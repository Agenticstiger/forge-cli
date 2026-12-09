# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid privacy-audit``: empirical privacy checks of synthetic records.

Reads the records a profile was released from (``--source``, the training set), the
synthetic records generated from that profile (``--synthetic``) and real records of the
same expose that the profile never read (``--holdout``), where they live, and writes the
checks as a JSON list of audit entries (``--out``). A run without a holdout is refused
unless ``--without-holdout`` says it is meant: then only the exact match runs.

Standard library only at module scope, so registering the command loads nothing heavy;
DuckDB, the profiler and the checks load when the command runs, and SynthEval only
for ``--membership``.

What the command prints and writes follows the profile's rule: nothing that depends on the
records leaves except the audit figures themselves, which are stated knowingly and rounded in
the direction that makes a check stricter. No row count, sample size, value or seed appears
in the output, a log or a refusal; a refusal names a column, a row number or a file.
"""

from __future__ import annotations

import argparse
import logging
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

COMMAND = "privacy-audit"

_DESCRIPTION = """\
Check synthetic records for what they give away about the records they were made from.

The records are read where they live, and only the audit entries leave. Three
checks, each stated with its threshold and whether it passed:

  exact-match            exactMatchShare: the share of synthetic rows equal to a training
                         row on every audited column (a missing value equals a missing value).
                         Passes when at most 0.01.
  nearest-record         closerToTrainingExcess: how far the share of synthetic rows whose
                         nearest training row is strictly closer than their nearest holdout
                         row (a tie counts b; Gower distance) lies above the share
                         independent rows would give by chance, b = training rows / (training
                         rows + holdout rows): (share - b) / (1 - b). About 0 for rows
                         independent of both tables, 1 for copies of training rows, negative
                         when they sit nearer the holdout. Passes when at most 0.2 (a share
                         of 0.6 at equal sizes). Needs --holdout, with at least a quarter as
                         many rows as the training records: a smaller holdout is refused,
                         so hold out at least a fifth of the records; and at least 1,000
                         synthetic rows. It can take minutes at 20,000 rows.
  membership-inference   miaMacroF1: how well a classifier tells training records from
                         holdout records (SynthEval). Passes when at most 0.6.
                         Needs --holdout and --membership, and the [audit] extra.

A threshold is a public choice: set one with --threshold <check>=<decimal>. When
the contract has a privacy block, a threshold above the default is refused: the
audit is held to the defaults or stricter.
The distance checks run on a sample of at most 20,000 rows of each table, each sampled on its
own; the exact match runs on every row. So above 20,000 training rows the nearest-record check
sees a sample of them and finds near copies of the sampled share only. The sample is the
same rows on every run over the same input in the same order with the same DuckDB version.
Each value is rounded to 3 places in the direction that makes the check stricter, and the
entry's result is computed from the rounded value. A holdout that is mostly the training
records is refused: the overlap is measured against the training table's own repetition, so a
table with few distinct rows is not refused for it.

Each entry also states a 95% interval and a verdict. The exact match has the exact (Clopper-Pearson)
interval of its share of synthetic rows. The nearest-record excess has a percentile bootstrap
over the sampled synthetic rows, with a fixed public seed. The membership figure has a Student t
interval on the spread of SynthEval's five repeats. An interval covers the sampling of the
synthetic rows, or the classifier's own randomness; it does not cover the sampling of the
training and holdout records or the 20,000-row cap. The verdict is passed or failed when the
whole interval lies on one side of the threshold and inconclusive when it lies on both; the
entry's result is still that of the stated value alone.

Exit status: 0 when every check that ran passed and no verdict is inconclusive, 1 when the audit
was refused (nothing is written), 2 when a check failed (the file is still written: a failed
check is stated), 3 when no check failed but a verdict is inconclusive (its interval lies on
both sides of the threshold, so the figure cannot say the check passed).
"""

_EPILOG = """\
examples:
  fluid privacy-audit contract.fluid.yaml --source real.csv --synthetic synth.csv \\
      --holdout holdout.csv --out audits.json
  fluid privacy-audit contract.fluid.yaml --source real.csv --synthetic synth.csv \\
      --without-holdout --threshold exact-match=0.005
"""

#: The direction each check's threshold holds: the value passes when at most the threshold.
PASSES_WHEN: Dict[str, str] = {
    "exact-match": "atMost",
    "membership-inference": "atMost",
    "nearest-record": "atMost",
}

#: A ``--table`` that names the role it is for: ``source``, ``synthetic`` or ``holdout``.
_ROLE_TABLE = re.compile(r"(source|synthetic|holdout)=(.+)\Z", re.DOTALL)


def register(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Wire ``fluid privacy-audit`` into the CLI."""
    p = subparsers.add_parser(
        COMMAND,
        help="Check synthetic records against the records they were made from (audit entries)",
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("contract", help="FLUID contract that declares the expose")
    p.add_argument(
        "--expose",
        "--expose-id",
        dest="expose_id",
        help="exposeId to audit (default: the contract's only expose)",
    )
    where = (
        "a .ndjson, .jsonl, .csv or .parquet file (a path or a file:// URL), or a "
        "postgres://, mysql:// or sqlite:/// database URI"
    )
    p.add_argument(
        "--source",
        required=True,
        help=f"the records the profile was released from, the training set: {where}",
    )
    p.add_argument(
        "--synthetic",
        required=True,
        help=f"the synthetic records generated from that profile: {where}",
    )
    p.add_argument(
        "--holdout",
        help=(
            "real records of the same expose that the profile never read, at least a quarter as "
            "many as the training records; the nearest-record and membership checks compare "
            "against them, and the nearest-record check can take minutes at 20,000 rows. A run "
            "needs it or --without-holdout"
        ),
    )
    p.add_argument(
        "--without-holdout",
        action="store_true",
        help=(
            "run without holdout records: only the exact match runs, and the report says the "
            "nearest-record and membership-inference checks were not run"
        ),
    )
    p.add_argument(
        "--table",
        action="append",
        help=(
            "the table of records read from a database, as name or schema.name: bare for every "
            "database, or source=NAME (the training records), synthetic=NAME or holdout=NAME "
            "for one of them; each at most once"
        ),
    )
    p.add_argument(
        "--out",
        help="where the audit entries go, as JSON (default: ./<exposeId>.privacy-audit.json)",
    )
    p.add_argument(
        "--threshold",
        action="append",
        metavar="CHECK=DECIMAL",
        help=(
            "the threshold of one check, a decimal from 0 to 1 with at most 3 decimal places "
            "(exact-match, nearest-record or membership-inference); one per check. A public "
            "choice, never taken from the records"
        ),
    )
    p.add_argument(
        "--membership",
        action="store_true",
        help=(
            "also run SynthEval's membership inference check; needs --holdout and "
            "pip install 'data-product-forge[audit]'"
        ),
    )
    p.add_argument("--env", help="environment overlay to apply to the contract first")
    p.set_defaults(func=run)


def _refusal(event: str, detail: str, context: Dict[str, str]) -> Any:
    """A :class:`CLIError` whose first context line says what happened (as ``fluid profile``)."""
    from fluid_build.cli.profile_cmd import _refusal as refusal

    return refusal(event, detail, context)


def _thresholds(given: Optional[Sequence[str]]) -> Dict[str, Decimal]:
    """Each check's threshold: the default, or the ``--threshold`` given. Refuses a form that is
    not NAME=VALUE, a name that is no check or is given twice, a value that is no decimal, one
    outside 0 to 1 and one stated to more than 3 places, before any record is read."""
    from fluid_build.profiler.audit import document

    chosen = {name: Decimal(text) for name, text in document.DEFAULT_THRESHOLDS.items()}
    seen: set = set()
    for item in given or []:
        name, sep, text = item.partition("=")
        if not sep:
            raise _refusal(
                "privacy_audit_threshold_invalid",
                "--threshold is written NAME=VALUE",
                {
                    "checks": ", ".join(document.CHECKS),
                    "read": "nothing: no record was read",
                    "next": "write it as --threshold <check>=<decimal>",
                },
            )
        if name not in chosen:
            raise _refusal(
                "privacy_audit_threshold_unknown",
                f"--threshold {name!r} names no check",
                {
                    "checks": ", ".join(document.CHECKS),
                    "read": "nothing: no record was read",
                    "next": "write it as --threshold <check>=<decimal>",
                },
            )
        if name in seen:
            raise _refusal(
                "privacy_audit_threshold_repeated",
                f"the threshold of {name} is given more than once",
                {"read": "nothing: no record was read", "next": "give one threshold per check"},
            )
        seen.add(name)
        try:
            chosen[name] = document.parse_threshold(text)
        except ValueError as exc:
            raise _refusal(
                "privacy_audit_threshold_invalid",
                f"the threshold of {name} {exc}",
                {
                    "read": "nothing: no record was read",
                    "next": "give a decimal from 0 to 1 with at most 3 decimal places",
                },
            ) from None
    return chosen


def _refuse_before_reading(args: argparse.Namespace) -> Dict[str, Decimal]:
    """The thresholds, after refusing the flag combinations no record needs to be read for."""
    holdout = getattr(args, "holdout", None)
    membership_asked = getattr(args, "membership", False)
    if getattr(args, "without_holdout", False) and (holdout or membership_asked):
        raise _refusal(
            "privacy_audit_without_holdout_conflict",
            "--without-holdout runs no check that compares with holdout records, and "
            + ("--holdout names some" if holdout else "--membership needs them"),
            {
                "read": "nothing: no record was read",
                "next": "leave --without-holdout out, or leave "
                + ("--holdout" if holdout else "--membership")
                + " out",
            },
        )
    if membership_asked and not holdout:
        raise _refusal(
            "privacy_audit_membership_needs_holdout",
            "--membership compares the training records with holdout records, and --holdout "
            "names none",
            {
                "read": "nothing: no record was read",
                "next": "give --holdout, or leave --membership out",
            },
        )
    thresholds = _thresholds(getattr(args, "threshold", None))
    _, named_tables = _parse_tables(getattr(args, "table", None))
    if getattr(args, "without_holdout", False):
        absent = [
            name
            for name in (item.partition("=")[0] for item in getattr(args, "threshold", None) or [])
            if name in ("nearest-record", "membership-inference")
        ]
        if "holdout" in named_tables or absent:
            raise _refusal(
                "privacy_audit_without_holdout_conflict",
                "--without-holdout runs no check that compares with holdout records, and "
                + (
                    "--table names the holdout records"
                    if "holdout" in named_tables
                    else f"--threshold sets the threshold of {absent[0]}, which does not run"
                ),
                {
                    "read": "nothing: no record was read",
                    "next": "leave --without-holdout out, or leave that flag out",
                },
            )
    if not holdout and not getattr(args, "without_holdout", False):
        raise _refusal(
            "privacy_audit_holdout_required",
            "no --holdout was given, and without holdout records the audit can only run the "
            "exact match",
            {
                "read": "nothing: no record was read",
                "next": "give --holdout, or give --without-holdout to run the exact match alone",
            },
        )
    if membership_asked:
        from fluid_build.profiler.audit import membership

        try:
            membership.require_installed()
        except membership.MembershipUnavailable as exc:
            raise _refusal(
                "privacy_audit_membership_unavailable",
                str(exc),
                {"read": "nothing: no record was read", "next": membership.AUDIT_INSTALL_COMMAND},
            ) from None
    return thresholds


def _parse_tables(given: Optional[Sequence[str]]) -> Tuple[Optional[str], Dict[str, str]]:
    """The bare ``--table`` and the ``role=NAME`` ones. Refuses a role given twice."""
    from fluid_build.profiler.audit import checks

    bare: Optional[str] = None
    named: Dict[str, str] = {}
    for item in given or []:
        match = _ROLE_TABLE.match(item)
        role = match.group(1) if match else "bare"
        if (bare is not None and role == "bare") or role in named:
            which = (
                "a bare --table"
                if role == "bare"
                else f"a --table for the {checks._role(role)} records"
            )
            raise _refusal(
                "privacy_audit_table_repeated",
                f"{which} is given more than once",
                {"read": "nothing: no record was read", "next": "give one --table per role"},
            )
        if match:
            named[role] = match.group(2)
        else:
            bare = item
    return bare, named


def _tables(given: Optional[Sequence[str]], located: Dict[str, str]) -> Dict[str, str]:
    """The table of each role's records. A bare ``--table`` is the table of every database role
    and of no file; ``role=NAME`` is that role's own. Refuses, naming the role, records in a
    database with no table, a table named for records in a file, and a bare table when none of
    the records is in a database."""
    from fluid_build.profiler import sources
    from fluid_build.profiler.audit import checks

    bare, named = _parse_tables(given)
    in_database = {
        role: location.split("://", 1)[0].lower() in sources.DATABASE_SCHEMES
        for role, location in located.items()
        if "://" in location
    }
    if bare is not None and not any(in_database.values()):
        raise checks.AuditRefused(
            "privacy_audit_table_unused",
            "--table names a table, and none of the records is read from a database",
            {"read": "nothing: no record was read", "next": "leave --table out"},
        )
    chosen: Dict[str, str] = {}
    for role in located:
        name = named.get(role, bare if in_database.get(role) else None)
        if in_database.get(role) and name is None:
            raise checks.AuditRefused(
                "privacy_audit_table_missing",
                f"the {checks._role(role)} records are in a database, and no table is named "
                "for them",
                {
                    "read": "nothing: no record was read",
                    "next": f"name it with --table {role}=NAME",
                },
            )
        if name is not None and not in_database.get(role):
            raise checks.AuditRefused(
                "privacy_audit_table_unused",
                f"a table is named for the {checks._role(role)} records, and they are a file, "
                "which is one table",
                {"read": "nothing: no record was read", "next": "leave that --table out"},
            )
        if name is not None:
            chosen[role] = str(name)
    return chosen


def _as_refusal(exc: Exception, located: Sequence[str]) -> Any:
    """The :class:`CLIError` for a refusal from the audit; nothing has been written."""
    from fluid_build.profiler import runner, sources
    from fluid_build.profiler.audit import checks, membership

    if isinstance(exc, checks.AuditRefused):
        return _refusal(exc.event, str(exc), exc.context)
    if isinstance(exc, membership.MembershipUnavailable):
        return _refusal(
            "privacy_audit_membership_unavailable",
            str(exc),
            {"written": "nothing", "next": membership.AUDIT_INSTALL_COMMAND},
        )
    if isinstance(exc, membership.MembershipFailed):
        return _refusal(
            "privacy_audit_membership_failed",
            str(exc),
            {"written": "nothing", "next": "run the audit without --membership"},
        )
    if isinstance(exc, runner.ProfileError):
        event = re.sub(r"^profile_", "privacy_audit_", exc.event)
        return _refusal(event, str(exc), exc.context)
    if isinstance(exc, sources.SourceError):
        return _refusal(
            "privacy_audit_source_unreadable",
            str(exc),
            {"read from": ", ".join(sources.describe_source(each) for each in located)},
        )
    # Anything else is a defect, and its text may hold a count or a value: only its type
    # is named, and nothing is logged.
    return _refusal(
        "privacy_audit_failed",
        f"the audit stopped on an unexpected error ({type(exc).__name__})",
        {"written": "nothing"},
    )


def _refuse_weaker_than_policy(
    contract: Any, given: Optional[Sequence[str]], thresholds: Dict[str, Decimal]
) -> None:
    """Under the contract's ``privacy`` block, refuse a threshold weaker than the default.

    The block sets no threshold of its own for these checks, so a contract that has one holds
    the audit to forge's defaults or stricter: each check passes when its value is at most the
    threshold (:data:`PASSES_WHEN`), so a larger threshold is weaker. Without the block a threshold is the operator's
    choice, as before. A block that cannot be read as written refuses the audit. Both refusals
    come before any record is read.
    """
    from fluid_build.forge_datamodel.privacy_policy import PolicyBroken, read_policy
    from fluid_build.profiler.audit import document

    try:
        rules = read_policy(contract)
    except PolicyBroken as exc:
        raise _refusal(
            "privacy_audit_privacy_policy_invalid",
            f"the contract's privacy block cannot be enforced: {exc}",
            {
                "read": "nothing: no record was read",
                "next": "correct the block (`fluid validate` names what is wrong), then audit",
            },
        ) from None
    if rules is None:
        return
    for item in given or []:
        name = item.partition("=")[0]
        floor = Decimal(document.DEFAULT_THRESHOLDS[name])
        weaker = (
            thresholds[name] > floor
            if PASSES_WHEN[name] == document.AT_MOST
            else thresholds[name] < floor
        )
        if weaker:
            raise _refusal(
                "privacy_audit_threshold_weaker_than_policy",
                f"--threshold {item} is weaker than {floor}, the threshold an audit of a "
                "contract with a privacy block is held to",
                {
                    "read": "nothing: no record was read",
                    "next": (
                        f"give --threshold {name}={floor} or "
                        + ("less" if PASSES_WHEN[name] == document.AT_MOST else "more")
                        + ", or leave it out"
                    ),
                },
            )


def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    """Run the checks and write the entries; return the exit code."""
    thresholds = _refuse_before_reading(args)
    from fluid_build._console import cprint_literal
    from fluid_build._contract_loader import CLIError, load_contract_with_overlay
    from fluid_build._optional import require
    from fluid_build.cli.core import FluidCLIError
    from fluid_build.cli.profile_cmd import _out_path, _write, refuse_policy_overlay
    from fluid_build.cli.security import validate_cli_path
    from fluid_build.profiler import runner, sources
    from fluid_build.profiler.audit import checks, document, membership

    require("duckdb", "profile", "fluid privacy-audit")
    located = {"source": args.source, "synthetic": args.synthetic}
    if args.holdout:
        located["holdout"] = args.holdout
    contract_path = validate_cli_path(args.contract, mode="read", file_type="contract")
    contract = load_contract_with_overlay(str(contract_path), args.env, logger)
    refuse_policy_overlay("privacy_audit", args.env, contract_path, contract, logger)
    _refuse_weaker_than_policy(contract, getattr(args, "threshold", None), thresholds)
    workspace = None
    try:
        expose_id = runner.resolve_expose_id(contract, args.expose_id)
        columns, skipped = checks.audit_columns(contract, expose_id)
        if not columns:
            raise checks.AuditRefused(
                "privacy_audit_no_columns",
                f"exposes[{expose_id}] has no column the audit reads",
                {"read": "nothing: no record was read"},
            )
        given = args.out or (
            f"{expose_id}.privacy-audit.json"
            if re.fullmatch(r"[A-Za-z0-9_.-]+", expose_id)
            else None
        )
        if given is None:
            raise runner.ProfileError(
                "profile_out_required",
                f"{expose_id!r} cannot name a file",
                {"next": "name the file with --out"},
            )
        out = _out_path(given, expose_id, list(located.values()))
        _refuse_out(out, contract_path)
        tables = _tables(args.table, located)
        prepared = {}
        names = [column.name for column in columns]
        for role, location in located.items():
            try:
                read = sources.read_columns(
                    location,
                    names,
                    table=tables.get(role),
                    scales=runner.column_scales(contract, expose_id),
                )
            except sources.SourceError as exc:
                raise sources.SourceError(f"the {checks._role(role)} records: {exc}") from None
            prepared[role] = checks.prepare_table(role, read, columns)
            del read
        workspace = checks.Workspace(
            columns, prepared["source"], prepared["synthetic"], prepared.get("holdout")
        )
        entries = _run_checks(workspace, args, thresholds, document, membership)
        _write(out, document.render(entries))
    except (CLIError, FluidCLIError):
        raise
    except Exception as exc:  # noqa: BLE001 - named by type only, see _as_refusal
        raise _as_refusal(exc, list(located.values())) from None
    finally:
        if workspace is not None:
            workspace.close()
    _report(cprint_literal, expose_id, entries, columns, skipped, out, bool(args.holdout))
    if any(each["result"] == "failed" for each in entries):
        return 2
    return 3 if any(each.get("verdict") == "inconclusive" for each in entries) else 0


def _refuse_out(out: Path, contract_path: Path) -> None:
    """Refuse an ``--out`` that is a directory or the contract, before any record is read."""
    from fluid_build.profiler.runner import ProfileError

    try:
        if out.is_dir():
            raise ProfileError(
                "profile_out_is_a_directory",
                f"{out} is a directory",
                {"read": "nothing: no record was read", "next": "name a file with --out"},
            )
        if out.exists() and out.samefile(contract_path):
            raise ProfileError(
                "profile_out_is_the_contract",
                f"{out} is the contract",
                {"read": "nothing: no record was read", "next": "name another file with --out"},
            )
    except OSError as exc:
        raise ProfileError(
            "profile_out_unusable",
            f"{out} cannot be used: {exc.strerror or type(exc).__name__}",
        ) from None


def _run_checks(
    workspace: Any,
    args: argparse.Namespace,
    thresholds: Dict[str, Decimal],
    document: Any,
    membership: Any,
) -> List[Dict[str, Any]]:
    """Every check that can run, as audit entries."""
    from fractions import Fraction

    from fluid_build import __version__

    own = {"name": "data-product-forge", "version": __version__}
    workspace.require_holdout_large_enough()
    workspace.require_distinct_holdout()
    from fluid_build.profiler.audit import intervals

    hits, rows = workspace.exact_match_counts()
    low, high = intervals.clopper_pearson(hits, rows)
    entries = [
        document.with_interval(
            document.entry(
                "exact-match",
                tool=own,
                metric="exactMatchShare",
                value=Fraction(hits, rows),
                threshold=thresholds["exact-match"],
                passes_when=PASSES_WHEN["exact-match"],
            ),
            low=low,
            high=high,
            method="clopper-pearson",
        )
    ]
    if workspace.has_holdout:
        excess, (low, high) = workspace.closer_to_training_figure()
        entries.append(
            document.with_interval(
                document.entry(
                    "nearest-record",
                    tool=own,
                    metric="closerToTrainingExcess",
                    value=excess,
                    threshold=thresholds["nearest-record"],
                    passes_when=PASSES_WHEN["nearest-record"],
                ),
                low=low,
                high=high,
                method="bootstrap-percentile",
            )
        )
    if args.membership:
        frames = workspace.sampled_frames()
        macro_f1, spread = membership.membership_figure(
            frames["training"],
            frames["synthetic"],
            frames["holdout"],
            categorical=[each.name for each in workspace.columns if each.domain == "category"],
            numerical=[each.name for each in workspace.columns if each.domain != "category"],
        )
        member = document.entry(
            "membership-inference",
            tool={"name": "syntheval", "version": membership.SYNTHEVAL_VERSION},
            metric="miaMacroF1",
            value=Fraction(macro_f1),
            threshold=thresholds["membership-inference"],
            passes_when=PASSES_WHEN["membership-inference"],
        )
        bounds = None if spread is None else intervals.t_interval(macro_f1, spread)
        entries.append(
            member
            if bounds is None
            else document.with_interval(
                member, low=bounds[0], high=bounds[1], method="student-t-4df"
            )
        )
    return entries


def _report(
    say: Any,
    expose_id: str,
    entries: Sequence[Dict[str, Any]],
    columns: Sequence[Any],
    skipped: Sequence[Tuple[str, str]],
    out: Path,
    holdout_given: bool,
) -> None:
    """Print the audit's figures and what was not run: no count, no value, no seed."""
    say(f"privacy-audit: exposes[{expose_id}]")
    for each in entries:
        say(
            f"  {each['name']}: {each['metric']} {each['value']} "
            f"(passes when {'at most' if each['passesWhen'] == 'atMost' else 'at least'} "
            f"{each['threshold']}): {each['result']}"
        )
        bounds = each.get("interval")
        if bounds:
            say(
                f"    {int(float(bounds['level']) * 100)}% interval {bounds['low']} to "
                f"{bounds['high']} ({bounds['method']}): {each['verdict']}"
            )
    ran = {each["name"] for each in entries}
    if not holdout_given:
        say(
            "  Not run: nearest-record and membership-inference compare with holdout "
            "records, and --without-holdout was given"
        )
    elif "membership-inference" not in ran:
        say("  Not run: membership-inference (ask for it with --membership)")
    if "nearest-record" in ran:
        say("  The distance checks ran on a sample of at most 20,000 rows of each table.")
    say("  Audited columns: " + ", ".join(each.name for each in columns))
    for name, reason in skipped:
        say(f"  Not audited: column {name!r}: {reason}")
    unsure = [each["name"] for each in entries if each.get("verdict") == "inconclusive"]
    if unsure:
        say(
            "  Inconclusive: "
            + ", ".join(unsure)
            + " (the interval lies on both sides of the threshold: a larger holdout or more "
            "synthetic rows narrows it)"
        )
    failed = [each["name"] for each in entries if each["result"] == "failed"]
    if failed:
        say("  Failed: " + ", ".join(failed) + " (stated in the file, never dropped)")
    say(f"  Audit entries written to {out}")
