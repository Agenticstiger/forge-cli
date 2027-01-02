# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid mask``: apply a contract's masking rules to records you already have.

Reads ``<in>/<exposeId>.parquet`` (or ``.csv`` or ``.jsonl``) for every expose the rules
need, applies every ``policy.privacy.masking`` rule of the chosen exposes (the string
strategies and the type-keeping ``scale``, ``shift`` and ``permute``), recomputes the derived
columns and summaries a distortion forces, and writes ``<out>/<exposeId>.parquet`` and
``<out>/masking.json``, the record of what was applied.

Before it writes, every rule about valid data the contract declares is measured on the input
and on the result. A rule whose band held on the input and fails on the result refuses the
write, and the message names the rule's id. A rule that already failed on the input is
reported and does not block. Files are written under a temporary name and renamed only when
every one was written.

Exit status: 0 when the records were written, 1 when the run was refused (nothing is written).
What the command prints and writes holds counts and ids of rules and columns, never a value, a
secret or a parameter.

Standard library only at module scope: registering the command loads nothing heavy.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

COMMAND = "mask"
EXTENSIONS = ("parquet", "csv", "jsonl")
_FILE_SAFE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")

_DESCRIPTION = """\
Apply a contract's masking rules (exposes[].policy.privacy.masking) to records you hold.

The records are read from --in, one file per expose (<exposeId>.parquet, .csv or .jsonl), and
the masked records are written to --out as <exposeId>.parquet, with masking.json beside them:
the rules applied, the families they share a parameter in, and the row counts.

scale, shift and permute keep a column's type and the contract's rules: a derived column or a
summary a distortion forces is recomputed from the distorted values. Every rule about valid
data the contract declares is measured before and after; a rule that held and now fails
refuses the write and is named. The secret is read from the environment variable (or keyring
entry) each rule names, never from the contract.

Exit status: 0 when the records were written, 1 when the run was refused (nothing is written).
"""

_EPILOG = """\
examples:
  fluid mask contract.fluid.yaml --in records/ --out masked/
  fluid mask contract.fluid.yaml --in records/ --out masked/ --expose dues --json
"""


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Wire ``fluid mask`` into the CLI."""
    p = subparsers.add_parser(
        COMMAND,
        help="Apply a contract's masking rules to records (type-keeping distortion included)",
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("contract", help="FLUID contract that declares the masking rules")
    p.add_argument(
        "--in", dest="in_dir", required=True, help="directory of <exposeId> record files"
    )
    p.add_argument(
        "--out", dest="out_dir", required=True, help="directory the masked records go to"
    )
    p.add_argument(
        "--expose",
        action="append",
        dest="exposes",
        metavar="ID",
        help="an exposeId to mask (repeatable; default: every expose with a masking rule)",
    )
    p.add_argument("--json", action="store_true", help="print the masking record as JSON")
    p.set_defaults(func=run)


def _refusal(event: str, detail: str, **context: str) -> Any:
    from fluid_build._contract_loader import CLIError

    return CLIError(1, event, {"detail": detail, **context})


def _locate(in_dir: Path, expose_id: str) -> Path:
    if not _FILE_SAFE.fullmatch(expose_id):
        raise _refusal("mask_expose_unnamed", f"exposeId {expose_id!r} cannot name a file")
    found = [in_dir / f"{expose_id}.{ext}" for ext in EXTENSIONS]
    found = [p for p in found if p.is_file()]
    if not found:
        raise _refusal(
            "mask_input_missing",
            f"no record file for expose {expose_id}: expected {expose_id}.parquet, "
            f"{expose_id}.csv or {expose_id}.jsonl in {in_dir}",
            next="put the file there, or leave the expose out with --expose",
        )
    if len(found) > 1:
        raise _refusal(
            "mask_input_ambiguous",
            f"more than one record file for expose {expose_id}: "
            + ", ".join(p.name for p in found),
        )
    return found[0]


def _literal(path: Path) -> str:
    """A DuckDB string literal of a file path (DuckDB reads a backslash as itself)."""
    from fluid_build.providers._sql_safety import quote_string_literal

    return quote_string_literal(path.as_posix(), backslash_escapes=False)


def _rel(prefix: str, expose_id: str) -> str:
    """The quoted name of a relation this command makes for an expose."""
    from fluid_build.providers._sql_safety import quote_identifier_for

    return quote_identifier_for("duckdb", f"{prefix}_{expose_id}")


def _reader(con: Any, path: Path, secret: Collection[str]) -> Tuple[str, List[str]]:
    """The read of ``path``, and the columns that it leaves out: a column of ``secret`` in another
    spelling."""
    from fluid_build.build_runners.duckdb._declared_types import is_one_column
    from fluid_build.build_runners.duckdb._spellings import (
        other_spellings,
        told_by,
        without,
        without_keys,
    )
    from fluid_build.providers._duckdb_compat import json_read

    literal = _literal(path)
    kind = {".parquet": "parquet", ".csv": "csv"}.get(path.suffix, "json")
    if kind == "parquet":
        plain = read = f"SELECT * FROM read_parquet({literal})"
    elif kind == "csv":
        plain = read = f"SELECT * FROM read_csv({literal}, header = true, auto_detect = true)"
    else:
        plain = f"SELECT * FROM read_json({literal}, format = 'newline_delimited')"
        read = json_read(con, f"{plain[:-1]}, auto_detect = true)")
    types = {str(row[0]): str(row[1]) for row in con.execute(f"DESCRIBE {read}").fetchall()}
    others = other_spellings(list(types), secret, told_by(con, kind, plain))
    whole = kind == "json" and "json" not in secret  # else the rule for the column covers it
    if whole and is_one_column(con, SimpleNamespace(run_id="", extras={}), plain):
        # A folder can have the name of a masked column, and the record a key of that name as well.
        kept = without_keys(con, read, types["json"], secret)
        if kept != read:
            raise _refusal(
                "mask_rule_refused",
                f"{path.name}: each record is read as one column json, as a map of its keys, and "
                "holds a key that the contract masks or restricts",
                next="write a record with at most 200 keys, and put those that are data into an "
                "object of it",
            )
    return without(read, others), others


def _needed(plan: Any, chosen: Sequence[str]) -> List[str]:
    """The chosen exposes and every expose a distortion forces to be written with them: the
    exposes of a summary's rows or total, and those that hold a column of a family the chosen
    ones distort or recompute, transitively."""
    out: List[str] = []
    pending = list(chosen)
    while pending:
        expose_id = pending.pop(0)
        if expose_id in out:
            continue
        out.append(expose_id)
        if plan is not None:
            pending += sorted(plan.companions(expose_id))
    return out


def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    """Mask the records; return the exit code."""
    from fluid_build._console import cprint_literal
    from fluid_build._contract_loader import load_contract_with_overlay
    from fluid_build._optional import require
    from fluid_build.cli.security import validate_cli_path

    require("duckdb", "local", "fluid mask")
    contract_path = validate_cli_path(args.contract, mode="read", file_type="contract")
    contract = load_contract_with_overlay(str(contract_path), None, logger)
    in_dir = Path(args.in_dir)
    # The engine reads a backslash in a path as a separator, so the directory is named the
    # way the engine names it: one form for the sandbox grant, the copy and the renames.
    out_dir = Path(str(args.out_dir).replace("\\", "/"))
    if not in_dir.is_dir():
        raise _refusal("mask_input_missing", f"--in {in_dir} is not a directory")
    if out_dir.exists() and not out_dir.is_dir():
        raise _refusal("mask_out_unusable", f"--out {out_dir} is not a directory")
    if out_dir.resolve() == in_dir.resolve():
        raise _refusal("mask_out_is_input", "--out is the --in directory: name another one")
    from fluid_build.cli._common import check_output_folders

    # Before the folder is made: one a link below the working folder takes outside it is
    # refused (``util/own_files``), so no masked record lands there.
    check_output_folders(str(out_dir / "masking.json"))
    record = _mask(contract, in_dir, out_dir, args.exposes)
    if args.json:
        cprint_literal(json.dumps(record, indent=2, sort_keys=True))
    else:
        _report(cprint_literal, record, out_dir)
    return 0


def _idle(chosen: Sequence[str], with_rules: Sequence[str], plan: Any) -> List[str]:
    """The chosen exposes no rule touches: they would be copied as they are, and the copy would
    pass for masked records. An expose a distortion recomputes or relates to a distorted one is
    not idle, whether or not it has a rule of its own."""
    return [
        i for i in chosen if i not in with_rules and not (plan is not None and plan.applies_to(i))
    ]


def _mask(
    contract: Mapping[str, Any], in_dir: Path, out_dir: Path, wanted: Optional[Sequence[str]]
) -> Dict[str, Any]:
    from fluid_build._contract_loader import CLIError
    from fluid_build.build_runners._masking import (
        LandingMasker,
        MaskingPolicyError,
        masking_rules,
        require_distortion_planned,
        secret_columns,
    )
    from fluid_build.data_rules import _compile
    from fluid_build.distortion._apply import DistortionPlan, measure_rule, safe_message
    from fluid_build.distortion._keys import DistortionError
    from fluid_build.providers._duckdb_compat import first_row
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    exposes = {
        str(e.get("exposeId")): e
        for e in contract.get("exposes") or []
        if isinstance(e, Mapping) and e.get("exposeId")
    }
    try:
        with_rules = [i for i, e in exposes.items() if masking_rules(e, allow_unsupported=True)]
    except MaskingPolicyError as exc:
        raise _refusal("mask_rule_invalid", str(exc)) from None
    chosen = list(dict.fromkeys(wanted)) if wanted else with_rules
    unknown = [i for i in chosen if i not in exposes]
    if unknown:
        raise _refusal("mask_expose_unknown", f"the contract has no expose {', '.join(unknown)}")
    if not chosen:
        raise _refusal("mask_no_rules", "no expose of the contract declares a masking rule")

    try:
        plan = DistortionPlan.build(contract)
    except (DistortionError, MaskingPolicyError) as exc:
        raise _refusal("mask_rule_refused", str(exc)) from None
    idle = _idle(chosen, with_rules, plan)
    if idle:
        raise _refusal(
            "mask_no_rules",
            f"expose {', '.join(idle)} declares no masking rule, so masking it would write its "
            "records unchanged",
            next="name an expose that has a masking rule",
        )
    needed = _needed(plan, chosen)
    unknown = [i for i in needed if i not in exposes]
    if unknown:
        raise _refusal("mask_expose_unknown", f"the contract has no expose {', '.join(unknown)}")
    # Every expose that is written gets its whole masking policy, the string strategies too.
    try:
        maskers: Dict[str, Any] = {}
        for expose_id in needed:
            masker = LandingMasker.for_expose(exposes[expose_id])
            if masker is not None:
                require_distortion_planned(masker.rules, plan, expose_id)
                maskers[expose_id] = masker
    except (DistortionError, MaskingPolicyError) as exc:
        raise _refusal("mask_rule_refused", str(exc)) from None
    files = {i: _locate(in_dir, i) for i in needed}
    for path in in_dir.iterdir():  # exposes the rules may read but nothing masks
        stem = path.stem
        if (
            stem in exposes
            and stem not in files
            and path.suffix[1:] in EXTENSIONS
            and _FILE_SAFE.fullmatch(stem)
        ):
            files[stem] = path
    order = [i for i in (plan.order if plan is not None else list(exposes)) if i in needed]
    order += [i for i in needed if i not in order]

    out_dir.mkdir(parents=True, exist_ok=True)
    allow = DuckDBAllowlist.none().with_paths(*files.values()).with_dirs(out_dir)
    con = secure_duckdb_connect(":memory:", allow=allow)
    temps: List[Path] = []
    try:
        try:
            for masker in maskers.values():
                masker.install(con)
        except MaskingPolicyError as exc:  # includes a missing numpy
            raise _refusal("mask_rule_refused", str(exc)) from None
        left_out: Dict[str, List[str]] = {}  # other spellings of a masked column
        for expose_id, path in files.items():
            try:
                secret = secret_columns(exposes.get(expose_id))
                read, left_out[expose_id] = _reader(con, path, secret)
                con.execute(f"CREATE TEMP VIEW {_rel('in', expose_id)} AS {read}")
            except CLIError:
                raise
            except Exception as exc:  # noqa: BLE001 - the engine's own text can hold a value
                raise _refusal(
                    "mask_failed",
                    f"reading the records of expose {expose_id} failed ({safe_message(exc)}); "
                    "nothing was written",
                ) from None
        rules = list(_compile.compile_rules(contract, dialect="duckdb"))
        runnable = [
            r
            for r in rules
            if r.status == _compile.EXECUTABLE
            and r.counts is not None
            and r.expose in files
            and all(read in files for read in r.reads)
        ]
        unmeasured: List[Dict[str, str]] = []
        for r in rules:
            if r.expose in files and r not in runnable:
                unmeasured.append({"id": r.id, "reason": _why_not_measured(r, files, _compile)})
        before = {(r.expose, r.id): measure_rule(con, r, lambda e: _rel("in", e)) for r in runnable}

        views: Dict[str, str] = {}
        records: Dict[str, List[Dict[str, Any]]] = {}
        for expose_id in order:
            base = f"SELECT * FROM {_rel('in', expose_id)}"
            sql = base
            try:
                if plan is not None and plan.applies_to(expose_id):
                    sql = plan.layer(con, expose_id, base, views)
                    counts_unchanged = plan.unchanged_counts(con, expose_id)
                    records[expose_id] = [dict(r) for r in plan.records(expose_id)]
                    for entry in records[expose_id]:
                        column = entry["column"].split(".", 1)[1]
                        if entry["kind"] == "scale" and column in counts_unchanged:
                            entry["unchanged"] = counts_unchanged[column]
                con.execute(f"CREATE TEMP VIEW {_rel('d', expose_id)} AS {sql}")
                views[expose_id] = f"SELECT * FROM {_rel('d', expose_id)}"
                masker = maskers.get(expose_id)
                if masker is not None:
                    columns = masker.landed_columns(con, views[expose_id], expose_id)
                    sql = masker.projection(views[expose_id], columns, con)
                    records.setdefault(expose_id, []).extend(
                        {"column": f"{expose_id}.{r.column}", "kind": r.strategy}
                        for r in masker.rules
                        if not r.distorting
                    )
                else:
                    sql = views[expose_id]
                con.execute(f"CREATE TEMP VIEW {_rel('out', expose_id)} AS {sql}")
            except (DistortionError, MaskingPolicyError) as exc:
                raise _refusal("mask_rule_refused", str(exc)) from None
            except Exception as exc:  # noqa: BLE001 - the engine's own text can hold a value
                raise _refusal(
                    "mask_failed",
                    f"masking expose {expose_id} failed ({safe_message(exc)}); nothing was "
                    "written",
                ) from None

        def after_table(e: str) -> str:
            return _rel("out", e) if e in needed else _rel("in", e)

        broken: List[str] = []
        failing: List[str] = []
        held: List[str] = []
        for r in runnable:
            was = before[(r.expose, r.id)]
            if was is None:
                unmeasured.append(
                    {
                        "id": r.id,
                        "reason": "the rule could not be measured (the engine refused its query, or a figure or a band bound is not a finite number)",
                    }
                )
                continue
            if not was:
                failing.append(r.id)
                continue
            now = measure_rule(con, r, after_table)
            if now is None:
                broken.append(r.id)  # held on the input and cannot be shown to hold now
            elif now:
                held.append(r.id)
            else:
                broken.append(r.id)
        if broken:
            raise _refusal(
                "mask_rule_broken",
                f"the masked records would break {len(broken)} rule(s) that held on the input: "
                + ", ".join(sorted(set(broken))),
                next="name a family so the columns a rule relates move together, or mask "
                "fewer columns; nothing was written",
            )

        counts: Dict[str, int] = {}
        try:
            for expose_id in needed:
                temp = out_dir / f".{expose_id}.parquet.{uuid.uuid4().hex}.tmp"
                temps.append(temp)
                row = first_row(
                    con.execute(
                        f"COPY (SELECT * FROM {_rel('out', expose_id)}) TO {_literal(temp)} "
                        "(FORMAT parquet)"
                    )
                )
                counts[expose_id] = int(row[0]) if row else 0
        except Exception as exc:  # noqa: BLE001 - the engine's own text can hold a value
            raise _refusal(
                "mask_failed",
                f"writing the masked records failed ({safe_message(exc)}); nothing was written",
            ) from None
        document = _document(needed, records, counts, held, failing, unmeasured, len(runnable))
        for expose_id in needed:
            if left_out[expose_id]:
                document["exposes"][expose_id]["leftOut"] = left_out[expose_id]
        mask_temp = out_dir / f".masking.json.{uuid.uuid4().hex}.tmp"
        temps.append(mask_temp)
        from fluid_build.util.own_files import write_text

        write_text(mask_temp, json.dumps(document, indent=2, sort_keys=True) + "\n")
        for expose_id, temp in zip(needed, temps, strict=False):
            os.replace(temp, out_dir / f"{expose_id}.parquet")
        os.replace(mask_temp, out_dir / "masking.json")
        temps = []
        return document
    finally:
        for temp in temps:
            try:
                temp.unlink()
            except OSError:
                # A leftover temp file holds distorted records only, beside the output the
                # user named; failing to remove it must not hide the error that got us here.
                pass
        if plan is not None:
            plan.close(con)
        con.close()


def _why_not_measured(rule: Any, files: Mapping[str, Path], compiled: Any) -> str:
    if rule.status != compiled.EXECUTABLE:
        return rule.reason or f"the compiler marks the rule {rule.status}"
    missing = [read for read in rule.reads if read not in files]
    if missing:
        return f"it reads {', '.join(missing)}, which has no record file in --in"
    return "the rule has no SQL to run"


def _document(
    needed: Sequence[str],
    records: Mapping[str, List[Dict[str, Any]]],
    counts: Mapping[str, int],
    held: Sequence[str],
    failing: Sequence[str],
    skipped: Sequence[Mapping[str, str]],
    checked: int,
) -> Dict[str, Any]:
    """The record of a run: expose, column, kind, family, row counts, rule ids and, for a rule
    that was not measured, the reason."""
    return {
        "exposes": {e: {"rows": counts.get(e, 0), "columns": records.get(e, [])} for e in needed},
        "rules": {
            "checked": checked,
            "held": sorted(set(held)),
            "alreadyFailing": sorted(set(failing)),
            "notMeasured": sorted(
                ({"id": r["id"], "reason": r["reason"]} for r in skipped),
                key=lambda r: (r["id"], r["reason"]),
            ),
        },
    }


def _report(say: Any, record: Mapping[str, Any], out_dir: Path) -> None:
    from fluid_build.build_runners.duckdb._spellings import LEFT_OUT
    from fluid_build.util.excerpt import excerpt

    say(f"mask: wrote {len(record['exposes'])} expose(s) to {out_dir}")
    for expose_id, entry in record["exposes"].items():
        say(f"  {expose_id}: {entry['rows']} row(s), {len(entry['columns'])} column(s) treated")
        for name in entry.get("leftOut", ()):
            say(f"  {expose_id}: column '{excerpt(name, 80)}' {LEFT_OUT}")
    rules = record["rules"]
    say(
        f"  rules: {len(rules['held'])} held on input and result, "
        f"{len(rules['alreadyFailing'])} already failing on the input, "
        f"{len(rules['notMeasured'])} not measured"
    )
    if rules["alreadyFailing"]:
        say("  already failing: " + ", ".join(rules["alreadyFailing"]))
    for entry in rules["notMeasured"]:
        say(f"  not measured: {entry['id']} ({entry['reason']})")


__all__ = ["COMMAND", "register", "run"]
