# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Argparse shims for the day-2 ops modules.

The ops modules (``status``, ``logs``, ``run_diff``, ``retention``) ship pure
report-builder functions that take a ``StateStore`` and return dataclasses.
This module wires them to argparse subparsers and renders the dataclasses to
human or JSON output.

Naming policy: avoids collision with the existing top-level
``fluid status / doctor / auth`` commands by grouping run-record introspection
under ``fluid runs <verb>`` and using ``fluid retention`` standalone.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any, Optional

from fluid_build.cli import _signing_notice
from fluid_build.cli.console import cprint, cprint_literal
from fluid_build.util.masked_values import mask_emitted

# ── Common helpers ─────────────────────────────────────────────────────


def _state_root(args: argparse.Namespace) -> Path:
    """Resolve the state-store root from CLI args or convention.

    Convention: ``./.fluid`` under the current working directory. Override via
    ``--state-root <path>``.
    """
    raw = getattr(args, "state_root", None)
    return Path(raw).resolve() if raw else (Path.cwd() / ".fluid").resolve()


def _build_state_store(state_root: Path):
    """Build a FileStateStore rooted at ``<state_root>``.

    The runner already lays down records under
    ``<state_root>/runs/<product>/<build>/runs/<run-id>.json`` —
    ``FileStateStore.__init__`` takes the parent (``.fluid/`` by convention)
    and the store appends ``runs/...`` itself.

    Lazy import — keeps the cli help fast and lets ``fluid runs --help`` work
    even if the build_runners subtree is broken.
    """
    from fluid_build.build_runners._state import FileStateStore

    return FileStateStore(state_root)


def _write_json(document: Any, **options: Any) -> None:
    """Write ``document`` to stdout as JSON, with every string in it masked as the console
    masks what it prints. Field ids stay as written."""
    json.dump(mask_emitted(document), sys.stdout, **options)


def _emit(args: argparse.Namespace, payload: Any) -> int:
    """Render ``payload`` (dataclass or dict) as JSON when ``--json`` is set,
    or as a human-readable plain block otherwise.
    """
    if is_dataclass(payload):
        payload = asdict(payload)
    if getattr(args, "json", False):
        _write_json(payload, indent=2, sort_keys=True, default=str)
        sys.stdout.write("\n")
        return 0
    _print_human(payload)
    return 0


def _scrub(value: Any) -> Any:
    """``value`` with every string, and every key, passed through the secret redactor: for a
    report that quotes what a contract wrote."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    if isinstance(value, dict):
        return {_scrub(k): _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return redact_secret_text(value) if isinstance(value, str) else value


def _print_human(d: Any, indent: int = 0) -> None:
    pad = "  " * indent
    if isinstance(d, dict):
        for k, v in d.items():
            if isinstance(v, (dict, list)) and v:
                cprint_literal(f"{pad}{k}:")
                _print_human(v, indent + 1)
            else:
                cprint_literal(f"{pad}{k}: {v}")
    elif isinstance(d, list):
        for item in d:
            if isinstance(item, dict):
                cprint_literal(f"{pad}-")
                _print_human(item, indent + 1)
            else:
                cprint_literal(f"{pad}- {item}")
    else:
        cprint_literal(f"{pad}{d}")


# ── `fluid runs` umbrella ──────────────────────────────────────────────


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    """Attach ``--state-root`` + ``--json`` to a leaf subparser.

    These need to live on the leaf rather than the parent because argparse
    subparsers don't inherit parent args — putting ``--json`` on
    ``fluid runs`` makes it invalid as ``fluid runs status --json``.
    """
    p.add_argument(
        "--state-root",
        help="Path to the .fluid state directory (default: ./.fluid)",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON")


def _add_release_flags(p: argparse.ArgumentParser) -> None:
    """The flags that make ``fluid runs status`` read sealed releases instead of run records."""
    p.add_argument(
        "--release-dir",
        action="append",
        dest="release_dirs",
        metavar="DIR",
        help=(
            "Read the sealed releases `fluid ship --release-dir` published (DIR is one release "
            "or a directory of them; repeatable) and say which was in force: for jobs Forge "
            "does not run, which leave no run record. Replaces the run records."
        ),
    )
    p.add_argument(
        "--on",
        metavar="YYYY-MM-DD",
        help="With --release-dir: the UTC day to answer for (default: now)",
    )
    p.add_argument(
        "--env",
        metavar="NAME",
        help=(
            "With --release-dir: answer only for the releases of this environment "
            "(default: one answer per environment the releases name)"
        ),
    )


def register_runs(subparsers: argparse._SubParsersAction) -> None:
    """Register ``fluid runs {status,verify-release,receipt,deploy,logs,diff}``."""
    p = subparsers.add_parser(
        "runs",
        help=(
            "Inspect run history and sealed releases "
            "(status / verify-release / receipt / deploy / logs / diff)"
        ),
    )
    sub = p.add_subparsers(dest="runs_subcmd", required=True)

    s = sub.add_parser(
        "status",
        help="Show last-N runs of a product, or the release that was in force (--release-dir)",
    )
    s.add_argument("product_id", help="Product id (e.g. bronze.crm_orders)")
    s.add_argument("--build", default=None, help="Build id to inspect (default: first found)")
    s.add_argument("--last", type=int, default=5, help="Number of recent runs to show (default 5)")
    _add_release_flags(s)
    _add_common_flags(s)
    s.set_defaults(func=_run_runs_status)

    v = sub.add_parser(
        "verify-release",
        help="Check a sealed release (a directory or s3://) against its release.json",
        description=(
            "Read-only. Checks that release.json is a fluid-release/1 record, that its "
            "identity_digest is the digest of its identity, and that every file it lists has the "
            "sha256 it names. Exit 0 intact, 1 not intact, 2 cannot decide (unreadable, access "
            "denied, or boto3 missing for s3://)."
        ),
    )
    v.add_argument(
        "source",
        metavar="SRC",
        help="A release directory, or the s3://bucket/prefix/ fluid ship --release-to wrote",
    )
    v.add_argument("--json", action="store_true", help="Emit JSON")
    v.set_defaults(func=_run_verify_release)

    _register_receipt(sub)
    _register_deploy(sub)

    lg = sub.add_parser("logs", help="Fetch component logs for a product/run")
    lg.add_argument("product_id", help="Product id")
    lg.add_argument(
        "--component",
        choices=["build", "infra", "server", "worker", "dlq"],
        default="build",
    )
    lg.add_argument("--run-id", default=None)
    lg.add_argument("--grep", default=None)
    lg.add_argument("--limit", type=int, default=1000)
    _add_common_flags(lg)
    lg.set_defaults(func=_run_runs_logs)

    d = sub.add_parser("diff", help="Schema + row-count delta between two runs")
    d.add_argument("product_id", help="Product id")
    d.add_argument("--build", required=True, help="Build id")
    d.add_argument("--run-a", required=True, help="Baseline run id")
    d.add_argument("--run-b", required=True, help="Comparison run id")
    _add_common_flags(d)
    d.set_defaults(func=_run_runs_diff)


def _register_receipt(sub: argparse._SubParsersAction) -> None:
    """``fluid runs receipt {record,check}``."""
    r = sub.add_parser(
        "receipt",
        help="Record what an environment's check of a sealed release found, or gate on it",
    )
    rsub = r.add_subparsers(dest="receipt_subcmd", required=True)
    rec = rsub.add_parser(
        "record",
        help="Write a release's receipt for its environment, write-once, beside the release",
        description=(
            "Verifies SRC, then writes a fluid-receipt/1 to <code hex>/receipts/<env>/ beside "
            "it (receipts/<env>/ beside a directory), with the fluid verify report stored "
            "next to it. PASSED when the report's verdict passes and every checked target "
            "reads back; a FAILED receipt is written too. --actor-* (or FLUID_ACTOR_*) says who "
            "acted: a claim, shown by receipt check and runs status, that never changes whether "
            "a receipt passes (a signature proves who signed, not who acted). Exit 0 PASSED, 1 "
            "FAILED or refused (nothing written), 2 cannot decide or a usage error (nothing "
            "written)."
        ),
    )
    rec.add_argument("source", metavar="SRC", help="A release directory, or its s3:// prefix")
    rec.add_argument(
        "--report",
        required=True,
        metavar="R",
        help="The report of fluid verify --release SRC --out R",
    )
    rec.add_argument(
        "--env",
        metavar="NAME",
        help="The release's environment (default: the one it was sealed for; must match)",
    )
    rec.add_argument(
        "--target",
        action="append",
        default=[],
        metavar="T",
        help=(
            "Where the release went: s3://bucket/key#versionId or git+<repo>@<commit> "
            "(repeatable; a git target is recorded, never checked)"
        ),
    )
    rec.add_argument(
        "--check-targets",
        action="store_true",
        help="Read each s3:// target version back and record its sha256 (a missing one fails)",
    )
    rec.add_argument(
        "--sign",
        action="store_true",
        help=(
            "Also store an in-toto Statement of the receipt, signed with cosign. "
            + _signing_notice.help_text()
        ),
    )
    rec.add_argument(
        "--sign-key",
        metavar="REF",
        help="With --sign: a cosign key (a path or a KMS URI) instead of keyless",
    )
    _add_actor_flags(rec)
    rec.add_argument("--json", action="store_true", help="Emit JSON")
    rec.set_defaults(func=_run_receipt_record)

    chk = rsub.add_parser(
        "check",
        help="Pass only when an earlier environment's newest receipt for this code passed",
        description=(
            "Verifies SRC, then reads the newest receipt of --env for SRC's code digest. Passes "
            "when it is PASSED, the report stored beside it still passes, and the release it "
            "names is there and intact. Never reads a release's gates or provenance. Reports "
            "whether each object carries an Object Lock. A receipt is only as trusted as who "
            "can write receipts/<env>/: keep that to the verifier's identity, or sign receipts "
            "with a signer build code cannot reach and pass --require-signed, which needs a "
            "bucket with Object Lock where no writer of receipts/<env>/ holds "
            "s3:DeleteObjectVersion, s3:BypassGovernanceRetention or s3:PutObjectRetention. A "
            "receipt whose lock ran out gates nothing: record a fresh one. Exit 0 passes, 1 does "
            "not, 2 cannot decide."
        ),
    )
    chk.add_argument("source", metavar="SRC", help="A release directory, or its s3:// prefix")
    chk.add_argument(
        "--env", required=True, metavar="NAME", help="The environment whose receipt is required"
    )
    chk.add_argument(
        "--require-locked",
        action="store_true",
        help="Also fail unless every object of the release and the receipt is locked",
    )
    chk.add_argument(
        "--require-locked-days",
        type=_lock_days,
        metavar="N",
        help=(
            "Also fail unless every lock ends at least N whole days from now (implies "
            "--require-locked)"
        ),
    )
    _add_signer_flags(chk, "the receipt's")
    chk.add_argument("--json", action="store_true", help="Emit JSON")
    chk.set_defaults(func=_run_receipt_check)


def _add_actor_flags(p: argparse.ArgumentParser) -> None:
    """``--actor-kind`` and the rest, for ``receipt record`` and ``deploy``: who acted."""
    p.add_argument(
        "--actor-kind",
        metavar="KIND",
        help="Who acted: person, service or agent; goes with --actor-id (FLUID_ACTOR_KIND)",
    )
    p.add_argument(
        "--actor-id",
        metavar="ID",
        help=(
            "A handle for who acted, 1 to 128 printable characters; not an email or a full name: "
            "everyone who can read the bucket reads the receipt, and receipts can sit in shared "
            "or public stores (FLUID_ACTOR_ID)"
        ),
    )
    p.add_argument(
        "--actor-sponsor",
        metavar="NAME",
        help="Who the actor acted for, such as the team that owns it (FLUID_ACTOR_SPONSOR)",
    )
    p.add_argument(
        "--actor-model",
        metavar="MODEL",
        help="With --actor-kind agent: the model it ran on (FLUID_ACTOR_MODEL)",
    )


def _actor(args: argparse.Namespace, logger: logging.Logger) -> Any:
    """``(True, the actor or None)`` from the ``--actor-*`` options, else ``FLUID_ACTOR_*``, or
    ``(False, None)`` after logging the usage error."""
    from fluid_build.util import receipt_record as rr

    try:
        return True, rr.actor_from(
            {part: getattr(args, f"actor_{part}") for part in rr.ACTOR_FIELDS}, os.environ
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return False, None


def _lock_days(text: str) -> int:
    """``--require-locked-days N`` as argparse takes it: whole days, or an error naming the fix."""
    from fluid_build.util.release_record import parse_lock_days

    try:
        return parse_lock_days(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _add_signer_flags(p: argparse.ArgumentParser, what: str) -> None:
    """``--require-signed`` and the signer it names, for ``receipt check`` and ``deploy``."""
    p.add_argument(
        "--require-signed",
        action="store_true",
        help=(
            f"Also fail unless {what} Statement verifies with cosign for this signer "
            "(--verify-key, or --certificate-identity with --certificate-oidc-issuer); implies "
            "--require-locked, needs Object Lock, and decides nothing on disk"
        ),
    )
    p.add_argument("--verify-key", metavar="REF", help="With --require-signed: a cosign key")
    p.add_argument(
        "--certificate-identity",
        metavar="ID",
        help="With --require-signed, keyless: the signer's exact certificate identity",
    )
    p.add_argument(
        "--certificate-oidc-issuer",
        metavar="URL",
        help="With --require-signed, keyless: the signer's exact OIDC issuer",
    )


def _register_deploy(sub: argparse._SubParsersAction) -> None:
    """``fluid runs deploy``."""
    dep = sub.add_parser(
        "deploy",
        help="Copy a sealed release's external files to its deploy targets, then record it",
        description=(
            "Verifies SRC, that it is the release of --env, and that the credentials are the "
            "account its deploy targets (fluid ship --deploy-targets) belong to; in S3 also "
            "that the bucket has versioning Enabled and release.json one version. Then copies "
            "each target, every Airflow DAG last: a target that already has the file's SHA-256 "
            "is left alone; otherwise the release object at its verified version is copied "
            "with If-Match the target's ETag, or If-None-Match * for a new one, and read back. "
            "Records a deploy receipt in deploys/<env>/ beside the release, which never gates "
            "(only a verify receipt in receipts/<env>/ does); --actor-* (or FLUID_ACTOR_*) says who "
            "deployed, a claim that changes nothing. Exit 0 deployed or nothing to "
            "change, 1 refused or failed (a FAILED deploy receipt, or a receipt that could not be "
            "written after targets were copied), 2 cannot decide before any target is written "
            "(a release outside <prefix>/<product>/<code hex>/<env>/ has nowhere for a receipt)."
        ),
    )
    dep.add_argument("source", metavar="SRC", help="A release directory, or its s3:// prefix")
    dep.add_argument(
        "--env", required=True, metavar="NAME", help="The environment the release was sealed for"
    )
    dep.add_argument(
        "--require-receipt",
        metavar="ENV",
        help="First pass `fluid runs receipt check SRC --env ENV` (a verify receipt of ENV)",
    )
    dep.add_argument(
        "--require-locked",
        action="store_true",
        help="With --require-receipt: also every object it relies on is locked",
    )
    dep.add_argument(
        "--require-locked-days",
        type=_lock_days,
        metavar="N",
        help=(
            "With --require-receipt: also every lock it relies on ends at least N whole days "
            "from now (implies --require-locked)"
        ),
    )
    _add_signer_flags(dep, "the --require-receipt receipt's")
    dep.add_argument(
        "--dry-run",
        action="store_true",
        help="Check everything and say what would be copied; write nothing",
    )
    dep.add_argument(
        "--sign",
        action="store_true",
        help=("Also sign the deploy receipt with cosign. " + _signing_notice.help_text()),
    )
    dep.add_argument("--sign-key", metavar="REF", help="With --sign: a cosign key")
    _add_actor_flags(dep)
    dep.add_argument("--json", action="store_true", help="Emit JSON")
    dep.set_defaults(func=_run_deploy)


# ── `fluid retention` umbrella ─────────────────────────────────────────


def register_retention(subparsers: argparse._SubParsersAction) -> None:
    """Register ``fluid retention sweep`` — periodic state-root cleanup."""
    p = subparsers.add_parser("retention", help="Retention sweep over the state directory")
    sub = p.add_subparsers(dest="retention_subcmd", required=True)

    sw = sub.add_parser(
        "sweep",
        help="Run a retention sweep with structured summary",
        description=(
            "Delete the run records, logs, lineage and dead letters older than each product's "
            "retention. The cursors and watermarks a build resumes from are never deleted. "
            "A product's retention is the `retention` block of its contract (the "
            "CONTRACT arguments, or the contract in the working folder) and the policy file "
            "<state-root>/policies/<product>/retention.json that `fluid policy-apply` wrote; "
            "when both exist they must agree. A product with neither, and a period a block "
            "leaves out, keep the defaults (runState P30D, runLogs P90D, lineage P365D, dlq "
            "P180D). A product whose declaration cannot be read, or is given twice or in two "
            "ways, is not swept; nothing is swept when a contract cannot be read; and the "
            "command exits 1. Without --state-root the state root is the .fluid folder of the "
            "working folder, which the checkout controls, so the sweep stays inside it: a "
            ".fluid, or a runs, logs, lineage, dlq or policies folder under it, that is a "
            "link is not followed (the report lists it under problems and the command exits "
            "1), and every deletion stays inside the state root. Naming the state root with "
            "--state-root follows such links; the contract in the working folder is then not "
            "read, only the CONTRACT arguments."
        ),
    )
    sw.add_argument(
        "contracts",
        nargs="*",
        metavar="CONTRACT",
        help="Contract(s) whose `retention` block sets the retention of their product "
        "(default: the contract in the working folder, when there is one; with --state-root "
        "only the contracts named here are read)",
    )
    _add_common_flags(sw)
    sw.set_defaults(func=_run_retention_sweep)


# ── Dispatchers ────────────────────────────────────────────────────────


def _run_release_status(args: argparse.Namespace, logger: logging.Logger) -> int:
    """``fluid runs status <product> --release-dir DIR [--on DAY] [--env NAME]``: the release in
    force, for each environment the releases name."""
    from datetime import datetime, timezone

    from fluid_build.cli.ops import release_status as rs

    on = None
    if args.on:
        on = rs.parse_day(args.on)
        if on is None:
            logger.error("--on %s is not a day (YYYY-MM-DD)", rs.clean(args.on, 40))
            return 2
    try:
        found = rs.find_releases(args.release_dirs, args.product_id)
    except (NotADirectoryError, PermissionError) as exc:
        logger.error("%s", exc)
        return 2
    if args.env is not None and not args.env.strip():
        logger.error("--env needs an environment name")
        return 2
    environment = rs.clean(args.env, 40) if args.env else None
    answers = rs.in_force_by_environment(
        found.releases, on, datetime.now(timezone.utc), environment
    )
    if getattr(args, "json", False):
        _write_json(
            {
                "product_id": args.product_id,
                "on": on.isoformat() if on else None,
                "answers": [
                    {
                        "environment": a.environment,
                        "in_force": a.at_start.as_dict() if a.at_start else None,
                        "during": [r.as_dict() for r in a.during],
                        "not_intact": [r.as_dict() for r in a.not_intact],
                    }
                    for a in answers
                ],
                "releases_read": len(found.releases),
                "not_read": found.skipped,
            },
            indent=2,
            sort_keys=True,
        )
        sys.stdout.write("\n")
    else:
        for line in rs.report(args.product_id, answers, found, on, environment):
            # soft_wrap: piped (a CI log), the console is 80 columns and would cut a digest
            cprint_literal(line, soft_wrap=True)
    return 0 if any(a.at_start or a.during for a in answers) else 1


def _run_verify_release(args: argparse.Namespace, logger: logging.Logger) -> int:
    """``fluid runs verify-release SRC``: 0 intact, 1 not intact, 2 cannot decide."""
    from fluid_build.api.release import INTACT, NOT_INTACT, verify_release

    result = verify_release(args.source)
    if getattr(args, "json", False):
        _write_json(result.as_dict(), indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return result.exit_code
    head = {INTACT: "intact", NOT_INTACT: "NOT INTACT"}.get(result.status, "cannot decide")
    cprint_literal(f"{result.source}: {head}", soft_wrap=True)
    for key, value in (
        ("release", result.identity_digest),
        ("code", result.code_digest),
        ("product", result.product_id),
        ("env", result.environment),
    ):
        if value:
            cprint_literal(f"  {key:<8} {value}", soft_wrap=True)
    if result.identity_digest:
        cprint_literal(f"  files    {result.files_checked} checked", soft_wrap=True)
    for problem in result.problems:
        cprint_literal(f"  - {problem}", soft_wrap=True)
    return result.exit_code


def _print_signing_notice(args: argparse.Namespace, signed: bool) -> None:
    """After a write with ``--sign``: what the signature published (``signed``: one was made)."""
    if signed and args.sign:
        cprint_literal(_signing_notice.notice(args.sign_key), soft_wrap=True)


def _run_receipt_record(args: argparse.Namespace, logger: logging.Logger) -> int:
    """``fluid runs receipt record SRC --report R``: 0 PASSED, 1 FAILED or refused, 2 undecided."""
    from fluid_build.cli import _release_receipt as receipts

    if args.sign_key and not args.sign:
        logger.error("--sign-key signs the receipt: add --sign")
        return 2
    ok, actor = _actor(args, logger)
    if not ok:
        return 2
    try:
        done = receipts.record_receipt(
            args.source,
            report_path=args.report,
            environment=args.env,
            targets=args.target,
            check_targets=args.check_targets,
            sign=args.sign,
            key_ref=args.sign_key,
            actor=actor,
        )
    except receipts.ReceiptError as exc:
        logger.error("%s", exc)
        return exc.exit_code
    if getattr(args, "json", False):
        _write_json(
            {"uri": done.uri, "written": done.written, "receipt": done.receipt},
            indent=2,
            sort_keys=True,
        )
        sys.stdout.write("\n")
    else:
        cprint_literal(f"Receipt {done.result}: {done.uri}", soft_wrap=True)
        if done.reason:
            cprint_literal(f"  - {done.reason}", soft_wrap=True)
        for key in ("code_digest", "identity_digest", "environment"):
            cprint_literal(f"  {key:<16} {done.receipt[key]}", soft_wrap=True)
        _print_signing_notice(args, True)
    return receipts.PASS if done.result == "PASSED" else receipts.FAIL


def _run_receipt_check(args: argparse.Namespace, logger: logging.Logger) -> int:
    """``fluid runs receipt check SRC --env E``: 0 passes, 1 does not, 2 cannot decide."""
    from fluid_build.cli import _release_receipt as receipts

    if not args.env.strip():
        logger.error("--env needs an environment name")
        return 2
    ok, signer = _signer(args, logger)
    if not ok:
        return 2
    found = receipts.check_receipt(
        args.source,
        environment=args.env,
        require_locked=args.require_locked,
        require_locked_days=args.require_locked_days,
        signer=signer,
    )
    if getattr(args, "json", False):
        _write_json(found.as_dict(), indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return found.exit_code
    _print_check(found)
    return found.exit_code


def _print_check(found: Any) -> None:
    """``receipt check``'s text: the verdict, what decided it, and what the locks say."""
    from fluid_build.cli import _release_receipt as receipts
    from fluid_build.util import receipt_record as rr

    head = {receipts.PASS: "passes", receipts.FAIL: "DOES NOT PASS"}.get(
        found.exit_code, "cannot decide"
    )
    cprint_literal(f"{found.source}: {head} ({found.environment} receipt)", soft_wrap=True)
    cprint_literal(f"  - {found.reason}", soft_wrap=True)
    for key, value in (
        ("code", found.code_digest),
        ("receipt", found.receipt),
        ("of", found.receipt_release),
        ("actor", rr.describe_actor(found.actor) if found.actor else None),
    ):
        if value:
            cprint_literal(f"  {key:<8} {value}", soft_wrap=True)
    if found.locks:
        held = [item for item in found.locks if item["lock"]]
        cprint_literal(f"  locked   {len(held)} of {len(found.locks)} object(s)", soft_wrap=True)
        if found.earliest_lock_end:
            cprint_literal(f"  locks end {found.earliest_lock_end} at the earliest", soft_wrap=True)
        for item in found.locks:
            if not item["lock"]:
                cprint_literal(f"    not locked: {item['uri']}", soft_wrap=True)
    for note in found.ignored:
        cprint_literal(f"  ignored  {note}", soft_wrap=True)


def _signer(args: argparse.Namespace, logger: logging.Logger) -> Any:
    """``(True, SignerPolicy or None)`` from ``--require-signed`` and its signer, or
    ``(False, None)`` after logging a usage error."""
    from fluid_build.cli import _release_receipt as receipts

    pinned = args.certificate_identity or args.certificate_oidc_issuer
    if not args.require_signed:
        if args.verify_key or pinned:
            logger.error("--verify-key and --certificate-* name the signer of --require-signed")
            return False, None
        return True, None
    if args.verify_key and pinned:
        logger.error("--require-signed takes --verify-key or a certificate identity, not both")
        return False, None
    if not args.verify_key and not (args.certificate_identity and args.certificate_oidc_issuer):
        logger.error(
            "--require-signed needs the signer: --verify-key REF, or --certificate-identity "
            "and --certificate-oidc-issuer"
        )
        return False, None
    return True, receipts.SignerPolicy(
        key_ref=args.verify_key,
        certificate_identity=args.certificate_identity,
        certificate_oidc_issuer=args.certificate_oidc_issuer,
    )


def _run_deploy(args: argparse.Namespace, logger: logging.Logger) -> int:
    """``fluid runs deploy SRC --env E``: 0 deployed, 1 refused or failed, 2 cannot decide."""
    from fluid_build.cli import _release_deploy as deploys

    for flag, value in (("--env", args.env), ("--require-receipt", args.require_receipt)):
        if value is not None and not value.strip():
            logger.error("%s needs an environment name", flag)
            return 2
    ok, signer = _signer(args, logger)
    if not ok:
        return 2
    locked = args.require_locked or args.require_locked_days is not None
    if (signer is not None or locked) and args.require_receipt is None:
        logger.error(
            "--require-locked, --require-locked-days and --require-signed apply to "
            "--require-receipt ENV"
        )
        return 2
    if args.sign_key and not args.sign:
        logger.error("--sign-key signs the deploy receipt: add --sign")
        return 2
    if args.sign and args.dry_run:
        logger.error("--dry-run writes no receipt to sign")
        return 2
    ok, actor = _actor(args, logger)
    if not ok:
        return 2
    done = deploys.deploy_release(
        args.source,
        environment=args.env,
        require_receipt=args.require_receipt,
        require_locked=args.require_locked,
        require_locked_days=args.require_locked_days,
        signer=signer,
        dry_run=args.dry_run,
        sign=args.sign,
        key_ref=args.sign_key,
        actor=actor,
    )
    if getattr(args, "json", False):
        _write_json(done.as_dict(), indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return done.exit_code
    head = {deploys.PASS: "deployed", deploys.FAIL: "NOT DEPLOYED"}.get(
        done.exit_code, "cannot decide"
    )
    if done.dry_run and done.exit_code == deploys.PASS:
        head = "dry run"
    cprint_literal(f"{done.source}: {head} ({done.environment})", soft_wrap=True)
    cprint_literal(f"  - {done.reason}", soft_wrap=True)
    if done.account:
        cprint_literal(f"  account  {done.account}", soft_wrap=True)
    for t in done.targets:
        version = f"#{t['version_id']}" if t.get("version_id") else ""
        cprint_literal(f"  {t['action']:<11} {t['to']}{version}", soft_wrap=True)
    if done.receipt:
        cprint_literal(f"  receipt  {done.receipt}", soft_wrap=True)
    _print_signing_notice(args, bool(done.receipt))
    return done.exit_code


def _run_runs_status(args: argparse.Namespace, logger: logging.Logger) -> int:
    if getattr(args, "release_dirs", None):
        return _run_release_status(args, logger)
    if getattr(args, "on", None) or getattr(args, "env", None):
        logger.error("--on and --env answer for --release-dir: pass the directory of releases too")
        return 2
    from fluid_build.cli.ops.status import build_status_report

    state_root = _state_root(args)
    store = _build_state_store(state_root)
    build_id = args.build or _autodiscover_build(state_root, args.product_id)
    if not build_id:
        logger.error(
            "no builds found for product %s under %s/runs/%s/",
            args.product_id,
            state_root,
            args.product_id,
        )
        return 1
    report = build_status_report(store, args.product_id, build_id, limit=args.last)
    return _emit(args, report)


def _run_runs_logs(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build.cli.ops.logs import LogComponent, fetch_logs

    state_root = _state_root(args)
    lines = fetch_logs(
        state_root,
        args.product_id,
        component=LogComponent(args.component),
        run_id=args.run_id,
        grep=args.grep,
        limit=args.limit,
    )
    if getattr(args, "json", False):
        _write_json(
            [
                {
                    "timestamp": l.timestamp,
                    "level": l.level,
                    "component": l.component,
                    "message": l.message,
                }
                for l in lines
            ],
            indent=2,
            default=str,
        )
        sys.stdout.write("\n")
        return 0
    if not lines:
        cprint(f"(no {args.component} logs for {args.product_id})")
        return 0
    for line in lines:
        ts = line.timestamp or "-"
        lvl = line.level or "-"
        cprint_literal(f"{ts}  {lvl:5s}  {line.message}")
    return 0


def _run_runs_diff(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build.cli.ops.run_diff import run_diff as _run_diff

    state_root = _state_root(args)
    store = _build_state_store(state_root)
    diff = _run_diff(
        store,
        args.product_id,
        args.build,
        run_a=args.run_a,
        run_b=args.run_b,
    )
    return _emit(args, diff)


def _run_retention_sweep(args: argparse.Namespace, logger: logging.Logger) -> int:
    from fluid_build.cli.ops.retention import (
        RetentionSummary,
        checkout_root_refusal,
        sweep_with_summary,
        unread_working_contract,
        working_contracts,
    )

    # The state root the operator did not name is the .fluid of the working folder: what is in
    # it, and in the files that set its periods, is the checkout's. The sweep stays inside it.
    # An empty --state-root names nothing: `_state_root` falls back to .fluid for it too.
    named_root = bool(getattr(args, "state_root", None))
    contracts = [Path(c) for c in getattr(args, "contracts", None) or []]
    refused: dict = {}
    if not named_root:
        link = checkout_root_refusal(Path.cwd())
        if link:
            return _report_retention(args, RetentionSummary(problems=link))
        if not contracts:
            # The bare command in a workspace reads the contract there, as validate/plan/apply
            # do. With a named root it reads none: that tree is not the working folder's.
            contracts, refused = working_contracts(Path.cwd())
    summary = sweep_with_summary(
        _state_root(args), contracts=contracts, refused=refused, named_root=named_root
    )
    if named_root and not contracts:
        summary.notes.extend(unread_working_contract(Path.cwd()))
    return _report_retention(args, summary)


def _report_retention(args: argparse.Namespace, summary: Any) -> int:
    """Print the sweep's summary; 1 when something was not swept."""
    # What a contract names (a product id, a key) reaches the report: no password in a URL.
    exit_code = _emit(args, _scrub(asdict(summary)))
    if summary.problems:
        # Said apart from the report, which --json keeps clean: these items were NOT swept.
        if not getattr(args, "json", False):
            cprint(
                f"Not swept: {len(summary.problems)} item(s) (see 'problems'): a retention "
                "policy that cannot be read, or a state folder that is a link. Fix the file, "
                "run `fluid policy-apply` again, or pass --state-root (then name the "
                "contracts to read as arguments)."
            )
        return 1
    return exit_code


# ── Helpers ────────────────────────────────────────────────────────────


def _autodiscover_build(state_root: Path, product_id: str) -> Optional[str]:
    """Pick the first build directory under ``runs/<product_id>/`` if any.

    The folder that keeps the record of an Iceberg publish after a runner is no build."""
    from fluid_build.providers.local.iceberg_publish import PUBLISH_RECORD_SUFFIX

    runs_dir = state_root / "runs" / product_id
    if not runs_dir.is_dir():
        return None
    for child in sorted(runs_dir.iterdir()):
        if child.is_dir() and not child.name.endswith(PUBLISH_RECORD_SUFFIX):
            return child.name
    return None
