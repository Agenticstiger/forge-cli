# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The drift pass over the apply's own OpenTofu state, for ``fluid diff`` and
``fluid verify --state-drift``.

``fluid apply`` already refreshes every resource it manages when it plans;
this runs the same refresh without applying anything. For a contract whose
provider is applied through OpenTofu, and whose apply state is reachable
(the workdir and backend ``fluid apply`` resolves, ``FLUID_STATE_BACKEND``
included, through :func:`~fluid_build.cli._apply_opentofu_engine.resolve_state_target`),
it emits the same module the apply would, runs ``tofu plan
-detailed-exitcode -out`` and ``tofu show -json`` on the saved plan, and
classifies the result with :mod:`fluid_build.iac.drift`. The user runs
``fluid``; ``tofu`` stays behind it.

What the pass leaves as it found it: the apply's ``main.tf.json`` is put
back, the saved plan is deleted (it holds every attribute value, secrets
included), and nothing is imported or written to state. ``tofu init``
refreshes the OpenTofu data directory (``iac/data_dir.py``) exactly as the apply's own init does.

When no state is reachable (no apply has run from here, a local contract,
no ``tofu`` on PATH) the pass reports ``not_checked`` with the reason and
the caller keeps its SDK comparison as the only answer, which is what it
did before this pass existed.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import os
from pathlib import Path
from typing import Any, Callable, List, Mapping, NamedTuple, Optional, Tuple

from fluid_build.cli import _apply_column_comments as _column_comments
from fluid_build.iac import drift as state_drift
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.drift import StateDriftReport
from fluid_build.iac.providers.snowflake_account import NOT_APPLIED

from ._common import CLIError, resolve_env_templates_in_contract
from ._logging import info, warn

#: The saved plan's file name inside the workdir; not the apply's ``tfplan``,
#: so a drift check never replaces a plan an apply is about to use.
PLAN_FILE = "fluid-drift.tfplan"

#: Error text lands in the report file and the CI log.
_MAX_DETAIL_CHARS = 500

#: Printed under every checked report: what a state read cannot see.
NOT_IN_STATE = (
    "      Not in the apply's state, so not checked here: what the build writes "
    "into these containers (object contents, object-level encryption of files "
    "written outside the apply), and shared containers this contract only "
    "references{referenced}. The live checks above read targets through the "
    "cloud SDKs where forge has an inspector."
)


#: ``_resolve_provider`` refusals that mean "apply provisions nothing through
#: OpenTofu for this contract", said in one line.
_NO_CLOUD_REASONS = {
    "generate_iac_local_target": "the contract runs on the local engine, which keeps no OpenTofu state",
    "generate_iac_no_provider": "the contract names no cloud that fluid apply provisions",
}


def _not_checked(detail: str, state: Optional[str] = None) -> StateDriftReport:
    return StateDriftReport(status=state_drift.NOT_CHECKED, state=state, detail=detail)


def _error(
    detail: str, state: Optional[str] = None, *, limit: int = _MAX_DETAIL_CHARS
) -> StateDriftReport:
    return StateDriftReport(status=state_drift.ERROR, state=state, detail=_safe(detail, limit))


def _safe(text: str, limit: int = _MAX_DETAIL_CHARS) -> str:
    from fluid_build.observability.secret_redactor import redact_secret_text

    text = redact_secret_text(" ".join(str(text or "").split()), extra_secrets=_cloud_secrets())
    if len(text) > limit:
        text = "..." + text[-(limit - 3) :]
    return text


def _cloud_secrets() -> List[str]:
    """Credential values a cloud's own error may echo and no pattern recognises, so a
    detail is scrubbed of them by value: the Databricks token, client secret and the
    other secrets of the named profile (``iac/providers/databricks_auth.py``)."""
    if not any(name.startswith("DATABRICKS_") for name in os.environ):
        return []
    from fluid_build.iac.providers.databricks_auth import credential_values

    try:
        return credential_values(os.environ)
    except Exception:  # noqa: BLE001 -- the plain redaction still applies
        return []


def _cli_error_text(exc: CLIError) -> str:
    context = getattr(exc, "context", None) or {}
    return str(context.get("error") or context.get("detail") or context.get("message") or exc.event)


def _owner_refusal(exc: CLIError, state: Optional[str] = None) -> Optional[StateDriftReport]:
    """The report for a stop of ``_apply_state_owner``: whose the state is and the ways on, which
    hold commands with full paths, so all of it and not its tail. ``None`` for any other error."""
    from ._apply_state_owner import EVENTS

    if exc.event not in EVENTS:
        return None
    return _error(" ".join([_cli_error_text(exc), *exc.suggestions]), state, limit=4000)


def _nothing_compared(why: str, state: Optional[str]) -> StateDriftReport:
    """A refusal of ``fluid apply``'s, said as this pass's: nothing was compared. All of it, as
    the field it names stands at the front."""
    return _error(why.replace(NOT_APPLIED, "The state was not compared."), state, limit=4000)


def _local_state_present(workdir: Path) -> bool:
    """Has an apply left local state in ``workdir``?

    ``terraform.tfstate``, or ``terraform.tfstate.d/`` for a ``TF_WORKSPACE``
    other than ``default``. Checked before ``tofu`` runs so a directory no
    apply ever ran in costs nothing and is not created.
    """
    from ._apply_opentofu_engine import LOCAL_STATE_FILE

    return (workdir / LOCAL_STATE_FILE).is_file() or (workdir / "terraform.tfstate.d").is_dir()


def _environment_hint(target: Any) -> str:
    """For a run without an environment that found no state: the environments that hold state
    in the directories below it, so "no apply state" never hides state that is one flag away.
    Empty when there are none, and for a run that names an environment (state kept without one
    is the owner question, :func:`_kept_without_env`)."""
    from ._apply_opentofu_engine import LOCAL_STATE_FILE, _is_env_name_for_state

    if target.env is not None:
        return ""
    try:
        names = sorted(
            child.name
            for child in target.workdir.iterdir()
            if _is_env_name_for_state(child.name) and (child / LOCAL_STATE_FILE).is_file()
        )
    except OSError:
        return ""
    if not names:
        return ""
    return f". This directory holds state for the environment(s) {', '.join(names)}: pass --env"


def _kept_without_env(target: Any) -> bool:
    """State kept without an environment beside this environment's directory: a run for the
    environment must put the owner question before it reads "no state"."""
    from ._apply_opentofu_engine import (
        LOCAL_STATE_FILE,
        _no_state_file,
        _parked_workspace_state,
    )

    if target.env is None:
        return False
    old = target.workdir.parent / LOCAL_STATE_FILE
    return not _no_state_file(old) or _parked_workspace_state(target, os.environ) is not None


def _no_state_detail(target: Any) -> str:
    return (
        f"no apply state for this contract at {target.workdir}: run from the directory "
        "`fluid apply` ran in (or pass --workspace-dir), or name the remote state with "
        "--state-backend / FLUID_STATE_BACKEND" + _environment_hint(target)
    )


def _read_refusal(exc: CLIError, target: Any) -> str:
    """The owner question as a read-only pass reports it: the short form, since the detail is
    capped and the apply prints the full one."""
    if exc.event != "state_env_owner_unknown":
        return _cli_error_text(exc)
    from fluid_build.iac.backend import backend_location

    from ._apply_opentofu_engine import _owner_command

    context = exc.context or {}
    alike = context.get("alike") or []
    evidence = f" {', '.join(alike)} holds the same objects." if alike else ""
    shared = target.shared_backend
    if shared and context.get("old") == backend_location(shared):
        evidence += (
            " Every contract without a packaging block keeps state there: answer default if "
            "this one never did."
        )
    return (
        f"--env {target.env} holds no state, and state kept without an environment at "
        f"{context.get('old')} does not say which environment it belongs to.{evidence} Answer "
        f"once with `{_owner_command(target)} <environment or default>`, then run this again."
    )


def check_state_drift(
    contract: Mapping[str, Any], args: Any, logger: logging.Logger
) -> StateDriftReport:
    """Compare the contract with the apply's refreshed OpenTofu state.

    ``args`` carries what ``fluid apply`` resolves its state from:
    ``provider`` (``--provider`` / ``FLUID_PROVIDER``), ``state_backend``
    (``--state-backend``, default ``FLUID_STATE_BACKEND``) and
    ``workspace_dir``. Never raises: the report's ``status`` says whether it
    compared, and anything unexpected is an ``error`` (could not look), so
    the caller's gate can never read a crash here as drift or as a pass.
    """
    try:
        return _check(contract, args, logger)
    except Exception as exc:  # noqa: BLE001 - reported as "could not compare"
        logger.debug("state drift pass failed", exc_info=True)
        return _error(f"{type(exc).__name__}: {exc}")


def _check(contract: Mapping[str, Any], args: Any, logger: logging.Logger) -> StateDriftReport:
    from fluid_build.iac import get_iac_plugin, resolve_engine, runner

    from ._apply_opentofu_engine import resolve_state_target
    from .generate_iac import _resolve_provider

    resolved = resolve_env_templates_in_contract(copy.deepcopy(dict(contract)))
    try:
        provider = _resolve_provider(resolved, getattr(args, "provider", None) or "auto")
    except CLIError as exc:
        reason = _NO_CLOUD_REASONS.get(exc.event) or _cli_error_text(exc)
        return _not_checked(reason)
    if resolve_engine(None, provider) != "opentofu":
        return _not_checked(f"'{provider}' is applied natively; there is no OpenTofu state")
    plugin = get_iac_plugin(provider)
    if plugin is None:
        return _not_checked(f"no OpenTofu plugin for provider '{provider}'")

    try:
        target = resolve_state_target(args, resolved, provider)
    except CLIError as exc:
        stopped = _owner_refusal(exc)
        if stopped is not None:
            return stopped
        if exc.event == "apply_state_in_start_folder":
            # A move command with two long paths: all of it, not its tail.
            return _error(_cli_error_text(exc), limit=2000)
        what = (
            "the state encryption setting"
            if str(exc.event).startswith("opentofu_state_encryption")
            else "the state backend"
        )
        return _error(f"{what} is not usable: {_cli_error_text(exc)}")
    if (
        target.backend is None
        and not _local_state_present(target.workdir)
        and not _kept_without_env(target)
    ):
        return _not_checked(_no_state_detail(target), state=target.location)
    if runner.tofu_path() is None and getattr(args, "ensure_opentofu", False):
        # Same provisioning ``fluid apply --ensure-opentofu`` does: a pinned,
        # SHA-256-verified build, prepended to PATH for this process.
        from fluid_build.iac.opentofu_install import OpenTofuInstallError, ensure_opentofu

        try:
            ensure_opentofu(logger=logger)
        except OpenTofuInstallError as exc:
            return _not_checked(f"OpenTofu could not be provisioned: {exc}", state=target.location)
    if runner.tofu_path() is None:
        return _not_checked(
            "OpenTofu is not installed, so the apply's state was not read "
            "(--ensure-opentofu provisions a pinned build)",
            state=target.location,
        )
    try:
        runner.require_tofu_version()
    except runner.TofuVersionError as exc:
        return _not_checked(str(exc), state=target.location)
    from fluid_build.iac.source import contract_source, source_contract_file

    # The contract's file, for a plugin that ships a build's local files.
    with contract_source(source_contract_file(getattr(args, "contract", None))):
        notes: List[str] = []
        report = _plan_and_classify(plugin, resolved, target, logger, notes)
    if notes:
        report.note = notes[0]
    return report


def _plan_and_classify(
    plugin: Any,
    contract: Mapping[str, Any],
    target: Any,
    logger: logging.Logger,
    notes: Optional[List[str]] = None,
) -> StateDriftReport:
    from fluid_build.iac import runner
    from fluid_build.iac.module import MODULE_FILE_NAME, write_dependency_lock, write_module
    from fluid_build.util.own_files import OwnFileRefused

    from ._apply_opentofu_engine import (
        _compare_declared_account,
        _guard_region_move,
        _reconcile_with_state,
        _tail,
        _tofu_env,
        emit_module,
        make_workdir,
        read_target,
        recorded_legacy_backend,
    )
    from ._apply_state_owner import check_state

    workdir: Path = target.workdir
    location = target.location
    module_path = workdir / MODULE_FILE_NAME
    try:
        # ``fluid diff`` has asked the sovereignty policy itself, and ``fluid verify`` reads
        # what is deployed, wherever that is.
        module, _actions = emit_module(plugin, contract, target, logger, check_placement=False)
    except CLIError as exc:
        return _error(f"the module could not be emitted: {_cli_error_text(exc)}", location)
    try:
        # Reached as `fluid apply` reaches it: a link on the way out of the project is
        # refused before this pass reads, writes or puts back anything where it leads.
        make_workdir(target)
    except CLIError as exc:
        why = getattr(exc, "message", "") or _cli_error_text(exc)
        return _error(f"the apply's workdir was not used: {why}", location)
    found = _module_before(module_path)
    written = True  # from here the module may change, a write that fails part way included
    try:
        try:
            write_module(module_path, module)
        except (OwnFileRefused, IsADirectoryError) as refused:
            written = False  # refused before anything was written: not a file at the name
            return _error(f"the module was not written: {refused}", location)
        # The same locked provider `fluid apply` installs (iac/module.py).
        write_dependency_lock(plugin, workdir)

        try:
            env = _tofu_env(plugin, target)
        except CLIError as exc:
            return _error(_cli_error_text(exc), location)
        # As `fluid plan --tofu` and `fluid apply` compare it, before `tofu init`: on another
        # account the contract's objects would be looked for where they never were.
        try:
            note = _compare_declared_account(plugin, contract, env, logger)
        except UnsupportedBindingError as exc:
            return _nothing_compared(" ".join([str(exc), *exc.remediation]), location)
        if note and notes is not None:
            notes.append(note)
        init = runner.tofu_init(
            str(workdir),
            backend=target.backend is not None,
            env=env,
            reconfigure=recorded_legacy_backend(target, env),
        )
        if not init.ok:
            return _error(
                "OpenTofu could not initialise the apply's workdir: "
                + _tail(init.stderr or init.stdout, _MAX_DETAIL_CHARS),
                location,
            )
        # State a previous release kept at the key without the provider is
        # read where it is until ``fluid apply`` moves it: this pass writes
        # no state, and a drift gate that runs before the first upgraded
        # apply must still see the real one.
        try:
            read = read_target(target, plugin.name, env, logger, ask="read")
        except CLIError as exc:
            return _owner_refusal(exc, location) or _error(_read_refusal(exc, target), location)
        if read is target and target.backend is None and not _local_state_present(workdir):
            # The state kept without an environment is not this one's (a sibling holds a copy
            # of it, or it is another cloud's): nothing is applied here to compare.
            return _not_checked(_no_state_detail(target), state=location)
        if read is not target:
            target, location = read, read.location
            module, _actions = emit_module(plugin, contract, target, logger, check_placement=False)
            write_module(module_path, module)
            init = runner.tofu_init(str(workdir), backend=True, env=env, reconfigure=True)
            if not init.ok:
                return _error(
                    "OpenTofu could not initialise the apply's workdir on the old state key: "
                    + _tail(init.stderr or init.stdout, _MAX_DETAIL_CHARS),
                    location,
                )
        # The apply refuses to run when state holds the contract's resources in
        # another region; the refresh would find them gone and this pass would
        # call that "deleted outside the apply".
        try:
            check_state(target, env, announce=False)
            _guard_region_move(plugin, contract, str(workdir), env)
            # The apply's one-time revocation of an older access list's stale
            # grants, so this plan shows what the apply will do.
            _reconcile_with_state(plugin, module_path, str(workdir), env, logger, announce=False)
            plan, doc = _plan_as_the_apply(plugin, contract, module_path, env)
        except CLIError as exc:
            stopped = _owner_refusal(exc, location)
            if stopped is not None:
                return stopped
            why = _cli_error_text(exc)
            if NOT_APPLIED in why:  # a refusal the plan makes: account locator, region, columns
                return _nothing_compared(why, location)
            return _error(why, location)
        report = state_drift.report_from_plan(doc, state=location, plan_exit_code=plan.returncode)
        if plugin.name == "snowflake":
            module_text = module_path.read_text(encoding="utf-8")
            report = _column_comments.report(report, module_text, doc)
        return report
    finally:
        if not (workdir / PLAN_FILE).is_dir():  # tofu's own error about a folder there is shown
            (workdir / PLAN_FILE).unlink(missing_ok=True)
        if written:
            _put_back(module_path, found)


def _plan_as_the_apply(
    plugin: Any, contract: Mapping[str, Any], module_path: Path, env: Any
) -> Tuple[Any, Mapping[str, Any]]:
    """``(plan, shown)`` of the module at ``module_path``, made again when the first plan
    would remove live table parameters the apply keeps (``_apply_kept_parameters``), or
    destroy a live object another address declares (``_apply_same_objects``), or replace a table
    only because the state holds no record of its partition keys (``_apply_table_layout``), so it
    shows what the apply will do. A plan that cannot be made or read is a ``CLIError``."""
    from . import _apply_dropped_projection as _dropped_projection
    from . import _apply_kept_parameters as _kept_parameters
    from . import _apply_same_objects as _same_objects
    from . import _apply_table_hold as _table_hold
    from . import _apply_table_layout as _table_layout

    plan, shown = _saved_plan(plugin, contract, module_path.parent, env)
    known = _table_layout.known(plugin, contract, shown)
    if _table_layout.follow(module_path, known):
        plan, shown = _saved_plan(plugin, contract, module_path.parent, env)
    pairs = _same_objects.found(plugin, shown)
    dropped = _dropped_projection.found(plugin, module_path, shown)
    ignores = _table_hold.hold_still(module_path, _kept_parameters.kept(plugin, shown))
    removing = _dropped_projection.follow(module_path, dropped)
    if _same_objects.follow(module_path, pairs) or ignores or removing:
        plan, shown = _saved_plan(plugin, contract, module_path.parent, env)
        _kept_parameters.check_kept(plugin, shown)
        _same_objects.check(plugin, shown)
        _dropped_projection.check(shown, dropped)
    _table_layout.check(plugin, shown, known)
    return plan, shown


def _saved_plan(
    plugin: Any, contract: Mapping[str, Any], workdir: Path, env: Any
) -> Tuple[Any, Mapping[str, Any]]:
    from fluid_build.iac import runner

    plan = runner.tofu_plan_detailed(str(workdir), out_file=PLAN_FILE, env=env)
    if plan.returncode not in (0, runner.PLAN_HAS_CHANGES):
        why = _refresh_failure(plan, plugin, contract, str(workdir), env)
        raise CLIError(1, "opentofu_plan_failed", {"error": why})
    shown = runner.tofu_show_plan(str(workdir), plan_file=PLAN_FILE, env=env)
    if shown is None:
        raise CLIError(
            1, "opentofu_plan_failed", {"error": "the saved plan could not be read back"}
        )
    return plan, shown


class _Found(NamedTuple):
    """What the workdir held at ``main.tf.json`` before this pass, to leave it as found."""

    #: The module, read where the pass's write goes; ``None`` when nothing was there to read.
    content: Optional[bytes]
    #: Where a symbolic link at the name led, as written in the link; ``None`` for no link.
    link: Optional[str]
    #: The file a link at the name leads to in the workdir when it is not there yet: the pass's
    #: write makes it through the link, and it is removed after. ``None`` otherwise.
    made: Optional[str]


def _module_before(module_path: Path) -> _Found:
    """What :func:`_put_back` needs to leave ``module_path`` as this pass found it.

    The module is read where the pass's own write goes (``iac.module.write_module``): the file
    at the name, or the one a link there leads to when that is a file in the workdir or below
    it. A link that leads anywhere else is replaced by that write, and what it leads to is
    never read: the link itself is kept, to be put back.
    """
    link = os.readlink(module_path) if os.path.islink(module_path) else None
    folder = os.path.realpath(module_path.parent)
    where = os.path.realpath(module_path)
    inside = where.startswith(folder.rstrip(os.sep) + os.sep)
    if inside and os.path.isfile(where):
        return _Found(Path(where).read_bytes(), link, None)
    made = where if link is not None and inside and not os.path.lexists(where) else None
    return _Found(None, link, made)


def _put_back(module_path: Path, found: _Found) -> None:
    """Leave the module as :func:`_module_before` found it, after the pass wrote its own."""
    from fluid_build.iac.module import write_module

    if found.content is not None:
        write_module(module_path, found.content)
    elif found.made is not None and os.path.islink(module_path):
        # The pass wrote through a link in the workdir to a file that was not there: remove
        # that file, and only while the link still leads to it.
        if os.path.realpath(module_path) == found.made:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(found.made)
    else:
        module_path.unlink(missing_ok=True)
        if found.link is not None:  # a link the pass's write replaced, put back as it was
            os.symlink(found.link, module_path)


def _refresh_failure(
    plan: Any,
    plugin: Any,
    contract: Mapping[str, Any],
    workdir: str,
    env: Mapping[str, str],
) -> str:
    """Why the refresh plan failed: a state-encryption refusal with its first fix (the
    migration only an apply can run), else the plugin's explanation, as ``fluid apply`` gives
    it, else the tail of tofu's output. tofu's own output of a failed account check holds the
    account the session is in, and the explanation does not."""
    from ._apply_opentofu_engine import _encryption_failure, _explained_failure, _tail

    output = (plan.stdout or "") + (plan.stderr or "")
    encrypted = _encryption_failure(output)
    if encrypted is not None:
        fix = (encrypted.suggestions or [""])[0]
        return f"{_cli_error_text(encrypted)} {fix}".strip()
    explained = _explained_failure(plugin, contract, output, workdir, env)
    if explained is not None:
        fix = (explained.suggestions or [""])[0]
        return f"the refresh plan failed: {_cli_error_text(explained)} {fix}".strip()
    return "the refresh plan failed: " + _tail(plan.stderr or plan.stdout, _MAX_DETAIL_CHARS)


def is_clean(report: Optional[StateDriftReport]) -> bool:
    """No state pass, one that did not run, or one that found nothing."""
    return report is None or not (report.has_errors or report.has_drift)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def render(report: StateDriftReport, say: Callable[[str], None]) -> None:
    """Print the state pass; ``say`` prints one line as plain text."""
    if report.note:
        say(f"  Note: {report.note}")
    if report.status == state_drift.NOT_CHECKED:
        say(
            f"State drift check: not run ({report.detail}). Drift comes from the live checks alone."
        )
        return
    if report.status == state_drift.ERROR:
        say(f"State drift check: FAILED ({report.state or 'state unknown'})")
        say(f"      {report.detail}")
        return
    say(
        f"State drift check: {len(report.resources)} resource(s) in the apply's state ({report.state})"
    )
    for resource in report.resources:
        if resource.status != state_drift.MATCH:
            say(f"  {resource.address}  {resource.human()}")
    matched = report.counts()[state_drift.MATCH]
    if matched:
        say(f"  {matched} resource(s) match")
    for resource in report.resources:
        if resource.outside_contract:
            say(
                f"  {resource.address}  also changed outside the apply in attributes the "
                "contract does not declare (apply leaves them, not drift): "
                + state_drift.shown(resource.outside_contract)
            )
    referenced = f" ({', '.join(report.referenced)})" if report.referenced else ""
    say(NOT_IN_STATE.format(referenced=referenced))


def log(report: StateDriftReport, logger: logging.Logger, *, out: Optional[str] = None) -> None:
    """The structured events the run record carries for the state pass."""
    if report.status == state_drift.NOT_CHECKED:
        info(logger, "state_drift_not_checked", detail=report.detail, state=report.state)
        return
    if report.status == state_drift.ERROR:
        warn(logger, "state_drift_check_failed", detail=report.detail, state=report.state)
        return
    pending = report.with_status(state_drift.PENDING)
    if pending:
        info(
            logger,
            "state_drift_changes_pending",
            resources=[r.address for r in pending],
            state=report.state,
        )
    drifted = report.with_status(state_drift.DRIFT)
    if drifted:
        warn(
            logger,
            "state_drift_detected",
            resources=[r.address for r in drifted],
            state=report.state,
            out=out,
        )
    else:
        info(logger, "state_drift_none", resources=len(report.resources), state=report.state)
