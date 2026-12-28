# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid preview``: private Snowflake copies of a product, one per pull request.

* ``create``: clone the product's schemas into ``<SOURCE>__PR_<number>`` (TRANSIENT, retention
  0, tagged), revoke every grant the copy carries, then let each ``--reviewer-role`` read what
  it reads on the source and no more. Writes ``.fluid/previews/<product>/pr-<number>.json``.
* ``list``: the previews this project made (``--live`` also reads Snowflake).
* ``destroy``: drop the preview of one pull request, after the guard, read live.
* ``sweep --expired``: drop every expired preview of the product, after the guard.

The contract is read for ``--from-env`` (the environment the preview copies, such as
``prod``); a ``pr-<number>`` environment is never read. Every command signs in as the
contract's Snowflake settings say, and runs with secondary roles off.
"""

from __future__ import annotations

import argparse
import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set

from fluid_build._contract_loader import CLIError, load_contract_with_overlay
from fluid_build.cli.console import cprint, cprint_json, success, warning

COMMAND = "preview"
LOG = logging.getLogger("fluid.cli.preview")
#: What ``--ttl`` is when it is left out.
_TTL = timedelta(hours=72)


def register(subparsers: "argparse._SubParsersAction[Any]") -> argparse.ArgumentParser:
    parser: argparse.ArgumentParser = subparsers.add_parser(
        COMMAND,
        help="Private Snowflake copies of a product for a pull request",
        description=(
            "Make, list and drop private Snowflake copies of a product, one per pull request. "
            "A preview clones the schemas the product owns into <SOURCE>__PR_<number>, keeps "
            "no grant from the copy, and lets each --reviewer-role read only what it reads on "
            "the source."
        ),
    )
    actions = parser.add_subparsers(dest="preview_action", metavar="ACTION")
    actions.required = True

    def common(p: argparse.ArgumentParser, *, contract_required: bool = True) -> None:
        p.add_argument(
            "contract",
            nargs=None if contract_required else "?",
            default=None if contract_required else "contract.fluid.yaml",
            help="Path to the contract.fluid.yaml file",
        )
        p.add_argument(
            "--from-env",
            dest="from_env",
            default=None,
            help="The environment the preview copies (its overlay is applied), such as prod",
        )
        p.add_argument("--json", dest="as_json", action="store_true", help="Print JSON")

    create = actions.add_parser("create", help="Clone the product into a private preview")
    common(create)
    create.add_argument("--pr", type=int, required=True, help="The pull request number")
    create.add_argument(
        "--ttl", default="72h", help="How long the preview lives (1h to 14d; default 72h)"
    )
    create.add_argument(
        "--reviewer-role",
        dest="reviewer_roles",
        action="append",
        default=[],
        help="A role that may read the preview, as much as it reads the source (repeatable)",
    )
    create.add_argument(
        "--at",
        default=None,
        help="Clone the source as it was at this UTC time (YYYY-MM-DDTHH:MM:SSZ)",
    )
    create.add_argument(
        "--allow-governance-role",
        dest="allow_governance_role",
        action="store_true",
        help="Make the preview with a role that holds account-level APPLY policy privileges",
    )
    create.add_argument(
        "--reuse",
        action="store_true",
        help="Keep an existing preview of this pull request: run its privacy step again and move its expiry",
    )
    create.set_defaults(func=run_create)

    listing = actions.add_parser("list", help="The previews this project made")
    common(listing, contract_required=False)
    listing.add_argument(
        "--live", action="store_true", help="Also read the previews from Snowflake"
    )
    listing.set_defaults(func=run_list)

    destroy = actions.add_parser("destroy", help="Drop the preview of one pull request")
    common(destroy)
    destroy.add_argument("--pr", type=int, required=True, help="The pull request number")
    destroy.set_defaults(func=run_destroy)

    sweep = actions.add_parser("sweep", help="Drop the product's expired previews")
    common(sweep)
    sweep.add_argument(
        "--expired",
        action="store_true",
        required=True,
        help="Drop the previews whose expiry has passed",
    )
    sweep.add_argument(
        "--dry-run", dest="dry_run", action="store_true", help="List them and drop nothing"
    )
    sweep.set_defaults(func=run_sweep)

    parser.set_defaults(cmd=COMMAND)
    return parser


def _refusal(exc: Any) -> CLIError:
    err = CLIError(
        1, getattr(exc, "event", "preview_refused"), {"error": getattr(exc, "message", str(exc))}
    )
    err.args = (err.context["error"],)
    if getattr(exc, "suggestions", None):
        err.suggestions = list(exc.suggestions)
    return err


class _SnowflakeSession:
    """:class:`fluid_build.providers.snowflake.preview.Session` over a forge connection: each
    query is one statement, its rows keyed by lower-case column name."""

    def __init__(self, connection: Any):
        self._connection = connection

    def execute(self, sql: str) -> None:
        self._connection.execute(sql)

    def query(self, sql: str) -> List[Dict[str, Any]]:
        return [
            {
                str(name).lower(): _plain_value(value)
                for name, value in row.items()
                if value is not None
            }
            for row in self._connection.records(sql)
        ]


def _plain_value(value: Any) -> Any:
    """A column's value as the preview compares it: text, a truth value or a number. The
    connector's other types (a timestamp, a fixed-point number, bytes) become one of those."""
    if isinstance(value, (str, bool, int, float, list, dict)):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, (bytes, bytearray)):
        return value.hex().upper()
    return str(value)


def _connect(contract: Mapping[str, Any]) -> Any:
    from fluid_build.providers.snowflake.connection import SnowflakeConnection
    from fluid_build.providers.snowflake.util.config import get_connection_params

    params = get_connection_params(contract=contract, schema=None)
    # Every statement names its objects in full, so the session starts in no database: the
    # source's may not be the one the settings name.
    params.pop("database", None)
    params.pop("schema", None)
    return SnowflakeConnection(**params)


def _check_pr(pr: int) -> int:
    from fluid_build import preview_env as pe

    try:
        pe.preview_database_name("A", pr)
    except ValueError as exc:
        raise CLIError(1, "preview_pr_invalid", {"error": f"--pr: {exc}"}) from None
    return pr


def _project(args: argparse.Namespace) -> str:
    from fluid_build.util.project_location import project_directory

    return project_directory(args.contract)


def _load(args: argparse.Namespace, env: Optional[str], logger: logging.Logger) -> Dict[str, Any]:
    contract: Dict[str, Any] = load_contract_with_overlay(args.contract, env, logger)
    return contract


def _target_of(contract: Mapping[str, Any]) -> Any:
    """The preview target of ``contract``; every error a typed refusal."""
    from fluid_build.providers.snowflake import preview as sp

    try:
        return sp.target_of(contract)
    except sp.PreviewRefusal as exc:
        raise _refusal(exc) from None
    except Exception as exc:  # noqa: BLE001 - a contract forge cannot preview, named
        raise CLIError(
            1, "preview_contract_unsupported", {"error": f"The contract cannot be previewed: {exc}"}
        ) from None


def _contract_id(contract: Mapping[str, Any]) -> str:
    cid = contract.get("id")
    if not isinstance(cid, str) or not cid:
        raise CLIError(1, "preview_contract_unsupported", {"error": "The contract has no id."})
    return cid


def _known_sources(project: str) -> Set[str]:
    """Every source database the project's records name. A record that cannot be read is
    named in a warning and left out: the guard reads the preview's tags live and does not rely
    on it."""
    from fluid_build import preview_env as pe

    records, problems = pe.list_records(project)
    for problem in problems:
        warning(f"preview record skipped: {problem}")
    sources, _previews = pe.names_of(records)
    return sources


def _load_record(project: str, contract_id: str, pr: int) -> Any:
    from fluid_build import preview_env as pe

    try:
        return pe.load_record(project, contract_id, pr)
    except ValueError as exc:
        raise CLIError(1, "preview_record_invalid", {"error": str(exc)}) from None


def _still_read(previews: Sequence[str]) -> str:
    return f"a role that was given access before may still read {', '.join(previews)}"


def _unsaved(why: BaseException) -> str:
    return (
        f"The preview's record could not be saved ({str(why) or type(why).__name__}), so it may "
        "still say what it said before."
    )


def _incomplete(failed: Any, contract: str, options: Any) -> CLIError:
    """The error of a create that stopped after its first change: why, and who can read the
    preview now. That only the running role can is said only when a read showed it."""
    cause = getattr(failed.cause, "message", None) or str(failed.cause)
    # What this run was given, again: without it the retry stops, takes the reviewers' access
    # away, or clones a schema that is still missing as of another time.
    pr, record = options.pr, failed.record
    given = [f"--from-env {record.from_env}"] if record.from_env else []
    given += [f"--ttl {options.ttl // timedelta(hours=1)}h"] if options.ttl != _TTL else []
    given += [f"--at {record.at}"] if record.at else []
    given += [f"--reviewer-role {role}" for role in record.reviewer_roles]
    given += ["--allow-governance-role"] if options.allow_governance_role else []
    again = " ".join([f"fluid preview create {contract} --pr {pr}", *given, "--reuse"])
    drop = f"fluid preview destroy {contract} --pr {pr}"
    if failed.not_private:
        readers = (
            "Its grants could not all be revoked again and checked, so "
            f"{_still_read(failed.not_private)}. Run fluid preview destroy to end that."
        )
        steps = [f"Run {drop} to drop the preview,", f"or {again} to try again."]
    else:
        readers = (
            "The preview's databases, schemas, tables and views carry no grant now, so only the "
            "running role can read it."
        )
        steps = [f"Run {again} to try again,", f"or {drop} to drop the preview."]
    noted = (
        "The preview's record says its privacy step failed."
        if failed.unsaved is None
        else _unsaved(failed.unsaved)
    )
    err = CLIError(
        1,
        "preview_create_incomplete",
        {
            "error": (
                f"fluid preview create stopped after it began making pr-{pr}: "
                f"{cause.rstrip('.')}. {readers} {noted}"
            )
        },
    )
    err.args = (err.context["error"],)
    err.suggestions = list(getattr(failed.cause, "suggestions", None) or []) + steps
    return err


def _create(
    contract: Mapping[str, Any], target: Any, options: Any, keep: Any, path: str, pr: int
) -> Any:
    """``create`` over the contract's own connection. However it stops after its first change,
    it says who may still read the preview: a record that cannot be saved, a connection that
    does not close and an interrupt of either come on top of that, never in its place."""
    from fluid_build.providers.snowflake import preview as sp

    def interrupted(previews: Sequence[str], unsaved: Optional[BaseException]) -> None:
        said = ["fluid preview create was interrupted" + ("." if not previews else ":")]
        if previews:
            said.append(
                f"{_still_read(previews)}. Run fluid preview destroy {path} --pr {pr} to drop it."
            )
        if unsaved is not None:
            said.append(_unsaved(unsaved))
        warning(" ".join(said))

    result: Any = None
    failed: Optional[Exception] = None
    try:
        with _connect(contract) as connection:
            try:
                result = sp.create(
                    _SnowflakeSession(connection),
                    contract,
                    target,
                    options,
                    on_record=keep,
                    on_interrupt=interrupted,
                )
            except sp.PrivacyFailed as stopped:
                failed = stopped
    except sp.PreviewRefusal as exc:
        raise _refusal(exc) from None
    except Exception as exc:  # noqa: BLE001 - one typed error for the command
        if failed is None:
            raise CLIError(1, "preview_create_failed", {"error": str(exc)}) from None
    except BaseException:  # noqa: BLE001 - Ctrl-C while the connection closes
        if failed is not None:
            warning(_incomplete(failed, path, options).context["error"])
        raise
    if failed is not None:
        raise _incomplete(failed, path, options) from None
    return result


def run_create(args: argparse.Namespace, logger: Optional[logging.Logger] = None) -> int:
    from fluid_build import preview_env as pe
    from fluid_build.providers.snowflake import preview as sp

    log = logger or LOG
    pr = _check_pr(args.pr)
    try:
        ttl = pe.parse_ttl(args.ttl)
        roles = tuple(pe.check_unquoted(r, "--reviewer-role") for r in args.reviewer_roles)
    except ValueError as exc:
        raise CLIError(1, "preview_options_invalid", {"error": str(exc)}) from None
    contract = _load(args, args.from_env, log)
    target = _target_of(contract)
    project = _project(args)
    _known_sources(project)
    earlier = _load_record(project, target.contract_id, pr)
    if earlier is not None and earlier.from_env != args.from_env:
        # The record names a preview of this pull request made with another --from-env; a new
        # one would replace that record, and nothing would point at the other preview any more.
        err = CLIError(
            1,
            "preview_env_mismatch",
            {
                "error": (
                    f"pr-{pr} of this product was made with --from-env {earlier.from_env!r} "
                    f"({', '.join(earlier.previews)}), not {args.from_env!r}."
                )
            },
        )
        err.args = (err.context["error"],)
        again = f"--from-env {earlier.from_env}" if earlier.from_env else "no --from-env"
        err.suggestions = [
            f"Run fluid preview destroy {args.contract} --pr {pr} first, or pass {again} to reuse it."
        ]
        raise err
    left = sp.left_behind(earlier, target) if earlier is not None else []
    if left:
        raise _refusal(sp.left_behind_refusal(left, pr))
    options = sp.CreateOptions(
        pr=pr,
        ttl=ttl,
        reviewer_roles=roles,
        at=args.at,
        from_env=args.from_env,
        allow_governance_role=args.allow_governance_role,
        reuse=args.reuse,
    )

    def keep(record: Optional[pe.PreviewRecord]) -> None:
        if record is None:
            pe.delete_record(project, target.contract_id, pr)
        else:
            pe.save_record(project, record)

    result = _create(contract, target, options, keep, args.contract, pr)
    path = pe.save_record(project, result.record)
    if args.as_json:
        cprint_json(sp.dumps(sp.document_of(result)))
        return 0
    record = result.record
    for database in record.databases:
        success(f"{database.preview}: {len(database.schemas)} schemas of {database.source} cloned")
    cprint(f"  expires {record.expires_at.strftime('%Y-%m-%dT%H:%M:%SZ')}; record {path}")
    if record.reviewer_roles:
        cprint(
            f"  reviewers {', '.join(record.reviewer_roles)}: SELECT on "
            f"{len(record.reviewer_grants)} objects"
        )
    else:
        cprint("  no reviewer role: only the running role can read the preview")
    for line in record.not_cloned:
        warning(f"not in the preview: {line}")
    for line in record.external_calls:
        warning(f"calls outside Snowflake: {line}")
    for line in result.warnings:
        warning(line)
    return 0


def run_list(args: argparse.Namespace, logger: Optional[logging.Logger] = None) -> int:
    from fluid_build import preview_env as pe
    from fluid_build.providers.snowflake import preview as sp

    project = _project(args)
    records, problems = pe.list_records(project)
    for problem in problems:
        warning(f"preview record skipped: {problem}")
    live: List[Dict[str, Any]] = []
    if args.live:
        contract = _load(args, args.from_env, logger or LOG)
        target = _target_of(contract)
        known = _known_sources(project)
        try:
            with _connect(contract) as connection:
                found = sp.find_previews(_SnowflakeSession(connection), target, known_sources=known)
        except sp.PreviewRefusal as exc:
            raise _refusal(exc) from None
        except Exception as exc:  # noqa: BLE001 - one typed error for the command
            raise CLIError(1, "preview_list_failed", {"error": str(exc)}) from None
        live = [
            {
                "database": f.database,
                "pr": f.pr,
                "expires_at": f.expires_at.strftime("%Y-%m-%dT%H:%M:%SZ") if f.expires_at else None,
                "guard": "ok" if not f.failures else "; ".join(f.failures),
            }
            for f in found
        ]
    if args.as_json:
        document: Dict[str, Any] = {"previews": [r.to_document() for r in records]}
        if args.live:
            document["live"] = live
        cprint_json(sp.dumps(document))
        return 0
    if not records:
        cprint("No preview records in this project.")
    for record in records:
        names = ", ".join(record.previews)
        cprint(
            f"pr-{record.pr} of {record.contract_id}: {names} (privacy {record.privacy}, expires "
            f"{record.expires_at.strftime('%Y-%m-%dT%H:%M:%SZ')})"
        )
        for line in (
            *sp.held_back_line(record),
            *sp.kept_rows_line(record),
            *sp.semantic_views_line(record),
        ):
            warning(line)
    for row in live:
        cprint(
            f"live {row['database']}: pr-{row['pr']}, expires {row['expires_at'] or 'unknown'}, "
            f"guard {row['guard']}"
        )
    return 0


def _failures_error(event: str, failed: Mapping[str, str]) -> CLIError:
    lines = "; ".join(f"{name}: {why}" for name, why in sorted(failed.items()))
    err = CLIError(
        1, event, {"error": f"{len(failed)} preview databases were not dropped. {lines}"}
    )
    err.args = (err.context["error"],)
    return err


def run_destroy(args: argparse.Namespace, logger: Optional[logging.Logger] = None) -> int:
    from fluid_build import preview_env as pe
    from fluid_build.providers.snowflake import preview as sp

    log = logger or LOG
    pr = _check_pr(args.pr)
    project = _project(args)
    # The base contract names the product; its record (if this project has one) names what
    # create made, whatever the contract or its overlays name now.
    base = _load(args, None, log)
    record = _load_record(project, _contract_id(base), pr)
    if record is not None and args.from_env is not None and args.from_env != record.from_env:
        raise CLIError(
            1,
            "preview_env_mismatch",
            {
                "error": (
                    f"pr-{pr} was made with --from-env {record.from_env!r}, not {args.from_env!r}: "
                    "destroy reads the databases its record names."
                )
            },
        )
    if record is not None:
        target = sp.target_of_record(record)
        try:
            contract = _load(args, record.from_env, log)
        except Exception as exc:  # noqa: BLE001 - never another environment's sign-in
            err = CLIError(
                1,
                "preview_env_unreadable",
                {
                    "error": (
                        f"pr-{pr} was made with --from-env {record.from_env!r}, and the contract "
                        f"cannot be read for it now ({exc}), so destroy cannot sign in as it did."
                    )
                },
            )
            err.args = (err.context["error"],)
            err.suggestions = [
                "Restore that environment's overlay, or drop "
                + ", ".join(record.previews)
                + " by hand after checking its FLUID_PREVIEW tags."
            ]
            raise err from None
    else:
        contract = _load(args, args.from_env, log)
        target = _target_of(contract)
    known = _known_sources(project)
    try:
        with _connect(contract) as connection:
            result = sp.destroy(_SnowflakeSession(connection), target, pr, known_sources=known)
    except sp.PreviewRefusal as exc:
        raise _refusal(exc) from None
    except Exception as exc:  # noqa: BLE001 - one typed error for the command
        raise CLIError(1, "preview_destroy_failed", {"error": str(exc)}) from None
    deleted = False
    if record is not None and not result.failed:
        deleted = pe.delete_record(project, record.contract_id, pr)
    if args.as_json:
        cprint_json(
            sp.dumps(
                {
                    "pr": pr,
                    "dropped": result.dropped,
                    "absent": result.absent,
                    "failed": result.failed,
                    "record_deleted": deleted,
                }
            )
        )
    else:
        for name in result.dropped:
            success(f"dropped {name}")
        if not result.dropped and not result.failed and record is not None:
            cprint(f"No preview database of pr-{pr} exists; its record is removed.")
    if result.failed:
        raise _failures_error("preview_guard_refused", result.failed)
    if record is None and not result.dropped:
        # No record (a fresh CI checkout) and nothing found: the preview may have been made with
        # another --from-env, so say so and fail, rather than report success with it left behind.
        err = CLIError(
            1,
            "preview_not_found",
            {
                "error": (
                    f"No preview database of pr-{pr} exists for --from-env "
                    f"{args.from_env or '(none: the base contract)'}, and this project has no "
                    "record of it."
                )
            },
        )
        err.args = (err.context["error"],)
        err.suggestions = ["Pass the --from-env the preview was made with."]
        raise err
    return 0


def run_sweep(args: argparse.Namespace, logger: Optional[logging.Logger] = None) -> int:
    from fluid_build import preview_env as pe
    from fluid_build.providers.snowflake import preview as sp

    contract = _load(args, args.from_env, logger or LOG)
    target = _target_of(contract)
    project = _project(args)
    known = _known_sources(project)
    try:
        with _connect(contract) as connection:
            expired, result = sp.sweep(
                _SnowflakeSession(connection), target, known_sources=known, dry_run=args.dry_run
            )
    except sp.PreviewRefusal as exc:
        raise _refusal(exc) from None
    except Exception as exc:  # noqa: BLE001 - one typed error for the command
        raise CLIError(1, "preview_sweep_failed", {"error": str(exc)}) from None
    records, _problems = pe.list_records(project, target.contract_id)
    for record in records:
        if record.previews and set(record.previews) <= set(result.dropped):
            pe.delete_record(project, record.contract_id, record.pr)
    others = sorted(r.pr for r in records if r.from_env != args.from_env)
    if args.as_json:
        cprint_json(
            sp.dumps(
                {
                    "expired": [f.database for f in expired],
                    "dropped": result.dropped,
                    "refused": result.failed,
                    "dry_run": args.dry_run,
                    "not_swept_other_env": [f"pr-{n}" for n in others],
                }
            )
        )
    else:
        for found in expired:
            stamp = f"expired {found.expires_at:%Y-%m-%dT%H:%M:%SZ}"
            if found.database in result.dropped:
                success(f"dropped {found.database} ({stamp})")
            elif found.database in result.failed:
                verb = "would keep" if args.dry_run else "kept"
                warning(f"{verb} {found.database}: {result.failed[found.database]}")
            else:
                cprint(f"would drop {found.database} ({stamp})")
        if not expired:
            cprint("No expired preview.")
        if others:
            cprint(
                "Previews made with another --from-env are swept with that --from-env: "
                + ", ".join(f"pr-{n}" for n in others)
            )
    return 1 if result.failed else 0
