# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify``'s masking dimension: did the masked columns land treated?

For every ``exposes[].policy.privacy.masking[]`` rule, every non-null value of
the column in the landed data must have the shape its strategy produces
(``build_runners/_masking.py``, ``MaskingRule.shape``): 64 lowercase hex
characters for ``hash``, 32 for ``tokenize``, ``aesgcm:v1:`` and base64url for
``encrypt``, the kept characters around ``*`` for ``mask``. A value that does
not is counted, and one is enough to fail the dimension, CRITICAL, so
``--strict`` fails a pipeline that landed cleartext whatever wrote it: the
DuckDB runner, a dbt model, or a hand-copied file.

``scale`` and ``shift`` keep the column's type and have no value shape: the column is
reported at ``info`` level as not checkable from the data, never as a pass. ``permute`` relabels a
column's declared levels, so every non-null value must be a declared level (an ``enum(...)``
type's or a ``validationRules`` enum's) or one of the column's placeholders; the values that
are not are counted, and one is CRITICAL. A file that was never masked holds only declared levels
too, so ``--strict`` counts a ``permute`` column that passes as not checkable from the data.

It is a shape check, not proof: a cleartext value that happens to be 64 hex
characters passes as a hash. It never reads a value back into the report: only
counts leave the query, because the values that fail are the cleartext.

A rule naming a column the data does not have fails (the build refuses that
rule, so the data came from somewhere else), and so does ``k_anonymity``,
which the build refuses and which has no per-value shape to check.

Local files are checked with DuckDB's ``regexp_full_match`` (RE2); S3+Glue
tables with Athena's ``regexp_like`` anchored with ``\\A(?:...)\\z``, in the
same query that counts the rows (``_verify_athena._count_rows``); BigQuery
tables with GoogleSQL's ``REGEXP_CONTAINS`` (RE2, which also finds rather than
matches) under the same anchors, each pattern a query parameter, in the query
that counts the table (``_verify_bigquery``). Trino's
``regexp_like`` finds rather than matches ("the pattern only needs to be
contained within string"), and in the Java pattern syntax it documents ``$``
also matches before a final line terminator, so ``^...$`` would pass
``"<64 hex>\\n"``; ``\\A`` and ``\\z`` anchor the whole string in Java, Joni
and RE2J alike.
"""

from __future__ import annotations

import dataclasses
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.providers._sql_safety import quote_ansi_string_literal

#: Statuses, in each verifier's own vocabulary.
LOCAL_OK, LOCAL_BAD = "match", "mismatch"
ATHENA_OK, ATHENA_BAD = "pass", "fail"
#: A dimension none of whose columns can be checked from the data (scale and shift only).
NOT_CHECKABLE = "skip"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def declared_rules(expose: Mapping[str, Any]) -> Tuple[List[Any], Optional[str]]:
    """``(rules, problem)``: the expose's masking rules, or why they cannot be read."""
    from fluid_build.build_runners._masking import MaskingPolicyError, masking_rules

    try:
        return masking_rules(expose, allow_unsupported=True), None
    except MaskingPolicyError as exc:
        return [], str(exc)


def _entry(rule: Any, **fields: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "column": rule.column,
        "strategy": rule.strategy,
        "expected_shape": rule.shape_description,
    }
    entry.update(fields)
    return entry


def _unchecked(
    rule: Any, present: bool, where: str, levels: Sequence[str] = ()
) -> Optional[Dict[str, Any]]:
    """The entry for a rule that cannot be queried; ``None`` when it can."""
    if rule.distorting:
        if not present:
            return _entry(
                rule,
                status="fail",
                offending=None,
                non_null=None,
                message=f"column {rule.column} is not in {where}, so the rule cannot be checked",
            )
        if rule.strategy != "permute":
            return _entry(
                rule,
                status="info",
                offending=None,
                non_null=None,
                message=(
                    f"not checkable from the data: {rule.strategy} keeps the column's type and "
                    "leaves no value shape, so a distorted file reads like an untouched one; "
                    "the run record of the landing says whether it was applied"
                ),
            )
        if not levels:
            return _entry(
                rule,
                status="fail",
                offending=None,
                non_null=None,
                message="permute needs declared levels (an enum type or a validationRules enum)",
            )
        return None
    if not rule.appliable:
        return _entry(
            rule,
            status="fail",
            offending=None,
            non_null=None,
            message=(
                f"{rule.strategy} is not applied at landing (the build refuses it) and has no "
                "per-value shape to check"
            ),
        )
    if not present:
        return _entry(
            rule,
            status="fail",
            offending=None,
            non_null=None,
            message=f"column {rule.column} is not in {where}, so the rule cannot be checked",
        )
    return None


def _recorded(entry: Mapping[str, Any]) -> bool:
    """Whether the run record of the landing vouches for this rule (see :func:`apply_run_record`)."""
    return bool(entry.get("evidence"))


def _permute_passed(entries: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        e.get("strategy") == "permute" and e.get("status") == "pass" and not _recorded(e)
        for e in entries
    )


def dimension(
    entries: Sequence[Dict[str, Any]], *, ok: str, bad: str, problem: Optional[str] = None
) -> Dict[str, Any]:
    """The dimension from per-column entries (or from a rule set that would not parse)."""
    if problem:
        return {"status": bad, "columns": [], "message": f"masking rules unreadable: {problem}"}
    failed = [e for e in entries if e["status"] == "fail"]
    if not failed:
        recorded = [e for e in entries if _recorded(e)]
        checked = ", ".join(
            f"{e['column']} ({e['strategy']})"
            for e in entries
            if e["status"] != "info" and not _recorded(e)
        )
        if not checked and not recorded:
            kept = ", ".join(f"{e['column']} ({e['strategy']})" for e in entries)
            return {
                "status": NOT_CHECKABLE,
                "columns": list(entries),
                "message": "not checkable from the data" + (f": {kept}" if kept else ""),
            }
        parts = []
        if checked:
            parts.append(f"every non-null value has its strategy's shape: {checked}")
        if recorded:
            parts.append(
                "applied at landing, as the run record of the landing says for this file: "
                + ", ".join(f"{e['column']} ({e['strategy']})" for e in recorded)
            )
        message = "; ".join(parts)
        if _permute_passed(entries):
            # A file that was never masked holds only declared levels too, so the pass shows no
            # relabelling; --strict counts it as not checkable, and the line must say so.
            message += (
                "; permute is not checkable from the data (a file that was never masked holds "
                "the same levels), so --strict does not count it as applied"
            )
        return {"status": ok, "columns": list(entries), "message": message}
    return {
        "status": bad,
        "columns": list(entries),
        "message": "; ".join(f"{e['column']}: {e['message']}" for e in failed),
    }


def _counted(rule: Any, non_null: int, offending: int) -> Dict[str, Any]:
    if rule.distorting and offending:
        return _entry(
            rule,
            status="fail",
            offending=offending,
            non_null=non_null,
            message=(
                f"{offending:,} of {non_null:,} non-null value(s) are neither a declared level "
                "nor a placeholder of the column"
            ),
        )
    if rule.distorting:
        return _entry(
            rule,
            status="pass",
            offending=0,
            non_null=non_null,
            message=f"{non_null:,} non-null value(s), all declared levels or placeholders",
        )
    if offending:
        return _entry(
            rule,
            status="fail",
            offending=offending,
            non_null=non_null,
            message=(
                f"{offending:,} of {non_null:,} non-null value(s) are not "
                f"{rule.shape_description}; the column holds untreated values"
            ),
        )
    return _entry(
        rule,
        status="pass",
        offending=0,
        non_null=non_null,
        message=f"{non_null:,} non-null value(s), all {rule.shape_description}",
    )


#: ``(finish)``: the query's values, in order, to the dimension (``None``: no rules).
Finish = Callable[[Sequence[int]], Optional[Dict[str, Any]]]


def _plan(
    expose: Mapping[str, Any],
    columns: Sequence[str],
    *,
    where: str,
    untreated: Callable[[str, Any], str],
    outside: Callable[[str, "Known"], str],
    ok: str,
    bad: str,
    quote: Callable[[str], str] = _quote,
) -> Tuple[List[str], Finish]:
    """``(select expressions, finish)``: two per queryable rule, the column's
    non-null count and ``untreated(quoted column, rule)``, the count of its
    values without the rule's shape. Rules that cannot be queried get their
    entry without a query. ``quote`` is the dialect's identifier quoting:
    double quotes for DuckDB and Athena, backticks for GoogleSQL, where a
    double-quoted name is a string literal and ``count("msisdn")`` would
    count every row."""
    rules, problem = declared_rules(expose)
    present = {c.lower(): c for c in columns}
    known = {r.column.lower(): _known(expose, r.column) for r in rules if r.strategy == "permute"}
    entries: List[Optional[Dict[str, Any]]] = []
    queried: List[Tuple[int, Any]] = []
    selects: List[str] = []
    for rule in rules:
        actual = present.get(rule.column.lower())
        levels = known.get(rule.column.lower(), ((), (), ()))
        entry = _unchecked(rule, actual is not None, where, levels[0])
        entries.append(entry)
        if entry is None and actual is not None:
            ident = quote(actual)
            counted = outside(ident, levels) if rule.distorting else untreated(ident, rule)
            selects += [f"count({ident})", counted]
            queried.append((len(entries) - 1, rule))

    def finish(values: Sequence[int]) -> Optional[Dict[str, Any]]:
        if problem:
            return dimension([], ok=ok, bad=bad, problem=problem)
        if not rules:
            return None
        for n, (index, rule) in enumerate(queried):
            entries[index] = _counted(rule, int(values[2 * n]), int(values[2 * n + 1]))
        return dimension([e for e in entries if e is not None], ok=ok, bad=bad)

    return selects, finish


#: A permuted column's declared levels, placeholder values and placeholder prefixes.
Known = Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...]]


def _known(expose: Mapping[str, Any], column: str) -> Known:
    from fluid_build.data_rules import _model
    from fluid_build.distortion._apply import declared_levels

    try:
        (model,) = _model.build({"exposes": [dict(expose)]})
    except ValueError:
        return ((), (), ())
    from fluid_build.forge_datamodel.semantics_builder import nfc

    found = model.model.columns.get(nfc(column))
    values = tuple(found.placeholder_values) if found is not None else ()
    prefixes = tuple(found.placeholder_prefixes) if found is not None else ()
    return declared_levels(model, column), values, prefixes


def _outside_known(dialect: str, text: str, known: Known) -> str:
    """A condition that is true for a text that is no declared level and no placeholder."""
    from fluid_build.fluid_sql import sql_literal

    levels, values, prefixes = known
    members = ", ".join(sql_literal(dialect, v) for v in dict.fromkeys([*levels, *values]))
    tests = [f"{text} IN ({members})"] if members else []
    tests += [f"SUBSTR({text}, 1, {len(p)}) = {sql_literal(dialect, p)}" for p in prefixes]
    return f"NOT ({' OR '.join(tests)})" if tests else "TRUE"


# ── Local files (DuckDB) ────────────────────────────────────────────────


def _duckdb_untreated(ident: str, rule: Any) -> str:
    pattern = quote_ansi_string_literal(rule.shape)
    return (
        f"count(*) FILTER (WHERE {ident} IS NOT NULL AND NOT "
        f"regexp_full_match(CAST({ident} AS VARCHAR), {pattern}))"
    )


def _duckdb_outside(ident: str, known: Known) -> str:
    test = _outside_known("duckdb", f"CAST({ident} AS VARCHAR)", known)
    return f"count(*) FILTER (WHERE {ident} IS NOT NULL AND {test})"


def local_dimension(
    con: Any, relation_sql: str, columns: Sequence[str], expose: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    """The masking dimension for a file DuckDB reads as ``relation_sql``.

    ``None`` when the expose declares no masking rule.
    """
    selects, finish = _plan(
        expose,
        columns,
        where="the file",
        untreated=_duckdb_untreated,
        outside=_duckdb_outside,
        ok=LOCAL_OK,
        bad=LOCAL_BAD,
    )
    values: List[int] = []
    if selects:
        from fluid_build.providers._duckdb_compat import one_row

        row = one_row(con.execute(f"SELECT {', '.join(selects)} FROM ({relation_sql})"))
        values = [int(v or 0) for v in row]
    return finish(values)


# ── The run record of the landing ───────────────────────────────────────

#: A run record larger than this is not read: the records forge writes are a few kilobytes.
_MAX_RECORD_BYTES = 4 << 20


def _needs_record(entry: Mapping[str, Any]) -> bool:
    """A rule the data cannot show: a ``scale`` or ``shift`` (``info``), or a ``permute`` that
    passed its level check, which a file that was never masked passes too."""
    return not _recorded(entry) and (
        entry.get("status") == "info"
        or (entry.get("strategy") == "permute" and entry.get("status") == "pass")
    )


def _column_key(name: Any) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", str(name)).lower()


def _record_lists_file(record: Mapping[str, Any], file_path: Any, workdir: Any, now: Any) -> bool:
    """Whether the record's ``facets.landed.files`` holds ``file_path`` with ``now``'s digest."""
    from pathlib import Path

    landed = (record.get("facets") or {}).get("landed")
    files = landed.get("files") if isinstance(landed, Mapping) else None
    if not isinstance(files, Mapping):
        return False
    here = Path(file_path).resolve()
    for entry in files.values():
        if not isinstance(entry, Mapping) or not isinstance(entry.get("path"), str):
            continue
        listed = Path(entry["path"])
        listed = listed if listed.is_absolute() else Path(workdir) / listed
        if (
            listed.resolve() == here
            and entry.get("sha256") == now["sha256"]
            and entry.get("bytes") == now["bytes"]
        ):
            return True
    return False


@dataclasses.dataclass(frozen=True)
class LandedFile:
    """The file a masking dimension is read from, and where its run records are."""

    product_id: Optional[str]
    expose_id: str
    path: Any
    workdir: Any


def _record_paths(landed: LandedFile) -> List[Any]:
    """Every run record of the product, newest first; none for an id that is not a folder.

    No limit on how many: a record this machine did not sign is passed over when it is read,
    so any number of them cannot push a signed one out of view."""
    from pathlib import Path

    product_id = landed.product_id or ""
    if not product_id or any(c in product_id for c in "/\\\x00") or product_id in (".", ".."):
        return []
    base = Path(landed.workdir) / ".fluid" / "runs" / product_id
    try:
        found = sorted(base.glob("*/runs/*.json"), key=lambda p: p.name, reverse=True)
    except (OSError, ValueError):
        return []
    return found


def _read_record(path: Any) -> Optional[Dict[str, Any]]:
    """The run record at ``path`` when it is a JSON object of a size forge writes, in a regular
    file (never a link or a pipe, which would wait for a writer)."""
    from fluid_build.build_runners._state import read_record_file

    return read_record_file(path)


def _vouching_columns(record: Mapping[str, Any], landed: LandedFile, now: Any) -> Any:
    """``facets.masking.columns`` of ``record`` when it is of a run that succeeded and replaced the
    file (``full_refresh``: a file an append run left holds earlier runs' rows, written under
    whatever rules those runs had), names this expose and lists this file with its current digest
    and size; else ``None``."""
    facets = record.get("facets")
    if not isinstance(facets, dict) or record.get("state") != "succeeded":
        return None
    placed, masking = facets.get("landed"), facets.get("masking")
    if not isinstance(placed, dict) or not isinstance(masking, dict):
        return None
    if placed.get("mode") != "full_refresh" or masking.get("expose") != landed.expose_id:
        return None
    columns = masking.get("columns")
    if not isinstance(columns, dict):
        return None
    try:
        lists_it = _record_lists_file(record, landed.path, landed.workdir, now)
    except (OSError, ValueError, RuntimeError):
        return None  # a path in the record that cannot be resolved vouches for nothing
    return columns if lists_it else None


def _find_record(
    landed: LandedFile, now: Any, untrusted: Optional[List[Tuple[str, bool]]] = None
) -> Optional[Tuple[str, Mapping[str, Any]]]:
    """``(run id, facets.masking.columns)`` of the newest run record that vouches for the file
    and that this machine wrote (``fluid_build.util.record_trust``).

    A record that would vouch for the file but carries no check of this machine's (another
    machine's, an older release's, one that was edited or copied in) is skipped as if it were not
    there; when none was trusted, ``(file name, carries a check)`` of each is in ``untrusted`` (a
    list the caller passes) on return, and when a trusted one was found the list is left empty.
    """
    from pathlib import Path

    from fluid_build.util import record_trust

    for path in _record_paths(landed):
        record = _read_record(path)
        columns = _vouching_columns(record, landed, now) if record is not None else None
        if columns is None or record is None:
            continue
        if not record_trust.is_trusted_for(
            record, landed.product_id or "", Path(path).parent.parent.name
        ):
            if untrusted is not None:
                untrusted.append((path.name, record_trust.FIELD in record))
            continue
        if untrusted is not None:
            untrusted.clear()
        return str(record.get("run_id") or path.stem), columns
    return None


def apply_run_record(
    masking: Optional[Dict[str, Any]],
    landed: LandedFile,
    untrusted: Optional[List[Tuple[str, bool]]] = None,
) -> Optional[Dict[str, Any]]:
    """``masking`` with each rule the data cannot show marked as applied when the run record of
    the landing says so for this very file.

    The record counts only when it lists the file with the SHA-256 and size it has now, so a file
    replaced after landing, an unmasked copy of the source and a landing with no record stay as
    they were: unchecked. The record also has to list the rule's column with its strategy.
    The record must also be one this machine wrote (``fluid_build.util.record_trust``): a record
    without this machine's check, such as another machine's, an older release's or one that was
    edited or copied in, is read as no record at all; when no record was trusted and some were
    found, ``(file name, carries a check)`` of each is in ``untrusted`` (a list the caller passes)
    on return. This is evidence that the rule ran on this file, not proof
    against someone who can write the record and the file and holds this machine's key.
    """
    if not masking or not any(_needs_record(e) for e in masking.get("columns") or []):
        return masking
    if not landed.product_id:
        return masking
    from fluid_build.build_runners._landed_files import file_digest

    now = file_digest(landed.path)
    if now is None:
        return masking
    found = _find_record(landed, now, untrusted)
    if found is None:
        return masking
    run_id, columns = found
    listed = {_column_key(k): v for k, v in columns.items() if isinstance(v, Mapping)}
    entries: List[Dict[str, Any]] = []
    for entry in masking["columns"]:
        said = listed.get(_column_key(entry.get("column")))
        if _needs_record(entry) and said is not None and said.get("strategy") == entry["strategy"]:
            entry = {
                **entry,
                "status": "pass",
                "evidence": {"source": "run record", "run_id": run_id},
                "message": (
                    f"applied at landing: run {run_id} lists this {entry['strategy']} and holds "
                    "this file's digest; the data itself cannot show it"
                ),
            }
        entries.append(entry)
    return dimension(entries, ok=LOCAL_OK, bad=LOCAL_BAD)


# ── Athena ──────────────────────────────────────────────────────────────


def athena_regex(shape: str) -> str:
    """``shape`` anchored for Athena's ``regexp_like``, which finds rather than matches."""
    return f"\\A(?:{shape})\\z"


def _athena_untreated(ident: str, rule: Any) -> str:
    pattern = quote_ansi_string_literal(athena_regex(rule.shape))
    return (
        f"count_if({ident} IS NOT NULL AND NOT "
        f"regexp_like(CAST({ident} AS varchar), {pattern}))"
    )


def _athena_outside(ident: str, known: Known) -> str:
    test = _outside_known("athena", f"CAST({ident} AS varchar)", known)
    return f"count_if({ident} IS NOT NULL AND {test})"


def athena_plan(
    expose: Mapping[str, Any], table_columns: Sequence[str]
) -> Tuple[List[str], Finish]:
    """``(select expressions, finish)`` for the count query.

    The expressions go after ``COUNT(*)``; ``finish(values)`` turns the values
    they return (in order) into the dimension, or ``None`` when the expose
    declares no masking rule. Column names come from the Glue table.
    """
    return _plan(
        expose,
        table_columns,
        where="the Glue table",
        untreated=_athena_untreated,
        outside=_athena_outside,
        ok=ATHENA_OK,
        bad=ATHENA_BAD,
    )


# ── BigQuery ────────────────────────────────────────────────────────────


def bigquery_plan(
    expose: Mapping[str, Any], table_columns: Sequence[str]
) -> Tuple[List[str], List[Tuple[str, str]], Finish]:
    """``(select expressions, (parameter, pattern) pairs, finish)`` for the count query.

    As :func:`athena_plan`, in GoogleSQL: backtick-quoted columns, and
    ``REGEXP_CONTAINS`` against a named STRING parameter holding the anchored
    shape, so no pattern is spliced into the SQL. Column names come from the
    live table's schema.
    """
    from fluid_build.build_runners._bigquery_load import quote_bq_ident

    params: List[Tuple[str, str]] = []

    def untreated(ident: str, rule: Any) -> str:
        name = f"fluid_mask_shape_{len(params)}"
        params.append((name, athena_regex(rule.shape)))
        return (
            f"COUNTIF({ident} IS NOT NULL AND NOT "
            f"REGEXP_CONTAINS(CAST({ident} AS STRING), @{name}))"
        )

    def outside(ident: str, known: Known) -> str:
        test = _outside_known("bigquery", f"CAST({ident} AS STRING)", known)
        return f"COUNTIF({ident} IS NOT NULL AND {test})"

    selects, finish = _plan(
        expose,
        table_columns,
        where="the BigQuery table",
        untreated=untreated,
        outside=outside,
        ok=ATHENA_OK,
        bad=ATHENA_BAD,
        quote=quote_bq_ident,
    )
    return selects, params, finish


def note_unchecked(
    severity: Dict[str, Any], masking: Optional[Mapping[str, Any]]
) -> Dict[str, Any]:
    """The severity with a SUCCESS reason that says masking could not be checked from the
    data, when it could not be: the other checks passed, and that is all the line may claim."""
    if not masking or severity.get("level") != "SUCCESS":
        return severity
    if severity.get("reason") != "All checks passed":
        return severity
    if masking.get("status") == NOT_CHECKABLE:
        what = "masking"
    elif _permute_passed(masking.get("columns") or []):
        what = "permute"
    elif any(e.get("status") == "info" for e in masking.get("columns") or []):
        what = "a scale or shift rule"
    else:
        return severity
    return {**severity, "reason": f"The other checks passed; {what} is not checkable from the data"}


def severity_problem(masking: Optional[Mapping[str, Any]]) -> Optional[Tuple[str, str]]:
    """``(reason, action)`` when the dimension failed, for the CRITICAL grading."""
    if not masking or masking.get("status") in (LOCAL_OK, ATHENA_OK, NOT_CHECKABLE):
        return None
    return (
        f"masked column(s) did not land treated: {masking.get('message')}",
        "Rebuild with the masking rules applied (the DuckDB runner applies them at "
        "landing), then delete or overwrite the data that landed untreated",
    )
