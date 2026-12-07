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


def _permute_passed(entries: Sequence[Mapping[str, Any]]) -> bool:
    return any(e.get("strategy") == "permute" and e.get("status") == "pass" for e in entries)


def dimension(
    entries: Sequence[Dict[str, Any]], *, ok: str, bad: str, problem: Optional[str] = None
) -> Dict[str, Any]:
    """The dimension from per-column entries (or from a rule set that would not parse)."""
    if problem:
        return {"status": bad, "columns": [], "message": f"masking rules unreadable: {problem}"}
    failed = [e for e in entries if e["status"] == "fail"]
    if not failed:
        checked = ", ".join(
            f"{e['column']} ({e['strategy']})" for e in entries if e["status"] != "info"
        )
        if not checked:
            kept = ", ".join(f"{e['column']} ({e['strategy']})" for e in entries)
            return {
                "status": NOT_CHECKABLE,
                "columns": list(entries),
                "message": "not checkable from the data" + (f": {kept}" if kept else ""),
            }
        message = f"every non-null value has its strategy's shape: {checked}"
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
