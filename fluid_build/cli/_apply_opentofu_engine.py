# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The OpenTofu apply engine behind ``fluid apply``.

Compiles the contract to a ``.tf.json`` module and delegates to ``tofu``
(init → plan → apply). Engine selection is automatic and per-provider —
the cloud providers route here, ``local`` keeps its native apply; there
is no user-facing engine switch.

Flow: load contract → emit ``.tf.json`` (+ optional remote backend) →
``tofu init`` → ``tofu plan`` (the review point; ``--mode dry-run`` stops
here) → data-loss gate → ``tofu apply``.

The proof gate splits that in two. ``fluid plan --tofu`` runs everything up
to ``tofu plan -out`` and keeps the saved plan next to ``plan.json``, whose
``planDigest`` covers its sha256 (:func:`plan_with_opentofu`). ``fluid apply``
of that ``plan.json`` checks the digest and runs ``tofu apply`` of exactly that
file, with no plan of its own but the plugin's checks of the session
(:func:`_apply_bound_plan`); OpenTofu refuses it if the state changed since.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import shlex
import stat
import tempfile
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build._contract_loader import applied_plan
from fluid_build.cli.console import cprint, cprint_literal
from fluid_build.iac import build_module, data_dir, get_iac_plugin, runner, target_identity
from fluid_build.iac.backend import (
    STATE_BACKEND_ENV,
    backend_location,
    envless_default_backend,
    is_shared_default,
    legacy_default_backend,
    parse_backend,
    resolve_state_backend_spec,
    state_env,
)
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.credentials import backend_clouds, build_tofu_env, credential_report
from fluid_build.iac.encryption import (
    StateEncryption,
    StateEncryptionError,
    configured_state_encryption,
    encryption_block,
    encryption_env,
    encryption_variables,
    explain_state_failure,
    require_supported_tofu,
)
from fluid_build.iac.module import MODULE_FILE_NAME, write_dependency_lock, write_module
from fluid_build.iac.naming import safe_ident
from fluid_build.iac.placement import (
    check_module_placement,
    places_to_record,
    refuse_blocked_module_region,
    refuse_blocked_plan_region,
    refuse_unreadable_own_plan,
    region_not_read,
    shell_region_findings,
)
from fluid_build.iac.source import contract_source, source_contract_file
from fluid_build.iac.state_migration import (
    CURRENT,
    LEFT,
    MIGRATED,
    NOTHING,
    OTHER_PROVIDER,
    PENDING,
    StateMigrationError,
    StateReconciliation,
    other_clouds,
    read_state,
    reconcile_env_state,
    records_backend,
)
from fluid_build.iac.state_migration import reconcile_state_key as _reconcile_state
from fluid_build.iac.state_owner import StatePlace, place_of
from fluid_build.iac.unfilled_names import refuse_unfilled_names
from fluid_build.observability.secret_redactor import redact_secret_text

from . import _apply_column_comments as _column_comments
from . import _apply_dropped_projection as _dropped_projection
from . import _apply_environment as _environment
from . import _apply_kept_parameters as _kept_parameters
from . import _apply_maintained_tables as _maintained
from . import _apply_policy_removal as policy_removal
from . import _apply_same_objects as _same_objects
from . import _apply_state_owner as _state_owner
from . import _apply_table_adoption as _table_adoption
from . import _apply_table_hold as _table_hold
from . import _apply_table_layout as _table_layout
from ._apply_cc_report import current_report
from ._common import CLIError, load_contract_with_overlay, resolve_env_templates_in_contract
from ._logging import info, warn
from .generate_iac import _resolve_provider, native_actions


def _credentials_line(present: List[str]) -> str:
    """The banner line that names the credential variables found in the environment.

    Not labelled ``credentials:``: the console redactor reads ``credentials: <word>`` as an
    assignment and masks the word, so the line said ``credentials: ***REDACTED***`` and, with
    none found, ``credentials: ***REDACTED*** detected in environment``.
    """
    return f"  auth vars:   {', '.join(present) if present else 'none detected in environment'}"


def apply_via_opentofu(
    args,
    logger: logging.Logger,
    contract: Optional[Mapping[str, Any]] = None,
    *,
    applied_state: Optional[List[Dict[str, Any]]] = None,
    redeclare: bool = False,
) -> int:
    """Run ``fluid apply`` through the OpenTofu engine. Returns an exit code.

    ``contract`` is the copy ``fluid apply`` already loaded and schema-gated.
    When given it is what ``tofu`` applies (its ``{{ env.* }}`` placeholders
    resolved here) and the file is not re-read, so a source changed after
    the gate cannot reach ``tofu`` unvalidated. Without it the contract is
    loaded from ``args.contract``.

    ``applied_state``, when given, receives the resources of the state a
    successful apply leaves (``runner.tofu_state_resources``, read once and not
    refreshed): the build phase starts the jobs it provisioned by the ids there.
    A dry run applies nothing and leaves it empty.

    Every compile of the run sees the contract's file (``iac/source.py``), so a
    plugin that ships a build's local files finds them as the runners do.

    ``redeclare`` is the second apply after a build (:func:`bigquery_governance_after_dbt`):
    it plans afresh, as a saved plan was made before the build and cannot declare again what
    the build dropped, and it reports nothing to the Command Center, which the first apply
    of the run already did.
    """
    with contract_source(source_contract_file(getattr(args, "contract", None))):
        return _apply_via_opentofu(args, logger, contract, applied_state, redeclare)


@dataclass
class _Engine:
    """One run's OpenTofu working state, from :func:`_open_engine` on."""

    contract: Dict[str, Any]
    provider: str
    plugin: Any
    target: "StateTarget"
    module_path: Path
    module: str
    actions: Any
    env: Dict[str, str] = field(repr=False)
    report: Any

    @property
    def workdir(self) -> str:
        return str(self.target.workdir)

    def emit(self, logger: logging.Logger, *, check_placement: bool = True) -> None:
        """Compile the contract for :attr:`target` and write the module in its workdir, made
        first without following a link out of the project (:func:`make_workdir`).
        ``check_placement`` is :func:`emit_module`'s."""
        from fluid_build.util.own_files import OwnFileRefused

        self.module, self.actions = emit_module(
            self.plugin, self.contract, self.target, logger, check_placement=check_placement
        )
        make_workdir(self.target)
        try:
            write_module(self.module_path, self.module)
        except (OwnFileRefused, IsADirectoryError) as refused:  # not a regular file there
            raise CLIError(1, "opentofu_module_not_written", {"error": str(refused)}) from None


def _apply_via_opentofu(
    args,
    logger: logging.Logger,
    contract: Optional[Mapping[str, Any]],
    applied_state: Optional[List[Dict[str, Any]]] = None,
    redeclare: bool = False,
) -> int:
    # Plan-binding verification — must run BEFORE any tofu apply so a
    # tampered plan.json is rejected before infra changes. The native
    # apply path (cli/apply.py::_verify_plan_digests) had this gate; the
    # OpenTofu cutover initially bypassed it, which silently disabled
    # plan-binding for every cloud provider that cut over (aws / gcp /
    # snowflake). This is the same gate, replicated here so the
    # OpenTofu path matches the native path's stage-7 guarantee.
    plan_data = _verify_plan_binding_for_opentofu(args, logger)
    _name_planned_env(args, plan_data)
    _name_planned_project(args, plan_data)
    # A plan.json from ``fluid plan --tofu`` binds a saved OpenTofu plan: read
    # once and checked here, before init, and those bytes are what is applied.
    bound = None if redeclare else _bound_tofu_plan(args, plan_data, logger)
    _refuse_answer_with_a_saved_plan(args, bound)

    eng = _open_engine(
        args,
        logger,
        contract,
        bound=bound[0] if bound else None,
        with_report=not redeclare,
        check_placement=not redeclare,
    )
    # Consumed subjects whose registry needs a credential: plan leaves them to apply,
    # which resolves it. Before any tofu apply, saved plan or not (schema_registry/verify.py).
    _verify_registry_at_apply(
        eng.contract, eng.provider, dry_run=bool(getattr(args, "dry_run", False))
    )
    if bound is not None:
        return _apply_bound_plan(eng, args, logger, *bound, applied_state=applied_state)

    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        # A dry-run is plan only and writes no state, so it never moves any
        # either: while the move is pending it plans against the old key, the
        # read-only path ``fluid diff`` takes (``read_target``). The copy is
        # left to the first real apply, which a plan-only CI role with
        # read-only state access never runs.
        read = read_target(eng.target, eng.provider, eng.env, logger)
        if read is not eng.target:
            eng.target = read
            eng.module_path = read.workdir / MODULE_FILE_NAME
            eng.emit(logger, check_placement=False)
            init = runner.tofu_init(
                eng.workdir,
                backend=read.backend is not None,
                env=eng.env,
                reconfigure=read.backend is not None,
            )
            if not init.ok:
                raise CLIError(
                    1, "opentofu_init_failed", {"error": _tail(init.stderr or init.stdout)}
                )
    else:
        # State a previous release kept at the key without the provider moves
        # to this provider's key (OpenTofu's own ``init -migrate-state``), so
        # the first apply after the upgrade does not plan every resource as
        # new (see ``iac.state_migration``). Before anything reads the state.
        reconcile_state_key(eng.target, eng.provider, eng.env, logger, migrate=True)

    _guard_before_plan(eng, args, logger)
    _drop_trashed(eng, logger, dry_run=dry_run)
    _table_adoption.before_lookup(eng.plugin, eng.provider, eng.contract, eng.actions, args)

    # What this run imports stays in state only once its ``tofu apply`` starts
    # (:func:`_imports_kept_only_by_an_apply`).
    with _imports_kept_only_by_an_apply(eng.workdir, eng.env, logger) as imported:
        # A table's look-up is strict under --adopt-tables (see _adopt_existing).
        adopted = _adopt_existing(
            eng.plugin,
            eng.contract,
            eng.actions,
            eng.workdir,
            eng.env,
            logger,
            imported.addresses,
            strict_tables=_table_adoption.asked(args),
        )
        tables, owners = _tables_through_import_blocks(eng, args, adopted, imported)

        plan = runner.tofu_plan(eng.workdir, env=eng.env)
        if not plan.ok:
            raise _plan_failure(eng.plugin, eng.contract, plan, eng.workdir, eng.env)
        changes = runner.change_summary(plan)
        cprint(f"\n  tofu plan: +{changes['add']} ~{changes['change']} -{changes['remove']}")
        shown = _shown_for_review(
            eng, changes, tables=tables, removals=runner.planned_removals(plan)
        )
        plan, changes, shown, known = _plan_keeping_layouts(eng, plan, changes, shown)
        # A live Iceberg table the plan would update in place is left as it is, unless
        # --allow-iceberg-update (``_apply_table_hold``), whatever brought it in.
        held = _table_hold.to_hold(args, _table_hold.planned_updates(eng.plugin, eng.module, shown))
        # Before the data-loss gate: a table that differs is refused naming what differs.
        adoption = _table_adoption.check_plan(
            eng.plugin, eng.module, tables, _read(shown), logger, held=held, owners=owners
        )
        plan, changes, shown = _plan_holding_tables(
            eng, logger, held, adoption, plan, changes, shown
        )
        if not redeclare:
            shown = _refuse_own_blocked_plan(eng, logger, shown)
        _table_layout.check(eng.plugin, _read(shown), known)
        _table_layout.say(logger, known)
        _same_objects.say_moves(runner.planned_moves(plan))
        _maintained.say_forgotten(
            eng.plugin, eng.contract, eng.actions, runner.planned_forgets(plan)
        )
        _maintained.check_owner(
            eng.plugin,
            eng.contract,
            _plan_reader(eng, shown),
            _table_adoption.asked(args),
            logger,
        )
        _record_planned(eng, changes, dry_run)
        destroyed, updated = _review_plan(
            eng,
            args,
            logger,
            changes,
            runner.planned_removals(plan),
            shown=shown,
            after_build=redeclare,
        )
        if dry_run:
            _preview_outside_opentofu(eng, logger, destroyed, changes)
            return 0
        # Access enforcement the cloud keeps outside OpenTofu (Unity Catalog column masks
        # and row filters) goes onto the tables that already exist BEFORE the apply, so a
        # grant the apply adds lands on a protected table. A failure stops the run here:
        # nothing has been applied.
        _state_owner.record_owner(eng.target, logger)
        _enforce_access(eng.plugin, "pre_apply", eng.contract)
        _prepare_destroys(eng.plugin, eng.contract, destroyed)
        imported.keep()

    _table_adoption.audit_take_over(logger, adoption.reviews)
    _table_hold.audit_updated(logger, updated)
    return _finish_apply(eng, logger, changes, destroyed, applied_state)


def _tables_through_import_blocks(
    eng: _Engine, args, adopted: List[Any], imported: Any
) -> Tuple[List[Any], Mapping[str, str]]:
    """The existing tables forge did not make that ``fluid apply`` found, moved from state
    into ``import`` blocks.

    The brownfield look-up (:func:`_adopt_existing`) imports a table to learn that it
    exists. Without ``--adopt-tables`` the run stops here (``_apply_table_adoption``);
    with it the table goes back out of state and into the module as an ``import`` block,
    so the plan shows its import and the check reads it from the saved plan. The other
    imports, a table forge made among them, stay in state for the apply, as before.

    Returns those tables, and the product another's marker names, by address.
    """
    found = _table_adoption.foreign_tables(eng.plugin, adopted, eng.workdir, eng.env, eng.contract)
    _table_adoption.refuse_unless_asked(args, found, eng.contract, eng.plugin)
    tables = found.tables
    if not tables:
        return [], {}
    addresses = [block.to for block in tables]
    released = runner.tofu_state_rm(eng.workdir, addresses, env=eng.env)
    if not released.ok:
        # Still held, so the run's own hand-back tries again as it stops.
        raise CLIError(
            1,
            "plan_tofu_adoption_not_released",
            {
                "error": "the tables to adopt could not be released from state for their "
                "import blocks: " + _tail(released.stderr or released.stdout, 200),
                "remediation": [
                    f"{data_dir.hand_command(eng.workdir, eng.env)} state rm "
                    + " ".join(addresses),
                    "then re-run",
                ],
            },
        )
    for address in addresses:
        imported.addresses.remove(address)
    _table_adoption.write_import_blocks(eng.module_path, tables)
    return tables, found.owners


def _plan_keeping_layouts(
    eng: _Engine, plan: Any, changes: Dict[str, int], shown: Any
) -> Tuple[Any, Dict[str, int], Any, Mapping[str, Any]]:
    """``(plan, changes, shown, known)`` the run goes on with: the same plan, or, when it would
    replace a table of this product only because the state holds no record of its partition
    keys, the plan made again without the reference to the trigger that records them
    (``_apply_table_layout``). Before every other review: the table is then held or updated
    like any other. ``known`` are those tables, for the check of the plan the run ends with."""
    known = _table_layout.known(eng.plugin, eng.contract, _read(shown))
    if not _table_layout.follow(eng.module_path, known):
        return plan, changes, shown, known
    again = runner.tofu_plan(eng.workdir, out_file=_WORKDIR_PLAN, env=eng.env)
    if not again.ok:
        raise _plan_failure(eng.plugin, eng.contract, again, eng.workdir, eng.env)
    changes = runner.change_summary(again)
    cprint(
        f"  tofu plan: +{changes['add']} ~{changes['change']} -{changes['remove']} "
        "(again: tables whose layout the state had no record of kept)"
    )
    shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    _table_layout.check(eng.plugin, shown, known)
    return again, changes, shown, known


def _plan_holding_tables(
    eng: _Engine,
    logger: logging.Logger,
    held: Mapping[str, Any],
    adoption: Any,
    plan: Any,
    changes: Dict[str, int],
    shown: Any,
) -> Tuple[Any, Dict[str, int], Any]:
    """``(plan, changes, shown)`` the run goes on with: the same plan, or, when it would
    update in place a table the plugin keeps as it is (a live Iceberg table), or remove
    live parameters the contract does not write, the plan made again with those attributes
    in that table's ``ignore_changes``: checked to leave the first with no change at all
    (``_apply_table_hold``), and to remove none of the second (``_apply_kept_parameters``).
    A live object the plan destroys at one address and declares at another is moved or
    forgotten in the same second plan (``_apply_same_objects``), and a projection forge
    wrote for dropped partition keys is removed by it (``_apply_dropped_projection``).
    ``shown`` is the plan the run goes on with as ``tofu show -json`` prints it
    (:func:`_shown_for_review`)."""
    kept = _kept_parameters.kept(eng.plugin, _read(shown))
    if _same_objects.may_find(eng.plugin, runner.planned_removals(plan)):
        _same_objects.readable(_read(shown))
    pairs = _same_objects.found(eng.plugin, _read(shown))
    _dropped_projection.readable(eng.plugin, runner.planned_removals(plan), _read(shown))
    dropped = _dropped_projection.found(eng.plugin, eng.module_path, _read(shown))
    ignores = _table_hold.hold_still(eng.module_path, {**kept, **held})
    removing = _dropped_projection.follow(eng.module_path, dropped)
    if not _same_objects.follow(eng.module_path, pairs) and not ignores and not removing:
        _dropped_projection.say(logger, dropped)
        return plan, changes, shown
    again = runner.tofu_plan(eng.workdir, out_file=_WORKDIR_PLAN, env=eng.env)
    if not again.ok:
        raise _plan_failure(eng.plugin, eng.contract, again, eng.workdir, eng.env)
    changes = runner.change_summary(again)
    left = ["live Iceberg tables left as they are"] if held else []
    left += ["table parameters the contract does not write kept"] if kept else []
    left += ["live objects with a new address kept"] if pairs else []
    left += ["the projection of dropped partition keys removed"] if removing else []
    cprint(
        f"  tofu plan: +{changes['add']} ~{changes['change']} -{changes['remove']} "
        f"(again: {' and '.join(left)})"
    )
    shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    _table_hold.check_held(shown, held, adopted=adoption.addresses)
    if kept:
        _kept_parameters.check_kept(eng.plugin, shown)
    if pairs:
        _same_objects.check(eng.plugin, shown)
    _dropped_projection.check(shown, dropped)
    _table_hold.say_held(logger, held)
    _dropped_projection.say(logger, dropped)
    _kept_parameters.say_kept(logger, kept)
    _same_objects.say(logger, pairs)
    return again, changes, shown


#: A plan no review has read back yet (``None`` is one ``tofu show -json`` could not read).
_UNREAD: Any = object()


def _plan_reader(eng: _Engine, shown: Any) -> Callable[[], Any]:
    """The saved plan as ``tofu show -json`` prints it, read when first asked for."""

    def read() -> Any:
        if shown is not _UNREAD:
            return shown
        return runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)

    return read


def _shown_for_review(
    eng: _Engine,
    changes: Mapping[str, int],
    shown: Any = _UNREAD,
    *,
    tables: Sequence[Any] = (),
    removals: Sequence[Tuple[str, str]] = (),
) -> Any:
    """The saved plan as ``tofu show -json`` prints it, read once for the reviews that need
    it: the tables to adopt, an in-place update the plugin may hold
    (``_apply_table_hold.may_hold``), a removal whose live object another address may declare
    (``_apply_same_objects.may_find``), removals from a state two contracts can share, and those
    that may drop a table's partition keys (``_apply_dropped_projection.may_find``) or replace a
    table for them (``_apply_table_layout.may_find``).
    ``shown`` as it is when a review read it already, and :data:`_UNREAD` when none needs it."""
    needed = (
        tables
        or _table_hold.may_hold(eng.plugin, changes)
        or _same_objects.may_find(eng.plugin, removals)
        or _state_owner.may_remove(eng.target, changes)
        or _dropped_projection.may_find(eng.plugin, removals)
        or _table_layout.may_find(eng.plugin, removals)
    )
    if shown is not _UNREAD or not needed:
        return shown
    return runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)


def _read(shown: Any) -> Optional[Dict[str, Any]]:
    """``shown`` for a reader that takes a plan or ``None``."""
    return None if shown is _UNREAD else shown


def _verify_registry_at_apply(
    contract: Optional[Mapping[str, Any]], provider: str, *, dry_run: bool
) -> None:
    """``schema_registry.verify.verify_at_apply``; function-local: it reaches httpx."""
    from fluid_build.schema_registry.verify import verify_at_apply

    verify_at_apply(contract or {}, dry_run=dry_run, provider=provider)


def _open_engine(
    args,
    logger: logging.Logger,
    contract: Optional[Mapping[str, Any]],
    *,
    bound: Optional[Mapping[str, Any]] = None,
    with_report: bool = True,
    check_placement: bool = True,
) -> _Engine:
    """Everything up to and including ``tofu init``, shared by ``fluid apply`` and
    ``fluid plan --tofu``: the contract, the plugin, a usable ``tofu``, the state
    target, the module and the provider credentials.

    ``bound`` is the ``opentofuPlan`` record of a saved plan being applied: one
    made for another provider or state is refused before anything is initialised.
    ``with_report=False`` leaves the run's Command Center report alone. ``check_placement`` is
    :func:`emit_module`'s: off for the second apply after a build, as the first one asked.
    """
    contract = _load_contract(args, logger, contract)
    provider = _resolve_provider(contract, getattr(args, "provider", None) or "auto")
    report = current_report() if with_report else None
    if report is not None:
        # Known from here on, so a refusal before the run is registered (a
        # sovereignty refusal in the emitter, an init that fails) still
        # reaches the Command Center with its product, version and platform.
        # A run refused earlier is described from the base contract instead
        # (``ApplyRunReport.finish``).
        report.identify(contract=contract, provider=provider, environment=_applied_env(args))

    plugin = get_iac_plugin(provider)
    if plugin is None:
        from fluid_build.iac.registry import iac_plugin_unavailable_reason

        why = iac_plugin_unavailable_reason(provider)
        raise CLIError(
            1,
            "opentofu_engine_unsupported_provider",
            {
                "error": f"no OpenTofu plugin for provider {provider!r}"
                + (f": {why}" if why else "")
            },
        )
    if runner.tofu_path() is None:
        # `tofu` isn't on PATH. When the operator opted in (--ensure-opentofu,
        # which `fluid generate ci` bakes into the apply stage), provision a
        # pinned, SHA-256-verified build with no root/gpg needed; otherwise
        # fail loud and point at the flag.
        if getattr(args, "ensure_opentofu", False):
            from fluid_build.iac.opentofu_install import OpenTofuInstallError, ensure_opentofu

            try:
                ensure_opentofu(logger=logger)
            except OpenTofuInstallError as exc:
                raise CLIError(1, "opentofu_engine_install_failed", {"error": str(exc)})
        if runner.tofu_path() is None:
            raise CLIError(
                1,
                "opentofu_engine_no_tofu",
                {
                    "error": "the `tofu` binary is required to provision cloud "
                    "infrastructure — re-run with `--ensure-opentofu` to auto-"
                    "provision a pinned, verified build, or install it from "
                    "https://opentofu.org/docs/intro/install/"
                },
            )
    # Fail loud if `tofu` is older than the supported floor — a stale
    # binary would otherwise be discovered only mid-apply, after partial
    # state has been mutated. See ``runner.require_tofu_version`` for the
    # version floor.
    try:
        runner.require_tofu_version()
    except runner.TofuVersionError as exc:
        raise CLIError(
            1,
            "opentofu_engine_unsupported_tofu_version",
            {"error": str(exc)},
        )

    target = resolve_state_target(args, contract, provider)
    if bound is not None:
        _check_plan_target(bound, provider, target)
        # With and without --no-verify-plan-binding, which skips the comparison of the targets.
        from ._run_placement import registers_schemas

        holds = provider == "aws" and registers_schemas(contract)
        for finding in refuse_blocked_record(contract, provider, bound, holds=holds):
            logger.warning(finding)
    backend, backend_origin, workdir = target.backend, target.origin, target.workdir
    eng = _Engine(
        contract=contract,
        provider=provider,
        plugin=plugin,
        target=target,
        module_path=workdir / MODULE_FILE_NAME,
        module="",
        actions=(),
        env={},
        report=report,
    )
    eng.emit(logger, check_placement=check_placement)
    from .plan import note_tasks_left_out_before  # plan imports this module

    note_tasks_left_out_before(plugin, contract, eng.actions)
    _refuse_unsupported_host(eng)
    # The provider version and checksums `tofu init` must accept, for a plugin
    # that ships a committed lock (iac/module.py::dependency_lock).
    write_dependency_lock(plugin, workdir)
    if bound is not None:
        # A saved plan installs the providers it was made with, not today's newest.
        _install_plan_lock(args, bound, workdir)

    env = _tofu_env(plugin, target)
    eng.env = env
    present, _absent = credential_report(plugin, env)

    cprint(f"\nOpenTofu engine — provider: {provider}")
    cprint(f"  module:      {eng.module_path}")
    # The resolved object, not just the backend type: the same bucket-only
    # spec keys state differently from the flag and from FLUID_STATE_BACKEND,
    # and a run that lands on an empty state re-plans every resource as new.
    state_line = ("remote: " + backend_location(backend)) if backend else "local"
    if backend_origin != "default":
        state_line += f" (from {backend_origin})"
    cprint(f"  state:       {state_line}")
    if target.encryption is not None:
        cprint(f"  encryption:  {target.encryption.describe()}")
    cprint(_credentials_line(present))
    _refuse_other_account(eng, logger, say=with_report)

    # The Command Center hears about the run now that the product, the
    # provider and the environment are known (best effort; see
    # cli/_apply_cc_report.py). Addresses and counts only, never tofu output.
    if report is not None:
        report.begin(
            contract=contract,
            provider=provider,
            environment=_applied_env(args),
            state=target.location,
        )

    init = runner.tofu_init(
        str(workdir),
        backend=backend is not None,
        env=env,
        reconfigure=recorded_legacy_backend(target, env),
    )
    if not init.ok:
        raise _encryption_failure(init.stderr or init.stdout) or CLIError(
            1, "opentofu_init_failed", {"error": _tail(init.stderr or init.stdout)}
        )
    return eng


def _refuse_unsupported_host(eng: _Engine) -> None:
    """Refuse a ``tofu`` the emitted module cannot be applied correctly with, before ``tofu init``.

    Optional plugin capability ``check_host(module, platform)``: it raises
    :class:`UnsupportedBindingError` for a module that this machine's ``tofu`` build would
    apply wrongly (Snowflake: a row filter over several columns under a 32-bit build).
    ``platform`` reads that binary's platform on demand, so a run whose module does not depend
    on the build makes no probe. A plan, an apply and an apply of a saved plan all open the
    engine here.
    """
    check = getattr(eng.plugin, "check_host", None)
    if not callable(check):
        return
    try:
        check(eng.module, runner.tofu_platform)
    except UnsupportedBindingError as exc:
        raise _binding_error(exc)


def _refuse_other_account(eng: _Engine, logger: logging.Logger, *, say: bool) -> None:
    """Refuse a contract that names an account other than the one ``tofu`` is given, before
    ``tofu init``.

    Optional plugin capability ``check_session(contract, env)``: it raises
    :class:`UnsupportedBindingError` when a declared account cannot be the one the provider
    connects to, and returns the declared accounts it could not compare (each has a ``label``
    and a ``reason``). The plan's own check covers what ``tofu`` can read; this covers what only
    the provider's settings hold (Snowflake: an organization-account name). A plan, an apply, its
    dry run, an apply of a saved plan and the apply after a build all open the engine here.

    What could not be compared is said in one plain line (``say`` is false for the apply after a
    build, which said it already) and in the ``opentofu_account_not_compared`` event. Both name
    the fields and the reason, never an account.
    """
    try:
        note = _compare_declared_account(eng.plugin, eng.contract, eng.env, logger)
    except UnsupportedBindingError as exc:
        raise _binding_error(exc)
    if note and say:
        cprint_literal(f"\n  Note: {note}")


def _compare_declared_account(
    plugin: Any, contract: Mapping[str, Any], env: Mapping[str, str], logger: logging.Logger
) -> Optional[str]:
    """The comparison of :func:`_refuse_other_account`, shared with the state pass of
    ``fluid diff`` (``_diff_state``): raises the plugin's refusal, logs what could not be
    compared and returns the line that says it, else ``None``."""
    check = getattr(plugin, "check_session", None)
    if not callable(check):
        return None
    skipped = list(check(contract, env) or [])
    if not skipped:
        return None
    labels = [str(item.label) for item in skipped]
    info(logger, "opentofu_account_not_compared", fields=labels, reason=str(skipped[0].reason))
    from fluid_build._errors import spell

    fields = ", ".join(spell(label, "  ") for label in labels)
    return (
        f"{fields} names an account that was not checked "
        f"against the account the provider is given: {spell(skipped[0].reason)}."
    )


def _guard_before_plan(eng: _Engine, args, logger: logging.Logger) -> None:
    """The read-only checks against the state that run before every ``tofu plan``."""
    # One state, two clouds: a key that does not name the provider (the
    # shared ``fluid/terraform.tfstate`` a bucket-only --state-backend gives a
    # contract without packaging and no --env, or an explicit key used for both) can hold
    # the other cloud's resources, which this plan would destroy.
    guard_state_shared_with_another_cloud(eng.target, eng.provider, eng.env)

    # One location, two contracts: ids that differ only in case or punctuation.
    _state_owner.check_state(eng.target, eng.env)

    # Pre-plan region guard. A module now pins the region its bindings name,
    # and moving a contract's resources to it would not show as a destroy.
    _guard_region_move(eng.plugin, eng.contract, eng.workdir, eng.env)

    # A dataset an older forge-cli applied with an authoritative access list has
    # its stale grants revoked once, before its grants become member resources.
    _reconcile_with_state(eng.plugin, eng.module_path, eng.workdir, eng.env, logger)

    # Pre-plan ownership-transition guard (RFC-packaging-modes.md file 10).
    # Runs BEFORE _adopt_existing — brownfield adoption is precisely the
    # mechanism that would re-own a shared pool — and before `tofu plan`,
    # which is where an ownership flip would otherwise first surface as a
    # destroy.
    _guard_packaging_transitions(
        eng.contract, eng.workdir, eng.env, args, logger, plugin=eng.plugin, actions=eng.actions
    )

    # Pre-plan Iceberg catalog-move guard: what an older forge-cli created for
    # an Iceberg table that lives in Lakekeeper / a REST catalog (Glue resources
    # on AWS, an EXTERNAL VOLUME on Snowflake) would otherwise be planned for
    # DESTROY (iac/catalog_moves.py).
    _guard_catalog_moves(
        eng.plugin, eng.contract, eng.provider, eng.workdir, eng.env, logger, actions=eng.actions
    )


#: An ANSI escape sequence, or a line of the box OpenTofu draws around a diagnostic: neither
#: belongs in a one-line error.
_TOFU_DECORATION_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])|[\u2502\u2577\u2575]")


def _tofu_diagnostic(text: str) -> str:
    """The first diagnostic of ``tofu``'s human output on one line: its ``Error:`` summary and
    the paragraph under it, without colours, the box drawn around it, or the advice after."""
    paragraphs: List[str] = []
    current: List[str] = []
    for line in (text or "").splitlines():
        line = " ".join(_TOFU_DECORATION_RE.sub(" ", line).split())
        if line:
            current.append(line)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    for index, paragraph in enumerate(paragraphs):
        if paragraph.startswith("Error:"):
            return " ".join(paragraphs[index : index + 2])
    return " ".join(paragraphs)[-300:]


def _drop_trashed(eng: _Engine, logger: logging.Logger, *, dry_run: bool) -> None:
    """Before ``tofu plan``: drop from the state what someone moved to the trash outside
    OpenTofu, which the provider still reads as present.

    Optional plugin capability ``trashed_in_state(state, say=...)``, discovered like
    ``reconcile_state``: the addresses in the current state whose objects are in a trash (on
    Databricks, an owner breach alert: ``iac/providers/databricks_alerts.py``). Kept, the plan
    would change nothing for one, and an apply that updates or deletes it fails. Dropped, the
    plan creates it again, or leaves it in the trash when the contract no longer asks for it.
    ``tofu state rm`` only forgets: the trashed object stays where it is. A dry run writes no
    state (the rule :func:`_apply_via_opentofu` keeps): it says what the apply will drop, and
    its plan still counts the object. Unlike an import (:func:`_imports_kept_only_by_an_apply`),
    a drop stays when the run stops before its apply: the state then matches the workspace,
    and the next plan creates the object.
    """
    find = getattr(eng.plugin, "trashed_in_state", None)
    if not callable(find):
        return
    state = runner.tofu_state_resources(eng.workdir, env=eng.env)
    if not state:
        return
    # What a plugin prints quotes the server, so it goes out literally. Only addresses the
    # state holds reach ``tofu state rm``.
    held = {str(resource.get("address") or "") for resource in state}
    found = (str(address) for address in find(state, say=cprint_literal))
    trashed = [address for address in dict.fromkeys(found) if address and address in held]
    if not trashed:
        return
    declared = set(_module_addresses(eng.module))
    if dry_run:
        for address in trashed:
            then = "and creates it again" if address in declared else "instead of deleting it"
            cprint_literal(
                f"  trashed:     {address} is in the trash: fluid apply drops it from the state "
                f"{then} (a dry run writes no state, so this plan still counts it)"
            )
        return
    dropped = runner.tofu_state_rm(eng.workdir, trashed, env=eng.env)
    if not dropped.ok:
        # Nothing was planned or applied, and OpenTofu writes the state whole or not at all.
        said = _tofu_diagnostic(dropped.stderr or dropped.stdout or "")
        err = CLIError(
            1,
            "opentofu_trashed_not_dropped",
            {
                "error": "what is in the trash could not be dropped from the state, so the plan "
                "would still count it: " + redact_secret_text(said, short_values=False)[:300],
            },
        )
        err.suggestions = list(err.suggestions) + [
            f"Run {data_dir.hand_command(eng.workdir, eng.env)} state rm {' '.join(trashed)}, "
            "then fluid apply again"
        ]
        raise err
    for address in trashed:
        then = (
            ", so this plan creates it again"
            if address in declared
            else "; the contract no longer asks for it"
        )
        cprint_literal(f"  trashed:     {address} is in the trash: dropped from the state{then}")
    info(logger, "opentofu_trashed_dropped_from_state", resources=trashed)


def _record_planned(eng: _Engine, changes: Mapping[str, int], dry_run: bool) -> None:
    if eng.report is not None:
        eng.report.record_infra(
            planned=changes,
            applied=None,
            resources=_module_addresses(eng.module),
            dry_run=dry_run,
        )


def _review_plan(
    eng: _Engine,
    args,
    logger: logging.Logger,
    changes: Mapping[str, int],
    removals: List[Tuple[str, str]],
    *,
    enforce: bool = True,
    shown: Any = _UNREAD,
    recorded: Optional[List[str]] = None,
    after_build: bool = False,
    saved: bool = False,
) -> Tuple[List[Dict[str, Any]], List[Any]]:
    """What the saved plan in the workdir does beyond its counts, then the data-loss gate.

    Returns the plan's deletes for the plugin's ``prepare_destroys``, and the in-place
    updates of live Iceberg tables the run may make (``_apply_table_hold.review``;
    ``recorded``: those a saved plan's record names). With ``enforce=False`` (``fluid plan
    --tofu``) the gates only say what the apply will refuse: the flags belong to the apply.
    ``after_build``: the apply that follows a build (:func:`apply_again_after_build`).
    ``saved``: the plan is one ``fluid plan --tofu`` saves, applied later than it is made.
    """
    # Revoking a grant destroys a member resource and loses no data: only the
    # removals of data-bearing resources reach the data-loss gate.
    access, shown = _removed_access(eng, changes, removals, shown)
    data_changes, revoked = _data_bearing_changes(changes, removals, eng.plugin, access)
    if revoked:
        cprint(
            f"  {len(revoked)} access grant(s), policy tag(s) or tag assignment(s) removed "
            "(access or metadata only, no data lost; the data-loss gate does not count them): "
            + ", ".join(revoked)
        )
    retired = _retired_definitions(changes, removals)
    if retired:
        cprint(
            f"  {len(retired)} job(s), workspace file(s), folder(s) or data quality "
            "monitor(s) removed (no table data lost; not gated; a job's run history and "
            "what a monitor has learned go with them): " + ", ".join(retired)
        )
    built = _build_definitions(eng.plugin, changes, removals)
    if built:
        cprint(_no_data_line(eng.plugin, built))
    _report_plan_notices(eng.plugin, eng.contract, logger)
    _report_removal_notices(eng.plugin, eng.contract, removals, logger)
    _stop_for_refused_removals(eng.plugin, eng.contract, removals, enforce=enforce)
    shown = _shown_for_review(eng, changes, shown)
    _report_refreshed_notices(eng, logger, shown)
    # Before the data-loss gate, whose flag must not be given without knowing whose they are.
    _state_owner.review_removals(
        eng.target, args, logger, changes, _read(shown), eng.env, enforce=enforce
    )
    # In-place updates that delete data — a dropped column — which the destroy
    # count above never sees (``~`` in the summary, not ``-``), and, for a plugin that asks,
    # a new resource that deletes rows (``+``).
    lost_in_place = _in_place_changes(
        eng.plugin,
        changes,
        eng.workdir,
        eng.env,
        shown,
        contract=eng.contract,
        saved=saved,
        after_build=after_build,
        removed=removals,
    )
    removed_policies = policy_removal.policy_removals(eng, changes, shown)
    layouts = _table_layout.replaced(eng.plugin, _read(shown), eng.contract)
    replaced = (
        _table_layout.explain(layouts, data_dir.hand_command(eng.workdir, eng.env))
        if layouts
        else _environment.explain(args, eng.contract, eng.target, _read(shown))
    )
    # Report what the plan's ``lifecycle.ignore_changes`` deliberately hides.
    # Without this, a contract whose column types no longer match the live
    # table plans clean and applies with exit 0 — including under the
    # destructive ``--mode replace``, where the operator reasonably reads
    # "apply complete" as "the table now matches the contract".
    _report_suppressed_drift(eng.plugin, eng.contract, eng.workdir, eng.env, args, logger)
    # The backstop of the Iceberg hold: a live Iceberg table the plan still updates in place.
    updated = _table_hold.review(
        eng.plugin, eng.module, shown, args, changes, recorded=recorded, enforce=enforce
    )
    # Before the gates a flag passes: no flag makes this apply work. What it says instead of
    # stopping comes once every gate has let the apply on.
    said = _review_new_columns(eng, changes, shown, enforce=enforce, after_build=after_build)
    if not enforce:
        if said:
            cprint_literal(said)
        _say_data_loss_ahead(data_changes, lost_in_place, replaced)
        policy_removal.stop_for_policy_removal(args, logger, removed_policies, enforce=False)
        return [], updated
    _enforce_gates(
        args,
        logger,
        eng.provider,
        changes,
        data_changes,
        lost_in_place,
        removed_policies,
        replaced=replaced,
    )
    if said:
        cprint_literal(said)
    return _planned_destroys(eng.plugin, changes, eng.workdir, eng.env), updated


def _review_new_columns(
    eng: _Engine, changes: Mapping[str, int], shown: Any, *, enforce: bool, after_build: bool
) -> str:
    """Stop for a declared column its table does not have yet and something the plan creates
    or attaches reads (``_apply_new_columns``), from the plugin's optional
    ``plan_unbuilt_columns``. Returns what to print when the apply goes on, ``""`` when there is
    nothing to say. A check that cannot be made never holds an apply back, which may be the one
    that protects a table a build made again: it is said, and what the apply meets is the
    cloud's own error."""
    find = getattr(eng.plugin, "plan_unbuilt_columns", None)
    if not callable(find) or not any(int(changes.get(kind, 0)) for kind in ("add", "change")):
        return ""
    if shown is _UNREAD:
        shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    cannot = "so a declared column its table does not have yet cannot be ruled out"
    if shown is None:
        return f"  the saved plan could not be read back, {cannot}"
    try:
        lines, protected = find(shown, eng.contract)
    except Exception as exc:  # noqa: BLE001 - the check is not the apply: said, never a stop
        return f"  the plan's new columns could not be checked ({type(exc).__name__}), {cannot}"
    if not lines:
        return ""
    from . import _apply_new_columns

    return _apply_new_columns.review(lines, protected, enforce=enforce, after_build=after_build)


def _enforce_gates(
    args,
    logger: logging.Logger,
    provider: str,
    changes: Mapping[str, int],
    data_changes: Mapping[str, int],
    lost_in_place: List[str],
    removed_policies: List[str],
    *,
    replaced: Optional[Tuple[str, List[str]]] = None,
) -> None:
    """The data-loss gate, and the stop for the policies the plan takes off a table
    (``_apply_policy_removal``): the stop is raised before the gate when the gate would let the
    plan through, so no override is announced for an apply that stops; when both refuse, one
    error says both; the flag's notice comes once both have passed."""
    stopped = policy_removal.stop_for_policy_removal(args, logger, removed_policies)
    if stopped is not None and not _data_loss_refused(args, data_changes, lost_in_place):
        raise stopped
    try:
        _enforce_data_loss_gate(
            args, logger, provider, changes, data_changes, lost_in_place, replaced=replaced
        )
    except CLIError as refused:
        if stopped is None:
            raise
        raise policy_removal.with_data_loss(refused, stopped) from refused
    if stopped is not None:  # the gate passed a plan it should refuse: the stop still holds
        raise stopped
    policy_removal.announce(args, logger, removed_policies)


def _data_loss_refused(args, data_changes: Mapping[str, int], lost_in_place: List[str]) -> bool:
    """Whether :func:`_enforce_data_loss_gate` refuses the plan."""
    if getattr(args, "allow_data_loss", False):
        return False
    return _data_loss_blocked(data_changes, False) or bool(lost_in_place)


def _say_data_loss_ahead(
    data_changes: Mapping[str, int],
    lost_in_place: List[str],
    replaced: Optional[Tuple[str, List[str]]] = None,
) -> None:
    """``fluid plan --tofu``: say whether the apply will need ``--allow-data-loss``.
    ``replaced`` is :func:`_enforce_data_loss_gate`'s."""
    if _data_loss_blocked(data_changes, False) or lost_in_place:
        cprint(
            "  ⚠️  this plan destroys or changes existing data: `fluid apply` will refuse "
            "it unless given --allow-data-loss"
        )
        if replaced is not None:
            why, ways = replaced
            for line in (why, *ways):
                cprint_literal(f"               {line}", soft_wrap=True)


def _preview_outside_opentofu(
    eng: _Engine,
    logger: logging.Logger,
    destroyed: List[Dict[str, Any]],
    changes: Mapping[str, int],
) -> None:
    """A dry run: print what the apply would do outside OpenTofu, and stop."""
    _column_comments.preview(eng, logger)
    _enforce_access(eng.plugin, "pre_apply", eng.contract, dry_run=True)
    _prepare_destroys(eng.plugin, eng.contract, destroyed, dry_run=True)
    _converge_output_ports(eng.plugin, eng.contract, dry_run=True)
    cprint("\ndry-run: plan only — not applying.")
    info(logger, "opentofu_apply_dry_run", provider=eng.provider, **changes)


def _finish_apply(
    eng: _Engine,
    logger: logging.Logger,
    changes: Mapping[str, int],
    destroyed: List[Dict[str, Any]],
    applied_state: Optional[List[Dict[str, Any]]],
    *,
    bound: bool = False,
) -> int:
    """``tofu apply`` of the saved plan in the workdir, and what follows it."""
    plugin, contract, workdir, env = eng.plugin, eng.contract, eng.workdir, eng.env
    # ``fluid apply`` is the headline state-changing command, so a receiver
    # configured with the standard OPENLINEAGE_URL must see it. Emission was
    # previously wired only into the acquisition runners, so a real Snowflake
    # apply produced zero events. Opt-in and zero-cost when unconfigured
    # (``resolve_lineage_emitter`` returns the null emitter), and every
    # emit call soft-fails — lineage never breaks an apply.
    with _apply_lineage(contract, provider=eng.provider, planned=changes) as record:
        apply_result, waited = _apply_saved_plan(
            plugin, contract, destroyed, workdir, env, resume=not bound
        )
        if not apply_result.ok:
            if bound and _saved_plan_stale(apply_result):
                # OpenTofu checked the state against the plan's snapshot and refused:
                # nothing was applied, so there is nothing to bind or enforce.
                raise _stale_plan_error(apply_result)
            # A table the failed apply created, its grants and the job that fills it can all
            # exist with no mask or filter: bind what exists (never drop) before failing.
            _enforce_after_failed_apply(plugin, contract)
            logger.debug(
                "opentofu apply raw output tail: %s",
                _tail(apply_result.stderr or apply_result.stdout),
            )
            raise _apply_failure(apply_result, workdir, plugin, contract)
        applied = _applied(changes, apply_result, waited)
        record(applied)

    cprint(f"\n  tofu apply complete: +{applied['add']} ~{applied['change']} -{applied['remove']}")
    if eng.report is not None:
        eng.report.record_infra(
            planned=changes, applied=applied, resources=_module_addresses(eng.module), dry_run=False
        )

    # The tables this apply created exist now, empty, and get their masks and row filter here.
    # A dbt job that writes one was created paused in this same apply (the plugin's ``emit``
    # reads the live bindings), and the next apply starts it once they are in place, so no
    # build fills a table first. A table that cannot be bound is closed to the principals it
    # restricts (a deny-all row filter, else revoked), and the run fails.
    _enforce_access(plugin, "post_apply", contract)
    # Descriptions of columns of tables that already existed (the module writes them only
    # when it creates a table).
    _column_comments.sync(eng, logger)
    # Output ports the cloud keeps outside OpenTofu (a Databricks Genie space) come last, on
    # tables that exist and are protected.
    _converge_output_ports(plugin, contract)

    if applied_state is not None:
        # After the bindings: a job the build phase starts writes tables already protected.
        applied_state.extend(runner.tofu_state_resources(workdir, env=env))
        if not applied_state:  # an apply that provisioned a job leaves a state with it
            cprint(
                f"  ⚠️  could not read the applied state back (tofu show -json in {workdir}): "
                "the build phase cannot find the jobs this apply provisioned."
            )

    info(logger, "opentofu_apply_ok", provider=eng.provider, **applied)
    return 0


# ---------------------------------------------------------------------------
# The saved OpenTofu plan: ``fluid plan --tofu`` writes it, ``fluid apply`` runs it
# ---------------------------------------------------------------------------

#: The workdir file ``tofu plan -out`` writes and ``tofu apply`` reads.
_WORKDIR_PLAN = "tfplan"


def plan_with_opentofu(
    args, logger: logging.Logger, contract: Mapping[str, Any], out: str
) -> Dict[str, Any]:
    """``fluid plan --tofu``: run ``tofu plan -out`` as ``fluid apply`` would, and keep it.

    The module, the state target and every check before the plan are the
    apply's own (:func:`_open_engine`, :func:`_guard_before_plan`). Next to the
    ``plan.json`` at ``out`` it writes, owner-only (0600):

    - ``<stem>.tfplan``: the saved plan ``fluid apply <out>`` applies, unchanged;
    - ``<stem>.tfplan.json``: that plan as ``tofu show -json`` prints it;
    - ``<stem>.gitlab-tofu.json``: the GitLab ``artifacts:reports:terraform``
      summary (:func:`runner.gitlab_plan_report`).

    Returns the ``opentofuPlan`` record the caller puts into the plan before its
    digests, so ``planDigest`` covers the saved plan's sha256.

    Brownfield adoption cannot write state here: a saved plan carries the state it
    was made from, and OpenTofu refuses it once the state has changed. So what
    :func:`_adopt_existing` imports is handed back at once, and adopted through
    ``import`` blocks in the plan instead: the reviewer sees it, the apply does it.
    """
    with contract_source(source_contract_file(getattr(args, "contract", None))):
        return _plan_with_opentofu(args, logger, contract, Path(out))


def _plan_with_opentofu(
    args, logger: logging.Logger, contract: Mapping[str, Any], out: Path
) -> Dict[str, Any]:
    from fluid_build.forge.core.plan_digest import sha256_bytes
    from fluid_build.iac.importer import ImportBlock

    # Before anything reads or writes state: the files go next to plan.json.
    out.parent.mkdir(parents=True, exist_ok=True)
    # Plan asked the sovereignty policy, or was told not to. The apply of this plan asks about its
    # own contract and shell, and about the region this plan is made for.
    eng = _open_engine(args, logger, contract, check_placement=False)
    _say_shell_region(eng, logger)
    from fluid_build.cli._default_bucket import check_default_bucket
    from fluid_build.cli.apply import _exposes_on, _spark_exposes

    spark = _spark_exposes(eng.contract)
    check_default_bucket(
        eng.contract,
        writes=spark,
        only=spark | _exposes_on(eng.contract, eng.provider),
        creates=eng.provider == "aws",
        preview=True,
    )
    reconcile_state_key(eng.target, eng.provider, eng.env, logger, migrate=True, ask="plan")
    _guard_before_plan(eng, args, logger)
    # The saved plan is made from the state as it is after this, so it creates again what
    # was in the trash; a state change after it would leave that plan stale.
    _drop_trashed(eng, logger, dry_run=False)
    _table_adoption.before_lookup(eng.plugin, eng.provider, eng.contract, eng.actions, args)

    with _imports_kept_only_by_an_apply(eng.workdir, eng.env, logger) as imported:
        # A table's look-up is strict under --adopt-tables (see _adopt_existing).
        adopted: List[ImportBlock] = _adopt_existing(
            eng.plugin,
            eng.contract,
            eng.actions,
            eng.workdir,
            eng.env,
            logger,
            imported.addresses,
            strict_tables=_table_adoption.asked(args),
        )
        # Read while the look-up's imports are in state: a table forge did not make stops
        # the plan unless it was asked to adopt it; the hand-back runs first, as it stops.
        found = _table_adoption.foreign_tables(
            eng.plugin, adopted, eng.workdir, eng.env, eng.contract
        )
        _table_adoption.refuse_unless_asked(args, found, eng.contract, eng.plugin)
        tables = found.tables
    _refuse_unreleased_imports(eng, adopted)
    if adopted:
        # Escaped as the module is: an import id carries contract text.
        _table_adoption.write_import_blocks(eng.module_path, adopted)
        cprint(f"  brownfield:  the saved plan adopts {len(adopted)} pre-existing resource(s)")

    plan = runner.tofu_plan(eng.workdir, out_file=_WORKDIR_PLAN, env=eng.env)
    if not plan.ok:
        raise _plan_failure(eng.plugin, eng.contract, plan, eng.workdir, eng.env)
    changes = runner.change_summary(plan)
    cprint(f"\n  tofu plan: +{changes['add']} ~{changes['change']} -{changes['remove']}")
    shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    if shown is None:
        raise CLIError(
            1,
            "plan_tofu_show_failed",
            {"error": f"`tofu show -json {_WORKDIR_PLAN}` failed in {eng.workdir}"},
        )
    plan, changes, shown, known = _plan_keeping_layouts(eng, plan, changes, shown)
    held = _table_hold.to_hold(args, _table_hold.planned_updates(eng.plugin, eng.module, shown))
    # Before the data-loss reading, and before any file is written next to plan.json.
    adoption = _table_adoption.check_plan(
        eng.plugin, eng.module, tables, shown, logger, held=held, owners=found.owners
    )
    plan, changes, shown = _plan_holding_tables(eng, logger, held, adoption, plan, changes, shown)
    _table_layout.check(eng.plugin, shown, known)
    _table_layout.say(logger, known)
    _same_objects.say_moves(runner.planned_moves(plan))
    _maintained.say_forgotten(eng.plugin, eng.contract, eng.actions, runner.planned_forgets(plan))
    governed = _maintained.check_owner(
        eng.plugin, eng.contract, _plan_reader(eng, shown), _table_adoption.asked(args), logger
    )
    _, updated = _review_plan(
        eng,
        args,
        logger,
        changes,
        runner.planned_removals(plan),
        enforce=False,
        shown=shown,
        saved=True,
    )
    _column_comments.preview(eng, logger)

    saved = (Path(eng.workdir) / _WORKDIR_PLAN).read_bytes()
    os.chmod(Path(eng.workdir) / _WORKDIR_PLAN, 0o600)
    target = _target_record(eng)
    cprint_literal(f"  target:      {target_identity.describe(eng.provider, target['identity'])}")
    for field_name, why in sorted(target["unread"].items()):
        cprint_literal(f"               {field_name} not bound: {why}")
    _say_provider_unbound(eng, logger, "plan_tofu_target_provider_unbound")
    stem = out.name[: -len(".json")] if out.name.endswith(".json") else out.name
    names = {
        "planFile": f"{stem}.tfplan",
        "showJson": f"{stem}.tfplan.json",
        "gitlabReport": f"{stem}.gitlab-tofu.json",
    }
    _write_private(out.parent / names["planFile"], saved)
    # ``tofu show -json`` holds every sensitive value in plain text (the json-format
    # docs mark them in ``*_sensitive``, they do not mask them): owner-only, like the
    # temporary file gitlab-tofu.sh keeps it in.
    _write_private(out.parent / names["showJson"], (json.dumps(shown) + "\n").encode())
    _write_private(out.parent / names["gitlabReport"], runner.gitlab_plan_report(shown).encode())
    # File names, not the directory: a long path wrapped mid-name in a terminal.
    # The provider versions and checksums this plan was made with travel with it: the
    # apply's ``tofu init`` installs exactly these (OpenTofu honours a lock it finds),
    # so another runner, days later, does not pick a newer provider release.
    lock = _read_lock(eng.workdir)
    if lock is not None:
        names["lockFile"] = f"{stem}{_LOCK_FILE}"
        _write_private(out.parent / names["lockFile"], lock)
    cprint_literal(f"  saved plan:  {', '.join(names.values())} (owner-only, next to {out.name})")
    return {
        **names,
        **({"lockSha256": sha256_bytes(lock)} if lock is not None else {}),
        "sha256": sha256_bytes(saved),
        "provider": eng.provider,
        "state": eng.target.location,
        **_state_version(eng),
        "changes": changes,
        "imports": sorted(block.to for block in adopted),
        # Under planDigest: an approval of plan.json is an approval of these take-overs.
        **(
            {"adoptedTables": sorted(review.table for review in adoption.reviews)}
            if adoption.reviews
            else {}
        ),
        # And the tables of another owner it governs.
        **({"governedTables": sorted(governed)} if governed else {}),
        # Under planDigest too: the live Iceberg tables it updates in place, as asked.
        **_table_hold.record_field(updated),
        # And the tables it keeps though the state had no record of their partition keys.
        **_table_layout.record_field(known),
        # Where the exposes were when the plan was made: the apply may fill the contract in anew.
        "places": places_to_record(eng.contract, eng.provider),
        "target": target,
    }


#: Where ``tofu init`` writes the providers it selected, in the workdir.
_LOCK_FILE = ".terraform.lock.hcl"

#: ``provider "<source>" {`` then, inside the block, ``version = "<version>"``.
_LOCKED_PROVIDER_RE = re.compile(r'provider\s+"([^"]+)"\s*\{[^}]*?\bversion\s*=\s*"([^"]+)"', re.S)


def _read_lock(workdir: str) -> Optional[bytes]:
    """The workdir's dependency lock, or ``None`` when ``tofu init`` wrote none (a module
    using only built-in resources)."""
    try:
        return (Path(workdir) / _LOCK_FILE).read_bytes()
    except OSError:
        return None


def _locked_providers(workdir: str) -> Dict[str, str]:
    """``{source: version}`` from the workdir's dependency lock; ``{}`` when there is none."""
    lock = _read_lock(workdir)
    if lock is None:
        return {}
    return dict(sorted(_LOCKED_PROVIDER_RE.findall(lock.decode("utf-8", "replace"))))


def _install_plan_lock(args, record: Mapping[str, Any], workdir: Path) -> None:
    """Put the saved plan's dependency lock into the workdir before ``tofu init``.

    The lock is read from next to ``plan.json`` and must be the bytes the plan's record
    names (``lockSha256``, under ``planDigest``). A plan made without one installs none.
    ``--no-verify-plan-binding`` skips the digest, not the file: without it there is no
    reviewed provider set to install."""
    from fluid_build.forge.core.plan_digest import sha256_bytes

    name = record.get("lockFile")
    if name is None:
        return
    if (
        not isinstance(name, str)
        or name in ("", ".", "..")
        or Path(name).name != name
        or "\\" in name
        or "\x00" in name
    ):
        raise _target_error(
            "tofu-plan-invalid",
            f"the saved plan's lockFile {name!r} is not a file name next to plan.json",
            "Re-run `fluid plan --tofu`.",
        )
    try:
        lock = (Path(str(args.contract)).parent / name).read_bytes()
    except OSError:
        raise _target_error(
            "tofu-plan-lock-missing",
            f"the saved plan's dependency lock {name} is not next to plan.json, so the "
            "provider versions it was reviewed with cannot be installed",
            f"Hand {name} over with plan.json and the saved plan, or re-run `fluid plan --tofu`.",
        )
    if not getattr(args, "no_verify_plan_binding", False) and sha256_bytes(lock) != record.get(
        "lockSha256"
    ):
        raise _target_error(
            "tofu-plan-lock-mismatch",
            f"{name} is not the dependency lock the plan was made with (its sha256 differs)",
            "Hand over the lock written with the plan, or re-run `fluid plan --tofu`.",
        )
    _write_private(workdir / _LOCK_FILE, lock)


def _target_record(eng: _Engine) -> Dict[str, Any]:
    """What a saved plan is bound to besides its state: the cloud target as the provider
    reads it (:mod:`fluid_build.iac.target_identity`), the backend block, the ``tofu``
    version and the provider versions ``tofu init`` locked. Read after ``tofu init``,
    on the plan's runner and again on the apply's, with the run's own environment."""
    from fluid_build.forge.core.plan_digest import sha256_bytes

    try:
        module = json.loads(eng.module)  # the emitted module: its provider block is static
    except ValueError:
        module = {}
    identity, unread = target_identity.target_identity(eng.provider, module, eng.env)
    version = runner.tofu_version()
    backend = eng.target.backend
    return {
        "identity": identity,
        "unread": unread,
        "backend": (
            sha256_bytes(json.dumps(backend, sort_keys=True, separators=(",", ":")).encode())
            if backend
            else ""
        ),
        "tofu": ".".join(str(part) for part in version) if version else "",
        "providers": _locked_providers(eng.workdir),
    }


def _refuse_answer_with_a_saved_plan(args, bound: Optional[Any]) -> None:
    """A saved plan was made against the state as it was: an answer that copies or records
    state now would change it and the plan would be refused as stale, after the change."""
    if bound is None or getattr(args, "state_owner_env", None) is None:
        return
    err = CLIError(
        1,
        "apply_state_owner_with_saved_plan",
        {
            "error": "--state-owner-env cannot be given when applying a saved plan: the plan was "
            "made against the state as it was, and nothing was changed."
        },
    )
    err.suggestions = [
        "Answer when you make the plan (fluid plan <contract> --tofu --env <env> "
        + "--state-owner-env <answer>), then apply that plan without it."
    ]
    raise err


def _refuse_another_target(
    eng: _Engine, args, logger: logging.Logger, record: Mapping[str, Any]
) -> None:
    """Refuse a saved plan applied to another target than it was made for, before anything
    runs: the cloud account, project, region or host, the backend, ``tofu`` or a provider.

    OpenTofu applies a saved plan on whatever account the apply's credentials belong to;
    this reads the target again here and compares it with the plan's. A field the plan
    recorded and this run cannot read fails closed; one the plan could not read is not
    compared, and this says so. ``--no-verify-plan-binding`` skips it, logged."""
    if getattr(args, "no_verify_plan_binding", False):
        warn(
            logger,
            "apply_tofu_plan_target_unverified_by_flag",
            message="--no-verify-plan-binding: the saved plan's target (account, region, "
            "backend, tofu and provider versions) was NOT compared with this apply's",
        )
        return
    recorded = record.get("target")
    if not isinstance(recorded, Mapping):
        raise _target_error(
            "tofu-plan-target-missing",
            "the saved plan records no target (account, region, backend, tofu and provider "
            "versions), so the target it was reviewed for is unknown",
            "Re-run `fluid plan --tofu` and apply that plan.",
        )
    now = _target_record(eng)
    toolchain: List[str] = []
    if recorded.get("tofu") != now["tofu"]:
        toolchain.append(f"tofu {recorded.get('tofu') or '?'} -> {now['tofu'] or '?'}")
    planned = recorded.get("providers") if isinstance(recorded.get("providers"), Mapping) else {}
    for source in sorted(set(planned) | set(now["providers"])):
        if planned.get(source) != now["providers"].get(source):
            toolchain.append(
                f"{source} {planned.get(source, 'none')} -> {now['providers'].get(source, 'none')}"
            )
    if toolchain:
        raise _target_error(
            "tofu-plan-toolchain",
            "the saved plan was made with another OpenTofu or provider version: "
            + "; ".join(toolchain),
            "Apply with the versions the plan was made with (the plan's dependency lock "
            "and tofu), or re-run `fluid plan --tofu` here.",
        )
    if recorded.get("backend") != now["backend"]:
        raise _target_error(
            "tofu-plan-target",
            "the saved plan was made for another state backend configuration than this " "apply's",
            "Apply with the --state-backend (or FLUID_STATE_BACKEND) the plan was made "
            "with, or re-run `fluid plan --tofu`.",
        )
    bound = recorded.get("identity")
    if not isinstance(bound, Mapping):
        raise _target_error(
            "tofu-plan-target-missing",
            "the saved plan's target record has no identity",
            "Re-run `fluid plan --tofu` and apply that plan.",
        )
    changed, unverified = target_identity.compare(bound, now["identity"])
    if changed:
        raise _target_error(
            "tofu-plan-target-mismatch",
            f"the saved plan was made for {target_identity.describe(eng.provider, bound)}, "
            f"but this apply's credentials and settings reach "
            f"{target_identity.describe(eng.provider, now['identity'])} ("
            + ", ".join(changed)
            + " differ). OpenTofu would apply it there.",
            "Apply with the credentials and region the plan was made for, or re-run "
            "`fluid plan --tofu` for this target and review that plan.",
        )
    if unverified:
        raise _target_error(
            "tofu-plan-target-unverified",
            "the saved plan is bound to "
            + ", ".join(f"{k} {bound[k]}" for k in unverified)
            + ", which this apply cannot read: "
            + "; ".join(f"{k}: {now['unread'].get(k, 'not read')}" for k in unverified),
            "Give this run what the plan's runner had (credentials, the SDK named above), "
            "or pass --no-verify-plan-binding for an emergency apply (logged).",
        )
    _say_provider_unbound(eng, logger, "apply_tofu_plan_target_provider_unbound")
    planned_unread = recorded.get("unread") if isinstance(recorded.get("unread"), Mapping) else {}
    for field_name in sorted(set(planned_unread) | (set(now["identity"]) - set(bound))):
        why = str(planned_unread.get(field_name, "not read when the plan was made"))
        cprint_literal(f"  ⚠️  target {field_name} not bound by the plan, not compared: {why}")
        warn(
            logger,
            "apply_tofu_plan_target_field_unbound",
            provider=eng.provider,
            field=str(field_name),
            reason=why,
        )


def _say_provider_unbound(eng: _Engine, logger: logging.Logger, event: str) -> None:
    """Name a provider whose target forge cannot read: its plan binds no account,
    project or host, so nothing stops it being applied to another one."""
    if target_identity.has_reader(eng.provider):
        return
    cprint_literal(
        f"  ⚠️  target: forge reads no account, project or host for {eng.provider}, "
        "so the saved plan is not bound to one"
    )
    warn(logger, event, provider=eng.provider)


def _target_error(kind: str, error: str, remediation: str) -> CLIError:
    return CLIError(
        1,
        "apply_plan_digest_" + kind.replace("-", "_"),
        {"kind": kind, "error": error, "remediation": [remediation]},
    )


def _state_version(eng: _Engine) -> Dict[str, Any]:
    """``{"stateLineage", "stateSerial"}`` of the state now, as ``tofu state pull`` reads it,
    or ``{}`` when it cannot be read. A saved plan records the state it was made from, and
    OpenTofu refuses it once lineage or serial moved on (``internal/backend/local``); recording
    them lets ``fluid apply`` refuse it too, before anything runs outside OpenTofu."""
    try:
        doc = read_state(Path(eng.workdir), eng.env)
    except Exception:  # noqa: BLE001 — OpenTofu's own check at apply time still stands
        return {}
    return {"stateLineage": doc.lineage, "stateSerial": doc.serial}


def _refuse_unreleased_imports(eng: _Engine, adopted: List[Any]) -> None:
    """Stop ``fluid plan --tofu`` when an adoption could not be handed back: the state would
    hold an object no apply took over, and its ``import`` block would plan it twice."""
    if not adopted:
        return
    held = sorted(
        {block.to for block in adopted} & set(runner.tofu_state_list(eng.workdir, env=eng.env))
    )
    if held:
        raise CLIError(
            1,
            "plan_tofu_adoption_not_released",
            {
                "error": "brownfield adoption imported resources the plan could not release "
                "from state again: " + ", ".join(held),
                "remediation": [
                    f"{data_dir.hand_command(eng.workdir, eng.env)} state rm " + " ".join(held),
                    "then re-run `fluid plan --tofu`",
                ],
            },
        )


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` owner-only (0600), atomically: a new file is made
    with ``mkstemp`` (0600, never through an existing link) and renamed over."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp)
        raise


def _bound_tofu_plan(
    args, plan_data: Optional[Mapping[str, Any]], logger: logging.Logger
) -> Optional[Tuple[Dict[str, Any], bytes]]:
    """``(record, bytes)`` of the saved OpenTofu plan ``plan.json`` binds, or ``None``.

    The file is read once, here; the bytes that matched the digest are the bytes
    applied, so a file swapped after this check is never run. Under
    ``--no-verify-plan-binding`` the digest is not compared (logged by the caller),
    but the plan still has to be there: without it there is nothing reviewed to run.
    """
    if plan_data is None:
        return None
    from ..forge.core.plan_digest import PlanBindingError, tofu_plan_record, verify_tofu_plan

    skip = bool(getattr(args, "no_verify_plan_binding", False))
    try:
        record = tofu_plan_record(plan_data)
        if record is None:
            return None
        path = Path(str(args.contract)).parent / record["planFile"]
        try:
            data: Optional[bytes] = path.read_bytes()
        except OSError:
            data = None
        if data is None or not skip:
            verify_tofu_plan(record, data)
    except PlanBindingError as exc:
        raise CLIError(
            1,
            f"apply_plan_digest_{exc.kind.replace('-', '_')}",
            {"kind": exc.kind, "error": str(exc)},
        )
    assert data is not None
    return record, data


def _say_shell_region(eng: _Engine, logger: logging.Logger) -> None:
    """``fluid plan --tofu``: say what the sovereignty policy finds about the region the shell
    gives the module. The plan is written all the same: its apply asks again."""
    holds = _holds_resources(eng.module)
    for finding in shell_region_findings(eng.contract, eng.provider, holds=holds):
        refused = " fluid apply refuses this plan." if "sovereignty (error)" in finding else ""
        cprint_literal(f"  ⚠️  {finding.rstrip('.')}.{refused}")
        warn(logger, "plan_tofu_sovereignty_shell_region", finding=finding)


def _recorded_region(record: Mapping[str, Any]) -> List[str]:
    """The region the plan's record names, or none: it could not be read, or there is no
    readable record (``--no-verify-plan-binding`` lets one through)."""
    target = record.get("target")
    identity = target.get("identity") if isinstance(target, Mapping) else None
    region = identity.get("region") if isinstance(identity, Mapping) else None
    return [region.strip()] if isinstance(region, str) and region.strip() else []


def _recorded_places(record: Mapping[str, Any], provider: str) -> Tuple[Set[str], bool]:
    """The regions the plan's record names, and whether it says an expose had one the region
    tables do not know: the target's on AWS (on Google it is a default that no resource of forge
    uses), and each expose's (``places_to_record``)."""
    places = record.get("places")
    kept = list(places.values()) if isinstance(places, Mapping) else []
    named = {region for region in kept if isinstance(region, str) and region}
    return named | set(_recorded_region(record) if provider == "aws" else ()), None in kept


#: The clouds whose resources name no region: only the record says where a saved plan goes.
_PLACED_BY_RECORD = frozenset({"snowflake", "databricks"})


def refuse_blocked_record(
    contract: Mapping[str, Any],
    provider: str,
    record: Mapping[str, Any],
    *,
    holds: bool = False,
    job_first: bool = False,
) -> List[str]:
    """Refuse a saved plan made for a place the sovereignty policy blocks, by its record alone:
    the contract may be filled in differently here. The lines to log. With ``job_first`` a job
    starts before the plan itself is read, so a region that the record does not name counts as
    one nobody read."""
    if job_first and provider == "aws" and not _recorded_region(record):
        refuse_blocked_plan_region(contract, provider, (), unread=True, holds=holds)
    regions, unknown = _recorded_places(record, provider)
    places = record.get("places")
    readable = isinstance(places, Mapping) and all(
        region is None or isinstance(region, str) for region in places.values()
    )
    lines: List[str] = []
    if provider in _PLACED_BY_RECORD and not readable and contract.get("sovereignty"):
        lines.append(
            f"{provider} sovereignty (warning): the saved plan does not say which region it was "
            "made for, so that was not checked. Make it again with this version of fluid."
        )
    if not regions and not unknown:
        return lines
    return lines + refuse_blocked_plan_region(
        contract, provider, regions, unknown=unknown, holds=holds
    )


def _planned_regions(plugin: Any, provider: str, placed: List[Mapping[str, Any]]) -> Set[str]:
    """The regions the creates and updates of a plan name."""
    if provider == "gcp":
        from fluid_build.providers.gcp.util.sovereignty import resource_placements

        resources: Dict[str, Dict[str, Any]] = {}
        for change in placed:
            by_name = resources.setdefault(str(change.get("type")), {})
            by_name[str(change.get("address"))] = change["values"]
        return {str(location) for _where, location in resource_placements(resources)}
    read = getattr(plugin, "recorded_regions", None)
    named = {str(region) for region in read(placed)} if callable(read) else set()
    # As it is written too: a name the plug-in does not take for a region is still to be asked.
    return named | {str(r["values"]["region"]) for r in placed if r["values"].get("region")}


def _refuse_blocked_plan(
    eng: _Engine, logger: logging.Logger, record: Mapping[str, Any], shown: Mapping[str, Any]
) -> None:
    """Ask the sovereignty policy about the regions the saved plan itself puts resources in: they
    are what OpenTofu uses, and the record may be unread or, under ``--no-verify-plan-binding``,
    edited. The recorded ones were asked about before ``tofu init`` (:func:`_open_engine`)."""
    placed = runner.saved_plan_placed(shown)
    named = _planned_regions(eng.plugin, eng.provider, placed)
    recorded, _unknown = _recorded_places(record, eng.provider)
    unread = bool(placed) and not named and not _recorded_region(record)
    if not unread and not named - recorded:
        return
    for finding in refuse_blocked_plan_region(
        eng.contract, eng.provider, named - recorded, unread=unread, holds=True
    ):
        logger.warning(finding)


def _refuse_own_blocked_plan(eng: _Engine, logger: logging.Logger, shown: Any) -> Any:
    """The same for the plan this apply made, where only the AWS provider could read the region
    (a machine's own): the module was not checked then. Returns the plan as read.

    The provider writes its region on each planned resource that has one. A plan that names none
    creates only what is in no region, such as a role: that is applied."""
    if not region_not_read(eng.contract, eng.provider):
        return shown
    if shown is _UNREAD:
        shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    if shown is None:
        findings = refuse_unreadable_own_plan(eng.contract)
    else:
        named = _planned_regions(eng.plugin, eng.provider, runner.saved_plan_placed(shown))
        findings = refuse_blocked_plan_region(
            eng.contract, eng.provider, named, holds=True, own_plan=True
        )
    for finding in findings:
        logger.warning(finding)
    return shown


def _holds_resources(module_text: str) -> bool:
    try:
        module = json.loads(module_text)
    except ValueError:
        return False
    return isinstance(module, Mapping) and bool(module.get("resource"))


def _apply_bound_plan(
    eng: _Engine,
    args,
    logger: logging.Logger,
    record: Mapping[str, Any],
    saved: bytes,
    *,
    applied_state: Optional[List[Dict[str, Any]]],
) -> int:
    """``fluid apply plan.json`` for a plan from ``fluid plan --tofu``: ``tofu apply`` of
    the saved plan it binds, with no plan of its own.

    The checks before a plan ran when it was made, and its imports are in it; only
    the plugin's checks of the session are planned again (:func:`_check_session`).
    What runs here otherwise reads the saved plan: the data-loss gate (the apply's
    ``--allow-data-loss`` decides), the plugin's notices, and what the cloud keeps
    outside OpenTofu. OpenTofu itself refuses a plan whose state has changed since.
    """
    dry_run = bool(getattr(args, "dry_run", False))
    # First: nothing (not even the state-key migration) runs against another target.
    _refuse_another_target(eng, args, logger, record)
    # Before the plan is written beside a state that is not this contract's. A state that moves
    # below is asked about by the move itself.
    _state_owner.check_state(eng.target, eng.env)
    # An apply of a saved plan checks the declared account and region against this run's
    # settings, which may not be the plan's.
    _check_session(eng.plugin, eng.contract, eng.workdir, eng.env)
    plan_path = Path(eng.workdir) / _WORKDIR_PLAN
    _write_private(plan_path, saved)
    shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    if shown is None:
        raise _unreadable_saved_plan(record)
    # Before the state moves: a refused plan leaves everything as it was.
    _refuse_blocked_plan(eng, logger, record, shown)
    if not dry_run:
        reconcile_state_key(eng.target, eng.provider, eng.env, logger, migrate=True)
    # Before the hooks: a stale plan is refused before anything outside OpenTofu runs.
    _refuse_stale_before_hooks(eng, record)
    changes = runner.saved_plan_changes(shown)
    cprint(
        f"\n  saved plan {record['planFile']} ({str(record['sha256'])[:19]}…): "
        f"+{changes['add']} ~{changes['change']} -{changes['remove']}"
    )
    _table_adoption.say_bound(record)
    # None under --no-verify-plan-binding: the record is unbound, and the apply's own flag decides.
    recorded = _table_hold.say_bound(args, record, logger)
    _record_planned(eng, changes, dry_run)
    removals = runner.saved_plan_removals(shown)
    if _same_objects.may_find(eng.plugin, removals):
        _same_objects.check(eng.plugin, shown)
    _table_layout.check_bound(eng.plugin, shown, record)
    _same_objects.say_moves(_same_objects.moves_in(shown))
    _maintained.say_forgotten(
        eng.plugin, eng.contract, eng.actions, runner.saved_plan_forgets(shown)
    )
    bound_tables = record.get("governedTables")
    _maintained.check_owner(
        eng.plugin,
        eng.contract,
        lambda: shown,
        _table_adoption.asked(args),
        logger,
        # Unbound under --no-verify-plan-binding: the apply's own flag decides then.
        recorded=(
            None
            if getattr(args, "no_verify_plan_binding", False)
            else (bound_tables if isinstance(bound_tables, list) else [])
        ),
    )
    destroyed, updated = _review_plan(
        eng, args, logger, changes, removals, shown=shown, recorded=recorded, saved=True
    )
    if dry_run:
        _preview_outside_opentofu(eng, logger, destroyed, changes)
        return 0
    _state_owner.record_owner(eng.target, logger)
    _enforce_access(eng.plugin, "pre_apply", eng.contract)
    _prepare_destroys(eng.plugin, eng.contract, destroyed)
    adopted_tables = record.get("adoptedTables")
    _table_adoption.audit_take_over(
        logger, adopted_tables if isinstance(adopted_tables, list) else []
    )
    _table_hold.audit_updated(logger, updated)
    return _finish_apply(eng, logger, changes, destroyed, applied_state, bound=True)


def _unreadable_saved_plan(record: Mapping[str, Any]) -> CLIError:
    """``fluid apply plan.json``: ``tofu show -json`` could not read the saved plan."""
    return CLIError(
        1,
        "apply_tofu_plan_unreadable",
        {
            "error": f"`tofu show -json` could not read the saved plan {record['planFile']}",
            "remediation": [
                "The plan needs the OpenTofu version and providers it was made with; "
                + "re-run `fluid plan --tofu` where you apply.",
                "A plan made with FLUID_STATE_ENCRYPTION set is read only with the same "
                + "setting, and one made without it only without it.",
            ],
        },
    )


def _same_state(recorded: Any, current: str) -> bool:
    """Is ``recorded`` the state ``current`` names? A local state is its file, wherever it was
    written down from: a plan made for a contract outside the working directory records it as an
    absolute path, an apply run in that folder names it relative to it."""
    if recorded == current:
        return True
    prefix = "local: "
    if not (
        isinstance(recorded, str) and recorded.startswith(prefix) and current.startswith(prefix)
    ):
        return False
    return os.path.realpath(recorded[len(prefix) :]) == os.path.realpath(current[len(prefix) :])


def _check_plan_target(record: Mapping[str, Any], provider: str, target: "StateTarget") -> None:
    """Refuse a saved plan made for another provider or another state than this apply's."""
    if record.get("provider") == provider and _same_state(record.get("state"), target.location):
        return
    raise CLIError(
        1,
        "apply_plan_digest_tofu_plan_target",
        {
            "kind": "tofu-plan-target",
            "error": f"the saved plan was made for {record.get('provider')!r} state "
            f"{record.get('state')!r}, but this apply resolves {provider!r} state "
            f"{target.location!r}",
            "remediation": [
                "Apply with the --state-backend (or FLUID_STATE_BACKEND) and working "
                "directory the plan was made with, or re-run `fluid plan --tofu`."
            ],
        },
    )


#: How OpenTofu refuses a saved plan whose state moved on (internal/backend/local/
#: backend_local.go): the state's serial changed, or it is another state altogether.
_STALE_PLAN_MARKERS = ("Saved plan is stale", "different state lineage")


def _refuse_stale_before_hooks(eng: _Engine, record: Mapping[str, Any]) -> None:
    """Refuse a saved plan whose state moved on, read before the plugin's hooks run (a
    Databricks ``prepare_destroys`` drops objects outside OpenTofu): ``tofu apply`` would
    refuse it only after them. A record without the state version, or a state that cannot
    be read, leaves the check to OpenTofu."""
    if "stateSerial" not in record:
        return
    now = _state_version(eng)
    if record.get("stateLineage") and now and not now["stateLineage"]:
        raise _state_missing_error(eng, record)
    if now and (now["stateLineage"], now["stateSerial"]) != (
        record.get("stateLineage"),
        record.get("stateSerial"),
    ):
        raise _stale_plan_error(None)


def _state_missing_error(eng: _Engine, record: Mapping[str, Any]) -> CLIError:
    """The saved plan was made against a state this run does not have at all."""
    local = not eng.target.backend
    err = CLIError(
        1,
        "apply_plan_digest_tofu_plan_state_missing",
        {
            "kind": "tofu-plan-state-missing",
            "error": f"the saved plan was made against existing state ({record.get('state')}), "
            "and this run finds no state there"
            + (
                ": local state stays in the workspace that holds it, so a plan made on one "
                "runner does not apply on another"
                if local
                else ""
            )
            + ". OpenTofu applied nothing.",
        },
    )
    err.suggestions = [
        (
            "Apply in the workspace the plan was made in, or keep state in a backend both "
            "runners reach (--state-backend s3://... or gcs://...)."
            if local
            else "Check the backend's credentials and key, or re-run `fluid plan --tofu`."
        )
    ]
    return err


def _saved_plan_stale(result: Any) -> bool:
    output = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
    return any(marker in output for marker in _STALE_PLAN_MARKERS)


def _stale_plan_error(result: Any) -> CLIError:
    err = CLIError(
        1,
        "apply_plan_digest_tofu_plan_stale",
        {
            "kind": "tofu-plan-stale",
            "error": "the saved plan is stale: the state changed after it was made (another "
            "apply ran in between), so it no longer shows what applying it would do. OpenTofu "
            "applied nothing.",
        },
    )
    err.suggestions = ["Re-run `fluid plan --tofu`, review the new plan, then apply that one."]
    return err


def _converge_output_ports(
    plugin: Any, contract: Mapping[str, Any], *, dry_run: bool = False
) -> None:
    """Run a plugin's ``converge_output_ports`` hook, if it has one.

    Optional plugin capability, discovered like ``post_apply``: the Databricks plugin creates,
    updates or trashes the product's Genie space through the Genie API, since the provider has
    no resource for one (``iac/providers/databricks_genie.py``). It runs after the access
    enforcement, so a space only ever opens on protected tables. A failure is a typed error
    and the run exits non-zero; the tables the apply made stay, and the next apply converges
    the space. With ``dry_run`` the plugin prints what it would do and writes nothing.
    """
    # Its lines quote titles (anyone's, from the Genie list) and the ``[fluid-genie:...]``
    # marker, which Rich would read as markup.
    _run_hook(
        plugin, "converge_output_ports", "opentofu_output_port_failed", contract, dry_run=dry_run
    )


def _run_hook(plugin: Any, hook: str, event: str, *args: Any, **kwargs: Any) -> None:
    """Run the plugin's optional ``hook``, if it has one, with what it prints going out
    literally: it quotes the contract and the server (statements, names, a server's error text
    with its ``[ERROR_CLASS]``), data, not markup, so a "[word]" in it neither vanishes nor
    raises. A typed refusal is the run's error (:func:`_binding_error`, under ``event``)."""
    run = getattr(plugin, hook, None)
    if not callable(run):
        return
    try:
        run(*args, say=cprint_literal, **kwargs)
    except UnsupportedBindingError as exc:
        raise _binding_error(exc, event) from exc


def _enforce_access(
    plugin: Any, hook: str, contract: Mapping[str, Any], *, dry_run: bool = False
) -> None:
    """Run a plugin's ``pre_apply`` / ``post_apply`` access-enforcement hook, if it has one.

    Optional plugin capability, discovered like ``plan_notices``: the Databricks plugin
    binds Unity Catalog column masks and row filters, which the provider cannot manage
    (``iac/providers/databricks_enforce.py``). Unlike the advisory hooks this one gates: a
    refusal or failure is a typed error and the run exits non-zero. With ``dry_run`` the
    plugin prints the statements and runs none. What a hook prints is data (table names,
    statements, a server's error text with its ``[ERROR_CLASS]``), so it goes out literally.
    """
    # ``post_apply`` takes no ``dry_run``: it never runs in one.
    flags = {"dry_run": True} if dry_run else {}
    _run_hook(plugin, hook, "opentofu_access_enforcement_failed", contract, **flags)


def _planned_destroys(
    plugin: Any, changes: Mapping[str, int], workdir: str, env: Mapping[str, str]
) -> List[Dict[str, Any]]:
    """What the saved plan only deletes (``runner.planned_deletes``), for the plugin's
    ``prepare_destroys`` and ``unblock_destroys``. ``[]`` for a plugin without
    ``prepare_destroys`` or a plan that removes nothing; a plan that cannot be read back is
    said, and nothing is cleared before the apply."""
    if not callable(getattr(plugin, "prepare_destroys", None)) or not changes.get("remove"):
        return []
    shown = runner.tofu_show_plan(workdir, plan_file="tfplan", env=env)
    if shown is None:
        cprint(
            "  note: the saved plan could not be read back, so what the provider plugin made "
            "outside OpenTofu in the resources it destroys is not cleared first."
        )
        return []
    return runner.planned_deletes(shown)


def _prepare_destroys(
    plugin: Any,
    contract: Mapping[str, Any],
    destroyed: List[Dict[str, Any]],
    *,
    dry_run: bool = False,
) -> None:
    """Run the plugin's ``prepare_destroys`` hook, if it has one, before ``tofu apply``.

    Optional plugin capability, discovered like ``pre_apply``: the Databricks plugin drops what
    it made outside OpenTofu (metric views, column mask and row filter functions) in the
    schemas the plan destroys, which Unity Catalog would otherwise refuse to delete
    (``iac/providers/databricks_vacated.py``). It gets the plan's deletes
    (:func:`_planned_destroys`). With ``dry_run`` it prints the statements and runs none. What
    it prints quotes live objects, so it goes out literally; a refusal stops the run before the
    apply.
    """
    if destroyed:
        _run_hook(
            plugin,
            "prepare_destroys",
            "opentofu_destroy_preparation_failed",
            contract,
            destroyed,
            dry_run=dry_run,
        )


def _apply_saved_plan(
    plugin: Any,
    contract: Mapping[str, Any],
    destroyed: List[Dict[str, Any]],
    workdir: str,
    env: Mapping[str, str],
    *,
    resume: bool = True,
) -> Tuple[Any, int]:
    """``tofu apply`` of the saved plan, with the destroys it could not make yet resumed
    (:func:`_resume_blocked_destroys`): the result that stands, and how many destroys waited
    for a second apply (0 when none did). ``resume=False`` (a plan from ``fluid plan --tofu``)
    never resumes: that takes a second plan, which nobody reviewed."""
    result = runner.tofu_apply(workdir, env=env)
    if result.ok or not resume:
        return result, 0
    return _resume_blocked_destroys(plugin, contract, result, destroyed, workdir, env) or (
        result,
        0,
    )


def _applied(changes: Mapping[str, int], result: Any, waited: int) -> Dict[str, int]:
    """What the apply made: its summary, or after a resume the plan's own changes (the first
    apply made all but the destroys that waited, the second plan held nothing else), with the
    second apply's destroys in place of those that waited."""
    applied = runner.change_summary(result)
    if not waited:
        return applied
    return {**changes, "remove": int(changes["remove"]) - waited + applied["remove"]}


def _resume_blocked_destroys(
    plugin: Any,
    contract: Mapping[str, Any],
    result: Any,
    destroyed: List[Dict[str, Any]],
    workdir: str,
    env: Mapping[str, str],
) -> Optional[Tuple[Any, int]]:
    """Finish the destroys a ``tofu apply`` could not make yet: ``(the second apply's result,
    how many waited)``, or ``None`` and the apply's own failure stands.

    OpenTofu destroys a resource and then what holds it, inside one apply. Unity Catalog keeps
    the functions of a table's column masks and row filter until the table is gone, and refuses
    to delete a schema that holds them, so a schema the contract stopped using fails to destroy
    in the very apply that destroyed its tables. Optional plugin capability
    ``unblock_destroys(contract, blocked, say)``: the addresses of the destroys it cleared (the
    Databricks plugin drops those functions once no table uses them, and says what it dropped,
    ``iac/providers/databricks_vacated.py``). Fails closed: it resumes only when every
    resource the apply failed on is a delete of the saved plan that the plugin cleared, no
    error is left unaccounted for, and the plan made after it holds nothing but some of those
    deletes, which the data-loss gate already passed.
    """
    unblock = getattr(plugin, "unblock_destroys", None)
    errored = runner.errored_resources(result)
    planned = {entry["address"]: entry for entry in destroyed}
    if not callable(unblock) or not errored or len(_diagnostics(result.events)) != len(errored):
        return None  # nothing to resume, or an error no failed resource accounts for
    if any(action != "delete" or address not in planned for address, action in errored):
        return None
    waited = sorted({address for address, _action in errored})
    try:
        blocked = [planned[address] for address in waited]
        cleared = set(unblock(contract, blocked, say=cprint_literal) or ())
    except Exception as exc:  # noqa: BLE001 — the apply's own failure is what the run raises
        cprint_literal(
            f"  what holds {', '.join(waited)} could not be cleared: {type(exc).__name__}"
        )
        return None
    if cleared != set(waited):
        return None  # a failure the plugin did not clear: the apply's own error stands
    plan = runner.tofu_plan(workdir, env=env)
    removals = {address for address, _kind in runner.planned_removals(plan)}
    only_those = {"add": 0, "change": 0, "remove": len(removals)}
    if not (plan.ok and removals and removals <= set(waited)) or (
        runner.change_summary(plan) != only_those
    ):
        cprint_literal(
            "  not destroyed again: the plan made after the apply holds more than "
            + ", ".join(waited)
        )
        return None
    cprint(f"  tofu plan (the destroys that waited): +0 ~0 -{len(removals)}")
    return runner.tofu_apply(workdir, env=env), len(waited)


def build_after_apply(
    args, logger: logging.Logger, contract: Mapping[str, Any], build_kwargs: Mapping[str, Any]
) -> int:
    """The build phase of a build-augmented mode, after a ``tofu apply`` that succeeded, then
    the plugin's ``post_build`` hook (:func:`after_builds`) and a second apply of the module
    where a build can drop what it declared (:func:`bigquery_governance_after_dbt`,
    ``_snowflake_after_build``), whatever the builds returned: one
    that failed part way may already have rebuilt a table. A dry run changes nothing, so it
    runs no hook (its plan already printed what the apply would declare). Before the builds,
    dry run or not, a build on Snowflake whose role reads what the contract masks is warned
    about (``_snowflake_build_role``)."""
    from fluid_build.build_runners import run_builds_from_args
    from fluid_build.cli._snowflake_build_role import warn_covered_build_roles

    warn_covered_build_roles(args, logger, contract)
    started = time.time()
    rc = run_builds_from_args(args, logger, force_run=True, **build_kwargs)
    if not getattr(args, "dry_run", False):
        after_builds(args, logger, contract)
        # After a failed build too: one that failed part way may already have rebuilt a table.
        governed = bigquery_governance_after_dbt(args, logger, contract, built_since=started)
        from fluid_build.cli._snowflake_after_build import snowflake_governance_after_build

        governed = governed or snowflake_governance_after_build(args, logger, contract)
        rc = rc or governed
    return rc


def _runs_dbt_here(build: Mapping[str, Any]) -> bool:
    """Whether the build runner runs ``build`` as a dbt project in this process. Not a dbt job
    that runs in a Databricks workspace, not a build another platform runs, and not inline
    ``properties.sql``, which runs as forge's own build, whose BigQuery load keeps a table's
    row access policies (``WRITE_TRUNCATE_DATA``)."""
    from fluid_build.build_runners.base import is_dbt_build, is_embedded_sql_build
    from fluid_build.util.contract import is_databricks_job_build, is_externally_run_build

    return (
        is_dbt_build(dict(build))
        and not is_embedded_sql_build(dict(build))
        and not is_databricks_job_build(build)
        and not is_externally_run_build(build)
    )


def _governs_bigquery(contract: Mapping[str, Any]) -> bool:
    """Whether the contract governs a BigQuery table with row filters or column restrictions
    (row access policies, policy tags)."""
    from fluid_build.iac.providers.gcp import governs_bigquery_table

    exposes = contract.get("exposes") or []
    return any(governs_bigquery_table(exposure, index) for index, exposure in enumerate(exposes))


def _expires_bigquery(contract: Mapping[str, Any]) -> bool:
    """Whether the partitions of a BigQuery table of the contract expire
    (``lifecycle.expire: true``)."""
    from fluid_build.iac.providers.gcp import BIGQUERY_TABLE, resolve_gcp_target
    from fluid_build.iac.providers.gcp_governance import retention_for

    for index, exposure in enumerate(contract.get("exposes") or []):
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if isinstance(binding, Mapping) and resolve_gcp_target(binding) == BIGQUERY_TABLE:
            try:
                if retention_for(exposure, index) is not None:
                    return True
            except ValueError:  # the apply before the build refused it
                continue
    return False


def _governed_tables(
    resolved: Mapping[str, Any],
) -> Dict[Tuple[str, str, str], Tuple[str, List[str]]]:
    """``(project, dataset, table)`` of each governed BigQuery table with required columns, as
    the OpenTofu emitter names it (the project case-folded), to its expose id and required
    column names."""
    from fluid_build.build_runners._bigquery_load import bigquery_load_target
    from fluid_build.iac.providers.gcp import governs_bigquery_table

    tables: Dict[Tuple[str, str, str], Tuple[str, List[str]]] = {}
    for index, exposure in enumerate(resolved.get("exposes") or []):
        if not isinstance(exposure, Mapping) or not governs_bigquery_table(exposure, index):
            continue
        target = bigquery_load_target(exposure.get("binding") or {}, exposure)
        schema = (exposure.get("contract") or {}).get("schema") or []
        required = [
            str(c["name"])
            for c in schema
            if isinstance(c, Mapping) and c.get("required") and c.get("name")
        ]
        if target and target.get("project") and required:
            key = (str(target["project"]).casefold(), target["dataset"], target["table"])
            tables[key] = (str(exposure.get("exposeId") or index), required)
    return tables


def _dbt_projects(args, contract: Mapping[str, Any], resolved: Mapping[str, Any]) -> List[Path]:
    """The dbt project of each dbt build this run ran here, read as written and as resolved
    (the runner reads a contract's builds as written and a plan's resolved)."""
    from fluid_build.build_runners._databricks_job_run import selected_builds
    from fluid_build.build_runners.dbt.runner import resolve_dbt_project_path
    from fluid_build.iac.source import source_contract_file

    source = source_contract_file(getattr(args, "contract", None))
    if source is None:
        return []
    build_id = getattr(args, "build_id", None)
    projects = {
        resolve_dbt_project_path(source, dict(build))
        for form in (contract, resolved)
        for build in selected_builds(form, build_id, _runs_dbt_here)
    }
    return sorted(p for p in projects if p is not None)


def _dbt_model_notes(
    args, contract: Mapping[str, Any], resolved: Mapping[str, Any], built_since: float
) -> List[str]:
    """One line for each dbt model this run rebuilt into a governed BigQuery table that leaves
    a required column NULLABLE: the model, its file, the table, the expose, and the fix. Read
    from the manifest and run results the run's dbt wrote
    (:func:`~fluid_build.build_runners.dbt.artifacts.built_models`); a model only counts when
    its build replaced the table (:func:`~fluid_build.build_runners.dbt.artifacts.replaces_table`).
    """
    from fluid_build.build_runners.dbt.artifacts import built_models, contract_gaps, replaces_table
    from fluid_build.build_runners.dbt.runner import full_refresh_mode

    tables = _governed_tables(resolved)
    full_refresh = full_refresh_mode(getattr(args, "mode", None))
    notes: List[str] = []
    for project in _dbt_projects(args, contract, resolved) if tables else []:
        for model in built_models(project, written_since=built_since) or []:
            key = (
                str(model.get("database") or "").casefold(),
                model.get("schema"),
                model.get("alias") or model.get("name"),
            )
            if key not in tables or not replaces_table(model, full_refresh=full_refresh):
                continue
            expose_id, required = tables[key]
            notes.extend(
                f"  dbt model {model.get('name')} ({model.get('original_file_path')}) rebuilt "
                f"the governed BigQuery table {'.'.join(key)} (expose {expose_id}) with {gap}, "
                f"so the rebuild leaves {', '.join(required)} NULLABLE and the table cannot keep "
                "its row access policies and policy tags without being replaced. Enforce a "
                "contract on the model, `config: {contract: {enforced: true}}`, with a not_null "
                "constraint on each of those columns; `fluid generate transformation` writes one."
                for gap in contract_gaps(model, required)
            )
    return notes


def _print_dbt_model_notes(
    args,
    logger: logging.Logger,
    contract: Mapping[str, Any],
    resolved: Mapping[str, Any],
    built_since: float,
) -> None:
    """Print :func:`_dbt_model_notes`. Advisory: anything it cannot read prints nothing, and
    the apply that follows decides."""
    try:
        notes = _dbt_model_notes(args, contract, resolved, built_since)
    except Exception as exc:  # noqa: BLE001 - advisory: the apply below decides
        logger.debug("dbt_model_notes_unread: %s", type(exc).__name__)
        return
    for note in notes:
        cprint_literal(note)


def bigquery_governance_after_dbt(
    args,
    logger: logging.Logger,
    contract: Mapping[str, Any],
    *,
    built_since: Optional[float] = None,
) -> int:
    """Apply the module again after a dbt build into a governed BigQuery table, or into one whose
    partitions expire.

    dbt-bigquery builds a ``table`` model, and an ``incremental`` one under ``--full-refresh``
    (``--mode replace-and-build``), with CREATE OR REPLACE TABLE. BigQuery drops every row
    access policy of a replaced table, and the new table takes its schema from the SELECT, so
    its column policy tags go too. The second apply declares both again: ``tofu`` finds the
    policies gone and creates them, and puts the policy tags back on the schema. The data-loss
    gate stays on whatever the run passed, so a change that would replace the table is refused,
    not run. Between the build and this apply the table is readable without them; an
    ``incremental`` model with the ``merge`` or ``insert_overwrite`` strategy, run without
    ``--full-refresh``, keeps them throughout. A replaced table has no partition expiry either:
    the generated project does not name it, because it can build in several environments
    (``engines/dbt/_bigquery_layout.py``). The second apply sets it back in place on a table that
    kept its partitions. Returns the apply's exit code, 0 when nothing ran.
    ``built_since``, when the build phase started, names models first (:func:`_dbt_model_notes`).
    """
    from fluid_build.build_runners._databricks_job_run import selected_builds

    resolved, provider = resolved_with_provider(args, logger, contract, assumed="gcp")
    build_id = getattr(args, "build_id", None)
    # The runner reads a contract's builds as written and a plan's resolved: either may run dbt.
    ran_dbt = any(selected_builds(c, build_id, _runs_dbt_here) for c in (contract, resolved))
    # Only the GCP module declares a BigQuery table's policies.
    if provider != "gcp" or not ran_dbt:
        return 0
    if not _governs_bigquery(resolved):
        return _expiry_after_dbt(args, logger, contract) if _expires_bigquery(resolved) else 0
    cprint_literal(
        "\n  A dbt build can recreate a governed BigQuery table, which drops its row access "
        "policies and policy tags: applying them again."
    )
    if built_since is not None:
        _print_dbt_model_notes(args, logger, contract, resolved, built_since)
    return apply_again_after_build(
        args,
        logger,
        contract,
        lambda losses: "applying the module again after the dbt build, to declare the row "
        "access policies and policy tags a rebuilt BigQuery table loses, was refused "
        f"({losses}), so a governed table the build rebuilt stays without them. "
        "--allow-data-loss does not apply to this step. Make the dbt model build the "
        "contract's schema (the same column types and modes; a required column is NOT "
        "NULL), then run fluid apply again",
    )


def _expiry_after_dbt(args, logger: logging.Logger, contract: Mapping[str, Any]) -> int:
    """The second apply for a table that is not governed and whose partitions expire."""
    cprint_literal(
        "\n  A dbt build can recreate a BigQuery table, which drops its partition expiry: "
        "applying the module again. The expiry comes back only on a table that dbt built with its "
        "partitions (partition_by in the model). If the project was generated by an earlier "
        "version, generate it again."
    )
    return apply_again_after_build(
        args,
        logger,
        contract,
        lambda losses: "applying the module again after the dbt build, to set the partition "
        f"expiry a rebuilt BigQuery table loses, was refused ({losses}), so its old rows do not "
        "expire. --allow-data-loss does not apply to this step. Make the dbt model build the "
        "contract's schema (the same column types and modes; a required column is NOT NULL) and "
        "its partitions (partition_by), then run fluid apply again",
    )


def resolved_with_provider(
    args, logger: logging.Logger, contract: Mapping[str, Any], *, assumed: str
) -> Tuple[Dict[str, Any], str]:
    """The contract as the apply resolved it (:func:`_load_contract`) and its provider; when
    either cannot be read again, the contract as given and ``assumed``, so the caller declares
    rather than skips."""
    try:
        resolved = _load_contract(args, logger, contract)
        return resolved, _resolve_provider(resolved, getattr(args, "provider", None) or "auto")
    except Exception:  # noqa: BLE001 - the apply resolved it already; when unsure, declare
        return dict(contract), assumed


def apply_again_after_build(
    args, logger: logging.Logger, contract: Mapping[str, Any], refused: Callable[[str], str]
) -> int:
    """Apply the module a second time after the build phase, planned afresh (``redeclare``),
    with the data-loss gate on whatever the run passed. A replacement the gate refuses is
    raised as ``apply_governance_after_build_refused``, its error ``refused(losses)``. The stop
    for a row access or masking policy (``_apply_policy_removal``) is on too, whatever the run
    passed: a build can attach a policy the contract does not declare, and the flag given for
    the plan before the build does not reach this new one. It says the build ran."""
    again = replace_namespace(args, allow_data_loss=False, allow_policy_removal=False)
    try:
        return apply_via_opentofu(again, logger, contract=contract, redeclare=True)
    except CLIError as exc:
        if exc.event == policy_removal.EVENT:  # its own event, said as the build has run
            raise policy_removal.after_build(exc) from exc
        if exc.event != "opentofu_data_loss_gate":
            raise
        losses = str(exc.context.get("error", "")).split("; `tofu`", 1)[0]
        error = refused(losses) + policy_removal.after_build_also(exc)
        raise CLIError(1, "apply_governance_after_build_refused", {"error": error}) from exc


def replace_namespace(args: Any, **changes: Any) -> Any:
    """A copy of the parsed arguments with ``changes`` set, the run's own left as they were."""
    import argparse

    copied = argparse.Namespace(**vars(args))
    for key, value in changes.items():
        setattr(copied, key, value)
    return copied


def after_builds(args, logger: logging.Logger, contract: Mapping[str, Any]) -> None:
    """The plugin's ``post_build`` hook, if it has one, after the build phase.

    Optional plugin capability, discovered like ``plan_notices``, and advisory: a dbt build run
    here may have rebuilt a table with CREATE OR REPLACE, which drops what the apply declared on
    it that dbt does not (the Databricks plugin's Unity Catalog keys), and the plugin declares
    it again. It gets the contract as the apply did, its ``{{ env.* }}`` templates resolved
    (:func:`_load_contract`), and never changes the run's exit code.
    """
    try:
        resolved = _load_contract(args, logger, contract)
        plugin = get_iac_plugin(
            _resolve_provider(resolved, getattr(args, "provider", None) or "auto")
        )
    except Exception:  # noqa: BLE001 — the apply resolved it already; nothing to add here
        return
    run = getattr(plugin, "post_build", None)
    if not callable(run):
        return
    try:
        with contract_source(source_contract_file(getattr(args, "contract", None))):
            run(resolved, say=cprint_literal)
    except Exception as exc:  # noqa: BLE001 — advisory: the build's own result stands
        cprint_literal(f"  after the build: {type(exc).__name__}: {exc}")


def _enforce_after_failed_apply(plugin: Any, contract: Mapping[str, Any]) -> None:
    """Best effort, bind-only ``post_apply`` for a ``tofu apply`` that failed part way.

    A failure here is printed, never raised: the error the run exits with is the apply's own
    (``opentofu_apply_failed``). The plugin binds what exists, revokes ``SELECT`` where it
    cannot, skips tables that do not exist and drops nothing (``after_failed_apply``).
    """
    run = getattr(plugin, "post_apply", None)
    if not callable(run):
        return
    cprint(
        "\n  tofu apply failed part way: binding the masks and row filter on the tables that "
        "exist before the run stops (no mask or filter is dropped)."
    )
    try:
        run(contract, say=cprint_literal, after_failed_apply=True)
    except UnsupportedBindingError as exc:
        cprint_literal(
            f"  access enforcement after the failed apply: {exc} {' '.join(exc.remediation)}"
        )
    except Exception as exc:  # noqa: BLE001 — the apply's own error is what the run raises
        cprint(f"  access enforcement after the failed apply could not run: {type(exc).__name__}")


def _bundle_of(args) -> Optional[str]:
    """The bundle a run takes its environment from: ``--bundle`` (the one found beside a
    plan), else the contract when it is a bundle, else ``None``."""
    bundle = getattr(args, "bundle", None)
    if not bundle:
        from fluid_build.forge.core.plan_digest import is_bundle_path

        contract = getattr(args, "contract", None)
        bundle = contract if contract and is_bundle_path(str(contract)) else None
    return str(bundle) if bundle else None


def _applied_env(args) -> Optional[str]:
    """The overlay env this apply is for: ``--env``, else the bundle's own (``--bundle``, a
    bundle given as the contract, or the one found beside the plan)."""
    env = getattr(args, "env", None)
    if env:
        return str(env)
    bundle = _bundle_of(args)
    if not bundle:
        return None
    try:
        from fluid_build.forge.core.bundle import read_bundle_source

        source = read_bundle_source(Path(bundle)) or {}
    except Exception:  # noqa: BLE001 - the env is a report field, not a gate
        return None
    return str(source["env"]) if source.get("env") else None


def _state_env(args) -> Optional[str]:
    """The environment that keys this run's state: ``--env``, else the one the bundle was
    built for, else the one the ``plan.json`` being applied was made for (its embedded
    contract is that environment's), else ``None`` (the state a run without an environment
    has always had). Apply refuses a ``--env`` or a bundle that disagrees with the plan.

    :func:`_applied_env` reads ``--env`` and the bundle for the run report and the
    credential scope, where a bundle it cannot read just means "no environment". State is a
    gate: that read error here would key the run under no environment and plan against
    another environment's resources, so it refuses (``apply_state_env_unreadable``) before
    anything is initialised, as does a name that cannot be one segment of a state location
    (``apply_state_env_invalid``, :func:`fluid_build.iac.backend.state_env`).
    """
    env, where = getattr(args, "env", None), "--env"
    if not env:
        env, where = _bundle_env(args), "the bundle's environment"
    if not env:
        env, where = getattr(args, "planned_env", None), "the plan's environment"
    if not env:
        return None
    try:
        return state_env(str(env))
    except ValueError as exc:
        raise _invalid_env(where, exc) from None


def _bundle_env(args) -> Optional[str]:
    """The environment the run's bundle was built for, refusing one that cannot be read."""
    bundle = _bundle_of(args)
    if not bundle:
        return None
    try:
        from fluid_build.forge.core.bundle import read_bundle_source

        source = read_bundle_source(Path(bundle)) or {}
    except Exception as exc:  # noqa: BLE001 - refused, never read as "no environment"
        err = CLIError(
            1,
            "apply_state_env_unreadable",
            {
                "error": f"the bundle {bundle!r} could not be read for the environment it was "
                f"built for ({type(exc).__name__}), and state is kept per environment. Nothing "
                "was initialised."
            },
        )
        err.suggestions = [
            "Rebuild it with `fluid bundle <contract> --env <env> --format tgz`, or pass --env."
        ]
        raise err from None
    return str(source["env"]) if source.get("env") else None


def _name_planned_env(args, plan_data: Optional[Mapping[str, Any]]) -> None:
    """Keep the environment the verified ``plan.json`` was made for, for the state it keys
    (:func:`_state_env`), or nothing for any other input. Read as the build phase reads it
    (``build_runners.base._plan_env``: ``contract_metadata.env``, else the env of the bundle
    an older plan was made from)."""
    from fluid_build.build_runners.base import _plan_env

    args.planned_env = _plan_env(dict(plan_data)) if plan_data else None


def _name_planned_project(args, plan_data: Optional[Mapping[str, Any]]) -> None:
    """Keep the folder of the project a verified ``plan.json`` was made for, as the root of the
    local state (:func:`_iac_root`), or nothing for any other input.

    A plan names its source contract (``contract_metadata``, under ``planDigest``), and the plan
    that made it kept its state in that contract's project folder: an apply of the plan reads
    the same state wherever it is typed, as ``fluid apply <contract>`` does. A source the plan
    names that is gone (the plan was made on another checkout) leaves the working directory.
    """
    args.planned_project_dir = None
    if not plan_data:
        return
    from fluid_build._contract_loader import resolve_source_contract
    from fluid_build.util.project_location import project_directory

    try:
        source = resolve_source_contract(str(args.contract), plan_data=dict(plan_data))[0]
    except (
        Exception
    ):  # noqa: BLE001 - a plan that records no usable source keeps the working directory
        return
    if source is None or not source.is_file():
        return
    directory = project_directory(str(source))
    if os.path.realpath(directory) != os.path.realpath(os.getcwd()):
        args.planned_project_dir = directory


def _module_addresses(module_text: str) -> List[str]:
    """``type.name`` of every resource the emitted module declares."""
    try:
        doc = json.loads(module_text)
    except ValueError:
        return []
    out: List[str] = []
    for rtype, by_name in sorted((doc.get("resource") or {}).items()):
        if isinstance(by_name, dict):
            out.extend(f"{rtype}.{name}" for name in sorted(by_name))
    return out


@dataclass(frozen=True)
class StateTarget:
    """Where ``fluid apply`` keeps one contract's OpenTofu workdir and state."""

    workdir: Path
    #: The ``terraform.backend`` block, or ``None`` for local state in ``workdir``.
    backend: Optional[Dict[str, Any]]
    #: ``--state-backend``, ``FLUID_STATE_BACKEND`` or ``default``.
    origin: str
    #: Where a release before the provider-keyed default kept this state, when
    #: that differs from ``backend`` (``iac.backend.legacy_default_backend``).
    legacy_backend: Optional[Dict[str, Any]] = None
    #: The key ``FLUID_STATE_ENCRYPTION`` names, or ``None``: the state is not encrypted.
    encryption: Optional[StateEncryption] = None
    #: ``--migrate-state-encryption``: this run reads plaintext state, writes it encrypted.
    migrate_encryption: bool = False
    #: The environment whose state this is (``_state_env``), or ``None``: the run names none
    #: and keeps the workdir and the key it always had.
    env: Optional[str] = None
    #: The environment-less default keys state may still be at (the same key without the
    #: environment, or the shared legacy key, then the key from before the provider joined
    #: it), in the order they are looked at. Empty for local state (its old location is the
    #: parent directory) and for an explicit key, which an environment never changes.
    old_backends: Tuple[Dict[str, Any], ...] = ()
    #: The one of ``old_backends`` that every contract without a packaging block shares, or
    #: ``None``: it is copied only when a plan of this module against it destroys nothing.
    shared_backend: Optional[Dict[str, Any]] = None
    #: ``(environment, backend block)`` of the other environments the workspace declares,
    #: where a copy of the old state may already be (remote default keys only; local
    #: siblings are the directories beside this one).
    siblings: Tuple[Tuple[str, Dict[str, Any]], ...] = ()
    #: ``--state-owner-env``: the environment the old state belongs to, ``default`` for runs
    #: without one, or ``None`` (no answer).
    owner_env: Optional[str] = None
    #: True when the other environments of a remote default key could not be listed, so a
    #: copy among them cannot be looked for (the owner question says so).
    siblings_unlisted: bool = False
    #: The project folder whose ``.fluid/iac`` holds ``workdir`` (``_iac_root``): the workdir
    #: is reached below it without following a link out of it (:func:`make_workdir`).
    project: Path = Path(".")
    #: The location, when another contract's id can lead to it (``iac.state_owner``), or
    #: ``None``: whose the state is is then never asked.
    place: Optional[StatePlace] = None

    @property
    def location(self) -> str:
        """The state's location, as the apply prints it."""
        if self.backend:
            return "remote: " + backend_location(self.backend)
        return f"local: {self.workdir / LOCAL_STATE_FILE}"


#: Where the local backend keeps state inside the workdir (``tofu`` default).
LOCAL_STATE_FILE = "terraform.tfstate"


def _iac_root(args) -> Path:
    """The folder whose ``.fluid/iac`` holds the apply's local state.

    ``--workspace-dir`` when it names a folder. Otherwise the project folder, which is what
    ``fluid apply`` runs in: the working directory for a contract at or below it, the contract's
    own folder for one anywhere else (``util.project_location``, as ``fluid ship`` and ``fluid
    apply`` choose it). ``fluid diff`` and ``fluid verify`` run where they are started, so they
    ask the same question of the contract path they were given, and read the state ``fluid apply``
    wrote wherever it was started.
    """
    given = getattr(args, "workspace_dir", None)
    if given is not None and str(given) not in ("", "."):
        return Path(given)
    planned = getattr(args, "planned_project_dir", None)
    if isinstance(planned, str) and planned:
        return Path(planned)
    contract = getattr(args, "contract", None)
    if isinstance(contract, str) and contract.lower().endswith((".yaml", ".yml")):
        from fluid_build.util.project_location import project_directory

        directory = project_directory(contract)
        if os.path.realpath(directory) != os.path.realpath(os.getcwd()):
            return Path(directory)
    return Path(".")


def _holds_state(folder: Path) -> bool:
    """Does ``folder`` (a contract's folder under ``.fluid/iac/<provider>``) hold local state?

    ``terraform.tfstate``, a ``TF_WORKSPACE`` copy under ``terraform.tfstate.d``, or either of
    those in an environment's folder below it. Nothing deeper is read: a ``.terraform`` folder
    holds provider files, not state.
    """

    def _here(directory: Path) -> bool:
        if (directory / LOCAL_STATE_FILE).is_file():
            return True
        workspaces = directory / (LOCAL_STATE_FILE + ".d")
        try:
            return workspaces.is_dir() and any(
                (child / LOCAL_STATE_FILE).is_file() for child in workspaces.iterdir()
            )
        except OSError:
            return False

    if _here(folder):
        return True
    try:
        return any(
            child.is_dir() and child.name != ".terraform" and _here(child)
            for child in folder.iterdir()
        )
    except OSError:
        return False


def _refuse_state_left_behind(args, root: Path, parts: Tuple[str, ...]) -> None:
    """Refuse a run that would not find the local state an earlier run left where it was started.

    Before the project folder was the contract's own for a contract outside the working
    directory, the state of ``fluid apply /abs/contract.fluid.yaml`` sat under the folder the
    command was typed in. A run now looks in the contract's folder, finds nothing, and would plan
    to create every resource again; it stops and names the move instead. The whole folder of the
    contract is looked at, whatever the environment of this run, so state kept without one is
    found for ``--env`` too.
    """
    given = getattr(args, "workspace_dir", None)
    if given is not None and str(given) not in ("", "."):
        return  # the operator named the folder: that is where the state is
    started = Path(getattr(args, "_invocation_dir", None) or os.getcwd())
    if os.path.realpath(started) == os.path.realpath(root):
        return
    unit = Path(".fluid") / "iac" / Path(*parts[:2])
    old, new = started / unit, root / unit
    if not _holds_state(old) or _holds_state(new):
        return
    old_dir = os.path.realpath(old)
    new_dir = os.path.join(os.path.realpath(root), *unit.parts)
    command = (
        f"mkdir -p {shlex.quote(new_dir)} && mv {shlex.quote(old_dir)}/* {shlex.quote(new_dir)}/"
    )
    raise CLIError(
        1,
        "apply_state_in_start_folder",
        {
            "message": (
                f"This contract's local state is under {os.path.realpath(started)}, where the "
                f"command was started, and {os.path.realpath(root)} holds none: a plan from "
                "here would create every resource again. Move it: " + command
            ),
            "from": old_dir,
            "to": new_dir,
            "command": command,
        },
    )


def resolve_state_target(args, contract: Mapping[str, Any], provider: str) -> StateTarget:
    """The workdir and backend ``fluid apply`` uses for ``contract``.

    One resolution for every command that reads the apply's state (``fluid
    diff`` and ``fluid verify --state-drift`` too), so a reader can never look
    at a different state from the one the apply wrote. Raises the apply's own
    ``apply_state_backend_invalid`` for a spec it cannot use.
    """
    # ``contract`` selects the default state key: packaging-bearing contracts
    # get a per-contract key so two products sharing one state bucket cannot
    # clobber each other; legacy contracts keep the shared key (RFC file 7), except
    # for a run with an environment, which takes the contract's own.
    #
    # ``--state-backend`` defaults from ``FLUID_STATE_BACKEND`` (flag wins;
    # an empty flag forces local state), so a CI job can keep state in a
    # bucket instead of the workspace it wipes after every run. That job
    # applies every product with the one value, so a bucket-only value keys
    # state per contract for all of them, packaging block or not.
    #
    # The provider is part of every per-contract default key, so one contract
    # applied to aws and to gcp (``--env`` overlays) keeps two states: with
    # one, each cloud's plan read the other's resources as orphans to destroy.
    #
    # The environment (``--env``, else the bundle's) is part of the default key and of the
    # workdir too: one contract applied with ``--env dev`` and ``--env prod`` keeps two
    # states, where it kept one that the second apply planned against.
    backend_spec, backend_origin = resolve_state_backend_spec(getattr(args, "state_backend", None))
    per_contract = backend_origin == STATE_BACKEND_ENV
    env = _state_env(args)
    owner = _owner_answer(args, env)
    try:
        backend = parse_backend(
            backend_spec,
            contract,
            per_contract_default=per_contract,
            provider=provider,
            env=env,
        )
        legacy = legacy_default_backend(
            backend_spec, contract, per_contract_default=per_contract, provider=provider
        )
        legacy, old_backends, siblings, unlisted = _env_state_places(
            args, contract, backend_spec, per_contract, provider, env, legacy
        )
    except ValueError as exc:
        raise CLIError(
            1,
            "apply_state_backend_invalid",
            {"source": backend_origin, "error": str(exc)},
        )
    # Per-contract workdir + state: each contract owns an isolated ``tofu``
    # state, so applying contract B never plans to destroy contract A's
    # resources (they share the provider but not the state). An environment owns its
    # own directory inside the contract's, for the same reason.
    root = _iac_root(args)
    parts = (provider, safe_ident(contract.get("id") or "contract"), *((env,) if env else ()))
    workdir = root / ".fluid" / "iac" / Path(*parts)
    if backend is None:
        _refuse_state_left_behind(args, root, parts)
    encryption, migrate = _state_encryption(args)
    target = StateTarget(
        workdir=workdir,
        backend=backend,
        origin=backend_origin,
        legacy_backend=legacy,
        encryption=encryption,
        migrate_encryption=migrate,
        env=env,
        old_backends=old_backends,
        shared_backend=next((block for block in old_backends if is_shared_default(block)), None),
        siblings=siblings,
        owner_env=owner,
        siblings_unlisted=unlisted,
        project=root,
        place=place_of(
            contract,
            spec=backend_spec,
            backend=backend,
            folder=root / ".fluid" / "iac" / Path(*parts[:2]),
        ),
    )
    _state_owner.check_folder(target)
    return target


#: What to do about a workdir a link leads outside the project, shown with the refusal.
_WORKDIR_LINK_FIXES = [
    "Move the folder the link leads to into the project and remove the link: the OpenTofu "
    + "workdir is kept in the project's .fluid/iac",
    "Or keep the workdir in another folder with --workspace-dir (fluid apply, diff and verify): "
    + "its .fluid/iac then holds it",
]


#: The same for a link at the name of a file OpenTofu keeps in the workdir.
_STATE_LINK_FIXES = [
    "A state file: put the file itself in the link's place, or keep the whole workdir in another "
    + "folder with --workspace-dir (fluid apply, diff and verify) and move the file into it",
    "The data directory of TF_DATA_DIR: set the variable to the absolute path of the folder the "
    + "link leads to",
]


def make_workdir(target: StateTarget) -> None:
    """Make ``target``'s workdir, reaching it from its project as forge reaches its own folders.

    Each folder below ``target.project`` is opened without following a link (``util/own_files``):
    a link that leads to another folder inside the project is followed, and one that leads
    outside it is refused as ``output_path_leads_outside`` before anything is made or written
    where it leads. A checkout can hold such a link at ``.fluid``. The names OpenTofu opens
    itself in the workdir get the same look (:mod:`fluid_build.iac.workdir_names`).
    """
    from fluid_build.iac.workdir_names import clear_links
    from fluid_build.util.own_files import OwnFileRefused, make_folder

    from .security import output_path_leads_outside

    # The project is taken as named (a --workspace-dir not made yet is made), and walked from
    # where it is: ``tofu`` and the module's writes reach the workdir through it the same way.
    os.makedirs(target.project, exist_ok=True)
    project = os.path.realpath(target.project)
    below = os.path.relpath(os.path.abspath(target.workdir), os.path.abspath(target.project))
    try:
        make_folder(os.path.join(project, below, MODULE_FILE_NAME), root=project)
    except OwnFileRefused as refused:
        raise output_path_leads_outside(
            refused, target.workdir, suggestions=_WORKDIR_LINK_FIXES
        ) from None
    try:
        clear_links(os.path.join(project, below), project=project, env=os.environ)
    except OwnFileRefused as refused:
        raise output_path_leads_outside(
            refused, refused.path, suggestions=_STATE_LINK_FIXES
        ) from None
    _state_owner.take_empty_folder(target)


def _owner_answer(args, env: Optional[str]) -> Optional[str]:
    """``--state-owner-env``: the environment the state kept without one belongs to,
    ``default`` for the runs that name no environment, or ``None`` (no answer).

    A name is held to the same grammar as ``--env``; ``default`` is the one reserved word
    that only an answer may use. An answer needs an environment to be about.
    """
    raw = getattr(args, "state_owner_env", None)
    if raw is None:
        return None
    value = str(raw)
    if value.lower() == "default":
        answer = "default"
    else:
        try:
            answer = state_env(value)
        except ValueError as exc:
            raise _invalid_env("--state-owner-env", exc)
    if env is None:
        err = CLIError(
            1,
            "apply_state_owner_without_env",
            {
                "error": f"--state-owner-env {answer} answers a question about an environment's "
                "state, and this run has no environment."
            },
        )
        err.suggestions = ["Add --env, or drop --state-owner-env."]
        raise err
    if answer != env and answer.lower() == env.lower():
        # A typo here would read as "another environment's" and start this one empty.
        err = CLIError(
            1,
            "apply_state_env_invalid",
            {
                "error": f"--state-owner-env {answer} differs from --env {env} only in case. "
                "Nothing was initialised."
            },
        )
        err.suggestions = [f"Pass the name exactly as --env does: --state-owner-env {env}."]
        raise err
    return answer


def _env_state_places(
    args,
    contract: Mapping[str, Any],
    spec: Optional[str],
    per_contract: bool,
    provider: str,
    env: Optional[str],
    legacy: Optional[Dict[str, Any]],
) -> Tuple[
    Optional[Dict[str, Any]],
    Tuple[Dict[str, Any], ...],
    Tuple[Tuple[str, Dict[str, Any]], ...],
    bool,
]:
    """``(legacy, old_backends, siblings, siblings unlisted)`` of the run.

    Without an environment the pre-provider key is the provider move's source, as it always
    was. With one, where an older release kept state without the environment (the key
    without it, then the pre-provider key) is nobody's by default: whose state it is is not
    recorded in it, so a move belongs to the operator's answer (``iac.state_migration``),
    never to a copy that assumes one. ``siblings`` is where a copy may already be.
    """
    if env is None:
        return legacy, (), (), False
    envless = envless_default_backend(
        spec, contract, per_contract_default=per_contract, provider=provider, env=env
    )
    siblings, unlisted = _sibling_backends(
        args, contract, spec, per_contract, provider, env, bool(envless)
    )
    return None, tuple(block for block in (envless, legacy) if block), siblings, unlisted


def _invalid_env(where: str, exc: ValueError) -> CLIError:
    err = CLIError(
        1, "apply_state_env_invalid", {"error": f"{where}: {exc}. Nothing was initialised."}
    )
    err.suggestions = ["Rename the environment, in its overlay file and in --env."]
    return err


def _sibling_backends(
    args,
    contract: Mapping[str, Any],
    spec: Optional[str],
    per_contract: bool,
    provider: str,
    env: Optional[str],
    default_key: bool,
) -> Tuple[Tuple[Tuple[str, Dict[str, Any]], ...], bool]:
    """``(the other environments' default locations, not listed)``, for the remote sibling
    check.

    Only a default key changes with the environment (``default_key``), and only the
    environments the workspace declares can be named: the contract's ``environments`` and,
    for the contract file behind what was given (itself, or the one a bundle or a
    ``plan.json`` records), its own ``environments``, which a contract composed for one no
    longer has, the overlay files beside it and the workspace's declarations (``loader``). Best
    effort, never a gate: when neither the contract names environments nor its file can be found
    or read, they are "not listed", which the owner question says.
    """
    if env is None or not default_key:
        return (), False
    environments = contract.get("environments")
    names: set = set(map(str, environments)) if isinstance(environments, dict) else set()
    listed = bool(names)
    with suppress(Exception):
        from fluid_build.loader import available_environments, declared_environments

        for given in (getattr(args, "contract", None), getattr(args, "bundle", None)):
            source = source_contract_file(given)
            if source is not None:
                names.update(available_environments(source))
                for _origin, declared in declared_environments(source, contract):
                    names.update(declared)
                listed = True
    found = []
    for name in sorted(names - {env}):
        try:
            state_env(name)
        except ValueError:
            continue
        block = parse_backend(
            spec, contract, per_contract_default=per_contract, provider=provider, env=name
        )
        if block:
            found.append((name, block))
    return tuple(found), not listed


def _state_encryption(args) -> Tuple[Optional[StateEncryption], bool]:
    """``FLUID_STATE_ENCRYPTION``'s key and whether this run migrates plaintext state."""
    try:
        encryption = configured_state_encryption()
    except StateEncryptionError as exc:
        raise _encryption_error(exc)
    migrate = bool(getattr(args, "migrate_state_encryption", False))
    if migrate and encryption is None:
        raise _encryption_error(
            StateEncryptionError(
                "opentofu_state_encryption_invalid",
                "migrate-without-key",
                "--migrate-state-encryption encrypts the state with the key "
                "FLUID_STATE_ENCRYPTION names, and it is not set.",
                ("Set FLUID_STATE_ENCRYPTION, then re-run",),
            )
        )
    return encryption, migrate


def recorded_legacy_backend(target: StateTarget, env: Optional[Mapping[str, str]] = None) -> bool:
    """True when the workdir's data directory (``iac/data_dir.py``) recorded a backend this run is
    moving from:
    the pre-provider key, or, for an environment, a key kept without it, which a dry run
    that read it leaves recorded.

    A plain ``tofu init`` stops there with "Backend configuration changed";
    the caller inits with ``-reconfigure`` instead, and :func:`reconcile_state_key`
    moves the state, so nothing is left behind.
    """
    return any(
        records_backend(target.workdir, block, env)
        for block in (target.legacy_backend, *target.old_backends)
        if block
    )


def reconcile_state_key(
    target: StateTarget,
    provider: str,
    env: Mapping[str, str],
    logger: logging.Logger,
    *,
    migrate: bool,
    ask: str = "apply",
) -> Optional[StateReconciliation]:
    """Bring state a previous release kept without the provider in its key along.

    A target with an environment is a different question, whose state is not recorded in
    it: :func:`_reconcile_env_state` asks the operator. ``ask`` names the command whose fix
    a refusal prints (``apply``, ``plan``, or ``read`` for the read-only passes).

    Runs after the workdir's ``tofu init`` on ``target.backend``.
    ``migrate=True`` (``fluid apply``) copies it with ``tofu init
    -migrate-state``; ``migrate=False`` (the read-only drift pass) only
    reports it, and :func:`read_target` then points the read at the old key.
    ``None`` when there is no old key to look at.
    """
    if target.env is not None:
        return _reconcile_env_state(target, provider, env, logger, migrate=migrate, ask=ask)
    if target.backend is None or target.legacy_backend is None:
        return None
    try:
        outcome = _reconcile_state(
            workdir=target.workdir,
            current=target.backend,
            legacy=target.legacy_backend,
            provider=provider,
            env=env,
            migrate=migrate,
            logger=logger,
            check_owner=_state_owner.owner_check(target),
        )
    except StateMigrationError as exc:
        raise _encryption_failure(str(exc)) or CLIError(
            1,
            exc.code,
            {
                "error": str(exc),
                "state": backend_location(target.backend),
                "legacy_state": backend_location(target.legacy_backend),
            },
        )
    line = outcome.summary()
    if line:
        cprint(f"  state move:  {line}")
        info(
            logger,
            "opentofu_state_key_reconciled",
            outcome=outcome.outcome,
            state=backend_location(target.backend),
            legacy_state=backend_location(target.legacy_backend),
            resources=outcome.resources,
        )
    return outcome


def _env_old_locations(
    target: StateTarget,
) -> Tuple[Tuple[Dict[str, Any], ...], Tuple[Tuple[str, Dict[str, Any]], ...], Tuple[str, ...]]:
    """``(old locations, sibling locations, siblings that could not be looked at)`` of an
    environment's target.

    Remote: what :func:`resolve_state_target` worked out. Local: the contract's own
    ``terraform.tfstate`` beside this environment's directory, and the state of every other
    environment directory there, as ``local`` backend blocks so the one move copies them.
    Fails closed: a path that cannot be looked at stays an old location (the probe then says
    why it cannot be read) or is named as a sibling that could not be checked, never taken
    for "no state". A sibling's state reached through a link is not read, so a planted link
    cannot make this environment start empty.
    """
    if target.backend is not None:
        unlisted = ("the other environments",) if target.siblings_unlisted else ()
        return target.old_backends, target.siblings, unlisted
    parent = target.workdir.parent
    old_file = parent / LOCAL_STATE_FILE
    if _no_state_file(old_file):
        return (), (), ()
    sources = ({"local": {"path": str(old_file.absolute())}},)
    try:
        children = sorted(parent.iterdir())
    except OSError:
        return sources, (), ("the other environments",)
    siblings: List[Tuple[str, Dict[str, Any]]] = []
    unchecked: List[str] = []
    for child in children:
        if child.name == target.env or not _is_env_name_for_state(child.name):
            continue
        state = child / LOCAL_STATE_FILE
        try:
            linked = child.is_symlink() or state.is_symlink()
        except OSError:
            unchecked.append(child.name)
            continue
        if linked or _no_state_file(state):
            continue
        siblings.append((child.name, {"local": {"path": str(state.absolute())}}))
    return sources, tuple(siblings), tuple(unchecked)


def _no_state_file(path: Path) -> bool:
    """True only when ``path`` surely holds no state file: missing, or not a regular file.
    A path that cannot be looked at is not "no state"."""
    try:
        return not stat.S_ISREG(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False


def _is_env_name_for_state(name: str) -> bool:
    try:
        state_env(name)
    except ValueError:
        return False
    return True


def _parked_workspace_state(target: StateTarget, env: Mapping[str, str]) -> Optional[Path]:
    """Local state a ``TF_WORKSPACE`` other than ``default`` kept without an environment, when
    this environment's own workspace holds none. ``None`` otherwise (and for remote state,
    whose probe and copy take the same workspace)."""
    workspace = (env.get("TF_WORKSPACE") or "").strip()
    if target.backend is not None or workspace in ("", "default"):
        return None
    parked = target.workdir.parent / "terraform.tfstate.d" / workspace / LOCAL_STATE_FILE
    own = target.workdir / "terraform.tfstate.d" / workspace / LOCAL_STATE_FILE
    return None if _no_state_file(parked) or not _no_state_file(own) else parked


def _leave_or_refuse_workspace_state(target: StateTarget, parked: Path) -> StateReconciliation:
    """forge moves no workspace state: an answer that leaves it starts this environment empty,
    and anything else stops before a plan would create everything again."""
    current = {"local": {"path": str(target.workdir / LOCAL_STATE_FILE)}}
    legacy = {"local": {"path": str(parked)}}
    if target.owner_env not in (None, target.env):
        left = StateReconciliation(
            LEFT, legacy, current, env=str(target.env), owner=str(target.owner_env)
        )
        cprint(f"  state move:  {left.summary()}")
        return left
    err = CLIError(
        1,
        "state_env_workspace_unmoved",
        {
            "error": f"{parked} holds state a TF_WORKSPACE kept without an environment, and "
            f"--env {target.env} holds none for it. forge does not move workspace state, so "
            "nothing was planned: a plan would create every resource again."
        },
    )
    err.suggestions = [
        f"If it is {target.env}'s, move it yourself under {target.workdir}, then run this again.",
        f"If it is not, run with --state-owner-env default until {target.env} has resources "
        + "(it is left untouched; forge records no answer for a TF_WORKSPACE).",
    ]
    raise err


def _say_owner_not_needed(owner: Optional[str]) -> None:
    """The answer was given and nothing needed it: say so, so it is taken out of the command."""
    if owner is not None:
        cprint(
            "  state move:  --state-owner-env was not needed: no state kept without an "
            "environment needed an answer here. You can remove it from this command."
        )


def _reconcile_env_state(
    target: StateTarget,
    provider: str,
    env: Mapping[str, str],
    logger: logging.Logger,
    *,
    migrate: bool,
    ask: str,
) -> Optional[StateReconciliation]:
    """An environment's location and the state kept before it had one (``iac.state_migration``).

    ``None`` when no old location can hold state (an explicit key, no environment-less file
    locally): nothing to ask. Otherwise the outcome, printed as the provider's move is; a
    refusal is a typed error carrying the fix.
    """
    parked = _parked_workspace_state(target, env)
    if parked is not None:
        return _leave_or_refuse_workspace_state(target, parked)
    sources, siblings, unchecked = _env_old_locations(target)
    if not sources:
        _say_owner_not_needed(target.owner_env)
        return None
    current = (
        target.backend
        if target.backend is not None
        else {"local": {"path": str((target.workdir / LOCAL_STATE_FILE).absolute())}}
    )
    try:
        outcome = reconcile_env_state(
            workdir=target.workdir,
            current=current,
            sources=sources,
            siblings=siblings,
            provider=provider,
            env_name=str(target.env),
            owner=target.owner_env,
            env=env,
            migrate=migrate,
            unchecked=unchecked,
            encryption=_encryption_args(target) or None,
            shared=target.shared_backend,
            logger=logger,
            check_owner=_state_owner.owner_check(target),
        )
    except StateMigrationError as exc:
        raise _env_state_error(exc, target, ask)
    if outcome.outcome == MIGRATED:
        _state_owner.carry_record(target, outcome.legacy, logger)
    line = outcome.summary()
    if line:
        cprint(f"  state move:  {line}")
        info(
            logger,
            "opentofu_state_key_reconciled",
            outcome=outcome.outcome,
            state=backend_location(outcome.current),
            legacy_state=backend_location(outcome.legacy),
            resources=outcome.resources,
            environment=target.env,
        )
    if outcome.outcome in (CURRENT, NOTHING, OTHER_PROVIDER):
        _say_owner_not_needed(target.owner_env)
    return outcome


def _env_state_error(exc: StateMigrationError, target: StateTarget, ask: str) -> CLIError:
    """The typed error of an environment's state move, with the command that answers it."""
    encrypted = _encryption_failure(str(exc))
    if encrypted is not None:
        # Another contract's state at the shared key must not block this environment.
        if target.shared_backend and target.owner_env is None:
            encrypted.suggestions = [*encrypted.suggestions, _leave_shared_fix(target)]
        return encrypted
    keys = ("old", "alike", "undeclared", "replaced")
    seen = {key: exc.data[key] for key in keys if exc.data.get(key)}
    err = CLIError(
        1, exc.code, {"error": str(exc), "state": target.location, "env": target.env, **seen}
    )
    fixes = _env_state_fixes(exc, target)
    if fixes:
        err.suggestions = fixes
    if ask == "read" and exc.code == "state_env_owner_unknown":
        err.suggestions.append("Then run this command again.")
    return err


def _owner_command(target: StateTarget) -> str:
    """The command that answers whose the old state is, short of the answer itself.
    ``plan --tofu`` copies or records the answer and deploys nothing; without the flag the
    run had, it would meet local state instead. A run that carries
    ``--migrate-state-encryption`` answers on ``fluid apply``, the one command that takes it:
    a plan could not read the plaintext state a copy starts from."""
    flag = " --state-backend <the same>" if target.origin == "--state-backend" else ""
    if target.migrate_encryption:
        return (
            f"fluid apply <contract> --env {target.env}{flag} --migrate-state-encryption "
            "--state-owner-env"
        )
    return f"fluid plan <contract> --tofu --env {target.env}{flag} --state-owner-env"


def _answer_once(target: StateTarget) -> str:
    """How an owner question is answered, and what the run that answers it goes on to do."""
    lead = (
        "Answer once, from a terminal, and never put --state-owner-env in a pipeline: there "
        "it answers for whichever environment runs first after the upgrade. "
    )
    if target.migrate_encryption:
        return lead + (
            "This run carries --migrate-state-encryption, which `fluid plan` does not take, so "
            "the answer goes on `fluid apply`, and that run goes on to apply."
        )
    return lead + "This command deploys nothing."


def _leave_shared_fix(target: StateTarget) -> str:
    """The way past a shared state that cannot be read or attributed: leave it."""
    return (
        f"If {backend_location(target.shared_backend or {})}, which every contract without a "
        f"packaging block shares, is not this contract's, run: {_owner_command(target)} "
        f"default (leaves it untouched and starts {target.env} empty)."
    )


def _env_state_fixes(exc: StateMigrationError, target: StateTarget) -> List[str]:
    """What the operator does about each refusal of an environment's state move."""
    env = target.env
    command = _owner_command(target)
    leaves = f"(leaves it untouched and starts {env} empty)"
    if exc.code == "state_env_owner_unknown":
        answers = _owner_question_fixes(exc.data, str(env), target.location, command, leaves)
        return [_answer_once(target), *answers]
    if exc.code == "state_env_shared_undeclared":
        return _shared_ways_out(target, command, leaves)
    if exc.code == "state_env_shared_unchecked":
        # Read-only, as the check is: `fluid plan` would lock and may write that state.
        look = (
            f"To see what tofu says, copy {target.workdir / 'main.tf.json'} into an empty "
            f"directory, point its backend at {exc.data.get('old')}, and run `tofu init` and "
            "`tofu plan -refresh=false -lock=false` there."
        )
        return [look, *_shared_ways_out(target, command, leaves)]
    if exc.code in ("state_migration_ambiguous", "state_migration_probe_failed"):
        return [_leave_shared_fix(target)] if target.shared_backend else []
    if exc.code == "state_env_answer_unrecorded":
        return [
            f"Check that no other run is applying {env}, and that this run may write its state, "
            + "then run it again."
        ]
    if exc.code == "state_env_owner_taken":
        holder = (list(exc.data.get("holders") or []) or ["that environment"])[0]
        return [
            f"Answer with the environment that holds it: --state-owner-env {holder} (leaves the "
            + f"old state untouched and starts {env} empty).",
        ]
    return []


def _shared_ways_out(target: StateTarget, command: str, leaves: str) -> List[str]:
    """What to do when the shared state is not safe to copy as it is."""
    env = target.env
    return [
        f"If none of it is {env}'s, run: {command} default {leaves}.",
        f"If it is {env}'s but the contract changed since it was last applied, check out the "
        + f"version applied last, run: {command} {env} (copies it), then apply the new version.",
        f"If it belongs to another environment, run: {command} <another environment> {leaves}.",
        f"If only part of it is {env}'s, move that part to "
        + f"{backend_location(target.backend or {})} yourself (`tofu state pull`, `tofu state "
        + "mv -state-out`, `tofu state push`), then run this again.",
    ]


def _owner_question_fixes(
    data: Mapping[str, Any], env: str, location: str, command: str, leaves: str
) -> List[str]:
    """The answers to "whose state is it", with what the question knows about it."""
    fixes = [
        f"If it is {env}'s, run: {command} {env} (copies it to {location}; the old "
        + "one stays where it is).",
        f"If it belongs to another environment, run: {command} <that environment> {leaves}.",
        f"If it belongs to runs without --env, run: {command} default {leaves}.",
        "If this state was already copied to another environment, answer with that "
        + "environment's name.",
    ]
    for name in data.get("alike") or ():
        fixes += [
            f"If it was copied to {name}, run: {command} {name} ({env} starts empty).",
            f"If {name} is a separate workspace or account with objects of the same names, "
            + f"run: {command} {env} (copies it).",
        ]
    if data.get("shared"):
        fixes.insert(
            0,
            f"If this contract never wrote there, the usual answer is default: {command} default "
            + f"{leaves}. A copy is refused unless a plan of this contract against it destroys "
            + "nothing.",
        )
    return fixes


def _key_names_provider(backend: Mapping[str, Any], provider: str) -> bool:
    """True when the backend's key (or GCS prefix) has ``provider`` as a path segment."""
    if "s3" in backend:
        path = str((backend.get("s3") or {}).get("key") or "")
    elif "gcs" in backend:
        path = str((backend.get("gcs") or {}).get("prefix") or "")
    else:
        return False
    return provider in path.split("/")


def guard_state_shared_with_another_cloud(
    target: StateTarget, provider: str, env: Mapping[str, str]
) -> None:
    """Refuse a remote state whose key names no provider and holds another cloud's resources.

    The per-provider default keys (``fluid/<id>/<provider>/...``) cannot be
    shared by two clouds, and local state lives in a per-provider workdir, so
    only a remote key that does not name the provider is read (one ``tofu
    state pull``). Whose resources they are is the migration's own rule
    (``state_migration.other_clouds``). Without this, the gcp plan on a key
    the aws apply wrote reads the aws resources as orphans, and
    ``--allow-data-loss`` destroys them.
    """
    if target.backend is None or _key_names_provider(target.backend, provider):
        return
    location = backend_location(target.backend)
    try:
        doc = read_state(target.workdir, env)
    except StateMigrationError as exc:
        raise _encryption_failure(str(exc)) or CLIError(
            1, exc.code, {"error": str(exc), "state": location}
        )
    others = sorted(other_clouds(doc.resources, provider))
    if not others:
        return
    raise CLIError(
        1,
        "state_shared_with_another_provider",
        {
            "error": (
                f"{location} holds resources of the {', '.join(others)} provider, and this is "
                f"the {provider} apply: its plan would read them as orphans to destroy. Give "
                "each provider its own state, with a key that names the provider in "
                "--state-backend (for example fluid/<id>/<provider>/terraform.tfstate) or a "
                f"bucket-only {STATE_BACKEND_ENV}, which keys state by contract and provider"
            ),
            "state": location,
            "providers": others,
        },
    )


def read_target(
    target: StateTarget,
    provider: str,
    env: Mapping[str, str],
    logger: logging.Logger,
    *,
    ask: str = "apply",
) -> StateTarget:
    """The target a read-only caller reads: the old key while its move is pending.

    Call after the workdir's init on ``target.backend``. When this returns a
    different target, the caller re-emits the module on its backend (or, for local state,
    in its workdir) and re-inits. An environment's pending move is one the operator
    answered (``--state-owner-env``) on a dry run: without the answer the read refuses.
    """
    outcome = reconcile_state_key(target, provider, env, logger, migrate=False, ask=ask)
    if outcome is None or outcome.outcome != PENDING:
        return target
    if "local" in outcome.legacy:
        return replace(target, workdir=Path(outcome.legacy["local"]["path"]).parent)
    return replace(target, backend=dict(outcome.legacy))


def emit_module(
    plugin: Any,
    contract: Mapping[str, Any],
    target: Optional[StateTarget],
    logger: logging.Logger,
    *,
    offline: bool = False,
    check_placement: bool = True,
) -> Tuple[str, List[Any]]:
    """``(main.tf.json text, native actions)`` the apply emits for ``contract``.

    ``offline`` is ``fluid plan``'s check of what the apply would refuse: no ``target`` (no
    state backend or encryption), and nothing that reaches a cloud (``native_actions``'s
    ``offline``, and a plugin's ``emit_refusals`` where it has one, since its ``emit`` may
    read the workspace). The same refusals raise the same errors; where the plugin has
    ``emit_refusals`` the text is ``""``, as no module is built.

    ``check_placement=False`` leaves the contract's sovereignty policy out: for a run that
    builds the same module a second time, for one that only reads what is already deployed
    (``cli/_diff_state.py``), and for ``fluid plan``, which asks the policy itself.
    """
    try:
        refuse_unfilled_names(contract)
    except UnsupportedBindingError as exc:
        raise _binding_error(exc)
    cloud = getattr(plugin, "name", None)
    findings = check_module_placement(contract, cloud) if check_placement else []
    # Only plan's check asks for offline.
    actions = (
        native_actions(contract, logger, offline=True, target=cloud)
        if offline
        else native_actions(contract, logger, target=cloud)
    )
    for finding in findings:
        logger.warning(finding)
    refusals = getattr(plugin, "emit_refusals", None) if offline else None
    try:
        if callable(refusals):
            for refusal in refusals(contract):
                raise refusal
            return "", actions
        module = build_module(
            plugin,
            contract,
            actions=actions,
            backend=target.backend if target is not None else None,
            **(_encryption_args(target) if target is not None else {}),
        )
    except UnsupportedBindingError as exc:
        # The emitter refused to substitute a different resource kind for the
        # declared binding. Surface it as a typed CLI error rather than a
        # traceback — and, critically, before anything reaches the warehouse.
        raise _binding_error(exc)
    if check_placement and cloud == "aws":
        for finding in refuse_blocked_module_region(contract, cloud, _holds_resources(module)):
            logger.warning(finding)
    return module, actions


def _binding_error(exc: UnsupportedBindingError, event: str = "unsupported_binding") -> CLIError:
    """A typed refusal as the run's error, under ``event``, or the refusal's own when its class
    names one (a Genie space's ``opentofu_output_port_failed``)."""
    return CLIError(
        1,
        getattr(exc, "event", None) or event,
        {"kind": exc.kind, "error": str(exc), "remediation": list(exc.remediation)},
    )


def credential_overlay(plugin: Any, env: Mapping[str, str]) -> Dict[str, str]:
    """``plugin.credential_env(env)``; a refusal (no host, two credentials, a
    profile for another workspace) is a typed CLI error before ``tofu`` starts."""
    try:
        return plugin.credential_env(env)
    except UnsupportedBindingError as exc:
        raise _binding_error(exc)


def _tofu_env(plugin: Any, target: StateTarget) -> Dict[str, str]:
    """``tofu``'s environment for one run of ``plugin`` on ``target``'s state.

    The allowlist (``iac/credentials.py``) for the plugin, the state backend's
    cloud and the encryption key's; then the plugin's ``credential_env`` overlay,
    derived from the full environment as before; then what the encryption key
    needs (``iac/encryption.py``), fetched now for this run. Every ``tofu`` call
    of the run, ``init`` to ``apply``, takes this one mapping: an encrypted saved
    plan is read back with the same key.
    """
    full = dict(os.environ)
    encryption = getattr(target, "encryption", None)
    clouds = backend_clouds(target.backend) + (encryption.clouds if encryption else ())
    env = build_tofu_env(plugin, clouds=clouds, base=full)
    env.update(credential_overlay(plugin, full))
    if encryption is not None:
        try:
            require_supported_tofu(runner.tofu_version())
            env.update(encryption_env(encryption))
        except StateEncryptionError as exc:
            raise _encryption_error(exc)
        if getattr(target, "migrate_encryption", False):
            warn(
                logging.getLogger(__name__),
                "opentofu_state_encryption_migration",
                message="--migrate-state-encryption: this run reads unencrypted state and "
                "writes it back encrypted; the state is not enforced until it ends",
                key=encryption.describe(),
            )
    return env


def _encryption_args(target: StateTarget) -> Dict[str, Any]:
    """``build_module``'s encryption block and variables for ``target``, or nothing."""
    encryption = getattr(target, "encryption", None)
    if encryption is None:
        return {}
    migrate = bool(getattr(target, "migrate_encryption", False))
    return {
        "encryption": encryption_block(encryption, migrate=migrate),
        "variables": encryption_variables(encryption),
    }


def _encryption_failure(output: str) -> Optional[CLIError]:
    """The fix-it for a ``tofu`` run that failed on state encryption, else ``None``."""
    refusal = explain_state_failure(output)
    return _encryption_error(refusal) if refusal is not None else None


def _encryption_error(exc: StateEncryptionError) -> CLIError:
    """A state-encryption refusal as the run's error: what happened, then the fix as
    the CLI's suggestions (a bullet list, as a plugin's plan fix-it prints)."""
    err = CLIError(1, exc.event, {"error": str(exc)})
    err.suggestions = list(exc.remediation)
    return err


@contextmanager
def _apply_lineage(contract: Mapping[str, Any], *, provider: str, planned: Mapping[str, Any]):
    """Emit START then COMPLETE / FAIL around one ``tofu apply``.

    Yields a ``record(applied)`` callback so the terminal event carries the
    real applied change counts rather than the planned ones. Any exception
    escaping the block (including the ``opentofu_apply_failed`` CLIError)
    produces a FAIL event and is re-raised untouched.
    """
    from fluid_build.api.lineage import RunEventType
    from fluid_build.build_runners._acquisition_common import generate_run_id, utc_now_iso
    from fluid_build.build_runners._lineage import emit_apply_event, resolve_lineage_emitter

    emitter = resolve_lineage_emitter()
    run_id = generate_run_id()
    started_at = utc_now_iso()
    applied: Dict[str, Any] = {}

    def record(counts: Mapping[str, Any]) -> None:
        applied.update(counts)

    emit_apply_event(
        emitter,
        contract,
        event_type=RunEventType.START,
        event_time=started_at,
        run_id=run_id,
        run_started_at=started_at,
        provider=provider,
        facets={"planned_changes": dict(planned)},
    )
    try:
        yield record
    except BaseException:
        emit_apply_event(
            emitter,
            contract,
            event_type=RunEventType.FAIL,
            event_time=utc_now_iso(),
            run_id=run_id,
            run_started_at=started_at,
            provider=provider,
            facets={"planned_changes": dict(planned)},
        )
        raise
    emit_apply_event(
        emitter,
        contract,
        event_type=RunEventType.COMPLETE,
        event_time=utc_now_iso(),
        run_id=run_id,
        run_started_at=started_at,
        provider=provider,
        facets={"planned_changes": dict(planned), "applied_changes": dict(applied)},
    )


def asks_for_the_provider(
    exc: CLIError, contract: Mapping[str, Any], logger: logging.Logger, *, builds_only: bool
) -> bool:
    """Whether ``exc``, raised by ``_resolve_provider``, stops ``fluid apply`` (and so its plan
    and dry run) because only ``--provider`` can answer it.

    Always for a ``--provider`` that contradicts the contract, and for a cloud beside a local
    expose (``cli/_mixed_providers.py``). For a contract on several clouds
    without one: when the native way, which takes such a contract, would hand it to a cloud that
    applies through OpenTofu only. That run ended with "native apply is retired", after a plan
    and a dry run that showed one of the clouds. ``builds_only`` is a build mode: there the
    native way provisions nothing and runs the builds, so it stays. So does a contract the local
    provider applies.
    """
    from fluid_build.iac.cutover import resolve_engine
    from fluid_build.iac.provider_match import detect_clouds

    event = getattr(exc, "event", None)
    if event in ("generate_iac_provider_mismatch", "apply_mixed_providers"):
        return True
    if event != "generate_iac_ambiguous_provider" or builds_only:
        return False
    from .apply import _simple_apply_provider  # apply imports this module

    try:
        chosen = [_simple_apply_provider(dict(contract), logger)]
    except CLIError:
        # No native provider for one of the platforms (Databricks): with two clouds that
        # OpenTofu applies, naming one is still the answer.
        chosen = detect_clouds(contract)
        return sum(resolve_engine(None, cloud) == "opentofu" for cloud in chosen) > 1
    return resolve_engine(None, chosen[0]) == "opentofu"


def resolve_apply_engine(
    args,
    logger: logging.Logger,
    contract: Optional[Mapping[str, Any]] = None,
    *,
    builds_only: bool = False,
) -> str:
    """Resolve the apply engine for ``fluid apply`` — automatic, per-provider.

    There is no user-facing engine switch: the cloud providers (all cut
    over) compile the contract to ``.tf.json`` and run ``tofu``; ``local``
    keeps its native apply. The per-provider mapping lives in
    ``iac.cutover``. Any failure to classify the contract falls back to
    ``native`` — the safe default.

    ``contract``, when given, is the copy ``fluid apply`` loaded: the engine
    is chosen from it rather than from a second read of ``args.contract``.
    ``builds_only`` says that the apply mode runs builds (:func:`asks_for_the_provider`).
    """
    from fluid_build.iac.cutover import resolve_engine
    from fluid_build.util.env_templates import EnvTemplateError

    try:
        contract = _load_contract(args, logger, contract)
        requested = getattr(args, "provider", None) or "auto"
        if not builds_only:
            from ._mixed_providers import refuse_cloud_beside_local

            refuse_cloud_beside_local(contract, requested)
        provider = _resolve_provider(contract, requested)
    except CLIError as exc:
        # A `--provider` that contradicts the contract's binding is an
        # operator error, not a classification failure. Falling through to
        # the broad handler would swallow it and route to the *native*
        # engine — trading one silent wrong-target apply for another. Let it
        # out so `fluid apply` fails with the same message
        # `fluid generate iac` gives. So does a contract on two clouds
        # that only `--provider` can settle.
        if contract is not None and asks_for_the_provider(
            exc, contract, logger, builds_only=builds_only
        ):
            raise
        return "native"
    except EnvTemplateError:
        # An unset or empty ``{{ env.* }}`` is not a classification failure. Routing it to
        # the native engine would apply the contract with the placeholder unrendered, or
        # with a fallback name, and exit 0: the outcome the strict render exists to stop.
        raise
    except Exception:  # noqa: BLE001 — cannot classify the contract → safe default
        return "native"
    return resolve_engine(None, provider)


def module_cloud(args: Any, logger: logging.Logger, contract: Mapping[str, Any]) -> str:
    """The cloud whose module this apply builds, for a contract :func:`resolve_apply_engine` sent
    to OpenTofu. The run's Command Center report hears of it too."""
    from fluid_build.iac.provider_match import canonical_cloud

    requested = getattr(args, "provider", None) or "auto"
    filled = _load_contract(args, logger, contract)
    provider = str(_resolve_provider(filled, requested))
    report = current_report()
    if report is not None:
        # As :func:`_open_engine` does: a refusal before it still says whose run it was.
        report.identify(contract=filled, provider=provider, environment=_applied_env(args))
    return canonical_cloud(provider) or provider


def refuse_module_before_a_job(
    args: Any, logger: logging.Logger, contract: Mapping[str, Any], cloud: str
) -> None:
    """Build the module in memory and let the sovereignty policy refuse it now: a managed job is
    about to start, and the module itself is built only after it. For what the exposes do not
    tell, such as a module that holds Lake Formation tags alone, or the planner of another cloud,
    which plans the first expose for a module of any cloud.

    Offline, as ``fluid plan`` builds it: no ``tofu``, no state, no file, no cloud call. Only the
    policy's refusal counts. The findings are the real module's to say, and so is any other
    error. Elsewhere than on AWS and GCP the exposes name every place of the module, and its
    emitter would log its findings here, so only the planners run."""
    from .generate_iac import _is_sovereignty_refusal

    plugin = get_iac_plugin(cloud) if cloud in ("aws", "gcp") else None
    silent = logging.Logger("fluid.cli.apply.before_a_job", logging.CRITICAL)
    try:
        with contract_source(source_contract_file(getattr(args, "contract", None))):
            filled = _load_contract(args, logger, contract)
            if plugin is None:
                native_actions(filled, silent, offline=True, target=cloud)
            else:
                emit_module(plugin, filled, None, silent, offline=True)
    except Exception as exc:  # noqa: BLE001 - anything else is raised when the module is built
        if _is_sovereignty_refusal(exc):
            raise


def _verify_plan_binding_for_opentofu(args, logger: logging.Logger) -> Optional[Dict[str, Any]]:
    """Stage-7 plan-binding gate, OpenTofu-engine edition.

    Mirrors :func:`fluid_build.cli.apply._verify_plan_digests` — same
    semantics, replicated here to avoid a circular import (this module
    is imported by ``cli/apply.py``). When the apply input is a
    ``plan.json``, recompute ``planDigest`` over the plan body and
    re-verify the ``bundleDigest`` if present.

    Honours ``--no-verify-plan-binding`` (logged at WARNING). Plans
    without a ``planDigest`` are treated as tamper signals.

    Returns the plan (``None`` for a contract input), so the saved OpenTofu plan
    it may bind is looked up in the same copy (:func:`_bound_tofu_plan`). Inside
    ``fluid apply`` it is the plan the run accepted
    (``_contract_loader.applied_plan``) and the file is not opened.
    """
    src = str(getattr(args, "contract", "") or "")
    if not src.endswith(".json"):
        return None  # raw contract input — no plan to verify
    skip = bool(getattr(args, "no_verify_plan_binding", False))
    if skip:
        logger.warning(
            "--no-verify-plan-binding: plan-binding verification was SKIPPED. "
            "This is an emergency escape hatch; the apply may be running "
            "against a changed or stale plan. Make sure this is recorded "
            "in the change log."
        )
    plan_data: Any = applied_plan(src)
    if plan_data is None:
        try:
            with open(src, encoding="utf-8") as handle:
                plan_data = json.load(handle)
        except (OSError, json.JSONDecodeError) as exc:
            raise CLIError(
                1,
                "opentofu_engine_plan_unreadable",
                {"error": f"{src}: {exc}"},
            )
    if not isinstance(plan_data, dict):
        raise CLIError(
            1, "opentofu_engine_plan_unreadable", {"error": f"{src}: root is not an object"}
        )
    if skip:
        return plan_data
    # Local import — keeps the plan_digest import + tarfile dependency
    # off the hot path for raw-contract applies.
    from ..forge.core.plan_digest import PlanBindingError, verify_plan_binding

    # Find an adjacent .tgz bundle if present (no --bundle arg on the
    # CLI today). The plan_digest module's verify_plan_binding accepts
    # bundle_path=None and only enforces bundle verification when the
    # plan carries a non-empty bundleDigest AND a bundle is available.
    bundle_path = None
    bundle_arg = getattr(args, "bundle", None)
    if bundle_arg and Path(bundle_arg).exists():
        bundle_path = Path(bundle_arg)
    else:
        candidate = Path(src).with_suffix(".tgz")
        if candidate.exists():
            bundle_path = candidate
    try:
        verify_plan_binding(plan_data, bundle_path=bundle_path)
    except PlanBindingError as exc:
        raise CLIError(
            1,
            f"apply_plan_digest_{exc.kind.replace('-', '_')}",
            {"kind": exc.kind, "error": str(exc)},
        )
    return plan_data


def _load_contract(
    args, logger: logging.Logger, loaded: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """Load the contract dict from a ``.fluid.yaml`` file or a ``.json`` plan.

    ``loaded`` is a contract the caller already holds; it is used instead of
    reading ``args.contract`` (templates are still resolved, on a copy).

    ``{{ env.* }}`` placeholders are resolved before the contract reaches the
    emitter — the OpenTofu data-plane is emitted straight from the contract's
    ``exposes[]``, so an unresolved template would otherwise land verbatim in
    the ``.tf.json``.
    """
    if loaded is not None:
        resolved: Dict[str, Any] = resolve_env_templates_in_contract(dict(loaded))
        return resolved
    src = str(args.contract)
    if src.endswith(".json"):
        plan: Any = applied_plan(src)
        if plan is None:
            with open(src, encoding="utf-8") as handle:
                plan = json.load(handle)
        contract = plan.get("contract") if isinstance(plan, dict) else None
        if not contract:
            raise CLIError(
                1,
                "opentofu_engine_no_contract",
                {"error": f"{src}: plan has no embedded contract"},
            )
        from fluid_build._contract_loader import contract_for_engines

        contract = contract_for_engines(contract)
    else:
        contract = load_contract_with_overlay(src, getattr(args, "env", None), logger)
    return resolve_env_templates_in_contract(contract)


def _adopt_existing(
    plugin: Any,
    contract: Mapping[str, Any],
    actions: Any,
    workdir: str,
    env: Mapping[str, str],
    logger: logging.Logger,
    held: Optional[List[str]] = None,
    *,
    strict_tables: bool = False,
) -> List[Any]:
    """Brownfield adoption — ``tofu import`` each declared resource that
    already exists in the cloud, so ``tofu apply`` reconciles it instead of
    failing "already exists" against pre-provisioned infrastructure.

    A table's import (``ImportBlock.table``) is only a look-up, which the caller refuses or
    turns into an ``import`` block (``cli/_apply_table_adoption.py``); ``strict_tables``
    (``--adopt-tables``) makes it strict, as ``strict_adoption`` makes every import.

    Best-effort: a candidate already in state is skipped, also at another address, which the
    plan then moves (``held_elsewhere``, ``cli/_apply_same_objects.py``); one that does not
    exist in the cloud fails to import and is left for ``tofu apply`` to
    create. Genuine apply-time errors still surface from ``tofu apply``.

    Except for a plugin with ``strict_adoption``, whose provider would REPLACE
    an existing object it creates over (Databricks' CREATE OR REPLACE TABLE,
    databricks/terraform-provider-databricks#6140): there an import that fails
    for any reason but "no such object" stops the apply, since the object may
    exist and the plan would then show its replacement as a plain create.

    An object whose id only the cloud gives is looked for by its name (optional plugin
    capability ``imports_by_name``, a Databricks job or alert): a name that does not say
    which object stops the run before the first import.

    Before the first import, the plugin's checks of the session run
    (:func:`_check_session`).

    Each import is appended to ``held``, which the caller hands back when the run
    does not apply (:func:`_imports_kept_only_by_an_apply`). Returns what it imported,
    each an ``ImportBlock`` with its id resolved, for ``fluid plan --tofu`` to render as
    ``import`` blocks (``iac.importer.import_section``).
    """
    candidates = plugin.discover_imports(contract, actions)
    by_name = getattr(plugin, "imports_by_name", None)
    if not candidates and not callable(by_name):
        return []
    strict = bool(getattr(plugin, "strict_adoption", False))
    in_state = set(runner.tofu_state_list(workdir, env=env))
    held_elsewhere = getattr(plugin, "held_elsewhere", None)
    state = runner.tofu_state_resources(workdir, env=env) if in_state and held_elsewhere else []
    pending = [
        block
        for block in candidates
        if block.to not in in_state and not (state and held_elsewhere(block, state))
    ]
    if callable(by_name):
        try:
            pending += by_name(contract, in_state, say=cprint_literal)
        except UnsupportedBindingError as exc:
            raise _binding_error(exc)
    if pending:
        _check_session(plugin, contract, workdir, env)
    adopted: List[Any] = []
    for block in pending:
        import_id = _import_id(block, workdir, env)
        if import_id is None:
            continue
        result = runner.tofu_import(workdir, block.to, import_id, env=env)
        if result.ok:
            adopted.append(replace(block, id=import_id, id_from=None))
            if held is not None:
                held.append(block.to)
        elif (strict or (strict_tables and getattr(block, "table", None))) and not (
            block.best_effort
        ):
            _refuse_unadopted(plugin, contract, block, result, workdir, env)
        else:
            logger.debug(
                "opentofu: import skipped %s (id=%s): %s",
                block.to,
                block.id,
                _tail(result.stderr or result.stdout, 200),
            )
    if adopted:
        cprint(f"  brownfield:  adopted {len(adopted)} pre-existing resource(s) into state")
    return adopted


def _check_session(
    plugin: Any, contract: Mapping[str, Any], workdir: str, env: Mapping[str, str]
) -> None:
    """Fail on the module's checks of the session before anything is imported, or before a
    saved plan is applied.

    ``tofu import`` reports a data source's failed postcondition as a warning and goes on, so a
    session on another account would take over an object that is not the contract's, or have
    the run say the object needs a flag or a comment. An apply of a saved plan checks the
    session against this run's settings, which may not be the plan's. ``tofu plan`` fails on
    the check. Optional plugin capability ``session_check_targets(contract)``: the data sources
    that hold those checks. The failure is reported as the plan's (:func:`_plan_failure`).
    """
    targets_of = getattr(plugin, "session_check_targets", None)
    if not callable(targets_of):
        return
    targets = list(targets_of(contract))
    if not targets:
        return
    checked = runner.tofu_plan_check(workdir, env=env, targets=targets)
    if not checked.ok:
        raise _plan_failure(plugin, contract, checked, workdir, env)


def _import_id(block: Any, workdir: str, env: Mapping[str, str]) -> Optional[str]:
    """``block.id``, or for a block whose id the cloud assigns (``ImportBlock.id_from``) that id
    completed from state, which the imports before it have just filled. ``None`` when the
    resource it derives from is not in state: then neither exists yet, and there is nothing
    to adopt."""
    if getattr(block, "id_from", None) is None:
        return block.id
    address, attribute = block.id_from
    for resource in runner.tofu_state_resources(workdir, env=env):
        if resource.get("address") == address:
            value = (resource.get("values") or {}).get(attribute)
            return block.id.replace("{}", value) if isinstance(value, str) and value else None
    return None


@dataclass
class _Imports:
    """What one run's brownfield adoption imported (:func:`_adopt_existing`)."""

    addresses: List[str] = field(default_factory=list)
    kept: bool = False

    def keep(self) -> None:
        """The apply starts: what this run imported is the apply's now."""
        self.kept = True


@contextmanager
def _imports_kept_only_by_an_apply(workdir: str, env: Mapping[str, str], logger: logging.Logger):
    """Hand back what a run imported when it ends before ``tofu apply`` starts.

    ``tofu import`` writes state at once. A run that then stops (a dry-run, a
    refusal, the data-loss gate, a failed plan) would leave objects in state that
    no apply of the contract ever took over, and one the contract then leaves out
    plans as a destroy: of an object forge-cli never created. ``tofu state rm``
    forgets them again (the objects stay as they are), so a run that applies
    nothing leaves the state as it found it, and the next apply adopts again.
    """
    imports = _Imports()
    try:
        yield imports
    except BaseException:
        _hand_back(imports, workdir, env, logger)
        raise
    if not imports.kept:
        _hand_back(imports, workdir, env, logger)


def _hand_back(
    imports: _Imports, workdir: str, env: Mapping[str, str], logger: logging.Logger
) -> None:
    if not imports.addresses:
        return
    count = len(imports.addresses)
    result = runner.tofu_state_rm(workdir, imports.addresses, env=env)
    if result.ok:
        cprint(f"  brownfield:  released the {count} adopted resource(s); nothing was applied")
        return
    warn(
        logger,
        "opentofu_adoption_release_failed",
        resources=imports.addresses,
        error=_tail(result.stderr or result.stdout, 200),
    )
    cprint(
        f"  ⚠️  {count} adopted resource(s) stay in state, though nothing was applied: "
        + ", ".join(imports.addresses)
        + f". To leave them unmanaged: {data_dir.hand_command(workdir, env)} state rm "
        + " ".join(imports.addresses)
    )


#: How ``tofu import`` reports an id with no object behind it (OpenTofu's
#: ``import`` command): the one failure adoption treats as "create it".
_IMPORT_ABSENT = "Cannot import non-existent remote object"


def _plugin_says_absent(plugin: Any, block: Any, output: str) -> bool:
    """Whether the plugin reads the output of the failed import of ``block`` as "no such object"
    (``import_is_absent``), for a provider that does not say it as OpenTofu does."""
    says = getattr(plugin, "import_is_absent", None)
    if not callable(says):
        return False
    try:
        return bool(says(block, output))
    except Exception:  # noqa: BLE001 - an answer that cannot be had is no answer: refuse
        return False


def _refuse_unadopted(
    plugin: Any,
    contract: Mapping[str, Any],
    block: Any,
    result: Any,
    workdir: str,
    env: Mapping[str, str],
) -> None:
    """Under ``strict_adoption``, stop on an import that failed for any reason but
    "no such object" (that one is left for ``tofu apply`` to create).

    ``tofu import`` reads the module's data sources first, so a failure the plugin
    knows (a catalog that does not exist) surfaces here, before the plan, and gets
    the fix-it the plan would give.
    """
    output = (result.stderr or "") + (result.stdout or "")
    if _IMPORT_ABSENT in output or _plugin_says_absent(plugin, block, output):
        return
    explained = _explained_failure(plugin, contract, output, workdir, env)
    if explained is not None:
        raise explained
    why = (
        "the provider replaces an existing object it creates over; "
        "applying now could replace it, with the plan showing a plain create"
    )
    if getattr(block, "table", None) and not getattr(plugin, "strict_adoption", False):
        noun = _table_adoption.noun_of(plugin)
        article = "an" if noun[:1].lower() in "aeiou" else "a"
        why = (
            f"--adopt-tables adopts {article} {noun} only once it is known to exist; planned as "
            f"new, an existing {noun} would fail the apply after the resources before it"
        )
    raise CLIError(
        1,
        "opentofu_adoption_failed",
        {
            "error": f"could not tell whether {block.id} already exists, so it was not "
            f"adopted into {block.to}: {_first_error(output)}",
            "why": why,
        },
    )


def _reviewed(plugin: Any, contract: Any) -> Tuple[bool, bool]:
    """``(changes, adds)``: whether ``plan_data_changes`` reads a plan's in-place updates, and
    its new resources. ``plan_data_changes_on_add`` is ``True`` for both, or a callable of the
    contract that says whether this contract's plans are read at all (a Snowflake contract that
    expires no table has nothing to read). A callable that raises leaves both read, which fails
    closed. Without it, updates only, as every plugin had it."""
    flag = getattr(plugin, "plan_data_changes_on_add", False)
    if callable(flag):
        try:
            wanted = bool(flag(contract))
        except Exception:  # noqa: BLE001 - read the plan: the review then decides
            wanted = True
        return wanted, wanted
    return True, bool(flag)


def _in_place_changes(
    plugin: Any,
    changes: Mapping[str, int],
    workdir: str,
    env: Mapping[str, str],
    shown: Any = _UNREAD,
    contract: Any = None,
    saved: bool = False,
    after_build: bool = False,
    removed: Sequence[Tuple[str, str]] = (),
) -> List[str]:
    """What the plan's in-place updates do to existing data, one line per change.

    Optional plugin capability ``plan_data_changes(plan)`` over the saved plan
    as ``tofu show -json`` prints it: a resource updated in place can still
    delete data (Databricks drops a removed column with ``ALTER TABLE ... DROP
    COLUMN``) or keep it under another name (a positional rename), and the
    change summary counts that as ``~``, never as ``-``. Fails closed: a plan
    with updates that cannot be read back counts. A plan the provider cannot
    apply at all (a Databricks column reorder) the plugin refuses, and no
    ``--allow-data-loss`` lets it through.

    A resource the plan only adds can delete data too: a Snowflake storage lifecycle
    policy attachment deletes the rows its policy matches on its first run, minutes
    after the apply. A plugin that sets ``plan_data_changes_on_add`` is called for a
    plan that only adds, as well, and with a callable only for a ``contract`` it answers
    yes for (:func:`_reviewed`). It is called, too, for a plan that removes (``removed``) one of
    the plugin's ``removed_access_types``, whose removal it may have more to say on.

    ``contract_data_changes(plan, contract, after_build=...)`` says the same where the plan
    alone does not show it: BigQuery drops a removed column, and hides a table's columns while
    a policy tag in them is new. ``after_build``: the apply that follows a build in the same
    run, where a column the build has just written is not a loss that may stop it.

    What the cloud refuses as it is now deletes nothing, and a plugin leaves it out. For a
    ``saved`` plan, applied when the cloud may have changed, its ``plan_changes_refused_now``
    adds it.
    """
    review = getattr(plugin, "plan_data_changes", None)
    by_contract = getattr(plugin, "contract_data_changes", None)
    if not callable(review) and not callable(by_contract):
        return []
    on_change, on_add = _reviewed(plugin, contract)
    kinds = getattr(plugin, "removed_access_types", ())
    if not (
        (on_change and int(changes.get("change", 0)))
        or (on_add and int(changes.get("add", 0)))
        or any(kind in kinds for _address, kind in removed)
    ):
        return []
    if shown is _UNREAD:
        shown = runner.tofu_show_plan(workdir, plan_file="tfplan", env=env)
    if shown is None:
        return ["the saved plan could not be read back, so a dropped column cannot be ruled out"]
    try:
        later = getattr(plugin, "plan_changes_refused_now", None) if saved else None
        return [
            *(review(shown) if callable(review) else ()),
            *(
                by_contract(shown, contract or {}, after_build=after_build)
                if callable(by_contract)
                else ()
            ),
            *(later(shown) if callable(later) else ()),
        ]
    except UnsupportedBindingError as exc:
        raise CLIError(
            1,
            "unsupported_binding",
            {"kind": exc.kind, "error": str(exc), "remediation": list(exc.remediation)},
        )


def _enforce_data_loss_gate(
    args,
    logger: logging.Logger,
    provider: str,
    changes: Mapping[str, int],
    data_changes: Mapping[str, int],
    lost_in_place: List[str],
    *,
    replaced: Optional[Tuple[str, List[str]]] = None,
) -> None:
    """The data-loss gate: refuse a plan that destroys a data-bearing resource or
    changes existing data in place, unless ``--allow-data-loss``; audit the override.
    ``replaced`` says why the plan replaces live tables for their layout, or removes those of the
    base contract (``_apply_environment.explain``), and the ways on
    (``_apply_table_layout.explain``); the flag is then the last of them.

    ``tofu`` has no CTAS/CLONE data snapshot (see AUTOGEN_SPIKE.md, risk R1), so a
    destructive plan fails closed.
    """
    allow_data_loss = bool(getattr(args, "allow_data_loss", False))
    destroys = int(data_changes.get("remove", 0))
    if not allow_data_loss and (_data_loss_blocked(data_changes, False) or lost_in_place):
        losses = [f"plan destroys {destroys} resource(s)"] if destroys > 0 else []
        if lost_in_place:
            losses.append("plan changes existing data in place (" + "; ".join(lost_in_place) + ")")
        if replaced is not None:
            why, ways = replaced
            raise CLIError(
                1,
                "opentofu_data_loss_gate",
                {
                    "error": "; ".join([*losses, why]) + "; `tofu` does not snapshot data",
                    "remediation": ways,
                },
            )
        raise CLIError(
            1,
            "opentofu_data_loss_gate",
            {
                "error": "; ".join(losses) + "; `tofu` does not snapshot data — re-run with "
                "--allow-data-loss to proceed"
            },
        )
    # Past the gate, only an override with a loss is left to audit.
    if not allow_data_loss:
        return
    if not (destroys > 0 or lost_in_place):
        return
    # Audit-trail: every destructive apply through the override is logged at
    # WARNING so CI log-scrapers + operators have a paper-trail. Matches the same
    # posture as the native engine's _verify_plan_binding bypass warning.
    if destroys > 0:
        cprint(
            f"\n  ⚠️  --allow-data-loss: {destroys} resource(s) will be "
            "DESTROYED and no pre-replace snapshot is taken — this engine has "
            "no CTAS/CLONE step, so `fluid rollback` will have no restore point."
        )
        logger.warning(
            "--allow-data-loss: bypassing the data-loss gate; %d resource(s) "
            "will be destroyed by `tofu apply` with NO pre-replace snapshot "
            "(`fluid rollback` has no restore point). Provider: %s. Plan changes: "
            "+%d ~%d -%d.",
            destroys,
            provider,
            changes["add"],
            changes["change"],
            changes["remove"],
        )
    if lost_in_place:
        # The lines quote live objects (a table's column types): data, not markup.
        cprint_literal(
            "\n  ⚠️  --allow-data-loss: existing data is changed in place with no snapshot: "
            + "; ".join(lost_in_place),
            soft_wrap=True,
        )
        logger.warning(
            "--allow-data-loss: bypassing the data-loss gate for in-place data changes "
            "(%s). Provider: %s.",
            "; ".join(lost_in_place),
            provider,
        )
    warn(
        logger,
        "opentofu_destructive_gate_override",
        provider=provider,
        resources_to_destroy=destroys,
        **({"in_place_data_loss": list(lost_in_place)} if lost_in_place else {}),
        **changes,
    )


def _explained_failure(
    plugin: Any,
    contract: Mapping[str, Any],
    output: str,
    workdir: str,
    env: Mapping[str, str],
) -> Optional[CLIError]:
    """A plugin's fix-it for a failed ``tofu`` run, or ``None`` when it has none.

    Optional plugin capability ``explain_plan_failure(output, contract, state)``
    turns a provider error the operator cannot act on (Databricks: "changing the
    'type' of an existing column is not supported", naming no column) into one
    they can. The event is ``opentofu_plan_failed`` for log parsers.
    """
    explain = getattr(plugin, "explain_plan_failure", None)
    if not callable(explain):
        return None
    try:
        refusal = explain(output, contract, runner.tofu_state_resources(workdir, env=env))
    except Exception as exc:  # noqa: BLE001 — advisory; the raw error still surfaces
        logging.getLogger(__name__).debug("plan-failure explanation failed: %s", exc)
        return None
    if refusal is None:
        return None
    err = CLIError(
        1,
        "opentofu_plan_failed",
        {"kind": refusal.kind, "error": str(refusal), "remediation": list(refusal.remediation)},
    )
    err.suggestions = list(refusal.remediation)
    return err


def _data_dir_note(workdir: str, env: Optional[Mapping[str, str]] = None) -> str:
    """For a hint that tells the user to run ``tofu`` by hand in ``workdir``: the setting that makes
    it read the directory forge's own runs use (``iac/data_dir.py``), else nothing."""
    setting = data_dir.data_dir_setting(workdir, os.environ if env is None else env)
    return f" (with {setting} set)" if setting else ""


def _plan_failure(
    plugin: Any,
    contract: Mapping[str, Any],
    plan: Any,
    workdir: str,
    env: Mapping[str, str],
) -> CLIError:
    """The error for a failed ``tofu plan``: the plugin's fix-it, else the raw tail."""
    output = (plan.stdout or "") + (plan.stderr or "")
    encrypted = _encryption_failure(output)
    if encrypted is not None:
        return encrypted
    explained = _explained_failure(plugin, contract, output, workdir, env)
    if explained is not None:
        return explained
    err = CLIError(
        1,
        "opentofu_plan_failed",
        {"error": _tail(redact_secret_text(plan.stderr or plan.stdout or "", short_values=False))},
    )
    if _mentions_state_lock(output):
        err.suggestions = list(err.suggestions) + [
            "The state is locked: wait for the other run, or clear a stale lock with "
            f"'tofu force-unlock <id>' in {shlex.quote(workdir)}{_data_dir_note(workdir, env)}"
        ]
    return err


def _guard_region_move(
    plugin: Any, contract: Mapping[str, Any], workdir: str, env: Mapping[str, str]
) -> None:
    """Fail closed when state holds this contract's resources in another region.

    The provider now takes the region the bindings name, where it used to take
    the environment's. A contract first applied from a shell in us-east-1 has
    its resources there; re-applied with the region pinned to eu-west-1, the
    refresh finds nothing in eu-west-1, drops the old resources from state as
    drift and plans them as creates. No destroy is planned, so the data-loss
    gate cannot fire, and the originals are left behind unmanaged. Reproduced
    against an emulator before this guard existed.
    """
    from fluid_build.iac import provider_config

    pinned = (provider_config(plugin, contract) or {}).get("region")
    recorded_regions = getattr(plugin, "recorded_regions", None)
    if not pinned or not callable(recorded_regions):
        return
    elsewhere = sorted(recorded_regions(runner.tofu_state_resources(workdir, env=env)) - {pinned})
    if elsewhere:
        raise CLIError(
            1,
            "opentofu_region_moved",
            {
                "error": f"state holds this contract's resources in {', '.join(elsewhere)}, "
                f"but its bindings name {pinned}. Applying would create them again in "
                f"{pinned} and leave the originals unmanaged",
                "state": workdir,
            },
        )


def _guard_packaging_transitions(
    contract: Mapping[str, Any],
    workdir: str,
    env: Mapping[str, str],
    args,
    logger: logging.Logger,
    *,
    plugin: Any = None,
    actions: Any = (),
) -> None:
    """Fail closed when a container's ownership would flip under existing state.

    Thin CLI adapter over ``iac.transition.guard_ownership_transitions``:
    the detection + remediation text live in ``iac/`` (no ``cli`` imports
    there), and this side owns the ``CLIError`` translation and the
    structured audit events the run record carries.

    A no-op for every contract without a ``packaging`` block (the LEGACY
    sentinel can never transition) and for a fresh workdir with no state.

    ``plugin``/``actions`` supply the import candidates
    (:meth:`IacProviderPlugin.discover_imports`) — the exact addresses
    :func:`_adopt_existing` is about to ``tofu import`` moments later. The
    guard needs them because a provider that emits no ``data`` sub-tree for
    a shared pool (Snowflake) leaves the REFERENCED container invisible in
    state, so the state diff alone cannot see the adoption coming.
    """
    from fluid_build.iac.transition import (
        PackagingTransitionError,
        guard_ownership_transitions,
    )

    state = runner.tofu_state_list(workdir, env=env)
    if not state:
        return
    import_candidates: List[str] = []
    if plugin is not None:
        try:
            import_candidates = [
                str(block.to) for block in plugin.discover_imports(contract, actions)
            ]
        except Exception as exc:  # pragma: no cover - defensive; guard must not crash apply
            logger.debug("opentofu: import-candidate probe failed: %s", exc)
    # A lookup the plugin makes for a table it only maintains is no sign of ownership.
    known: Tuple[str, ...] = ()
    without_lookups = getattr(plugin, "without_lookups", None)
    if callable(without_lookups):
        state, known = without_lookups(contract, state, import_candidates)
    unowned = getattr(plugin, "without_unowned_containers", None)
    if callable(unowned):
        read = functools.partial(runner.tofu_state_resources, workdir, env=env)
        state, more = unowned(contract, state, read)
        known += more
    try:
        adoptions = guard_ownership_transitions(
            contract,
            state,
            workdir=workdir,
            adopt_shared_container=bool(getattr(args, "adopt_shared_container", False)),
            import_candidates=import_candidates,
            known_container_types=known,
            logger=logger,
        )
    except PackagingTransitionError as exc:
        # Structured audit event BEFORE the raise, so the run record shows
        # the blocked transition even though the apply never proceeded.
        info(logger, "packaging_transition_blocked", **exc.event_fields())
        raise CLIError(
            1,
            "packaging_transition_blocked",
            {"kind": exc.kind, "error": str(exc), "remediation": list(exc.remediation)},
        )
    if adoptions:
        # WARNING-level audit trail for the override — same discipline as
        # ``opentofu_destructive_gate_override``.
        warn(
            logger,
            "packaging_adoption_override",
            containers=[t.as_event() for t in adoptions],
            count=len(adoptions),
        )


def _guard_catalog_moves(
    plugin: Any,
    contract: Mapping[str, Any],
    provider: str,
    workdir: str,
    env: Mapping[str, str],
    logger: logging.Logger,
    *,
    actions: Any = (),
) -> None:
    """Fail closed when the plan would destroy what an older forge-cli created for
    an Iceberg table that now lives in another catalog (Glue resources on AWS, an
    EXTERNAL VOLUME on Snowflake).

    Thin CLI adapter over ``iac.catalog_moves.guard_catalog_moves``, the shape
    of :func:`_guard_packaging_transitions`: detection and remediation text live
    in ``iac/``, and this side owns the ``CLIError`` and the audit event.

    A no-op for a provider whose emitter moved nothing
    (``catalog_moves.catalog_move_spec``), for every contract without a moved
    expose (checked before the state is even listed), and for a fresh workdir.
    A probe that cannot run is skipped rather than failing the apply, since
    the data-loss gate still stands behind it, but never silently: that gate's
    remedy is ``--allow-data-loss``, the one thing an operator must not reach
    for here, so the skip is a WARNING that says so.
    """
    from fluid_build.iac.catalog_moves import (
        CatalogMoveError,
        catalog_move_spec,
        guard_catalog_moves,
        moved_iceberg_exposes,
    )

    spec = catalog_move_spec(plugin, provider)
    if spec is None:
        return
    moved = moved_iceberg_exposes(contract, spec=spec)
    if not moved:
        return

    def _skipped(reason: str) -> None:
        warn(
            logger,
            "iceberg_catalog_move_probe_skipped",
            provider=provider,
            reason=reason,
            exposes=[{"expose": e, "catalog": k} for e, k in moved],
            remedy=(
                "if the plan below destroys resources an older forge-cli created for these "
                "exposes, do NOT pass --allow-data-loss: release them with `tofu state rm` "
                "and re-run apply"
            ),
        )

    state = runner.tofu_state_list(workdir, env=env)
    if not state:
        # ``tofu state list`` answers [] for a fresh workdir and for a failed
        # listing alike; ``state pull`` tells the two apart.
        try:
            doc = read_state(Path(workdir), env)
        except Exception as exc:  # StateMigrationError, or no ``tofu`` at all
            _skipped(f"the state could not be read: {exc}")
            return
        if doc.resources:
            _skipped(
                f"`tofu state list` listed nothing, but the state holds "
                f"{len(doc.resources)} resource(s)"
            )
        return
    try:
        guard_catalog_moves(plugin, contract, state, workdir=workdir, actions=actions, spec=spec)
    except CatalogMoveError as exc:
        # Structured audit event BEFORE the raise, as for a packaging transition.
        info(logger, "iceberg_catalog_move_blocked", **exc.event_fields())
        raise CLIError(
            1,
            "iceberg_catalog_move_blocked",
            {"kind": exc.kind, "error": str(exc), "remediation": list(exc.remediation)},
        )
    except Exception as exc:  # defensive: a failed probe must not fail the apply
        _skipped(f"the probe failed: {type(exc).__name__}: {exc}")


def _report_suppressed_drift(
    plugin: Any,
    contract: Mapping[str, Any],
    workdir: str,
    env: Mapping[str, str],
    args,
    logger: logging.Logger,
) -> None:
    """Surface drift the emitted module's ``ignore_changes`` suppresses.

    Optional plugin capability: a cloud plugin that pins
    ``lifecycle.ignore_changes`` on an attribute derived from the contract
    implements ``suppressed_drift(contract, prior_resources)`` and returns
    one record per drifted object. Plugins without it are silently skipped,
    so this stays a no-op for every other cloud.

    Reporting, not gating. ``ignore_changes`` on Snowflake columns is a
    deliberate design decision (the build engine owns the real column types,
    and Snowflake rejects most in-place scale changes) — the defect was that
    the apply said nothing about it. ``fluid verify --strict`` remains the
    gate; this makes sure the operator knows to run it.
    """
    detect = getattr(plugin, "suppressed_drift", None)
    if not callable(detect):
        return
    try:
        prior = runner.tofu_prior_state_resources(workdir, env=env)
        drift = detect(contract, prior)
    except Exception as exc:  # noqa: BLE001 — advisory only, never fails an apply
        logger.debug("suppressed-drift report unavailable: %s", type(exc).__name__)
        return
    if not drift:
        return

    mode = str(getattr(args, "mode", None) or "amend")
    for record in drift:
        details = []
        for item in record.get("type_mismatches") or []:
            details.append(f"{item['column']}: contract={item['declared']} live={item['live']}")
        for name in record.get("missing") or []:
            details.append(f"{name}: declared but absent from the live table")
        for name in record.get("extra") or []:
            details.append(f"{name}: present in the live table but not declared")
        cprint(
            f"\n  ⚠️  column drift NOT reconciled on {record['table']} "
            f"(mode={mode}): " + "; ".join(details)
        )
        logger.warning(
            "opentofu_suppressed_column_drift table=%s mode=%s details=%s",
            record["table"],
            mode,
            "; ".join(details),
        )
    cprint(
        '      The emitted module pins lifecycle.ignore_changes=["column"], so '
        "`tofu` will not alter these columns — the build engine owns the "
        "materialized types. Run `fluid verify --strict` to gate on it."
    )
    warn(logger, "opentofu_suppressed_drift_reported", tables=[r["table"] for r in drift])


#: Resource types whose destroy revokes access and deletes no data: a member grant,
#: a Lake Formation permission, a policy tag or its taxonomy. Removing one is how a
#: contract revokes a reader or lifts a column restriction, so the data-loss gate
#: does not count it (it did, and a revocation needed --allow-data-loss, the flag
#: that also lets the same plan drop tables). The same split policy-as-code gates
#: over ``tofu show -json`` make by resource type (OPA's Terraform tutorial weighs
#: deletes per type). A key's IAM grant is not here: without it BigQuery cannot
#: decrypt the table. ``databricks_grant`` is authoritative for one principal on one
#: securable, so removing it revokes that principal's privileges and nothing else. A
#: ``databricks_entity_tag_assignment`` is one governance tag on a schema or table:
#: removing a label from the contract deletes the tag, and the table keeps its data. A
#: Snowflake grant, masking policy, row access policy or a mask's attachment to a column
#: is access too: dropping one lifts a restriction or revokes a role, and the table keeps
#: its rows (a changed row filter creates its new policy first and drops the old one).
#: A ``snowflake_tag_association`` is one tag on one object: removing it deletes metadata, not
#: data. A ``snowflake_tag`` is not listed: dropping it also unassigns the masking policies on
#: it and removes every assignment of the tag, including ones a person made, so it keeps the gate.
ACCESS_ONLY_RESOURCE_TYPES = frozenset(
    {
        "google_bigquery_dataset_iam_member",
        "google_bigquery_table_iam_member",
        "google_storage_bucket_iam_member",
        "google_data_catalog_policy_tag_iam_member",
        "google_data_catalog_policy_tag",
        "google_data_catalog_taxonomy",
        "aws_lakeformation_permissions",
        "databricks_grant",
        "databricks_entity_tag_assignment",
        "snowflake_grant_privileges_to_account_role",
        "snowflake_masking_policy",
        "snowflake_row_access_policy",
        "snowflake_table_column_masking_policy_application",
        "snowflake_tag_association",
    }
)


#: Resource types whose destroy deletes a definition the contract re-creates, and
#: no table data: a Databricks job (its run history goes with it) and a workspace
#: file of a dbt project uploaded from the build's repository. Removing a build
#: from the contract removes them, ungated, with a line saying so (founder
#: decision for the Databricks provider, 2026-10-29). A schema's data quality
#: monitor is one too: deleting it deletes its hidden scan job and what it has
#: learned, never a row (``iac/providers/databricks_quality.py``). So is a Glue table
#: optimizer, which schedules an Iceberg table's maintenance (``fluid_build/maintenance``).
RUN_DEFINITION_RESOURCE_TYPES = frozenset(
    {
        "databricks_job",
        "databricks_workspace_file",
        "databricks_directory",
        "databricks_data_quality_monitor",
        # An owner breach alert (``iac/providers/databricks_alerts.py``): deleting it deletes
        # the alert's definition, which Databricks keeps in the trash 30 days, and no row.
        "databricks_alert_v2",
        # A Glue Data Catalog table optimizer (``exposes[].iceberg.maintenance``, backend
        # glue): a schedule of compaction, retention or orphan deletion. Deleting it stops
        # that upkeep and deletes no file and no row.
        "aws_glue_catalog_table_optimizer",
    }
)


def _removed_access(
    eng: _Engine, changes: Mapping[str, int], removals: List[Tuple[str, str]], shown: Any
) -> Tuple[List[str], Any]:
    """``(addresses, shown)``: the removals that the plugin's ``removed_access(plan)`` reads as
    access and no data, where the kind of the resource alone does not say it (an S3 bucket
    policy: letting readers in, or keeping everyone out). Asked only where the plan removes one
    of its ``removed_access_types``; ``shown`` is the plan, read back for it. Fails closed: a
    plan that cannot be read, or events that do not account for every removal, name none."""
    judge = getattr(eng.plugin, "removed_access", None)
    kinds = getattr(eng.plugin, "removed_access_types", ())
    removed = {addr for addr, kind in removals if kind in kinds}
    if not callable(judge) or not removed or len(removals) != int(changes.get("remove", 0)):
        return [], shown
    if shown is _UNREAD:
        shown = runner.tofu_show_plan(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)
    if not isinstance(shown, Mapping):
        return [], shown
    return [addr for addr in judge(shown) if addr in removed], shown


def _data_bearing_changes(
    changes: Mapping[str, int],
    removals: List[Tuple[str, str]],
    plugin: Any = None,
    access: Sequence[str] = (),
) -> Tuple[Dict[str, int], List[str]]:
    """``(changes with only data-bearing removals, addresses of access-only removals)``.

    Neither access-only removals (by kind, or by ``access``, :func:`_removed_access`), run
    definitions (:func:`_retired_definitions`) nor what a build ran with
    (:func:`_build_definitions`) count. Fails closed: when the plan's
    per-resource events do not account for every removal in its summary (an older
    ``tofu``, a truncated stream), every removal counts, as before.
    """
    counted = {key: int(changes.get(key, 0)) for key in ("add", "change", "remove")}
    if len(removals) != counted["remove"]:
        return counted, []
    revoked = [
        addr for addr, kind in removals if kind in ACCESS_ONLY_RESOURCE_TYPES or addr in access
    ]
    counted["remove"] -= (
        len(revoked)
        + len(_retired_definitions(changes, removals))
        + len(_build_definitions(plugin, changes, removals))
    )
    return counted, revoked


#: What the removals a provider plugin's ``retired_definitions`` names are, when the plugin
#: does not say (``retired_definitions_label``): on AWS, what a forge Spark build ran with.
_BUILD_DEFINITIONS = "what a removed build ran with (its artifacts, role, log group and job)"


def _no_data_line(plugin: Any, addresses: List[str]) -> str:
    """The line for the removals a provider plugin says hold no data (:func:`_build_definitions`),
    which the data-loss gate does not count. The plugin's ``retired_definitions_label`` says
    what they are: a text, or a callable given these addresses; a plugin without one (or with
    one that gives no text) names what a removed build ran with."""
    label = getattr(plugin, "retired_definitions_label", None)
    if callable(label):  # names only the kinds among these addresses
        try:
            label = label(list(addresses))
        except Exception:  # noqa: BLE001 - a label that fails is no label
            label = None
    if not isinstance(label, str) or not label.strip():
        label = _BUILD_DEFINITIONS
    listed = ", ".join(addresses)
    return f"  Not gated: {len(addresses)} resource(s) that hold no data: {label}: {listed}"


def _build_definitions(
    plugin: Any, changes: Mapping[str, int], removals: List[Tuple[str, str]]
) -> List[str]:
    """Addresses of removed resources the provider plugin says hold no data: its optional
    ``retired_definitions(removals)`` (on AWS, what a forge Spark build ran with: its
    artifacts, role, log group and job). Only addresses the plan removes, none the other
    exemptions already count, and ``[]`` when the plan's events do not account for every
    removal (fail closed)."""
    hook = getattr(plugin, "retired_definitions", None)
    if not callable(hook) or len(removals) != int(changes.get("remove", 0)):
        return []
    exempt = ACCESS_ONLY_RESOURCE_TYPES | RUN_DEFINITION_RESOURCE_TYPES
    removed = {addr for addr, kind in removals if kind not in exempt}
    named = [str(addr) for addr in hook(list(removals))]
    return [addr for addr in dict.fromkeys(named) if addr in removed]


def _retired_definitions(changes: Mapping[str, int], removals: List[Tuple[str, str]]) -> List[str]:
    """Addresses of removed run definitions (:data:`RUN_DEFINITION_RESOURCE_TYPES`),
    ``[]`` when the plan's events do not account for every removal (fail closed)."""
    if len(removals) != int(changes.get("remove", 0)):
        return []
    return [addr for addr, kind in removals if kind in RUN_DEFINITION_RESOURCE_TYPES]


def _report_plan_notices(plugin: Any, contract: Mapping[str, Any], logger: logging.Logger) -> None:
    """Print what the plugin says the apply cannot do itself (``plan_notices``), such as
    a Unity Catalog privilege on an object the product does not own. Advisory only."""
    notices = getattr(plugin, "plan_notices", None)
    if not callable(notices):
        return
    try:
        for line in notices(contract):
            # A notice can quote live objects, so it is data, not markup.
            cprint_literal(f"  note: {line}")
    except Exception as exc:  # noqa: BLE001 — advisory only, never fails an apply
        logger.debug("plan notices unavailable: %s", type(exc).__name__)


def _report_refreshed_notices(eng: "_Engine", logger: logging.Logger, shown: Any = _UNREAD) -> None:
    """Print what the plugin finds in the plan's refreshed state (``refreshed_notices``), such
    as a Snowflake table the module leaves as it is because it is transient. The plugin calls
    the reader only when it needs the state; the reader takes it from ``shown`` when the review
    read the plan already, else reads it once. Advisory only."""
    notices = getattr(eng.plugin, "refreshed_notices", None)
    if not callable(notices):
        return

    def read_prior() -> List[Dict[str, Any]]:
        if isinstance(shown, Mapping):
            prior = (shown.get("prior_state") or {}).get("values") or {}
            resources = (prior.get("root_module") or {}).get("resources")
            return (
                [r for r in resources if isinstance(r, dict)] if isinstance(resources, list) else []
            )
        return runner.tofu_prior_state_resources(eng.workdir, plan_file=_WORKDIR_PLAN, env=eng.env)

    try:
        for line in notices(eng.contract, read_prior):
            # A notice names live objects, so it is data, not markup.
            cprint_literal(f"  note: {line}")
    except Exception as exc:  # noqa: BLE001 - advisory only, never fails an apply
        logger.debug("refreshed notices unavailable: %s", type(exc).__name__)


def _stop_for_refused_removals(
    plugin: Any,
    contract: Mapping[str, Any],
    removals: List[Tuple[str, str]],
    *,
    enforce: bool,
) -> None:
    """Stop when the plugin says these removals must not be applied (``removal_refusal``), and
    for ``fluid plan --tofu`` (``enforce=False``) say that the apply will. No flag passes it."""
    hook = getattr(plugin, "removal_refusal", None)
    refused = hook(contract, list(removals)) if callable(hook) else None
    if refused is None:
        return
    if enforce:
        raise _binding_error(refused)
    cprint_literal(f"  note: the apply will stop: {refused} {' '.join(refused.remediation)}")


def _report_removal_notices(
    plugin: Any,
    contract: Mapping[str, Any],
    removals: List[Tuple[str, str]],
    logger: logging.Logger,
) -> None:
    """Print what the plugin says about the plan's removals (``removal_notices``), such as
    a plain table the contract now declares another kind of table. Advisory only: the
    data-loss gate that follows is unchanged."""
    notices = getattr(plugin, "removal_notices", None)
    if not callable(notices):
        return
    try:
        for line in notices(contract, list(removals)):
            cprint_literal(f"  note: {line}")
    except Exception as exc:  # noqa: BLE001 - advisory only, never fails an apply
        logger.debug("removal notices unavailable: %s", type(exc).__name__)


def _reconcile_with_state(
    plugin: Any,
    module_path: Path,
    workdir: str,
    env: Mapping[str, str],
    logger: logging.Logger,
    *,
    announce: bool = True,
) -> List[Dict[str, Any]]:
    """Let the plugin patch the written module against the current state.

    Optional plugin capability ``reconcile_state(module, state_resources)``: the GCP
    plugin uses it once per dataset an older forge-cli applied with an authoritative
    access list, so a grant the contract no longer makes is revoked rather than left
    unmanaged (``iac/providers/gcp.py::reconcile_legacy_dataset_access``). A no-op for
    a fresh workdir and for plugins without it. ``fluid diff`` calls it too
    (``announce=False``), so its plan shows the revocation the apply will make.
    """
    reconcile = getattr(plugin, "reconcile_state", None)
    if not callable(reconcile):
        return []
    state = runner.tofu_state_resources(workdir, env=env)
    if not state:
        return []
    module = json.loads(module_path.read_text(encoding="utf-8"))
    reports = reconcile(module, state)
    if not reports:
        return []
    blocked = [r for r in reports if r.get("blocked")]
    if blocked:
        raise CLIError(
            1,
            "opentofu_dataset_access_unreconciled",
            {
                "error": "state holds dataset(s) an older forge-cli applied with an "
                "authoritative access list that holds no owner entry once the grants the "
                "contract no longer makes are revoked, so it cannot be narrowed in place: "
                + "; ".join(f"{r['dataset']}: {', '.join(r['revoked'])}" for r in blocked),
                "remediation": [
                    "Give the dataset an owner entry (bq update or the console), or keep one "
                    "of those grantees in accessPolicy for this apply, then re-run."
                ],
            },
        )
    write_module(module_path, json.dumps(module, indent=2))
    if not announce:
        return reports
    datasets = [r for r in reports if "dataset" in r]  # others are said by the plan
    for report in datasets:
        kept = report.get("kept") or []
        cprint(
            f"\n  dataset {report['dataset']}: its access list was written by an older "
            "forge-cli; this apply revokes the entries no grant of the contract gives on "
            "the whole dataset: "
            + ", ".join(report["revoked"])
            + (
                f"; it keeps {', '.join(kept)}, because a dataset needs an owner "
                "(remove it by hand if it should go)"
                if kept
                else ""
            )
        )
    if datasets:
        warn(logger, "gcp_dataset_access_reconciled", datasets=datasets)
    return reports


def _data_loss_blocked(changes: Mapping[str, int], allow_data_loss: bool) -> bool:
    """A plan that removes resources is blocked unless ``--allow-data-loss`` is set."""
    return int(changes.get("remove", 0)) > 0 and not allow_data_loss


def _tail(text: str, limit: int = 800) -> str:
    return (text or "")[-limit:]


def _diagnostics(events: Any) -> List[Mapping[str, Any]]:
    """The error diagnostics in a ``tofu -json`` stream, in the order printed."""
    found: List[Mapping[str, Any]] = []
    for event in events or []:
        diag = event.get("diagnostic") if isinstance(event, Mapping) else None
        if isinstance(diag, Mapping) and diag.get("severity", "error") == "error":
            found.append(diag)
    return found


def _mentions_state_lock(text: str) -> bool:
    """True when tofu says the state lock is the problem.

    Matched on the phrases tofu prints ("Error acquiring the state lock",
    "Error locking state"), never on a bare "lock", which "block" contains.
    """
    low = text.lower()
    return "state lock" in low or "locking state" in low


def _apply_failure(
    result: Any, workdir: str, plugin: Any = None, contract: Optional[Mapping[str, Any]] = None
) -> CLIError:
    """The error for a failed ``tofu apply``: what failed, on which resource, and the way on.

    ``-json`` puts every diagnostic on stdout as one JSON line, so the raw tail
    was a run of ``{"@level":...}`` objects. The diagnostics are read back into
    a summary, the resource address and the provider's detail; output that holds
    none (a crash, a timeout) falls back to the first ``Error:``, else the exit
    code. Tofu records state as it goes, so what was created before the failure
    is normally tracked and a re-run converges: the suggestions say so. A plugin's
    optional ``apply_failure_hints(address, detail)`` adds its way on for the resource that
    failed, ahead of the engine's own ``tofu state list`` hint. A plugin whose method takes the
    keyword ``diagnostics`` gets every diagnostic of the failure as well (``address``,
    ``summary`` and ``detail`` each, redacted), so that it can give each failed object its own
    hint; what the failure shows stays the first diagnostic in full, with the others counted.
    One that takes the keyword ``contract`` gets the contract applied.
    """
    diagnostics = _diagnostics(getattr(result, "events", None))
    context: Dict[str, Any] = {}
    locked = False
    address = detail = summary = ""
    if diagnostics:
        first = diagnostics[0]
        # Redacted before it is cut: a credential split at the limit (a URL that lost
        # its ``@``) matches no pattern.
        address = redact_secret_text(str(first.get("address") or "").strip(), short_values=False)
        detail = redact_secret_text(str(first.get("detail") or "").strip(), short_values=False)
        summary = (
            redact_secret_text(str(first.get("summary") or "").strip(), short_values=False)
            or "tofu apply failed"
        )
        context["error"] = summary + (f" ({address})" if address else "")
        if address:
            context["resource"] = address
        if detail:
            context["detail"] = detail[:800]
        if len(diagnostics) > 1:
            context["more_errors"] = len(diagnostics) - 1
        locked = _mentions_state_lock(summary + " " + detail)
    else:
        output = result.stderr or result.stdout or ""
        context["error"] = (
            _first_error(redact_secret_text(output, short_values=False), 800)
            if "Error:" in output
            else f"tofu apply exited {getattr(result, 'returncode', 1)}"
        )
        locked = _mentions_state_lock(output)
    err = CLIError(1, "opentofu_apply_failed", context)
    hints = [
        f"To see what exists, run 'tofu state list' in {shlex.quote(workdir)}"
        f"{_data_dir_note(workdir)}"
    ]
    hints = _plugin_failure_hints(plugin, diagnostics, address, summary, detail, contract) + hints
    if locked:
        hints.append(
            "The state is locked: wait for the other run, or 'tofu force-unlock <id>'"
            f"{_data_dir_note(workdir)}"
        )
    err.suggestions = list(err.suggestions) + hints
    return err


def _plugin_failure_hints(
    plugin: Any,
    diagnostics: Sequence[Mapping[str, Any]],
    address: str,
    summary: str,
    detail: str,
    contract: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """The plugin's own way on for a failed apply (its optional ``apply_failure_hints``), ``[]``
    when it has none. ``address``, ``summary`` and ``detail`` are the first diagnostic's, as the
    failure shows them; a hook that takes the keyword ``diagnostics`` also gets every
    diagnostic, to give each failed object its own hint."""
    plugin_hints = getattr(plugin, "apply_failure_hints", None)
    if not callable(plugin_hints):
        return []
    # A delete's diagnostic carries no address, and the provider's own message may sit in the
    # summary with no detail (Snowflake's "already exists" and its refusal to drop a policy that
    # is in use do), so the plugin reads the summary and the detail together, with or without an
    # address: every diagnostic for a hook that takes them, else the first.
    said = f"{summary}\n{detail}".strip() if summary and summary != "tofu apply failed" else detail
    if _takes_keyword(plugin_hints, "diagnostics"):
        if not diagnostics:
            return []
        more: Dict[str, Any] = {"diagnostics": _diagnostic_fields(diagnostics)}
        if _takes_keyword(plugin_hints, "contract"):
            more["contract"] = contract
        return list(plugin_hints(address, said, **more))
    return list(plugin_hints(address, said)) if (address or said) else []


def _takes_keyword(method: Any, name: str) -> bool:
    """Whether ``method`` takes the keyword ``name`` (a ``**kwargs`` catch-all counts): a
    plugin's optional hook may predate a keyword the engine passes, so the engine asks first
    rather than fail on a ``TypeError``."""
    import inspect

    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):  # a builtin or C callable without a signature
        return False
    param = params.get(name)
    if param is not None:
        return param.kind in (
            inspect.Parameter.KEYWORD_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        )
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _diagnostic_fields(diagnostics: Sequence[Mapping[str, Any]]) -> List[Dict[str, str]]:
    """Each diagnostic of a failed apply as its ``address``, ``summary`` and ``detail``, as
    text, redacted as the failure's own message is."""
    return [
        {
            key: redact_secret_text(str(diag.get(key) or "").strip(), short_values=False)
            for key in ("address", "summary", "detail")
        }
        for diag in diagnostics
    ]


def _first_error(text: str, limit: int = 400) -> str:
    """``tofu`` output from its first ``Error:`` on, where the cause is stated.

    The tail of a failed import is the data-source context printed after the
    error, which cut the cause itself off mid-sentence.
    """
    start = (text or "").find("Error:")
    return text[start : start + limit] if start >= 0 else _tail(text, limit)
