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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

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


def _reader(path: Path) -> str:
    from fluid_build.providers._sql_safety import quote_string_literal

    literal = quote_string_literal(str(path))
    if path.suffix == ".parquet":
        return f"SELECT * FROM read_parquet({literal})"
    if path.suffix == ".csv":
        return f"SELECT * FROM read_csv({literal}, header = true, auto_detect = true)"
    return f"SELECT * FROM read_json({literal}, format = 'newline_delimited', auto_detect = true)"


def _holds(band: Any, value: Any) -> bool:
    """Whether a measured figure is within the rule's band."""
    from decimal import Decimal

    figure = Decimal(str(value if value is not None else 0))
    op, bound = band.operator, band.value
    if op == "mustBeBetween":
        low, high = (Decimal(str(b)) for b in bound)
        return low <= figure <= high
    limit = Decimal(str(bound))
    return {
        "mustBe": figure == limit,
        "mustBeLessThan": figure < limit,
        "mustBeLessOrEqualTo": figure <= limit,
        "mustBeGreaterThan": figure > limit,
        "mustBeGreaterOrEqualTo": figure >= limit,
    }[op]


def _needed(plan: Any, chosen: Sequence[str]) -> List[str]:
    """The chosen exposes and the child exposes their summaries read, transitively."""
    out: List[str] = []
    pending = list(chosen)
    while pending:
        expose_id = pending.pop(0)
        if expose_id in out:
            continue
        out.append(expose_id)
        if plan is not None:
            pending += plan.summary_children(expose_id)
    return out


def _measure(con: Any, rule: Any, table: Any) -> Optional[bool]:
    """Whether the rule's band holds, or ``None`` when it could not be measured."""
    try:
        row = con.execute(rule.measure(table)).fetchone()
    except Exception:  # noqa: BLE001 - named by the rule's id only, never the engine's message
        return None
    return _holds(rule.band, row[0] if row else 0) if rule.band is not None else None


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
    out_dir = Path(args.out_dir)
    if not in_dir.is_dir():
        raise _refusal("mask_input_missing", f"--in {in_dir} is not a directory")
    if out_dir.exists() and not out_dir.is_dir():
        raise _refusal("mask_out_unusable", f"--out {out_dir} is not a directory")
    if out_dir.resolve() == in_dir.resolve():
        raise _refusal("mask_out_is_input", "--out is the --in directory: name another one")
    record = _mask(contract, in_dir, out_dir, args.exposes)
    if args.json:
        cprint_literal(json.dumps(record, indent=2, sort_keys=True))
    else:
        _report(cprint_literal, record, out_dir)
    return 0


def _mask(
    contract: Mapping[str, Any], in_dir: Path, out_dir: Path, wanted: Optional[Sequence[str]]
) -> Dict[str, Any]:
    from fluid_build.build_runners._masking import (
        LandingMasker,
        MaskingPolicyError,
        masking_rules,
    )
    from fluid_build.data_rules import _compile
    from fluid_build.distortion._apply import DistortionPlan
    from fluid_build.distortion._keys import DistortionError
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
        maskers: Dict[str, Any] = {}
        for expose_id in chosen:
            masker = LandingMasker.for_expose(exposes[expose_id])
            if masker is not None:
                maskers[expose_id] = masker
    except (DistortionError, MaskingPolicyError) as exc:
        raise _refusal("mask_rule_refused", str(exc)) from None
    needed = _needed(plan, chosen)
    unknown = [i for i in needed if i not in exposes]
    if unknown:
        raise _refusal("mask_expose_unknown", f"the contract has no expose {', '.join(unknown)}")
    files = {i: _locate(in_dir, i) for i in needed}
    for path in in_dir.iterdir():  # exposes the rules may read but nothing masks
        stem = path.stem
        if stem in exposes and stem not in files and path.suffix[1:] in EXTENSIONS:
            files[stem] = path
    order = [i for i in (plan.order if plan is not None else list(exposes)) if i in needed]
    order += [i for i in needed if i not in order]

    out_dir.mkdir(parents=True, exist_ok=True)
    allow = DuckDBAllowlist.none().with_paths(*files.values()).with_dirs(out_dir)
    con = secure_duckdb_connect(":memory:", allow=allow)
    temps: List[Path] = []
    try:
        for masker in maskers.values():
            masker.install(con)
        for expose_id, path in files.items():
            con.execute(f'CREATE TEMP VIEW "in_{expose_id}" AS {_reader(path)}')
        rules = [r for r in _compile.compile_rules(contract, dialect="duckdb")]
        runnable = [
            r
            for r in rules
            if r.status == _compile.EXECUTABLE
            and r.counts is not None
            and r.expose in files
            and all(read in files for read in r.reads)
        ]
        before = {(r.expose, r.id): _measure(con, r, lambda e: f'"in_{e}"') for r in runnable}

        views: Dict[str, str] = {}
        records: Dict[str, List[Dict[str, str]]] = {}
        for expose_id in order:
            if expose_id not in needed:
                continue
            base = f'SELECT * FROM "in_{expose_id}"'
            sql = base
            try:
                if plan is not None and plan.applies_to(expose_id):
                    sql = plan.layer(con, expose_id, base, views)
                    records[expose_id] = plan.records(expose_id)
                con.execute(f'CREATE TEMP VIEW "d_{expose_id}" AS {sql}')
                views[expose_id] = f'SELECT * FROM "d_{expose_id}"'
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
                con.execute(f'CREATE TEMP VIEW "out_{expose_id}" AS {sql}')
            except (DistortionError, MaskingPolicyError) as exc:
                raise _refusal("mask_rule_refused", str(exc)) from None
            except Exception as exc:  # noqa: BLE001 - the engine's own text can hold a value
                raise _refusal(
                    "mask_failed",
                    f"masking expose {expose_id} failed ({type(exc).__name__}); no value is "
                    "shown here, and nothing was written",
                ) from None

        def after_table(e: str) -> str:
            return f'"out_{e}"' if e in needed else f'"in_{e}"'

        broken: List[str] = []
        failing: List[str] = []
        skipped: List[str] = []
        held: List[str] = []
        for r in runnable:
            was = before[(r.expose, r.id)]
            if was is None:
                skipped.append(r.id)
                continue
            if not was:
                failing.append(r.id)
                continue
            now = _measure(con, r, after_table)
            if now is None:
                skipped.append(r.id)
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
        for expose_id in needed:
            temp = out_dir / f".{expose_id}.parquet.{uuid.uuid4().hex}.tmp"
            temps.append(temp)
            from fluid_build.providers._sql_safety import quote_string_literal

            row = con.execute(
                f'COPY (SELECT * FROM "out_{expose_id}") TO {quote_string_literal(str(temp))} '
                "(FORMAT parquet)"
            ).fetchone()
            counts[expose_id] = int(row[0]) if row else 0
        document = _document(needed, records, counts, held, failing, skipped, len(runnable))
        mask_temp = out_dir / f".masking.json.{uuid.uuid4().hex}.tmp"
        temps.append(mask_temp)
        mask_temp.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", "utf-8")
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
                pass
        if plan is not None:
            plan.close(con)
        con.close()


def _document(
    needed: Sequence[str],
    records: Mapping[str, List[Dict[str, str]]],
    counts: Mapping[str, int],
    held: Sequence[str],
    failing: Sequence[str],
    skipped: Sequence[str],
    checked: int,
) -> Dict[str, Any]:
    """The record of a run: expose, column, kind, family, row counts and rule ids."""
    return {
        "exposes": {e: {"rows": counts.get(e, 0), "columns": records.get(e, [])} for e in needed},
        "rules": {
            "checked": checked,
            "held": sorted(set(held)),
            "alreadyFailing": sorted(set(failing)),
            "notMeasured": sorted(set(skipped)),
        },
    }


def _report(say: Any, record: Mapping[str, Any], out_dir: Path) -> None:
    say(f"mask: wrote {len(record['exposes'])} expose(s) to {out_dir}")
    for expose_id, entry in record["exposes"].items():
        say(f"  {expose_id}: {entry['rows']} row(s), {len(entry['columns'])} column(s) treated")
    rules = record["rules"]
    say(
        f"  rules: {len(rules['held'])} held on input and result, "
        f"{len(rules['alreadyFailing'])} already failing on the input, "
        f"{len(rules['notMeasured'])} not measured"
    )
    if rules["alreadyFailing"]:
        say("  already failing: " + ", ".join(rules["alreadyFailing"]))


__all__ = ["COMMAND", "register", "run"]
