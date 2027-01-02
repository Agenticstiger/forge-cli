# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID Apply Command - The Heart of Data Product Orchestration

This is the core orchestration engine that transforms declarative FLUID contracts
into fully deployed, governed, and discoverable data products. It coordinates
multiple providers, handles dependencies, manages rollbacks, and ensures
comprehensive observability throughout the deployment process.

Key Responsibilities:
- Infrastructure provisioning (OpenTofu engine, cloud resources)
- Data transformation execution (dbt, Spark, SQL)
- Quality gate enforcement (tests, validations, SLA checks)
- Governance policy application (security, compliance, discovery)
- Monitoring and alerting setup
- Documentation generation and registration
- Dependency resolution and orchestration
- Rollback and recovery management
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import shlex
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Tuple

from fluid_build._console import literal_error_text
from fluid_build._contract_loader import contract_for_engines, read_extensions
from fluid_build._errors import FluidUserError
from fluid_build.attribution.keys import environment_scoped, set_environment
from fluid_build.cli.console import cprint, success, warning
from fluid_build.observability.tracing import traced_stage as _traced_stage
from fluid_build.util.run_coroutine import run_blocking

from ._apply_cc_report import reports_apply_run

# Rich imports for enhanced output
try:
    from rich.console import Console
    from rich.layout import Layout
    from rich.live import Live
    from rich.panel import Panel
    from rich.progress import (
        BarColumn,
        Progress,
        SpinnerColumn,
        TaskID,
        TextColumn,
        TimeElapsedColumn,
    )
    from rich.table import Table
    from rich.text import Text
    from rich.tree import Tree

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

from ..structured_logging import (
    log_metric,
    log_operation_failure,
    log_operation_start,
    log_operation_success,
)
from ._common import (
    CLIError,
    build_provider,
    hydrate_dotenv,
    load_contract_with_overlay,
    read_json,
)
from .core import ProgressManager, confirm_action

# Import orchestration engine (extracted for maintainability)
from .orchestration import (
    ExecutionContext,
    ExecutionPlan,
    FluidOrchestrationEngine,
    FluidPlanGenerator,
    RollbackStrategy,
)

COMMAND = "apply"


# ==========================================
# Plugin apply-time hooks (entry-point group)
# ==========================================


def _dispatch_apply_hook(
    hook: Callable[..., Any],
    contract_dir: Path,
    contract: Dict[str, Any],
    errors: List[str],
    env: Optional[str],
) -> None:
    """Invoke a single apply-hook, forwarding the resolved apply ``--env``
    only to hooks that opt in via their signature.

    Backward-compatible signature dispatch. This mirrors pluggy's
    ``argnames`` opt-in model (pytest's plugin system): a hook receives
    only the arguments it actually declares, so adding a new argument
    never breaks an existing hook.

    * **Legacy 3-parameter hooks** ``(contract_dir, contract, errors)`` are
      called exactly as before — ``hook(contract_dir, contract, errors)``,
      with no behavior change whatsoever.
    * **Hooks that opt into env by keyword** — those declaring a keyword-
      compatible parameter named ``env`` (``POSITIONAL_OR_KEYWORD`` /
      ``KEYWORD_ONLY``) or accepting ``**kwargs`` — receive the value as
      ``env=<value>``.
    * **Hooks that accept a 4th positional parameter** (arity >= 4, or a
      ``*args`` catch-all) receive the value as the 4th positional argument.

    A hook whose signature cannot be introspected (some C-level callables
    raise ``ValueError``/``TypeError`` from :func:`inspect.signature`) falls
    back to the legacy 3-argument call, so it keeps working unchanged.

    The env value is an argparse-validated ``--env`` flag string (not
    attacker-controlled contract content); it is forwarded verbatim and
    never used to construct a shell command, path, or identifier here.
    """
    import inspect

    legacy_args = (contract_dir, contract, errors)
    try:
        params = list(inspect.signature(hook).parameters.values())
    except (TypeError, ValueError):
        # Un-introspectable callable (e.g. some builtins / C functions):
        # preserve the legacy 3-argument contract rather than guessing.
        hook(*legacy_args)
        return

    Parameter = inspect.Parameter
    has_var_keyword = any(p.kind is Parameter.VAR_KEYWORD for p in params)
    has_var_positional = any(p.kind is Parameter.VAR_POSITIONAL for p in params)
    accepts_env_keyword = has_var_keyword or any(
        p.name == "env" and p.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY)
        for p in params
    )
    positional_slots = sum(
        1 for p in params if p.kind in (Parameter.POSITIONAL_ONLY, Parameter.POSITIONAL_OR_KEYWORD)
    )

    if accepts_env_keyword:
        # Prefer the explicit keyword — unambiguous and order-independent.
        hook(*legacy_args, env=env)
    elif has_var_positional or positional_slots >= 4:
        # A 4th positional slot (named anything, e.g. ``deploy_env``) or a
        # ``*args`` catch-all: pass the env value positionally.
        hook(*legacy_args, env)
    else:
        # Exactly the legacy 3-parameter contract — call unchanged.
        hook(*legacy_args)


def _run_apply_hooks(
    contract: Dict[str, Any],
    contract_dir: Path,
    logger: logging.Logger,
    *,
    force: bool = False,
    env: Optional[str] = None,
) -> int:
    """Invoke any plugin-registered apply-time hooks.

    External packages can register a hook by declaring an entry-point in
    their ``pyproject.toml``::

        [project.entry-points."fluid_build.apply_hooks"]
        my-hook = "my_pkg.hooks:verify_something"

    The referenced callable is invoked as
    ``hook(contract_dir, contract, errors_list)`` and may append messages
    to ``errors_list`` to indicate apply-time invariants that have been
    violated (e.g. scaffold bundle digest drift).

    **Env plumbing.** The resolved apply ``--env`` (``env``) is forwarded to
    hooks that opt in via their signature — see :func:`_dispatch_apply_hook`.
    Legacy 3-parameter hooks are unaffected; env-aware hooks no longer have
    to rely on the CI runner exporting ``DEPLOY_ENV`` (the classic
    "forget-to-set-it → silent no-op in prod" footgun).

    **Trust model.** The hook receives a ``copy.deepcopy`` of the contract,
    not the live reference, so a buggy or malicious hook cannot mutate the
    contract the rest of apply will consume. Plugin code is otherwise
    uncontained (no sandboxing, no timeout, runs in-process); see
    ``SECURITY.md`` for the full plugin trust statement.

    Returns 0 if all hooks passed (or ``force`` was set), non-zero
    otherwise. Plugin exceptions are caught and reported as errors so a
    buggy hook can't crash ``fluid apply`` itself.
    """
    import copy

    from fluid_build._forge_extensions import as_written
    from fluid_build.observability.secret_redactor import redact_secret_text

    try:
        import importlib.metadata as _md

        try:
            eps = _md.entry_points(group="fluid_build.apply_hooks")
        except TypeError:
            eps = _md.entry_points().get("fluid_build.apply_hooks", [])
    except Exception as e:
        logger.warning("apply hook discovery failed: %s", type(e).__name__)
        return 0

    from fluid_build.plugin_manager import is_allowed

    errors: List[str] = []
    for ep in eps:
        # Operator allow/block gate — an apply_hook runs plugin code, so the same
        # FLUID_PLUGINS_ALLOWLIST/BLOCKLIST policy that governs every other plugin
        # surface governs it too. Enforced BEFORE ep.load().
        if not is_allowed(ep.name):
            logger.debug("apply hook %s skipped by allow/block policy", ep.name)
            continue
        # Defense-in-depth: each hook gets its own deep copy. A hook can
        # observe the contract freely but cannot poison the data structure
        # the rest of apply or other hooks rely on.
        # A hook gets the contract as written: no extension's part at its old place.
        hook_contract = copy.deepcopy(as_written(contract))
        try:
            hook = ep.load()
            _dispatch_apply_hook(hook, contract_dir, hook_contract, errors, env)
        except Exception as e:
            # Pre-redact the exception message — the SecretRedactingFilter
            # only scrubs args bound to ``password=%s``-style template
            # tokens, but plugin exception messages are free-form text
            # that may embed credential-shaped substrings anywhere. We
            # apply ``redact_secret_text`` directly so the error is safe
            # both for the log line below and for any reporter consuming
            # the errors list.
            errors.append(redact_secret_text(f"apply hook {ep.name!r} raised: {e}"))

    if not errors:
        return 0

    if force:
        for err in errors:
            logger.warning("apply hook drift ignored (--force-pattern-drift): %s", err)
        return 0

    for err in errors:
        logger.error("apply hook: %s", err)
    return 1


def _run_apply_hooks_for_source(
    args: argparse.Namespace, contract: Dict[str, Any], logger: logging.Logger
) -> int:
    """Run apply-time hooks on the OpenTofu path, on the loaded contract.

    The native path calls :func:`_run_apply_hooks` at its own call site; the
    OpenTofu path hands ``args`` straight to :func:`apply_via_opentofu`, so
    this adapter mirrors that call, anchored at the source's directory, to
    keep the hook surface identical on both engines. ``contract`` is the copy
    ``run()`` loaded and gated (a ``plan.json``'s embedded contract, or the
    ``.fluid.yaml`` with its ``--env`` overlay): the hooks see what ``tofu``
    applies, never a re-read of the file.
    """
    src = str(getattr(args, "contract", "") or "")
    from fluid_build._contract_loader import applied_input_folder

    rc = _run_apply_hooks(
        contract,
        applied_input_folder(src),
        logger,
        force=bool(getattr(args, "force_pattern_drift", False)),
        env=getattr(args, "env", None),
    )
    if rc != 0:
        logger.error(
            "apply aborted by an apply-time plugin hook. " "Pass --force-pattern-drift to override."
        )
    return rc


def _gate_contract_for_apply(
    contract: Dict[str, Any],
    logger: logging.Logger,
    *,
    local_iceberg: bool = True,
    local_masking: bool = True,
    sql: bool = True,
    dbt: bool = True,
) -> None:
    """Reject pre-0.7 + schema-invalid contracts before any DDL.

    Thin wrapper over ``cli/plan.py::_gate_contract_for_plan_or_apply`` so
    the pre-0.7 rejection and JSON-schema validation logic lives in exactly
    one place (DRY). ``fluid apply`` calls this on the contract it is about
    to apply — whether loaded from a ``.fluid.yaml`` or extracted from a
    pre-built ``plan.json`` — so an end-of-life or structurally-broken
    contract never reaches a provider with exit 0. ``sql`` is
    ``refuse_credential_variables``'s. ``dbt=False`` is for a mode that never starts a build:
    a scheduled ``--mode maintain`` goes on.

    Raises:
        CLIError: ``contract_version_unsupported`` for pre-0.7 contracts,
            ``apply_contract_invalid`` for schema-invalid contracts,
            ``credential_variable_refused`` for one that needs a credential-shaped variable
            in a name, a location or SQL, ``dbt_warehouse_refused`` for a dbt build whose
            warehouse nobody named and forge does not choose.
    """
    from fluid_build.cli.plan import (
        _gate_contract_for_plan_or_apply,
        refuse_credential_variables,
        refuse_unchosen_dbt_warehouse,
    )

    _gate_contract_for_plan_or_apply(
        contract,
        logger,
        command="apply",
        local_iceberg=local_iceberg,
        local_masking=local_masking,
    )
    refuse_credential_variables(contract, sql=sql)
    if dbt:
        refuse_unchosen_dbt_warehouse(contract)


def _gate_build_ids_for_apply(contract: Dict[str, Any]) -> None:
    """Refuse, before anything is applied, an id the build phase would refuse.

    The build phase turns ``contract.id`` and ``builds[].id`` into directory
    names, so it takes a narrower grammar than the schema: ``1orders``, or an
    id of 129 characters, passes ``fluid validate`` and ``fluid plan``, which
    only warn (``build_runners._ids.build_id_warning``). The
    build runner checks the ids itself, but on the OpenTofu engine it runs
    after ``tofu apply``, so such an id was refused once the product was
    provisioned, as an "Unexpected error". This is the runner's own check
    (``build_runners._ids.validate_build_ids``), run ahead of the hooks,
    ``tofu`` and the runner on both engines.

    Raises:
        CLIError: ``apply_build_identifier_invalid``.
    """
    from fluid_build.build_runners._ids import (
        IDENT_RULE,
        IdentifierViolation,
        validate_build_ids,
    )

    try:
        validate_build_ids(contract)
    except IdentifierViolation as exc:
        raise CLIError(
            1,
            "apply_build_identifier_invalid",
            {
                "field": exc.kind,
                "value": repr(exc.value),
                "hint": (
                    "The build phase keeps each build's run records, cursors and "
                    "watermarks under .fluid/runs/<contract.id>/<build.id>/, so both ids "
                    f"must {IDENT_RULE}. The contract schema allows more, so fluid "
                    "validate and fluid plan only warn about it. Nothing was applied."
                ),
            },
        ) from exc


def _databricks_job_runs(contract: Dict[str, Any], build_id: Optional[str]) -> bool:
    """True when a build phase of ``contract`` starts Databricks job runs
    (``build_runners/_databricks_job_run.py``) or Lakeflow pipeline updates
    (``build_runners/_databricks_pipeline_run.py``): it needs the apply's state, and the SDK."""
    from fluid_build.build_runners._databricks_job_run import started_builds
    from fluid_build.build_runners._databricks_pipeline_run import started_pipeline_builds

    return bool(started_builds(contract, build_id) or started_pipeline_builds(contract, build_id))


def _state_for_job_runs(
    contract: Dict[str, Any], mode: Any, build_id: Optional[str]
) -> Dict[str, Any]:
    """``apply_via_opentofu`` keyword arguments: ``applied_state`` when this apply's build
    phase starts Databricks job runs, so the engine hands back the state it leaves."""
    from fluid_build.forge.core.apply_modes import needs_build

    if needs_build(mode) and _databricks_job_runs(contract, build_id):
        return {"applied_state": []}
    return {}


def _jobs_from_state(engine_kwargs: Dict[str, Any], contract: Dict[str, Any]) -> Dict[str, Any]:
    """``run_builds_from_args`` keyword arguments: the Databricks jobs and the Lakeflow
    pipelines the applied state holds for ``contract``, by build id
    (``_databricks_job_run.jobs_in_state``, ``_databricks_pipeline_run.pipelines_in_state``)."""
    if "applied_state" not in engine_kwargs:
        return {}
    from fluid_build.build_runners._databricks_job_run import jobs_in_state
    from fluid_build.build_runners._databricks_pipeline_run import pipelines_in_state
    from fluid_build.iac.providers.databricks_jobs import job_product

    state = engine_kwargs["applied_state"]
    product = job_product(contract)
    return {
        "databricks_jobs": jobs_in_state(state, product),
        "databricks_pipelines": pipelines_in_state(state, product),
    }


def _gate_databricks_sdk_for_apply(
    contract: Dict[str, Any], build_id: Optional[str], dry_run: bool, engine: str
) -> None:
    """Refuse, before anything is applied, a build phase that starts Databricks job runs
    without databricks-sdk, which starts them. Otherwise ``tofu apply`` would provision the
    jobs and the build would then fail. Only the OpenTofu engine starts them (the native one
    provisions no job), and a dry run starts none.

    Raises:
        CLIError: ``apply_databricks_sdk_missing``.
    """
    if dry_run or engine != "opentofu" or not _databricks_job_runs(contract, build_id):
        return
    import importlib.util

    try:
        found = importlib.util.find_spec("databricks.sdk") is not None
    except (ImportError, ValueError):
        found = False
    if not found:
        raise CLIError(
            1,
            "apply_databricks_sdk_missing",
            {
                "error": "a dbt or lakeflow build runs on Databricks, and the build phase starts it "
                "through databricks-sdk, which is not installed; nothing was applied",
                "hint": "pip install 'data-product-forge[databricks]', or apply with "
                "--mode amend to provision it without starting it",
            },
        )


def _gate_unwritten_job_models_for_apply(
    contract: Dict[str, Any], contract_path: str, build_id: Optional[str]
) -> None:
    """Refuse, before anything is applied, a dbt build that runs as a Databricks job and would
    build a model an earlier forge wrote and nobody has filled in: the workspace runs dbt, so
    the runner's own check (``refuse_unwritten_models``) is never reached. Warn where the
    files do not show it: a macro, a snapshot or a Python model can bring one in as well.

    Raises:
        CLIError: ``apply_dbt_unwritten_model``.
    """
    from fluid_build.iac.source import source_contract_file
    from fluid_build.util.contract import is_databricks_job_build

    jobs = [
        build
        for build in contract.get("builds") or []
        if isinstance(build, dict)
        and is_databricks_job_build(build)
        and (not build_id or build.get("id") == build_id)
    ]
    source = source_contract_file(contract_path) if jobs else None
    if source is None:
        return
    from fluid_build.build_runners.dbt.runner import build_selectors, resolve_dbt_project_path
    from fluid_build.engines.dbt._old_project import (
        surely_built,
        unwritten_models,
        unwritten_refusal,
    )

    for build in jobs:
        project = resolve_dbt_project_path(source, build)
        found = unwritten_models(project) if project else []
        if not found:
            continue
        built = surely_built(project, found, build_selectors(build))
        if built:
            raise CLIError(
                1,
                "apply_dbt_unwritten_model",
                {"error": unwritten_refusal(project, built) + " Nothing was applied."},
            )
        logging.getLogger("fluid.apply.gate").warning(
            "dbt_unwritten_models build=%s: %s forge cannot see from here whether the job builds %s.",
            build.get("id"),
            unwritten_refusal(project, found),
            "it" if len(found) == 1 else "them",
        )


def _gate_spark_builds_for_apply(contract: Dict[str, Any], build_id: Optional[str]) -> None:
    """Refuse, before anything is applied, a Spark build the build phase would refuse
    without starting it (``build_runners.spark._reconcile.run_refusal``): a contract before
    the managed lane, or an ``execution.runtime.timeout`` it cannot read. The build phase
    runs after ``tofu apply``, so it used to provision the product and then fail.

    Raises:
        CLIError: ``apply_spark_invalid``.
    """
    from fluid_build.build_runners.base import is_spark_job_build
    from fluid_build.build_runners.spark._reconcile import run_refusal

    for build in contract.get("builds") or []:
        if not isinstance(build, dict) or not is_spark_job_build(build):
            continue
        if isinstance(build_id, str) and build_id and build.get("id") != build_id:
            continue
        refusal = run_refusal(contract, build)
        if refusal:
            raise CLIError(
                1, "apply_spark_invalid", {"error": refusal, "hint": "Nothing was applied."}
            )


def _spark_workspace(args: Any, plan_data: Optional[Dict[str, Any]]) -> Path:
    """The source contract's directory, where local Spark runs (runtime: local) keep their
    state: the build phase anchors there too (``_contract_loader.source_contract_path``),
    so a contract, a bundle and a plan of it find the same runs."""
    from fluid_build._contract_loader import applied_input_folder, source_contract_path

    try:
        source = source_contract_path(args.contract, plan_data=plan_data)
    except Exception:  # noqa: BLE001 - an unreadable bundle or plan: the input's directory
        source = None
    return source.parent if source is not None else applied_input_folder(args.contract)


def _gate_compute_for_apply(
    args, contract: Dict[str, Any], plan_data: Optional[Dict[str, Any]], build_id: Optional[str]
) -> None:
    """Refuse, before anything is applied, a warehouse the build phase could not tell.

    This is the runner's own decision (``compute_run.prepare_run``), which on the OpenTofu
    engine would come after ``tofu apply``. It says nothing: the run prints the warnings.

    Raises:
        CLIError: ``apply_compute_refused``.
    """
    from fluid_build.build_runners.base import _run_env
    from fluid_build.compute_policy import ComputePolicyError
    from fluid_build.compute_run import prepare_run

    builds = contract.get("builds") or []
    if build_id:
        builds = [b for b in builds if isinstance(b, dict) and b.get("id") == build_id]
    quiet = logging.getLogger("fluid.compute.gate")
    quiet.disabled = True
    flag = getattr(args, "warehouse", None)
    try:
        prepare_run(
            contract=contract,
            builds=builds,
            source=args.contract,
            plan_data=plan_data,
            environment=_run_env(args, plan_data),
            flag=flag if isinstance(flag, str) else None,
            log=quiet,
        )
    except (ComputePolicyError, ValueError) as exc:
        from fluid_build import _written_places

        said = f"{exc} {getattr(exc, 'remediation', '')}".rstrip()
        detail = {
            "kind": getattr(exc, "kind", type(exc).__name__),
            "error": _written_places.text(said, contract),
            "applied": "nothing was applied",
        }
        raise CLIError(1, "apply_compute_refused", detail) from exc


def _gate_selected_build_for_apply(contract: Dict[str, Any], build_id: Optional[str]) -> None:
    """Refuse, before anything is applied, a ``--build-id`` that names no build.

    The build runner keeps the builds whose id equals ``--build-id`` and, with
    none left, logs "Build not found" and returns 1. On the OpenTofu engine it
    runs after ``tofu apply``, so a mistyped id provisioned the product and
    then failed. This is the runner's own match
    (``build_runners.base.run_builds_from_args``), run ahead of the hooks,
    ``tofu`` and the runner on both engines. Like the runner, it checks nothing
    for an empty ``--build-id``, which filters nothing, or for a contract with
    no builds, where the runner returns before it filters.

    Raises:
        CLIError: ``apply_build_id_not_found``.
    """
    builds = contract.get("builds") or []
    if not (isinstance(build_id, str) and build_id) or not builds:
        return
    # The runner's filter: an exact match, case and spaces included.
    if any(isinstance(build, dict) and build.get("id") == build_id for build in builds):
        return
    available = [build["id"] for build in builds if isinstance(build, dict) and build.get("id")]
    if available:
        why, fix = "no build of the contract has that id", "Pass one of the available ids"
    else:
        why, fix = "none of the contract's builds declares an id", "Give the build you mean an id"
    raise CLIError(
        1,
        "apply_build_id_not_found",
        {
            "build_id": repr(build_id),
            "available": available,
            "hint": (
                "--build-id selects the build whose id equals it exactly, case and spaces "
                f"included, and {why}. {fix}, or drop --build-id to run every build. "
                "Nothing was applied."
            ),
        },
    )


def _log_apply_failure(logger: logging.Logger, start_time: float, error: Exception) -> None:
    """Record a pre-dispatch ``apply_contract`` failure for the structured log."""
    log_operation_failure(logger, "apply_contract", error=error, duration=time.time() - start_time)


def _load_apply_source(
    args: argparse.Namespace, verified_plan_data: Optional[Dict[str, Any]], logger: logging.Logger
) -> Dict[str, Any]:
    """Load, once, the contract ``fluid apply`` was given.

    Every consumer takes this one copy: the engine choice
    (``resolve_apply_engine``), the pre-apply gate, the OpenTofu engine, the
    build runner and the native provider. None of them re-reads the file, so
    the contract that is applied is the contract that was validated, even if
    the file changes after the gate returns (TOCTOU).

    For a ``plan.json`` it is the digest-attested copy embedded in
    ``verified_plan_data``. A plan with no embedded contract, or an empty or
    non-mapping one, is refused with ``apply_plan_missing_contract``: there is
    nothing to validate, and such a plan used to fall back to the native
    engine and run its actions unchecked. Otherwise the contract is loaded
    with its ``--env`` overlay, as the native path always did.

    Raises:
        CLIError: ``apply_plan_missing_contract``, or ``apply_execution_failed``
            when the contract cannot be loaded.
    """
    if verified_plan_data is not None:
        embedded = verified_plan_data.get("contract")
        if not isinstance(embedded, dict) or not embedded:
            raise CLIError(
                1,
                "apply_plan_missing_contract",
                {
                    "path": str(args.contract),
                    "hint": (
                        "plan.json embeds no contract, so there is nothing to "
                        "validate before applying it. Re-run ``fluid plan "
                        "<contract> --out <plan>.json`` with a current forge-cli."
                    ),
                },
            )
        return contract_for_engines(embedded)
    logger.info(f"Loading FLUID contract: {args.contract}")
    try:
        return load_contract_with_overlay(args.contract, args.env, logger)
    except CLIError:
        raise
    except Exception as exc:  # noqa: BLE001 — mapped as the native path always did
        from fluid_build.cli._errors import FluidUserError

        if isinstance(exc, FluidUserError):
            raise
        logger.error(f"💥 Unexpected error during execution: {exc}")
        if getattr(args, "debug", False):
            import traceback

            logger.error(traceback.format_exc())
        raise CLIError(1, "apply_execution_failed", {"error": str(exc)}) from exc


# ==========================================
# CLI Command Registration & Execution
# ==========================================


class _RetiredBuildFlagAction(argparse.Action):
    """Fail ``--build`` with the migration instruction instead of guessing.

    ``--build`` was the pre-mode-matrix way to run a contract's builds.
    Silently reinterpreting it (as prefix abbreviation to ``--build-id`` did)
    is the worst outcome on a command that provisions and destroys
    infrastructure: the value the operator meant as "run the builds" became a
    filter string, and their contract path stopped being the contract.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(
            "--build was replaced by the apply mode matrix. Use "
            "`--mode amend-and-build` (or `--mode replace-and-build`) to run "
            "the contract's builds, and `--build-id <id>` to filter to one "
            "build. See `fluid apply --help`."
        )


def _add_release_pin_argument(group: argparse._ArgumentGroup) -> None:
    """``--expect-release-digest``: the sealed release this run means (``_release_signature``)."""
    group.add_argument(
        "--expect-release-digest",
        default=None,
        metavar="SHA",
        help="The digest ship printed, or FLUID_EXPECT_RELEASE_DIGEST.",
    )


def _add_signature_arguments(group: argparse._ArgumentGroup) -> None:
    """``--require-signed`` and the flags that name its signer (``_release_signature``)."""
    group.add_argument(
        "--require-signed",
        action="store_true",
        default=False,
        help=(
            "Apply a sealed release only when its release.json signature verifies for the "
            "signer named. Needs --expect-release-digest."
        ),
    )
    group.add_argument(
        "--verify-key",
        default=None,
        metavar="REF",
        help="With --require-signed: the cosign key (path or KMS URI).",
    )
    group.add_argument(
        "--certificate-identity",
        default=None,
        metavar="ID",
        help="Keyless: the signer's exact identity.",
    )
    group.add_argument(
        "--certificate-oidc-issuer",
        default=None,
        metavar="URL",
        help="Keyless: the signer's exact OIDC issuer.",
    )
    group.add_argument(
        "--identity-regexp",
        default=None,
        metavar="RE",
        help="Keyless: an expression for the identity (anchor it with ^ $).",
    )
    group.add_argument(
        "--oidc-issuer-regexp",
        default=None,
        metavar="RE",
        help="Keyless: an expression for the issuer (anchor it with ^ $).",
    )
    group.add_argument(
        "--trusted-root",
        default=None,
        metavar="FILE",
        help="With --require-signed: the trusted root of a Sigstore of your own.",
    )


def register(subparsers: argparse._SubParsersAction):
    """Register the apply command with comprehensive options"""
    p = subparsers.add_parser(
        COMMAND,
        help="Apply a plan or contract against providers with full orchestration",
        # 3 examples + doc link. Long-form flag reference lives in the
        # docs page.
        epilog=(
            "  fluid apply                                    # CWD contract\n"
            "  fluid apply contract.fluid.yaml --env prod --yes\n"
            "  fluid apply contract.fluid.yaml --dry-run --verbose\n\n"
            "Docs: https://agenticstiger.github.io/forge_docs/cli/apply.html"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        # No prefix abbreviation on the platform's mutation command.
        # argparse's default expands any unambiguous prefix, so the retired
        # ``--build <contract>`` (replaced by the mode matrix) silently
        # resolved to ``--build-id`` and bound the operator's contract PATH
        # as a build-id filter. The positional then fell back to CWD
        # auto-discovery and apply ran the DDL phase against a contract the
        # user never named — on the observed run it planned a destructive
        # change and was stopped only by the OpenTofu destroy gate. A typo'd
        # flag on a destructive command must be an error, not a
        # reinterpretation.
        allow_abbrev=False,
    )

    # Core arguments
    p.add_argument(
        "contract",
        nargs="?",
        default=None,
        help=(
            "Path to contract.fluid.yaml, a plan JSON file, or a sealed release "
            "directory (needs --env). Omitted: ./contract.fluid.yaml. A release's dbt "
            "project code runs unsandboxed (a model hook can write anywhere you "
            "can); inline SQL is sandboxed. verify-release proves a release is "
            "self-consistent, not who made it: apply releases only from a source "
            "you trust."
        ),
    )
    p.add_argument("--env", help="Environment overlay (dev, staging, prod, etc.)")

    # --- Mode matrix (11-stage pipeline stage 7) ---
    # Six modes express every realistic deploy decision. See
    # ``fluid_build.forge.core.apply_modes`` for the full matrix + semantics.
    # Default is ``amend`` (additive schema evolution, data preserved).
    from fluid_build.forge.core.apply_modes import CANONICAL_CHOICES as _MODE_CHOICES

    mode_group = p.add_argument_group("Apply Mode (stage-7 dispatch)")
    mode_group.add_argument(
        "--mode",
        choices=_MODE_CHOICES,
        default=None,  # resolved by parse_mode; None = amend
        help=(
            "dry-run | create-only | amend (default) | amend-and-build | replace | "
            "replace-and-build | reconcile | maintain (both deploy nothing). See docs/apply.md."
        ),
    )
    mode_group.add_argument(
        "--allow-data-loss",
        action="store_true",
        default=False,
        help=(
            "Required for every replace (nothing is backed up), and OpenTofu "
            "plans that destroy data or drop/rename Databricks columns."
        ),
    )
    mode_group.add_argument(
        "--allow-iceberg-update",
        action="store_true",
        default=False,
        help="Update live Iceberg tables in place (pause their writers first).",
    )
    mode_group.add_argument(
        "--allow-policy-removal",
        action="store_true",
        default=False,
        help="Let a plan take off a policy the contract does not declare.",
    )
    mode_group.add_argument(
        "--adopt-shared-container",
        action="store_true",
        default=False,
        help=(
            "Take OWNERSHIP of a container this contract referenced as a shared pool "
            "(shared -> isolated); audited, data-loss gate kept."
        ),
    )
    mode_group.add_argument(
        "--adopt-tables",
        action="store_true",
        default=False,
        help="Take over existing objects the contract names.",
    )
    mode_group.add_argument(
        "--bundle",
        default=None,
        help=(
            "Path to the .tgz bundle this plan.json was generated against. "
            "When the plan carries a bundleDigest it is re-verified against "
            "this bundle before any DDL; auto-discovered from a sibling "
            ".tgz when omitted."
        ),
    )
    # SECURITY: the plan-binding gate and the federation upstream-digest
    # gate are distinct trust domains — a single ``--no-verify-digest``
    # waiver for both was a security finding. Each now has its own
    # narrowly-scoped escape hatch; both log at WARNING for audit.
    mode_group.add_argument(
        "--no-verify-plan-binding",
        action="store_true",
        default=False,
        help="Skip the plan and bundle digest checks (recovery only; logged at WARNING).",
    )
    _add_release_pin_argument(mode_group)
    _add_signature_arguments(mode_group)
    mode_group.add_argument(
        "--no-verify-federation",
        action="store_true",
        default=False,
        help="Skip the federated-consumes upstream-digest gate (DR escape hatch).",
    )

    execution_group_tofu = mode_group
    execution_group_tofu.add_argument(
        "--ensure-opentofu",
        action="store_true",
        default=False,
        help=(
            "If the `tofu` binary is missing, provision a pinned, SHA-256-"
            "verified OpenTofu build (no root / gpg needed) before the cloud "
            "apply; `fluid generate ci` bakes this in."
        ),
    )

    # Execution control
    execution_group = p.add_argument_group("Execution Control")
    execution_group.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    execution_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Render plan without applying (alias for --mode dry-run)",
    )
    execution_group.add_argument(
        "--timeout", type=int, default=120, help="Global timeout in minutes (default: 120)"
    )
    execution_group.add_argument(
        "--parallel-phases",
        action="store_true",
        help="Enable parallel execution of independent phases",
    )
    execution_group.add_argument(
        "--max-workers", type=int, default=4, help="Maximum parallel workers (default: 4)"
    )

    # Rollback and safety
    safety_group = p.add_argument_group("Safety & Rollback")
    safety_group.add_argument(
        "--rollback-strategy",
        choices=["none", "immediate", "phase_complete", "full_rollback"],
        default="phase_complete",
        help="Rollback strategy on failure (default: phase_complete)",
    )
    safety_group.add_argument(
        "--require-approval",
        action="store_true",
        help="Require explicit approval for destructive operations",
    )
    safety_group.add_argument(
        "--backup-state", action="store_true", help="Create state backup before execution"
    )
    safety_group.add_argument(
        "--validate-dependencies",
        action="store_true",
        help="Validate all dependencies before execution",
    )
    safety_group.add_argument(
        "--force-pattern-drift",
        action="store_true",
        help=(
            "Override apply-time hooks that detect drift (e.g. a scaffold-bundle "
            "digest mismatch); drift normally means a fresh generate is needed."
        ),
    )
    safety_group.add_argument(
        "--allow-skipped-builds",
        action="store_true",
        help=(
            "Exit 0 in a build mode even when every build was skipped (missing "
            "dbt project or driver script); otherwise exit 1, as DDL-only "
            "success on an empty table is a broken deployment."
        ),
    )

    # Reporting and monitoring
    reporting_group = p.add_argument_group("Reporting & Monitoring")
    reporting_group.add_argument(
        "--report",
        default="runtime/apply_report.html",
        help="Output path for execution report (default: runtime/apply_report.html)",
    )
    reporting_group.add_argument(
        "--report-format",
        choices=["html", "json", "markdown"],
        default="html",
        help="Report format (default: html)",
    )
    reporting_group.add_argument(
        "--metrics-export",
        choices=["none", "prometheus", "datadog", "cloudwatch"],
        default="none",
        help="Export metrics to monitoring system",
    )
    reporting_group.add_argument(
        "--notify", help="Notification destinations (e.g., slack:channel, email:user@domain.com)"
    )

    # Development and debugging
    debug_group = p.add_argument_group("Development & Debugging")
    debug_group.add_argument(
        "--verbose", action="store_true", help="Enable verbose output with detailed progress"
    )
    debug_group.add_argument(
        "--debug", action="store_true", help="Enable debug mode with full logging"
    )
    debug_group.add_argument(
        "--keep-temp-files", action="store_true", help="Keep temporary files for debugging"
    )
    debug_group.add_argument("--profile", action="store_true", help="Enable performance profiling")

    # Build execution (absorbed from 'fluid execute')
    build_group = p.add_argument_group("Build Execution")
    # ``--build`` was retired when the mode matrix replaced it; its
    # auto-upgrade path (``resolve_mode_with_build_alias``) is gone. With
    # argparse's default prefix abbreviation it nevertheless resolved to
    # ``--build-id``, so ``fluid apply --build contract.fluid.yaml`` bound
    # the operator's CONTRACT PATH as a build-id filter and applied an
    # auto-discovered contract instead. ``allow_abbrev=False`` on the parser
    # closes that; this explicit registration turns the resulting bare
    # "unrecognized arguments" into the actual migration instruction.
    build_group.add_argument(
        "--build",
        dest="_retired_build",
        action=_RetiredBuildFlagAction,
        nargs="?",
        help=argparse.SUPPRESS,
    )
    build_group.add_argument(
        "--build-id",
        dest="build_id",
        help=(
            "The builds[] id to run (--mode amend-and-build, replace-and-build) or keep "
            "running (--mode reconcile). Unset, a build mode runs every build."
        ),
    )
    build_group.add_argument(
        "--expose-id",
        dest="expose_id",
        help="With --mode maintain: the Iceberg expose whose iceberg.maintenance runs.",
    )
    build_group.add_argument(
        "--warehouse", metavar="NAME", help="Build on NAME, not the class or contract warehouse."
    )
    build_group.add_argument(
        "--delay",
        type=int,
        default=2,
        help="Seconds between build iterations (default: 2)",
    )
    build_group.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop build execution on first failure",
    )
    build_group.add_argument(
        "--no-output",
        action="store_true",
        help="Suppress build script output (show summary only)",
    )

    # Advanced options
    advanced_group = p.add_argument_group("Advanced Options")
    advanced_group.add_argument(
        "--workspace-dir",
        type=Path,
        default=Path("."),
        help="Workspace directory (default: current directory)",
    )
    advanced_group.add_argument("--state-file", type=Path, help="Custom state file location")
    advanced_group.add_argument(
        "--config-override", help="JSON string to override contract configuration"
    )
    # ``--provider`` MUST be registered explicitly: without it, argparse
    # abbreviation-matching silently folds ``--provider local`` into
    # ``--provider-config`` (its only registered ``--provider*`` sibling),
    # populating ``provider_config`` with a provider name. Harmless until
    # ``--provider-config`` became a path validated against the filesystem.
    #
    # ``default=SUPPRESS``: the subparser writes its default onto the SAME
    # namespace the global parser already populated, so a plain ``default=None``
    # silently discarded ``fluid --provider X apply ...`` — the run then used the
    # contract's own binding and printed a provider the operator never asked
    # for. SUPPRESS leaves the attribute alone unless the flag is given here.
    advanced_group.add_argument(
        "--provider",
        default=argparse.SUPPRESS,
        help="Override provider name (default: from contract binding)",
    )
    advanced_group.add_argument(
        "--project", help="Override project/account (default: from contract)"
    )
    advanced_group.add_argument(
        "--region", help="Override region/location (default: from contract)"
    )
    advanced_group.add_argument(
        "--provider-config", help="Path to provider-specific configuration file"
    )
    advanced_group.add_argument(
        "--state-backend",
        default=None,
        # Three lines, paid for by one off --mode: ``fluid apply --help`` stays
        # at main's 96 lines, which FLUID_LOG_LEVEL=DEBUG takes to the cap of
        # 100 (tests/test_cli_help_style.py).
        help="Remote state (s3://bucket/key or gcs://bucket/prefix). "
        "Default $FLUID_STATE_BACKEND (bucket only: keys per contract, fluid/<id>/; "
        'the flag too with --env), else local; "" forces local.',
    )
    # Once per state, after FLUID_STATE_ENCRYPTION is first set: the run reads the
    # plaintext state and writes it back encrypted (iac/encryption.py). Hidden, as
    # the help is at its line cap (tests/test_cli_help_style.py); the
    # opentofu_state_not_encrypted error that needs it names it.
    advanced_group.add_argument(
        "--migrate-state-encryption",
        action="store_true",
        default=False,
        help=argparse.SUPPRESS,
    )
    # Once per environment, when state kept before environments had a location of their own
    # exists and this run's own location holds none: which environment owns the old state
    # (iac/state_migration.py). Hidden for the same reason; the state_env_owner_unknown
    # error that needs it names it.
    advanced_group.add_argument(
        "--state-owner-env",
        metavar="ENV",
        default=None,
        help=argparse.SUPPRESS,
    )

    p.set_defaults(cmd=COMMAND, func=run)


def _actions_from_source(
    *,
    contract: Dict[str, Any],
    provider,
    logger: logging.Logger,
    plan_data: Optional[Dict[str, Any]] = None,
    mode: Optional[str] = None,
):
    """Resolve the actions simple mode dispatches, from what the gates checked.

    ``contract`` is the contract the pre-apply gate validated and
    ``plan_data`` the digest-verified ``plan.json`` (``None`` for a contract
    source), both loaded once by ``run()``. Nothing here opens a file: it
    used to read the source a second time, so a file rewritten after the
    gates was what ran (TOCTOU).

    For a plan, the actions are its recorded ``actions``. A destructive mode
    (``replace`` / ``replace-and-build``) instead re-plans ``contract``, the
    plan's verified embedded copy, with the provider's native planner. So does
    the local provider in every mode: ``fluid plan`` records abstract ops
    (``provisionDataset``, ``scheduleTask``) it cannot dispatch, and it used to
    answer them by deriving ONE SQL action from the contract (the first build's
    SQL into the first expose's file), whatever else the plan held. Planned
    like the contract file, each build lands in the expose its ``outputs`` name.

    For a contract, a provider with a ``plan()`` method (like AwsProvider,
    GcpProvider) generates service-level actions it can dispatch (e.g.
    ``s3.ensure_bucket``, ``glue.ensure_table``). For other providers, or
    when no planner is available, the 0.7.1 ProviderActionParser infers
    high-level actions (``provisionDataset``, etc.).

    The optional ``mode`` argument is forwarded to provider planners that
    accept it so destructive modes (``replace`` / ``replace-and-build``)
    can emit CREATE OR REPLACE + a pre-flight CLONE snapshot. Providers
    that don't accept ``mode`` (older signatures) fall back to the
    mode-less call.
    """
    if plan_data is not None:
        # When a destructive mode is in play, re-translate the embedded
        # contract via the provider's native planner so the actions are
        # CTAS-shaped + carry the pre-flight CLONE. Without this, the
        # abstract ``provisionDataset`` / ``scheduleTask`` actions baked into
        # plan.json would dispatch via the abstract handler which only emits
        # ``INSERT INTO`` regardless of mode.
        is_destructive = (mode or "").lower() in ("replace", "replace-and-build")
        is_local = getattr(provider, "name", None) == "local"
        if (
            contract
            and (is_destructive or is_local)
            and hasattr(provider, "plan")
            and callable(getattr(provider, "plan", None))
        ):
            try:
                native_actions = provider.plan(contract, mode=mode)
            except FluidUserError:
                raise  # a refusal (an unresolved build output, say), not a planner failure
            except Exception as exc:  # noqa: BLE001
                if is_local:
                    from fluid_build.observability.secret_redactor import redact_secret_text

                    # No fallback to the recorded actions: the local provider would
                    # answer them by deriving its own SQL, which is what this avoids.
                    raise CLIError(
                        1,
                        "apply_local_plan_failed",
                        {"error": redact_secret_text(str(exc), short_values=False)},
                    ) from exc
                if not isinstance(exc, TypeError):
                    logger.warning(
                        "plan_retranslation_failed: falling back to recorded actions (%s)",
                        exc,
                    )
                native_actions = None
            if native_actions:
                logger.info(
                    "plan_retranslated_for_mode mode=%s actions=%d",
                    mode,
                    len(native_actions),
                )
                return native_actions
        return plan_data.get("actions", [])

    # Prefer provider.plan() when available — it generates service-level
    # actions (s3.*, glue.*, athena.*) that the provider's apply() can dispatch.
    if hasattr(provider, "plan") and callable(getattr(provider, "plan", None)):
        try:
            try:
                actions = provider.plan(contract, mode=mode)
            except TypeError:
                # Provider's plan() doesn't accept ``mode``; fall back so
                # older providers still work.
                actions = provider.plan(contract)
            if actions:
                logger.info(f"Provider planner generated {len(actions)} actions")
                return actions
        except FluidUserError:
            raise  # a refusal the provider named: the action parser must not paper over it
        except Exception as e:
            if getattr(provider, "name", None) == "local":
                from fluid_build.observability.secret_redactor import redact_secret_text

                # As for a plan.json: the parser's abstract actions would be answered by the
                # local provider running the primary build only, whatever else the contract has.
                raise CLIError(
                    1,
                    "apply_local_plan_failed",
                    {"error": redact_secret_text(str(e), short_values=False)},
                ) from e
            logger.warning(f"Provider planner failed ({e}), falling back to action parser")

    # Fallback: use 0.7.1 ProviderActionParser (high-level actions)
    try:
        from ..forge.core.provider_actions import ProviderActionParser

        parser = ProviderActionParser(logger)
        provider_actions = parser.parse(contract)

        if provider_actions:
            # Stamp each action with the CURRENT latest bundled schema
            # version rather than a hardcoded literal. When the schema
            # ships 0.8.x, the metadata tracks it automatically.
            from fluid_build.schema_manager import SchemaManager

            latest_version = SchemaManager.latest_bundled_version()
            logger.info(
                f"Parsed {len(provider_actions)} provider actions (schema {latest_version})"
            )
            return [
                {
                    "op": action.action_type.value,
                    "action_id": action.action_id,
                    "provider": action.provider,
                    "params": action.params,
                    "depends_on": action.depends_on,
                    "metadata": {"type": "provider_action", "version": latest_version},
                }
                for action in provider_actions
            ]
    except ImportError:
        logger.debug("Provider action parser not available")

    # Final fallback
    return [{"op": "ensure_dataset"}, {"op": "ensure_table"}]


def _resolve_bundle_path(plan_data: Dict[str, Any], args, logger: logging.Logger):
    """Locate the .tgz bundle a plan.json was generated against.

    Returns ``None`` when the plan declares no ``bundleDigest`` (a raw
    plan with no bundle to pin). When a ``bundleDigest`` IS present and no
    bundle can be located, this still returns ``None`` — and
    ``verify_plan_binding`` then fails closed with ``bundle-missing``.
    """
    if not plan_data.get("bundleDigest"):
        return None
    explicit = getattr(args, "bundle", None)
    if explicit:
        return Path(explicit)
    # Auto-discover a single sibling bundle next to the plan.json.
    plan_dir = Path(args.contract).resolve().parent
    candidates = sorted(plan_dir.glob("*.tgz")) + sorted(plan_dir.glob("*.tar.gz"))
    if len(candidates) == 1:
        logger.info("Auto-discovered bundle for plan-binding: %s", candidates[0])
        return candidates[0]
    if len(candidates) > 1:
        logger.warning(
            "Multiple .tgz bundles next to %s — pass --bundle to disambiguate.",
            args.contract,
        )
    return None


def _verify_plan_digests(
    plan_data: Dict[str, Any], args, logger: logging.Logger, *, bundle_path=None
) -> None:
    """Enforce the stage-7 plan-binding gate.

    "Apply consumes exact plan" check: before any DDL runs,
    recompute ``planDigest`` over the plan body and compare against the
    value stored in ``plan.json``. When the plan carries a non-empty
    ``bundleDigest``, the bundle is also re-verified — a missing bundle
    fails closed (``bundle-missing``) rather than silently skipping.
    Mismatch → ``CLIError`` with a stable ``event`` field so CI logs can
    classify the failure.

    ``--no-verify-plan-binding`` waives the check for legitimate
    emergencies (bundle unreachable during DR). The waiver is logged at
    WARNING level so audit trails show the operator made the call.

    Plans without a ``planDigest`` field are refused: legitimate plans always
    carry one. This catches both (a) plans produced by an older fluid version
    and (b) plans that had the digest stripped.

    The digests are unkeyed SHA-256, so this is integrity against accident, not
    authenticity: anyone who can write ``plan.json`` can recompute them.
    """
    if getattr(args, "no_verify_plan_binding", False):
        logger.warning(
            "--no-verify-plan-binding: plan-binding verification was SKIPPED. "
            "This is an emergency escape hatch; the apply may be running "
            "against a changed or stale plan. Make sure this is recorded "
            "in the change log."
        )
        return

    # Local import so plan_digest's own import of bundle/tarfile only loads
    # when verification actually happens (keeps cold-path tests fast).
    from ..forge.core.plan_digest import PlanBindingError, verify_plan_binding

    try:
        verify_plan_binding(plan_data, bundle_path=bundle_path)
        if bundle_path is not None:
            # The dbt projects the bundle packs: the checkout must still hold them,
            # where the build runner will read them (its anchor for a plan).
            from fluid_build._contract_loader import note_applied_bundle, resolve_source_contract

            # The plan is bound to this bundle, so a plan whose recorded checkout
            # paths are gone (planned in another job's checkout) anchors in the
            # checkout that holds it, for this check and the rest of the run. Reset
            # when the run returns (_scopes_dbt_binding).
            note_applied_bundle(Path(bundle_path))
            _bind_dbt_projects(
                read_extensions(plan_data.get("contract") or {}),
                Path(bundle_path),
                lambda: resolve_source_contract(args.contract, plan_data=plan_data),
                "the plan",
            )
        else:
            _bind_contract_plan_dbt_projects(plan_data, args, logger)
    except PlanBindingError as exc:
        # ``exc.kind`` is a ``PlanBindingError`` kind: ``bundle-mismatch``, ``plan-tamper``,
        # ``dbt-project-unbound``, ``dbt-project-missing``, ``dbt-project-changed``, ...
        # Surface it as the stable event field so CI log parsers can match.
        raise CLIError(
            1,
            f"apply_plan_digest_{exc.kind.replace('-', '_')}",
            context={"kind": exc.kind, "error": str(exc)},
        )


#: The dbt project kinds a dry run warns about instead of refusing.
_DRY_RUN_DBT_PROJECT_KINDS = ("dbt-project-unbound", "dbt-project-missing", "dbt-project-changed")


def _bind_contract_plan_dbt_projects(
    plan_data: Dict[str, Any], args, logger: logging.Logger
) -> None:
    """The dbt half of the gate for a plan made from a contract file: the files
    ``fluid plan`` recorded (:func:`_bind_plan_dbt_projects`).

    A dry run runs no dbt and uploads nothing, and the documented journey makes the
    dbt project after the plan, so it warns. A real apply refuses, whatever its mode.
    """
    from fluid_build._contract_loader import resolve_source_contract

    from ..forge.core.plan_digest import PlanBindingError

    try:
        _bind_plan_dbt_projects(
            plan_data,
            lambda: resolve_source_contract(args.contract, plan_data=plan_data),
        )
    except PlanBindingError as exc:
        if not (getattr(args, "dry_run", False) and exc.kind in _DRY_RUN_DBT_PROJECT_KINDS):
            raise
        logger.warning(
            "dry run: a real apply of this plan refuses its dbt project (%s): %s",
            exc.kind,
            exc,
        )


def _bind_plan_dbt_projects(
    plan_data: Dict[str, Any], locate: Callable[[], Tuple[Optional[Path], str]]
) -> None:
    """The dbt half of the binding for a plan made from a contract file.

    ``fluid plan`` recorded, under ``planDigest``, the files each dbt build of the
    contract reads (``dbtProjects``), or why it could not (``{"unbound": why}``).
    Every dbt build of the plan's own contract must have a bound record, its project
    must be where the dbt runner will read it (``locate`` returns the source contract
    the runner anchors at), and the files dbt reads there must be the recorded ones.
    A record for a build that is no dbt build of the contract is refused, and a
    contract with no dbt build and no record binds nothing and looks nothing up.
    Raises :class:`PlanBindingError` (``dbt-project-unbound``, ``dbt-project-missing``
    or ``dbt-project-changed``) naming paths, never file contents.

    The bound files are then set for this run, so the dbt runner checks the
    directory it is about to run again, just before dbt starts.
    """
    from fluid_build.build_runners.dbt.project_files import (
        BoundProject,
        binds_dbt_project,
        check_project,
        set_bound_projects,
        unnamed_dbt_builds,
    )
    from fluid_build.build_runners.dbt.runner import resolve_dbt_project_path
    from fluid_build.util.contract import is_databricks_job_build

    from ..forge.core.bundle import merkle_root
    from ..forge.core.plan_digest import DBT_PROJECTS_FIELD, PlanBindingError

    contract = read_extensions(plan_data.get("contract"))
    builds = {
        build.get("id"): build
        for build in (contract.get("builds") if isinstance(contract, dict) else None) or []
        if isinstance(build, dict) and isinstance(build.get("id"), str)
    }
    unnamed = unnamed_dbt_builds(contract if isinstance(contract, dict) else {})
    if unnamed:
        raise PlanBindingError(
            "dbt-project-unbound",
            f"builds[{unnamed[0]}] is a dbt build with no id, so plan.json cannot bind its "
            "project. Give it an id, re-run ``fluid plan`` and apply that plan.",
        )
    dbt_builds = sorted(i for i, b in builds.items() if binds_dbt_project(b))
    record = plan_data.get(DBT_PROJECTS_FIELD)
    record = record if isinstance(record, dict) else {}
    if not dbt_builds and not record:
        return
    retry = "Re-run ``fluid plan`` and apply that plan."
    files_of: Dict[str, Dict[str, str]] = {}
    for build_id in dbt_builds:
        entry = record.get(build_id)
        if entry is None:
            raise PlanBindingError(
                "dbt-project-unbound",
                f"plan.json binds no dbt project for build {build_id!r}: it was made before "
                f"fluid plan bound dbt projects. {retry}",
            )
        if isinstance(entry, dict) and isinstance(entry.get("unbound"), str):
            raise PlanBindingError(
                "dbt-project-unbound",
                f"fluid plan could not bind the dbt project of build {build_id!r}: "
                f"{entry['unbound']}. Fix that, re-run ``fluid plan`` and apply that plan.",
            )
        files = entry.get("files") if isinstance(entry, dict) else None
        if (
            not isinstance(files, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in files.items())
            or entry.get("digest") != merkle_root(files)
        ):
            raise PlanBindingError(
                "dbt-project-unbound",
                f"the dbt project record of build {build_id!r} in plan.json is not a file "
                f"list with its digest. {retry}",
            )
        files_of[build_id] = files
    for build_id in sorted(record):
        if build_id not in files_of:
            raise PlanBindingError(
                "dbt-project-changed",
                f"plan.json binds a dbt project for build {build_id!r}, which is not a dbt "
                "build of the contract it carries. Re-run ``fluid plan``.",
            )
    anchor, why = locate()
    bound: Dict[str, BoundProject] = {}
    for build_id, files in sorted(files_of.items()):
        if anchor is None:
            raise PlanBindingError(
                "dbt-project-missing",
                f"plan.json binds the dbt project of build {build_id!r}, and the checkout "
                f"to check it against cannot be found: plan.json {why}. Run ``fluid apply`` "
                "in the checkout ``fluid plan`` ran in.",
            )
        build = builds[build_id]
        project = resolve_dbt_project_path(anchor, dict(build))
        if project is None:
            raise PlanBindingError(
                "dbt-project-missing",
                f"build {build_id!r}: no dbt_project.yml for repository "
                f"{build.get('repository', './')!r} from {anchor.parent}, or it is outside "
                "the contract's workspace. Run ``fluid apply`` in the checkout ``fluid plan`` "
                "ran in, or restore the project.",
            )
        databricks_job = is_databricks_job_build(build)
        problem = check_project(project, files, ignore_hidden=databricks_job)
        if problem is not None:
            raise PlanBindingError(
                "dbt-project-changed",
                f"the dbt project of build {build_id!r} at {project} changed since fluid "
                f"plan: {problem}. Re-run ``fluid plan`` to bind the files as they are now, "
                "or restore them.",
            )
        bound[build_id] = BoundProject(
            build_id=build_id,
            files=dict(files),
            bundle="plan.json",
            source="plan",
            ignore_hidden=databricks_job,
        )
    set_bound_projects(bound)


def _bind_dbt_projects(
    contract: Dict[str, Any],
    bundle_path: Path,
    locate: Callable[[], Tuple[Optional[Path], str]],
    subject: str,
) -> None:
    """The dbt half of the stage-7 binding: the checkout holds the dbt code the bundle packs.

    For each build whose project the bundle packs under ``sources/dbt/<build id>/``,
    the build must be a dbt build of ``contract``, its project must be where the
    dbt runner will read it (``resolve_dbt_project_path`` from the source contract
    ``locate`` returns, where the runner anchors ``subject``), and the files dbt
    reads there must be those bytes; and a dbt build the bundle packs nothing for
    is refused too, so a bundle made before projects were packed is refused for a
    contract with a dbt build. A contract without one binds nothing, and nothing is
    looked up for it. Raises :class:`PlanBindingError` ``bundle-mismatch`` with what
    differs.

    The bound files are then set for this run, so the dbt runner checks the
    directory it is about to run again, just before dbt starts
    (``build_runners/dbt/runner.py::execute_dbt_build``).
    """
    from fluid_build.build_runners.dbt.project_files import (
        BoundProject,
        binds_dbt_project,
        set_bound_projects,
    )

    from ..forge.core.bundle import read_bundle_dbt_trees
    from ..forge.core.plan_digest import PlanBindingError

    trees = read_bundle_dbt_trees(bundle_path)
    builds = {
        build.get("id"): build
        for build in contract.get("builds") or []
        if isinstance(build, dict) and isinstance(build.get("id"), str)
    }
    unpacked = sorted(i for i, b in builds.items() if binds_dbt_project(b) and i not in trees)
    if unpacked:
        raise PlanBindingError(
            "bundle-mismatch",
            f"{bundle_path} packs no dbt project for the dbt builds {unpacked}, so their dbt "
            "code is not bound (a bundle made before fluid bundle packed dbt projects packs "
            "none). Re-run ``fluid bundle`` and ``fluid plan``.",
        )
    if not trees:
        return
    anchor, why = locate()
    bound: Dict[str, BoundProject] = {}
    for build_id, files in sorted(trees.items()):
        project = BoundProject(build_id=build_id, files=dict(files), bundle=str(bundle_path))
        _check_bound_build(builds.get(build_id), project, anchor, f"{subject} {why}")
        bound[build_id] = project
    set_bound_projects(bound)


def _check_bound_build(
    build: Optional[Dict[str, Any]], bound: Any, anchor: Optional[Path], why: str
) -> None:
    """One packed project (a ``BoundProject``) against the checkout, as
    :func:`_bind_dbt_projects` describes; ``why`` says why ``anchor`` is ``None``."""
    from fluid_build.build_runners.dbt.project_files import binds_dbt_project, check_project
    from fluid_build.build_runners.dbt.runner import resolve_dbt_project_path

    from ..forge.core.plan_digest import PlanBindingError

    build_id, files, bundle_path = bound.build_id, bound.files, bound.bundle
    if build is None or not binds_dbt_project(build):
        raise PlanBindingError(
            "bundle-mismatch",
            f"{bundle_path} packs a dbt project for build {build_id!r}, which is not a dbt "
            "build of the contract it carries. Re-run ``fluid bundle`` and ``fluid plan``.",
        )
    if anchor is None:
        raise PlanBindingError(
            "bundle-mismatch",
            f"{bundle_path} packs the dbt project of build {build_id!r}, and the checkout "
            f"to check it against cannot be found: {why}. Run ``fluid apply`` in the "
            "checkout the bundle was built from.",
        )
    project = resolve_dbt_project_path(anchor, dict(build))
    if project is None:
        raise PlanBindingError(
            "bundle-mismatch",
            f"{bundle_path} packs the dbt project of build {build_id!r} ({len(files)} files), "
            f"and there is none where the build runs it: no dbt_project.yml for repository "
            f"{build.get('repository', './')!r} from {anchor.parent}, or it is outside the "
            "contract's workspace. Run ``fluid apply`` in the checkout the bundle was "
            "built from.",
        )
    problem = check_project(project, files)
    if problem is not None:
        raise PlanBindingError(
            "bundle-mismatch",
            f"the dbt project of build {build_id!r} at {project} differs from the copy "
            f"{bundle_path} packs: {problem}. Re-run ``fluid bundle`` and ``fluid plan`` to "
            "bind the files as they are now, or restore them.",
        )


def _verify_bundle_dbt_projects(args, contract: Dict[str, Any], logger: logging.Logger) -> None:
    """``fluid apply <bundle.tgz>``: the checkout holds the dbt code the bundle packs.

    The plan-less twin of the check ``fluid apply plan.json`` runs (:func:`_bind_dbt_projects`),
    anchored where the build runner anchors a bundle (the source contract its MANIFEST
    records). ``--no-verify-plan-binding`` skips it, logged at WARNING.
    """
    from ..forge.core.plan_digest import PlanBindingError, is_bundle_path

    if not is_bundle_path(str(args.contract)):
        return
    from fluid_build._contract_loader import resolve_source_contract
    from fluid_build.build_runners.dbt.project_files import binds_dbt_project

    from ..forge.core.bundle import read_bundle_dbt_trees

    dbt_builds = [b for b in contract.get("builds") or [] if binds_dbt_project(b)]
    if not dbt_builds and not read_bundle_dbt_trees(Path(args.contract)):
        return
    if getattr(args, "no_verify_plan_binding", False):
        logger.warning(
            "--no-verify-plan-binding: the dbt projects the bundle packs were NOT checked "
            "against the checkout. Make sure this is recorded in the change log."
        )
        return
    try:
        _bind_dbt_projects(
            contract,
            Path(args.contract),
            lambda: resolve_source_contract(args.contract),
            "the bundle",
        )
    except PlanBindingError as exc:
        raise CLIError(
            1,
            f"apply_plan_digest_{exc.kind.replace('-', '_')}",
            context={"kind": exc.kind, "error": str(exc)},
        )


def _scopes_dbt_binding(fn: Callable[..., int]) -> Callable[..., int]:
    """One binding scope per ``fluid apply``: its dbt runner re-checks what its own gate bound.

    The bound files live in a context variable (``set_bound_projects``), and so does
    the bundle the plan was verified against (``applied_bundle_scope``); this resets
    both when the run returns, so a later apply in the same process starts unbound.
    """
    import functools

    @functools.wraps(fn)
    def _wrapper(args: argparse.Namespace, logger: logging.Logger) -> int:
        from fluid_build._contract_loader import applied_bundle_scope
        from fluid_build.build_runners.dbt.project_files import (
            reset_bound_projects,
            set_bound_projects,
        )

        token = set_bound_projects(None)
        try:
            with applied_bundle_scope():
                return fn(args, logger)
        finally:
            reset_bound_projects(token)

    return _wrapper


def _check_plan_mode(plan_data: Dict[str, Any], resolved_mode) -> None:
    """Refuse a ``plan.json`` applied with a mode other than the one it was made for.

    ``fluid plan x.yaml --mode X --out p.json`` records the mode it was
    generated for (``None`` = mode-unaware). ``fluid apply p.json --mode Y``
    must match it; ``amend`` and ``None`` are treated as the same additive
    default. Otherwise an additive apply would run against a plan generated
    for replace, or a build against a plan that never planned one.
    """
    recorded_mode = plan_data.get("mode")
    requested_mode_value = resolved_mode.value if resolved_mode is not None else None
    _amend_aliases = {None, "amend"}
    requested_norm = None if requested_mode_value in _amend_aliases else requested_mode_value
    recorded_norm = None if recorded_mode in _amend_aliases else recorded_mode
    if requested_norm != recorded_norm:
        raise CLIError(
            1,
            "apply_plan_mode_mismatch",
            {
                "plan_mode": recorded_mode,
                "requested_mode": requested_mode_value,
                "hint": (
                    "the plan was generated for "
                    f"mode={recorded_mode!r} but apply requested "
                    f"mode={requested_mode_value!r}. Re-run "
                    f"``fluid plan <contract> --mode {requested_mode_value}`` "
                    "to produce a mode-aware plan, or change "
                    "``--mode`` on apply to match."
                ),
            },
        )


def _refuse_env_other_than_the_plan(
    planned_env: Any, applied_env: Any, plan: Any, contract: Any = None
) -> None:
    """Refuse an ``--env`` other than the one the plan was made for, before anything runs.

    The plan digest covers the environment the plan names, so a different one named here would
    write keys the approved plan never held (prod's cost on dev's plan). So is a plan refused whose
    ``contract`` still has an entry of the environment's name, whatever environment the plan names:
    it was made without applying the entry, as releases before 0.60.0 did.
    """
    from fluid_build.loader import has_environment

    env = applied_env or planned_env
    left_out = bool(env) and isinstance(contract, dict) and has_environment(contract, str(env))
    if left_out and planned_env:
        refusal = CLIError(
            1,
            "apply_env_differs_from_plan",
            {
                "error": f"the contract in the plan still has the entry environments.{env}, so "
                "the plan was made without applying it",
                "planned": str(planned_env),
                "applied": str(applied_env or ""),
                "plan": str(plan),
            },
        )
        refusal.suggestions = list(refusal.suggestions) + [
            f"Run fluid plan again with --env {shlex.quote(str(env))}"
        ]
        raise refusal
    if not left_out and not (applied_env and planned_env and applied_env != planned_env):
        return
    made_for = f"environment {str(planned_env)!r}" if planned_env else "no environment"
    err = CLIError(
        1,
        "apply_env_differs_from_plan",
        {
            "error": f"the plan was made for {made_for} and this apply "
            f"names {str(applied_env)!r}; the plan's digest covers its environment, so "
            "another one would write keys the approved plan never held",
            "planned": str(planned_env) if planned_env else "",
            "applied": str(applied_env),
            "plan": str(plan),
        },
    )
    as_planned = f"with --env {shlex.quote(str(planned_env))}" if planned_env else "without --env"
    err.suggestions = list(err.suggestions) + [
        f"Run fluid apply {as_planned}, or run fluid plan "
        f"again with --env {shlex.quote(str(applied_env))}"
    ]
    raise err


def _load_verified_plan(args, resolved_mode, logger: logging.Logger) -> Dict[str, Any]:
    """Load ``plan.json`` and run every stage-7 plan gate on it, before anything runs.

    Returns a deep copy of the plan exactly as the digest check attested it;
    every consumer downstream (the native provider dispatch AND the build
    runner) must use this copy rather than re-reading the file, so the
    structure that drives DDL or a build is provably the one that was
    checked (TOCTOU).

    The gates, in order:

    1. plan-binding (``planDigest`` + ``bundleDigest``), see
       :func:`_verify_plan_digests`. The bundle a bound plan pins is located
       once, here (``--bundle`` or a single sibling ``.tgz``), and written
       back to ``args.bundle`` so the OpenTofu engine re-verifies against
       the SAME bundle instead of running a second, different discovery.
    2. plan/apply mode match, see :func:`_check_plan_mode`.

    Both used to run only on the native, non-build branch of ``run()``, after
    the ``needs_build`` early return, so ``--mode amend-and-build`` executed a
    tampered plan's builds while ``--mode amend`` refused the same file.
    """
    import copy as _copy

    logger.info("Loading pre-generated execution plan")
    from fluid_build._contract_loader import applied_release, note_applied_plan

    released = applied_release()
    plan_folder = Path(args.contract).resolve().parent
    try:
        if released is not None and released.reread is not None:
            # ``fluid apply RELEASE_DIR``: the plan and bundle copies are read again against the
            # verified bytes, and the plan is parsed from exactly those.
            plan_data = json.loads(released.reread())
        else:
            plan_data = read_json(args.contract)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        # A typed exit 1, as before these gates moved here; letting it escape
        # made a truncated or non-UTF-8 plan.json an "unhandled exception".
        raise CLIError(
            1, "apply_plan_unreadable", {"path": str(args.contract), "error": str(exc)}
        ) from exc
    if not isinstance(plan_data, dict):
        raise CLIError(
            1,
            "apply_plan_unreadable",
            {"path": str(args.contract), "error": "plan.json root is not an object"},
        )
    bundle_path = _resolve_bundle_path(plan_data, args, logger)
    try:
        _verify_plan_digests(plan_data, args, logger, bundle_path=bundle_path)
    except Exception as exc:
        if released is None:
            raise
        from fluid_build.cli import _apply_release

        if not isinstance(exc, _apply_release.UNREADABLE):
            raise
        # The bundle copy was replaced after it was pinned and no longer reads as an archive.
        raise _apply_release.unreadable_copy("the unpacked release's bundle.tgz", exc) from None
    if bundle_path is not None and not getattr(args, "bundle", None):
        args.bundle = str(bundle_path)
    # The environment the plan was made for, now the bundle is known: the keys apply writes name
    # the one the approved plan.json names (``--env``, else the bundle's, else the plan's own).
    plan_meta = plan_data.get("contract_metadata")
    planned_env = plan_meta.get("env") if isinstance(plan_meta, dict) else None
    applied_env = _applied_env_of(args)
    _refuse_env_other_than_the_plan(
        planned_env, applied_env, args.contract, plan_data.get("contract")
    )
    if planned_env:
        set_environment(planned_env)
    else:
        # The approved plan names no environment, so the block it carries lists no fluid_env.
        # Writing one now would tag resources with a key the reviewed plan never showed.
        set_environment(None)
        if applied_env:
            cprint(
                f"  --env {applied_env} selects the overlay only: the plan names no environment, "
                "so apply writes no fluid_env key (the keys match the approved plan)."
            )
    verified_plan_data = _copy.deepcopy(plan_data)
    _check_plan_mode(verified_plan_data, resolved_mode)
    # From here on every reader of this run's plan gets the accepted one, never the file again.
    note_applied_plan(args.contract, plan_folder, plan_data)
    _report_describes(plan_data)
    return verified_plan_data


def _report_describes(plan_data: Dict[str, Any]) -> None:
    """Tell the report of the run which contract the accepted plan holds."""
    from fluid_build.cli._apply_cc_report import current_report

    report = current_report()
    if report is not None:
        report.describe(plan_data.get("contract"))


def _managed_actions(plan_actions: Any, streaming: Any) -> list[Any]:
    """The actions of a plan that belong to the managed Flink builds, told apart by provider."""
    providers = {artifact.provider for artifact in streaming}
    return [a for a in plan_actions or [] if isinstance(a, dict) and a.get("provider") in providers]


def _gate_managed_plan_binding(
    verified_plan_data: Optional[Dict[str, Any]], streaming: Any, *, mixed: bool
) -> None:
    """A bound plan's managed actions must be the ones the contract compiles to now.

    A mixed plan holds the other engines' actions as well; the plan and bundle digests,
    checked when the plan was loaded, cover those, so only the managed subset is compared.
    """
    if verified_plan_data is None:
        return
    actions = verified_plan_data.get("actions")
    if mixed:
        actions = _managed_actions(actions, streaming)
    if actions != [artifact.plan_action(step) for step, artifact in enumerate(streaming, 1)]:
        raise CLIError(
            1,
            "apply_streaming_artifact_mismatch",
            {"error": "Compiled streaming resources differ from the bound plan; regenerate it"},
        )


def _read_config_override(args: argparse.Namespace) -> Any:
    """``--config-override`` as JSON; an invalid text is a refusal with exit code 2."""
    try:
        return json.loads(args.config_override)
    except json.JSONDecodeError as exc:
        error = CLIError(
            2,
            "invalid_config_override",
            {"error": str(exc), "config_override": args.config_override},
        )
        error.message = "Invalid --config-override JSON"
        raise error from exc


def _confirm_mixed_apply(
    args: argparse.Namespace, streaming: Any, resolved_mode: Any, logger: logging.Logger
) -> bool:
    """One confirmation before either half of a mixed contract is touched.

    The managed builds and the engines each ask for nothing of their own once this has
    been answered: a user who declines gets nothing deployed. Not asked with ``--yes``, a
    dry run, no terminal, or a ``--build-id`` that leaves one half out (that half alone
    runs as it always has). The managed half is applied first, as before: a managed job
    reads a topic, and an engine's build reads its output, never the other way round.
    """
    selected = getattr(args, "build_id", None)
    managed_ids = {artifact.build_id for artifact in streaming}
    if selected:
        return True  # one half only: it asks for itself, or for nothing, as it always did
    if args.yes or args.dry_run or not os.isatty(0):
        return True
    lines = [
        f"  - managed Flink build {artifact.build_id} ({artifact.target}): deployed or replaced"
        for artifact in streaming
    ]
    lines.append("  - every other build and expose of the contract: applied by its engine")
    from fluid_build.forge.core.apply_modes import ApplyMode, is_destructive

    if isinstance(resolved_mode, ApplyMode) and is_destructive(resolved_mode):
        # The engine's own preview, which names the tables it drops, is skipped once this is
        # answered, so the risk is said here.
        lines.append(
            f"  WARNING: --mode {resolved_mode.value} can drop or replace the tables the "
            "engines write; the managed builds are not affected"
        )
    text = (
        "This contract has managed Flink builds beside other work. One apply will:\n"
        + "\n".join(lines)
        + f"\n({len(managed_ids)} managed, then the rest; the engines' own preview is skipped.)"
    )
    if RICH_AVAILABLE:
        console = Console()
        console.print(f"\n{text}")
        answered = confirm_action("\nProceed with both?", default=False, console=console)
    else:
        logger.info(text)
        answered = input("Proceed with both? [y/N]: ").strip().lower() in ["y", "yes"]
    if not answered:
        logger.info("Operation cancelled: nothing was deployed or applied")
        return False
    args.yes = True  # asked once: the engines' own prompt must not ask a second time
    return True


def _apply_managed_half(
    args: argparse.Namespace,
    source_contract: Dict[str, Any],
    streaming: Any,
    verified_plan_data: Optional[Dict[str, Any]],
    resolved_mode: Any,
    dry_run: bool,
    logger: logging.Logger,
) -> Optional[int]:
    """Reconcile the managed builds of a mixed contract; None means go on to the engines.

    ``--build-id`` of a managed build reconciles that build alone and ends the run; any
    other id goes to the engines alone, with no reconcile. If the reconcile fails the run
    stops here, so the other half is never applied after a half that did not land.
    """
    from fluid_build.streaming.runtime import reconcile

    managed_ids = {artifact.build_id for artifact in streaming}
    selected = getattr(args, "build_id", None)
    if verified_plan_data is not None:
        # The engines must not see actions of a provider they do not run.
        providers = {artifact.provider for artifact in streaming}
        rest = [
            a
            for a in verified_plan_data.get("actions") or []
            if not (isinstance(a, dict) and a.get("provider") in providers)
        ]
        shift = len(verified_plan_data.get("actions") or []) - len(rest)
        for action in rest:
            if isinstance(action, dict) and isinstance(action.get("step"), int):
                action["step"] -= shift
        verified_plan_data["actions"] = rest
        verified_plan_data["total_actions"] = len(rest)
    if selected and selected not in managed_ids:
        return None
    hook_rc = _run_apply_hooks_for_source(args, source_contract, logger)
    if hook_rc:
        return hook_rc
    try:
        results = reconcile(
            source_contract,
            mode=resolved_mode.value,
            dry_run=dry_run,
            build_id=selected if selected else None,
            workspace=_spark_workspace(args, verified_plan_data),
        )
    except (ValueError, OSError) as exc:
        raise CLIError(
            1,
            "apply_streaming_failed",
            {
                "error": str(exc),
                "not_applied": (
                    "the rest of the contract was not applied, because the managed Flink "
                    "reconcile failed first"
                ),
            },
        ) from exc
    for result in results:
        cprint(
            f"Flink {result['build']}: {result['status']} (delivery requires fluid verify)",
            markup=False,
        )
    return 0 if selected else None


def _check_build_id_mode(build_id: Optional[str], resolved_mode) -> None:
    """``--build-id`` filters the build phase, so it needs a mode that has one, or
    ``reconcile``, where it names the stream to keep running.

    With ``amend`` / ``replace`` / ``create-only`` / ``dry-run`` there is no
    build to filter: the flag used to be accepted and silently dropped, so an
    operator who asked for one build got a DDL-only apply and exit 0. Refuse
    it instead of guessing, and never let it change the mode.
    """
    from fluid_build.forge.core.apply_modes import is_reconcile, needs_build

    # argparse hands over ``str`` or ``None``; anything else is not an
    # operator-supplied id (``parse_mode`` treats non-strings the same way).
    if (
        isinstance(build_id, str)
        and build_id
        and not needs_build(resolved_mode)
        and not is_reconcile(resolved_mode)
    ):
        raise CLIError(
            1,
            "apply_build_id_requires_build_mode",
            {
                "build_id": build_id,
                "mode": resolved_mode.value,
                "hint": (
                    "--build-id selects which build runs, and --mode "
                    f"{resolved_mode.value} runs no build. Pass --mode amend-and-build "
                    "(or replace-and-build) to run that build, --mode reconcile to keep "
                    "that stream running, or drop --build-id."
                ),
            },
        )


def _warn_on_federated_consumes_drift(
    args: argparse.Namespace, contract: Dict[str, Any], logger: logging.Logger
) -> None:
    """The cross-mesh federation digest gate (stage-7 apply gate), warn-only.

    Called once from ``run()`` above the engine dispatch, so it covers every
    engine: it used to sit below the OpenTofu branch and the build modes'
    early returns, so ``upstreamDigest`` drift was only ever reported for the
    native engine's contract-file route.
    """
    # --- Cross-mesh federation digest gate (stage-7 apply gate) ---
    # When ``consumes[]`` declares an ``upstreamWorkspace``, the
    # federation validator fetches the live upstream digest and
    # compares it against the pinned ``upstreamDigest``.
    #
    # This WARNS, it does not abort. Unlike the plan-binding gate --
    # which compares two artifacts we produced ourselves and so can
    # only disagree if one was tampered with -- this gate's verdict
    # depends on somebody else's registry being up and honest. A hard
    # failure would mean another team's git server going down blocks
    # our production applies, and the first thing anyone would reach
    # for is ``--no-verify-federation``, permanently. A warning that
    # names the workspace keeps the signal and keeps the escape hatch
    # unused. Enforcement becomes reasonable once the fetch path has
    # a track record; the payload shape below is already the one an
    # enforcing version would raise with.
    if not getattr(args, "no_verify_federation", False):
        fed_violations = []
        try:
            from fluid_build.forge.federation import validate_federated_consumes

            fed_violations = validate_federated_consumes(contract, workspace_root=Path.cwd())
        except Exception as exc:  # noqa: BLE001 - gate must never break apply
            # Reaching here means the validator itself failed, not
            # that an upstream was unreachable (that is a violation
            # row, below). A contract with no federated consumes
            # returns an empty list without raising, and an absent
            # ``federation/upstreams.yaml`` loads as an empty
            # manifest -- so neither of the two normal quiet cases
            # lands here, and this is worth saying out loud rather
            # than swallowing at DEBUG the way it used to be.
            logger.warning(
                "federation_gate_error: the federated-consumes check could not "
                "run (%s: %s). consumes[] pins were NOT verified for this apply.",
                type(exc).__name__,
                exc,
            )
        if fed_violations:
            # Stable, machine-parseable payload mirroring
            # PlanBindingError's contract so CI templates can match
            # both gates with one regex.
            # Count by kind rather than picking two out of five:
            # "unpinned", "unknown-workspace" and "not-wired" are
            # violations too, and a summary that counts only drift
            # and unreachability reports "0 drifted, 0 unreachable"
            # while listing N findings.
            counts: Dict[str, int] = {}
            for v in fed_violations:
                counts[v.kind] = counts.get(v.kind, 0) + 1
            breakdown = ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
            payload = {
                "kind": "upstream-mismatch",
                "violations": [
                    {
                        "consume_index": v.consume_index,
                        "upstream_workspace_id": v.upstream_workspace_id,
                        "upstream_product_id": v.upstream_product_id,
                        "expected_digest": v.expected_digest,
                        "actual_digest": v.actual_digest,
                        "reason": v.reason,
                        "violation_kind": v.kind,
                    }
                    for v in fed_violations
                ],
                "first_violation": fed_violations[0].reason,
                "counts_by_kind": counts,
                "drift_count": counts.get("drift", 0),
                "unreachable_count": counts.get("unreachable", 0),
            }
            logger.warning(
                "apply_consumes_drift: %d federated consumes[] %s could not "
                "be confirmed in sync (%s). Applying anyway. Details: %s",
                len(fed_violations),
                "entry" if len(fed_violations) == 1 else "entries",
                breakdown,
                json.dumps(payload, sort_keys=True),
            )
            for v in fed_violations:
                logger.warning(
                    "  consumes[%d] %s/%s [%s]: %s",
                    v.consume_index,
                    v.upstream_workspace_id,
                    v.upstream_product_id,
                    v.kind,
                    v.reason,
                )
    else:
        logger.warning(
            "--no-verify-federation: federation digest gate was SKIPPED. "
            "Federated consumes[] entries with drifted upstreams will "
            "apply against stale data. Make sure this is recorded in "
            "the change log."
        )


def _run_reconcile_mode(
    args: argparse.Namespace,
    logger: logging.Logger,
    *,
    start_time: float,
    build_id: Optional[str],
    dry_run: bool,
) -> int:
    """``fluid apply --mode reconcile``: keep the contract's always-on Spark streams running
    with the config the last apply deployed (``cli/_spark_apply.py::reconcile_only``).

    It runs no ``tofu``, no DDL and no build, and takes no plan: a ``plan.json`` is refused,
    and the contract goes through the same schema gate, ``--build-id`` check and apply-time
    hooks as any apply before a stream is looked at.

    Raises:
        CLIError: ``apply_reconcile_needs_contract``, or a gate's error.
    """
    if str(args.contract or "").endswith(".json"):
        raise CLIError(
            1,
            "apply_reconcile_needs_contract",
            {
                "path": str(args.contract),
                "hint": (
                    "--mode reconcile applies no plan: it reads the contract, what the last "
                    "fluid apply deployed and how the runs are doing. Pass the contract "
                    "(contract.fluid.yaml)."
                ),
            },
        )
    try:
        contract = _load_apply_source(args, None, logger)
        # Reconcile writes no file, so the local Iceberg refusal is not its to make.
        _gate_contract_for_apply(contract, logger, local_iceberg=False, sql=False, dbt=False)
        _gate_selected_build_for_apply(contract, build_id)
        from fluid_build.cli._run_placement import check_run_placement, written_by_jobs

        streams = written_by_jobs(contract, build_id=build_id, streams_only=True)
        check_run_placement(contract, logger, module=None, written=streams)
        _ask_whose_default_bucket(
            contract, only=_spark_exposes(contract), writes=True, creates=False, dry_run=dry_run
        )
    except CLIError as exc:
        _log_apply_failure(logger, start_time, exc)
        raise
    hook_rc = _run_apply_hooks_for_source(args, contract, logger)
    if hook_rc:
        return hook_rc
    from fluid_build.cli import _spark_apply as _spark
    from fluid_build.observability.run_id import get_or_create_run_id

    ask = None if args.yes or dry_run or not os.isatty(0) else _confirm_reconcile
    return _spark.reconcile_only(
        contract,
        logger,
        build_id=build_id,
        dry_run=dry_run,
        workspace=_spark_workspace(args, None),
        confirm=ask,
        run_id=get_or_create_run_id(),
    )


def _spark_exposes(contract: Mapping[str, Any]) -> FrozenSet[str]:
    """The exposes that the contract's Spark runs write or maintain: all of them for a build that
    names no output, or when its Spark builds cannot be read, which the compile reports."""
    from fluid_build.build_runners.spark._desired import spark_builds

    exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    every = frozenset(str(e.get("exposeId")) for e in exposes)
    try:
        builds = spark_builds(contract)
    except ValueError:
        return every
    if any(not build.get("outputs") for build in builds):
        return every
    written = {str(output) for build in builds for output in build["outputs"]}
    blocks = {str(e.get("exposeId")): (e.get("iceberg") or {}).get("maintenance") for e in exposes}
    # Glue's own optimizers run without forge.
    maintained = {name for name, b in blocks.items() if b and b.get("backend", "spark") == "spark"}
    return every & (written | maintained)


def _exposes_on(contract: Mapping[str, Any], cloud: Any) -> FrozenSet[str]:
    """The exposes on ``cloud``: one of them can name a bucket in S3 too, as Tableflow's does."""
    from fluid_build.iac.provider_match import canonical_cloud, is_cloud

    exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    named = canonical_cloud(cloud)
    return frozenset(str(e.get("exposeId")) for e in exposes if is_cloud(e.get("binding"), named))


def _leaves_aws_alone(args: Any) -> bool:
    """Whether ``--provider`` names another cloud. Without it the contract has one cloud, and one
    without AWS has no table there to ask about."""
    from fluid_build.iac.provider_match import canonical_cloud

    requested = getattr(args, "provider", None) or "auto"
    return requested != "auto" and canonical_cloud(requested) != "aws"


def _ask_whose_default_bucket(
    contract: Mapping[str, Any],
    *,
    dry_run: bool,
    writes: bool = False,
    builds: bool = False,
    creates: bool = True,
    only: Optional[FrozenSet[str]] = None,
    applied: Optional[FrozenSet[str]] = None,
) -> None:
    """``cli/_default_bucket.py::check_default_bucket``, before anything is created or started. A
    contract with no table there asks nothing. ``writes``: the mode loads data, ``builds``: it
    runs the builds; a Spark build writes whatever the mode, as every apply starts it. ``creates``:
    the mode runs OpenTofu, which creates the buckets the contract names. ``only``: the exposes that
    the mode touches, ``applied``: the ones of the cloud that OpenTofu applies."""
    from fluid_build.cli._default_bucket import check_default_bucket

    check_default_bucket(
        contract,
        only=only,
        writes=writes or _spark_exposes(contract),
        builds=builds,
        creates=creates,
        applied=applied,
        preview=dry_run,
    )


def _check_where_it_writes(
    args: Any,
    contract: Dict[str, Any],
    logger: logging.Logger,
    *,
    opentofu: bool,
    builds: bool,
    build_id: Optional[str],
    job_first: bool,
    plan: Optional[Mapping[str, Any]],
) -> None:
    """Ask the sovereignty policy about every place the engines of this run write, before a hook,
    a question, a job or a build (``cli/_run_placement.py``)."""
    if not contract.get("sovereignty"):
        return
    from fluid_build._build_region import build_name
    from fluid_build.cli._run_placement import (
        builds_that_run,
        check_run_placement,
        with_a_profile_of_their_own,
        written_by_builds,
        written_by_jobs,
        written_here,
    )

    module = record = None
    if opentofu:
        from fluid_build.cli._apply_opentofu_engine import module_cloud
        from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD

        module = module_cloud(args, logger, contract)
        saved = plan.get(TOFU_PLAN_FIELD) if plan is not None else None
        record = saved if isinstance(saved, Mapping) else None  # its shape is the engine's to check
    written: Optional[FrozenSet[str]]
    if builds:
        written = written_by_builds(contract, build_id=build_id)
    elif opentofu:
        written = written_by_jobs(contract, build_id=build_id)
    else:
        written = written_here(contract)
    run = builds_that_run(contract, build_id=build_id) if builds else []
    own_profile = with_a_profile_of_their_own(run, _spark_workspace(args, plan)) if run else []
    check_run_placement(
        contract,
        logger,
        module=module,
        written=written,
        job_first=job_first,
        plan=record,
        builds=[build_name(contract, build) for build in run],
        own_profile=[build_name(contract, build) for build in own_profile],
    )
    if module and job_first:
        from fluid_build.cli._apply_opentofu_engine import refuse_module_before_a_job

        refuse_module_before_a_job(args, logger, contract, module)


def _check_expose_id_mode(expose_id: Optional[str], resolved_mode) -> None:
    """``--expose-id`` names the table ``--mode maintain`` maintains; any other mode has no
    use for it, and taking it silently would run something the operator did not ask for."""
    from fluid_build.forge.core.apply_modes import is_maintain

    if isinstance(expose_id, str) and expose_id and not is_maintain(resolved_mode):
        raise CLIError(
            1,
            "apply_expose_id_requires_maintain_mode",
            {
                "expose_id": expose_id,
                "mode": resolved_mode.value,
                "hint": (
                    "--expose-id names the Iceberg table --mode maintain maintains. Pass "
                    "--mode maintain, or drop --expose-id."
                ),
            },
        )


def _run_maintain_mode(
    args: argparse.Namespace,
    logger: logging.Logger,
    *,
    start_time: float,
    expose_id: Optional[str],
    dry_run: bool,
) -> int:
    """``fluid apply --mode maintain``: run an Iceberg table's maintenance (backend spark) once,
    with the job config the last apply deployed (``cli/_spark_apply.py::maintain_only``).

    Like ``--mode reconcile`` it runs no ``tofu``, no DDL and no build, and takes no plan: a
    ``plan.json`` is refused, and the contract goes through the same schema gate and apply-time
    hooks as any apply before a run is started.

    Raises:
        CLIError: ``apply_maintain_needs_contract``, or a gate's error.
    """
    if str(args.contract or "").endswith(".json"):
        raise CLIError(
            1,
            "apply_maintain_needs_contract",
            {
                "path": str(args.contract),
                "hint": (
                    "--mode maintain applies no plan: it reads the contract and the job config "
                    "the last fluid apply deployed. Pass the contract (contract.fluid.yaml)."
                ),
            },
        )
    try:
        contract = _load_apply_source(args, None, logger)
        _gate_contract_for_apply(contract, logger, local_iceberg=False, sql=False, dbt=False)
        from fluid_build.cli._run_placement import note_maintained_placement

        note_maintained_placement(contract, logger, expose_id=expose_id)
        _ask_whose_default_bucket(
            contract, only=_spark_exposes(contract), writes=True, creates=False, dry_run=dry_run
        )
    except CLIError as exc:
        _log_apply_failure(logger, start_time, exc)
        raise
    hook_rc = _run_apply_hooks_for_source(args, contract, logger)
    if hook_rc:
        return hook_rc
    from fluid_build.cli import _spark_apply as _spark
    from fluid_build.observability.run_id import get_or_create_run_id

    # As reconcile asks: at a terminal, before a run that may delete rows and files (--yes and
    # the maintenance DAG, which passes it, skip the question).
    ask = None if args.yes or dry_run or not os.isatty(0) else _confirm_reconcile
    return _spark.maintain_only(
        contract,
        logger,
        expose_id=expose_id,
        dry_run=dry_run,
        workspace=_spark_workspace(args, None),
        run_id=get_or_create_run_id(),
        confirm=ask,
    )


def _confirm_reconcile(question: str) -> bool:
    """Ask on the terminal before ``--mode reconcile`` starts or cancels a run, or ``--mode
    maintain`` starts one (``--yes`` skips it, as it skips apply's own prompt). An empty or closed input is a no; Ctrl-C
    stops the command, as it stops any apply."""
    prompt = f"{question} [y/N]: "
    try:
        if RICH_AVAILABLE:
            from rich.markup import escape

            # The question quotes a run's failure, which the runtime reports: never markup.
            answer = Console().input(escape(prompt))
        else:
            answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _skipped_count(result: dict) -> int:
    """The actions the provider reported but did not run (``results[*].skipped``)."""
    results = result.get("results")
    if not isinstance(results, list):
        return 0
    return sum(1 for r in results if isinstance(r, dict) and r.get("skipped"))


def _render_apply_result(
    *,
    success: bool,
    no_outputs: bool,
    result: dict,
    output_count: int,
    start_time: float,
    logger: logging.Logger,
) -> None:
    """Render the simple-mode apply result — Rich panels when available, else logs.

    Pure presentation extracted verbatim from ``run``: it only reads the
    already-computed ``result`` and prints/logs, so it can affect *what is
    displayed*, never the deployment itself.
    """
    # Show results
    if RICH_AVAILABLE:
        console = Console()
        if success and not no_outputs:
            # Success panel
            console.print("\n[green]✅ Data product deployed successfully[/green]")

            # Summary table
            summary_table = Table(show_header=False, box=None)
            summary_table.add_column("Metric", style="cyan")
            summary_table.add_column("Value", style="white")

            if "applied" in result:
                summary_table.add_row("Actions Applied", str(result["applied"]))
            if _skipped_count(result):
                summary_table.add_row("Actions Skipped", str(_skipped_count(result)))

            total_time = time.time() - start_time
            summary_table.add_row("Duration", f"{total_time:.2f}s")

            if output_count > 0:
                summary_table.add_row("Files Generated", str(output_count))

            console.print(summary_table)

            # Show output files
            if "results" in result:
                for r in result["results"]:
                    if r.get("status") == "ok" and "written" in r:
                        for path in r["written"]:
                            console.print(f"  📁 [cyan]{path}[/cyan]")
        elif no_outputs:
            # Honest "ran but did nothing useful" panel.
            console.print("\n[yellow]⚠️  Apply ran but produced no output files.[/yellow]")
            if "applied" in result:
                console.print(f"  [dim]Actions applied: {result['applied']}[/dim]")
            console.print(
                "  [dim]This usually means the contract uses an "
                "engine the active provider doesn't yet materialise "
                "(e.g. dlt acquisition on the local provider). "
                "Try a different provider with `--provider <name>` "
                "or fix the contract's engine choice.[/dim]"
            )
        else:
            error_msg = result.get("error", "Unknown error")
            console.print(literal_error_text(f"\n❌ Deployment failed: {error_msg}", "red"))

            # Show individual action errors
            if "results" in result:
                console.print("\n[bold]Action Errors:[/bold]")
                for i, r in enumerate(result["results"]):
                    if r.get("status") == "error":
                        console.print(
                            Text.assemble(
                                f"  {i + 1}. ",
                                ("✗", "red"),
                                literal_error_text(
                                    f" {r.get('op', 'unknown')}: {r.get('error', 'no details')}"
                                ),
                            )
                        )
    else:
        if success and not no_outputs:
            logger.info("✅ Data product deployed successfully")
            if "applied" in result:
                logger.info(f"Applied {result['applied']} action(s)")
            if _skipped_count(result):
                logger.info(f"Skipped {_skipped_count(result)} action(s)")
        elif no_outputs:
            logger.warning("⚠️  Apply ran but produced no output files.")
            if "applied" in result:
                logger.info(f"Actions applied: {result['applied']}")
        else:
            error_msg = result.get("error", "Unknown error")
            logger.error(f"❌ Deployment failed: {error_msg}")


def _write_apply_report(
    *,
    args,
    contract: dict,
    result: dict,
    success: bool,
    execution_id: str,
    total_time: float,
    logger: logging.Logger,
) -> None:
    """Write the simple-mode HTML/JSON execution report when ``--report`` is set.

    Extracted verbatim from ``run``; self-contained and already wrapped in its
    own try/except, so a report-write failure never fails the apply.
    """
    # Generate report if requested (simple mode)
    if hasattr(args, "report") and args.report:
        try:
            from fluid_build.util.own_files import write_text

            report_path = Path(args.report)

            report_format = getattr(args, "report_format", "html")
            contract_name = contract.get("name") or contract.get("id") or "Unknown"
            applied_count = result.get("applied", 0)
            failed_count = result.get("failed", 0)

            if report_format == "html":
                from html import escape

                # The name is contract text and the id may come from the environment: both
                # are shown as text, never read as markup.
                shown_name = escape(str(contract_name), quote=True)
                shown_id = escape(str(execution_id), quote=True)
                html_content = f"""<!DOCTYPE html>
<html>
<head>
    <title>FLUID Apply Report</title>
    <style>
        body {{ font-family: Arial, sans-serif; margin: 40px; }}
        .header {{ background: #1f2937; color: white; padding: 20px; border-radius: 8px; }}
        .metrics {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; margin: 20px 0; }}
        .metric {{ background: #f8fafc; padding: 15px; border-radius: 8px; border-left: 4px solid #3b82f6; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>FLUID Apply Report</h1>
        <p>Contract: {shown_name}</p>
        <p>Execution ID: {shown_id}</p>
        <p>Status: {"Success" if success else "Failed"}</p>
    </div>
    <div class="metrics">
        <div class="metric"><h3>Actions Applied</h3><p>{applied_count}</p></div>
        <div class="metric"><h3>Failed</h3><p>{failed_count}</p></div>
        <div class="metric"><h3>Duration</h3><p>{total_time:.2f}s</p></div>
        <div class="metric"><h3>Mode</h3><p>Simple</p></div>
    </div>
</body>
</html>"""
                write_text(report_path, html_content)
            elif report_format == "json":
                import json as json_mod

                write_text(
                    report_path,
                    json_mod.dumps(
                        {
                            "execution_id": execution_id,
                            "contract": contract_name,
                            "success": success,
                            "applied": applied_count,
                            "failed": failed_count,
                            "duration_seconds": round(total_time, 2),
                            "mode": "simple",
                        },
                        indent=2,
                    ),
                )

            logger.info(f"📄 Execution report generated: {report_path}")
        except Exception as e:
            logger.warning(f"Failed to generate report: {e}")


#: How many unsupported platform fields ``apply_platform_unsupported`` names.
_PLATFORMS_SHOWN = 10


#: A platform a contract declares: (field, provider key, written or run outside forge-cli).
_Declared = Tuple[str, str, bool]


def _declared_platforms(contract: Dict[str, Any]) -> Tuple[List[_Declared], List[_Declared]]:
    """Each expose's ``binding.platform`` and each build's
    ``execution.runtime.platform``, spelled as ``providers._normalize_name``
    spells a registry key, each with whether something outside forge-cli writes
    that expose (a job, or a producer the expose declares) or is that build."""
    from fluid_build.util.contract import (
        get_expose_id,
        is_externally_run_build,
        written_outside_forge,
    )

    def _key(platform: Any) -> str:
        from fluid_build.providers import resolve_retired_platform

        # ``redshift`` (retired as a provider) is served by its successor, ``aws``.
        return resolve_retired_platform(str(platform).strip().lower().replace("-", "_"))

    lands: List[_Declared] = []
    for i, expose in enumerate(contract.get("exposes") or []):
        binding = expose.get("binding") if isinstance(expose, dict) else None
        platform = binding.get("platform") if isinstance(binding, dict) else None
        if platform:
            outside = written_outside_forge(contract, get_expose_id(expose))
            lands.append((f"exposes[{i}].binding.platform", _key(platform), outside))
    runs: List[_Declared] = []
    for i, build in enumerate(contract.get("builds") or []):
        execution = build.get("execution") if isinstance(build, dict) else None
        runtime = execution.get("runtime") if isinstance(execution, dict) else None
        platform = runtime.get("platform") if isinstance(runtime, dict) else None
        if platform:
            outside = is_externally_run_build(build)
            runs.append((f"builds[{i}].execution.runtime.platform", _key(platform), outside))
    return lands, runs


def _note_unprovisioned_topics(
    contract: Dict[str, Any], args: Any, engine_contract: Optional[Dict[str, Any]] = None
) -> None:
    """Say which declared Kafka topics this run leaves, and the command that provisions them.

    ``kafka`` is a companion cloud (``iac.provider_match.COMPANION_CLOUDS``): beside another
    cloud's tables the run applies those, and the topics are a second pass with their own
    state (``--provider kafka``). Only a contract that opted in (a ``binding.properties.topic``
    block) is told; one that names topics to describe them hears nothing new.
    ``engine_contract`` is the one the engine is picked from, without a managed job's tables.
    """
    from fluid_build.iac.kafka_topics import declares_topic_block, topic_specs

    if not declares_topic_block(contract):
        return
    from fluid_build.cli.generate_iac import _resolve_provider

    try:
        picked_from = contract if engine_contract is None else engine_contract
        if _resolve_provider(picked_from, getattr(args, "provider", None) or "auto") == "kafka":
            return
    except Exception:  # noqa: BLE001 - a note must never fail an apply
        return
    names = ", ".join(f"{s.expose_id} ({s.name})" for s in topic_specs(contract) if s.block)
    cprint(
        f"\n  note: this run does not create the Kafka topics {names}. "
        f"Run: fluid apply {getattr(args, 'contract', '<contract>')} --provider kafka",
        markup=False,
    )


def _simple_apply_provider(contract: Dict[str, Any], logger: logging.Logger) -> str:
    """The provider simple-mode apply uses when ``--provider`` names none.

    A ``binding.platform`` says where an expose lands and a build's
    ``execution.runtime.platform`` where it runs; neither is a provider name,
    though ``local``, ``gcp``, ``aws`` and ``snowflake`` are also
    providers. Read as one, a Kafka binding or a Flink build's
    ``runtime.platform: kubernetes`` ended the run as ``provider_unknown``.

    The platforms are consulted as before: every expose's, the last one naming
    a provider choosing it; then, when that is ``local`` or there is none, the
    builds', the first one naming a provider choosing it; ``local`` when none
    does. What changed is a platform that names no provider:

    * A build that runs outside forge-cli, and an expose such a build writes,
      name where that job runs and writes. So does an expose that declares
      ``producer: {kind: external}``: whatever writes its records runs outside
      forge-cli. No provider applies them here (the local planner lands nothing
      for them), so such a platform is passed over.
    * Any other platform no registered provider serves stops the run with
      ``apply_platform_unsupported`` (one the plugin policy removed is left to
      ``build_provider``, which says so). It is never handed to another
      provider, which would write it as a local placeholder file and report
      success. A build's platform is checked when the provider is ``local``:
      the local provider runs the builds' SQL on DuckDB, where a build declared
      to run elsewhere was never meant to run.
    """
    from fluid_build import providers as registry

    lands, runs = _declared_platforms(contract)
    registry.discover_providers(logger)

    def _served(name: str) -> bool:
        # A plan-only provider (``native_apply = False``: databricks) is applied by
        # the OpenTofu engine alone; this path cannot serve its platform, and
        # handing it to another provider would land a placeholder file.
        provider = registry.PROVIDERS.get(name)
        if provider is not None:
            return bool(getattr(provider, "native_apply", True))
        return name in registry.POLICY_BLOCKED

    unsupported = [f"{w}: {n}" for w, n, outside in lands if not outside and not _served(n)]
    named = [n for _w, n, _outside in lands if _served(n)]
    name = named[-1] if named else "local"
    if name == "local":
        named = [n for _w, n, _outside in runs if _served(n)]
        name = named[0] if named else name
    if name == "local":
        unsupported += [f"{w}: {n}" for w, n, outside in runs if not outside and not _served(n)]
    # A platform the plugin policy removed is left to build_provider only when it
    # is the provider chosen; handed to another one it would land as that
    # provider's placeholder file.
    unsupported += [
        f"{w}: {n} (blocked by FLUID_PLUGINS_ALLOWLIST/BLOCKLIST)"
        for w, n, outside in lands
        if not outside
        and n != name
        and n in registry.POLICY_BLOCKED
        and registry.PROVIDERS.get(n) is None
    ]
    if unsupported:
        shown = ", ".join(unsupported[:_PLATFORMS_SHOWN])
        if len(unsupported) > _PLATFORMS_SHOWN:
            shown += f" and {len(unsupported) - _PLATFORMS_SHOWN} more"
        raise CLIError(
            2,
            "apply_platform_unsupported",
            {
                "error": (
                    f"no forge-cli provider applies {shown}, and fluid apply hands "
                    "a platform to no other provider"
                ),
                "providers": ", ".join(sorted(registry.PROVIDERS)),
            },
        )
    return name


class _ApplyDeclined(Exception):
    """The user declined apply's confirmation prompt, so nothing was applied. Raised past
    the apply (as Click's ``confirm(abort=True)`` raises ``Abort``) so that nothing after
    it runs either, such as the local Spark runs' reconcile; ``run`` returns 0 for it, the
    exit code a decline has always had."""


def _run_simple_apply(
    *,
    args,
    contract: Dict[str, Any],
    gated_contract: Dict[str, Any],
    resolved_mode,
    execution_id: str,
    start_time: float,
    logger: logging.Logger,
    plan_data: Optional[Dict[str, Any]] = None,
) -> int:
    """Execute the simple (direct-provider) apply path.

    Lifted verbatim out of ``run()`` (Phase-2 ``run`` decomposition). This
    is the non-orchestrated path taken when the contract has no complex
    config (or a flat ``plan.json`` is supplied): detect provider, resolve
    actions, show the preview / confirmation, honour ``--dry-run``, dispatch
    to the provider, write rollback state, then render + report. Returns the
    process exit code (``0`` success / ``1`` failure); raises ``_ApplyDeclined`` when the
    user declines the confirmation prompt.

    The actions come from ``gated_contract`` (the contract as the pre-apply
    gate checked it) and ``plan_data`` (the digest-verified plan), never from
    the file; ``contract`` (which carries ``--config-override``) only picks
    the provider, project and region, and is what the provider applies with.

    ALL apply gates — plan-binding digest, plan/apply mode-mismatch,
    federation-consumes drift, and the data-loss safety gate — run in
    ``run()`` BEFORE this helper is called and are unchanged. This is a
    pure structural move: the gate ordering (every gate before any
    provider dispatch) is preserved because the call site sits after the
    gates in ``run()``.

    Kept in ``apply.py`` so ``patch("fluid_build.cli.apply.<name>")`` test
    seams (``build_provider`` / ``_actions_from_source`` / ``RICH_AVAILABLE``
    / hooks) resolve against this module's globals exactly as they did
    inline.
    """
    logger.info("🚀 Executing data product build (simple mode)")

    project = None
    region = contract.get("region", "local")

    # The project comes from the first expose binding that names one.
    for expose in contract.get("exposes", []):
        binding = expose.get("binding", {})
        if "platform" in binding:
            location = binding.get("location", {})
            if "project" in location and not project:
                project = location["project"]

    # Explicit CLI flags override the contract-derived values; the contract's
    # provider is worked out only when --provider names none.
    requested = getattr(args, "provider", None)
    if str(requested or "").strip().lower() == "auto":  # as --provider auto means elsewhere
        requested = None
    provider_name = requested or _simple_apply_provider(contract, logger)
    if getattr(args, "project", None):
        project = args.project
    if getattr(args, "region", None):
        region = args.region

    # For AWS, extract region from binding.location or env vars and let
    # resolve_account_and_region() discover the account via STS.
    if provider_name == "aws":
        if not project or project == contract.get("id"):
            project = None  # Let AwsProvider resolve from STS
        if region == "local":
            # Try binding.location.region first
            for expose in contract.get("exposes", []):
                loc_region = expose.get("binding", {}).get("location", {}).get("region")
                if loc_region and not loc_region.startswith("{{"):
                    region = loc_region
                    break
            else:
                region = None  # Let AwsProvider resolve from env/defaults

    # Fallback to contract-level project or ID for providers that use it.
    # Snowflake resolves database/account from binding + env and should not
    # inherit the contract id as a pseudo-project.
    if not project and provider_name not in {"aws", "snowflake"}:
        project = contract.get("project") or contract.get("id", "local-project")

    # Set appropriate default region for provider
    if provider_name == "gcp" and region == "local":
        region = "US"  # Default BigQuery location

    logger.info(f"Detected provider: {provider_name}, project: {project}")
    provider = build_provider(provider_name, project, region, logger)
    if provider_name == "local":
        # One anchoring rule for a relative ``binding.location.path``: the
        # SOURCE contract's directory, as the build runner and ``fluid
        # verify`` use. The local provider used to write it relative to the
        # working directory, so verify from another directory missed it.
        from fluid_build._contract_loader import source_contract_dir

        provider.anchor_dir = source_contract_dir(args.contract, logger, plan_data=plan_data)

    # Get actions from what the gates checked — pass the resolved apply mode
    # so destructive modes (replace / replace-and-build) trigger
    # CREATE OR REPLACE TABLE + pre-flight CLONE snapshot in
    # the provider's planner.
    actions = _actions_from_source(
        contract=gated_contract,
        plan_data=plan_data,
        provider=provider,
        logger=logger,
        mode=resolved_mode.value if resolved_mode is not None else None,
    )

    if not actions:
        logger.warning("No actions to execute")
        return 0

    # Show execution preview and get confirmation (unless --yes flag)
    if not args.yes and not args.dry_run and os.isatty(0):
        if RICH_AVAILABLE:
            console = Console()
            console.print("\n[bold cyan]🚀 Execution Preview[/bold cyan]")
            console.print(f"Provider: [yellow]{provider_name}[/yellow]")
            console.print(f"Project: [yellow]{project}[/yellow]")
            console.print(f"Actions: [yellow]{len(actions)}[/yellow]")

            # Show action breakdown
            action_types = {}
            for action in actions:
                op = action.get("op", "unknown")
                action_types[op] = action_types.get(op, 0) + 1

            if action_types:
                console.print("\nAction breakdown:")
                for op, count in sorted(action_types.items()):
                    console.print(f"  • {op}: {count}")

            # Safety warnings for destructive operations
            destructive_ops = ["drop_table", "delete_data", "truncate_table"]
            destructive_actions = [a for a in actions if a.get("op") in destructive_ops]

            if destructive_actions:
                console.print(
                    f"\n[red]⚠️  Warning: {len(destructive_actions)} potentially destructive actions![/red]"
                )

            if not confirm_action("\nProceed with execution?", default=False, console=console):
                console.print("[yellow]Operation cancelled[/yellow]")
                raise _ApplyDeclined
        else:
            logger.info(f"About to execute {len(actions)} actions")
            response = input("Proceed? [y/N]: ").strip().lower()
            if response not in ["y", "yes"]:
                logger.info("Operation cancelled")
                raise _ApplyDeclined

    # Dry run mode
    if args.dry_run:
        logger.info("🔍 Dry run mode - showing execution plan")
        if RICH_AVAILABLE:
            console = Console()
            console.print(Panel("🔍 Dry Run - No changes will be made", border_style="yellow"))
            table = Table(title="📋 Planned Actions")
            table.add_column("Operation", style="cyan")
            table.add_column("Details", style="white")
            for action in actions:
                table.add_row(action.get("op", "unknown"), str(action.get("metadata", {})))
            console.print(table)
        else:
            logger.info(f"Would execute {len(actions)} actions:")
            for action in actions:
                logger.info(f"  - {action.get('op')}: {action.get('metadata', {})}")
        if provider_name == "local":
            from fluid_build.cli.plan import warn_local_url_writes

            warn_local_url_writes(actions)
        return 0

    # Execute with provider
    logger.info(f"Executing {len(actions)} actions...")

    # --- Lifecycle hooks: pre_apply ---
    from fluid_build.cli.hooks import run_on_error, run_post_apply, run_pre_apply

    actions = run_pre_apply(provider, actions, logger)

    try:
        if RICH_AVAILABLE:
            console = Console()
            console.print("[green]🚀 Executing actions...[/green]")
            with ProgressManager(console) as progress:
                task = progress.add_task(f"Executing {len(actions)} actions...", total=None)
                result = provider.apply(actions=actions, plan={"contract": contract})
                progress.update(task, completed=True)
        else:
            result = provider.apply(actions=actions, plan={"contract": contract})
    except Exception as exc:
        run_on_error(provider, exc, "apply", logger)
        raise

    # --- Lifecycle hooks: post_apply ---
    run_post_apply(provider, result, logger)

    # Check for success (local provider uses 'failed' field, others use 'status')
    success = result.get("failed", 1) == 0 or result.get("status") == "success"

    # Rollback-state writer: when the plan contained
    # ``rollback_snapshot`` markers (emitted for destructive
    # modes by per-provider planners) AND the apply succeeded,
    # append the snapshot metadata to ``.fluid/rollback-state.json``
    # so ``fluid rollback`` can find them. Best-effort: a
    # writer failure does not abort the apply.
    if success:
        try:
            from fluid_build.cli._rollback_writer import (
                write_snapshots_for_apply,
            )

            write_snapshots_for_apply(
                actions,
                contract=contract,
                env=getattr(args, "env", None),
                provider=getattr(provider, "name", None) or provider_name or "unknown",
                workspace_root=Path.cwd(),
                logger=logger,
                results=(
                    result.get("results") if isinstance(result.get("results"), list) else None
                ),
                mode=resolved_mode.value if resolved_mode is not None else None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("rollback_state_writer_skipped: %s", exc, exc_info=True)

    # Three outcomes — success_with_outputs (green), success_no_outputs
    # (yellow warning, render the misconfigured-contract case),
    # failure (red).
    output_count = 0
    if isinstance(result.get("results"), list):
        output_count = sum(
            len(r.get("written", [])) for r in result["results"] if r.get("status") == "ok"
        )
    # ``no_outputs`` fires only when ``applied == 0 AND
    # output_count == 0`` so two legitimate "0 local files"
    # cases stay green:
    #   * Cloud applies (snowflake / bigquery / aws) where
    #     materialisation is in the cloud catalog.
    #   * Acquisition builds where the engine runner wrote
    #     parquet under its own path (apply.py doesn't see those
    #     writes via ``result["results"]``).
    applied_count = int(result.get("applied", 0)) if isinstance(result.get("applied"), int) else 0
    no_outputs = success and output_count == 0 and applied_count == 0

    # Show results (Rich panel / plain log) — extracted helper.
    _render_apply_result(
        success=success,
        no_outputs=no_outputs,
        result=result,
        output_count=output_count,
        start_time=start_time,
        logger=logger,
    )

    total_time = time.time() - start_time
    # Drop the always-green "Execution completed" footer when the
    # run had no output — a hidden retort that contradicted the
    # warning panel above. Surface the duration via the summary
    # table only.
    if success and not no_outputs:
        logger.info(f"✅ Execution completed in {total_time:.2f}s")

    # Log metrics and completion
    log_metric(logger, "apply_duration", total_time, unit="seconds")
    log_metric(logger, "actions_executed", result.get("applied", 0), unit="count")

    # Generate report if requested (simple mode) — extracted helper.
    _write_apply_report(
        args=args,
        contract=contract,
        result=result,
        success=success,
        execution_id=execution_id,
        total_time=total_time,
        logger=logger,
    )

    if success:
        log_operation_success(
            logger,
            "apply_contract",
            duration=total_time,
            execution_id=execution_id,
            mode="simple",
        )
    else:
        log_operation_failure(
            logger,
            "apply_contract",
            error=result.get("error", "Unknown error"),
            duration=total_time,
        )

    return 0 if success else 1


def _run_orchestrated_apply(
    *,
    args,
    contract: Dict[str, Any],
    plan,
    execution_id: str,
    start_time: float,
    logger: logging.Logger,
) -> int:
    """Execute the complex (``FluidOrchestrationEngine``) apply path.

    Lifted verbatim out of ``run()`` (Phase-2 ``run`` decomposition). Taken
    when the contract carries complex config (infrastructure / sources /
    governance / …) or a legacy nested-plan orchestration format. Builds the
    ``ExecutionContext``, runs the engine's async plan, emits the final
    report / notifications / metrics, and returns the exit code (``0``
    success / ``1`` failure); raises ``_ApplyDeclined`` when the user declines the
    confirmation prompt.

    Same gate-ordering guarantee as ``_run_simple_apply``: every apply gate
    runs in ``run()`` before this helper is called.
    """
    # Complex orchestration mode (original code)
    # Initialize console for rich output
    console = None
    if RICH_AVAILABLE and not args.debug:
        console = Console()
        console.print(
            Panel(
                "🌊 FLUID Apply - Data Product Orchestration Engine",
                subtitle=f"Execution ID: {execution_id}",
                border_style="blue",
            )
        )

    # Create execution context
    context = ExecutionContext(
        execution_id=execution_id,
        contract=contract,
        plan=plan,
        workspace_dir=args.workspace_dir,
        state_file=args.state_file or Path("runtime/apply_state.json"),
        console=console,
        logger=logger,
    )

    # Setup artifacts directory
    context.artifacts_dir = context.workspace_dir / "runtime" / "artifacts" / execution_id
    context.logs_dir = context.workspace_dir / "runtime" / "logs" / execution_id

    # Show execution plan summary
    _display_execution_plan(plan, console, logger)

    # Confirmation prompt (unless --yes or dry-run)
    if not args.yes and not args.dry_run and os.isatty(0):
        if not _confirm_execution(plan, console):
            logger.info("Execution cancelled by user")
            raise _ApplyDeclined

    # Initialize orchestration engine
    engine = FluidOrchestrationEngine(context)

    if args.dry_run:
        logger.info("🔍 Dry run mode - showing execution plan without making changes")
        _display_dry_run_summary(plan, console, logger)
        return 0

    # Execute the plan. The user-facing "🚀 Executing actions..."
    # message lands later via the progress UI; this breadcrumb is
    # for the structured log only (DEBUG).
    logger.debug("Starting data product deployment orchestration")

    execution_result = run_blocking(engine.execute_plan())

    # Generate final report
    _generate_final_report(execution_result, args, context, logger)

    # Send notifications
    if args.notify:
        _send_notifications(execution_result, args.notify, logger)

    # Export metrics
    if args.metrics_export != "none":
        _export_metrics(execution_result, args.metrics_export, logger)

    # Determine exit code
    if execution_result.get("success", False):
        total_time = time.time() - start_time
        logger.info(f"✅ Data product deployment completed successfully in {total_time:.2f}s")

        # Log metrics and success
        log_metric(logger, "apply_duration", total_time, unit="seconds")
        log_metric(
            logger, "phases_executed", execution_result.get("phases_executed", 0), unit="count"
        )
        log_operation_success(
            logger,
            "apply_contract",
            duration=total_time,
            execution_id=execution_id,
            mode="orchestrated",
        )

        return 0
    else:
        total_time = time.time() - start_time
        error_msg = execution_result.get("error", "Unknown error")
        logger.error(f"❌ Data product deployment failed: {error_msg}")

        # Log failure
        log_operation_failure(logger, "apply_contract", error=error_msg, duration=total_time)

        return 1


def _applied_env_of(args: argparse.Namespace) -> Optional[str]:
    """The overlay env of this apply: ``--env``, else its bundle's own."""
    from fluid_build.cli._apply_opentofu_engine import _applied_env

    return _applied_env(args)


#: ``--report``'s default: kept relative, so it lands in the project directory the run is in.
_DEFAULT_REPORT = "runtime/apply_report.html"

#: Environment variables that name a file or directory the operator set. A relative one means the
#: folder it was typed in, so it is made absolute before the run moves to the contract's folder.
_PATH_ENV_VARS = (
    "FLUID_SECRETS_FILE",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_CONFIG_FILE",
    "DBT_PROFILES_DIR",
    "TF_CLI_CONFIG_FILE",
    "TOFU_CLI_CONFIG_FILE",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "SNOWFLAKE_PRIVATE_KEY_PATH",
    "DATABRICKS_CONFIG_FILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "FLUID_WORKSPACE_ROOT",
    "FLUID_HOME",
    "FLUID_STORE_ROOT",
    "FLUID_CONFIG",
    "FLUID_REF_ROOT",
    "FLUID_USER_HOME",
    "FLUID_VAULT_JWT_FILE",
    "FLUID_RUN_SECRETS_FILE",
    "FLUID_AUDIT_ROOT",
    # What ``tofu`` and the clients and SDKs the runners start read: its provider cache, the cloud
    # CLIs' and Docker's configuration folders, the CA bundles of the HTTP, Node and git clients,
    # and the PostgreSQL client's password and service files. ``TF_DATA_DIR`` is left as typed: a
    # relative one is OpenTofu's to resolve from the folder of each stack it runs in.
    "TF_PLUGIN_CACHE_DIR",
    "CLOUDSDK_CONFIG",
    "DOCKER_CONFIG",
    "REGISTRY_AUTH_FILE",
    "AZURE_CONFIG_DIR",
    "AZURE_FEDERATED_TOKEN_FILE",
    "KUBE_CONFIG_PATH",
    "CURL_CA_BUNDLE",
    "AWS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "NETRC",
    "PGPASSFILE",
    "PGSERVICEFILE",
)
#: The same, a list separated by ``os.pathsep``.
_PATH_LIST_ENV_VARS = ("FLUID_DUCKDB_ALLOWED_DIRS", "KUBECONFIG", "SSL_CERT_DIR")
#: ``PATH``, whose relative and empty entries (an empty one is the working directory) are made
#: absolute too: after the run moves into the contract's folder they would otherwise find the
#: project's own program where the operator meant the one in the folder they started in. A
#: leading ``~`` is the operator's home, as the shells that start programs read it.
_EXECUTABLE_PATH_ENV_VAR = "PATH"
#: The other lists of folders that programs the run starts search, read like ``PATH``: a relative or
#: empty entry (an empty one is the working directory) becomes absolute from where it was typed.
_SEARCH_PATH_ENV_VARS = ("PYTHONPATH", "NODE_PATH", "CLASSPATH")
#: The ones of those whose reader skips an empty entry, so it stays empty.
_EMPTY_ENTRY_IGNORED = ("NODE_PATH",)
#: Everything ``_project_directory`` makes absolute and puts back.
_RESTORED_ENV_VARS = (
    *_PATH_ENV_VARS,
    *_PATH_LIST_ENV_VARS,
    *_SEARCH_PATH_ENV_VARS,
    _EXECUTABLE_PATH_ENV_VAR,
)
#: The namespace field that holds the folder ``fluid apply`` was started in (set by
#: ``_project_directory``, not an option: read by name so a stage-field scan skips it).
_INVOCATION_DIR = "_invocation_dir"


def _typed_path(previous: str, value: str) -> str:
    """``value`` as an absolute path from the folder it was typed in (``~`` is the operator's home,
    as every reader of these variables expands it)."""
    return os.path.abspath(os.path.join(previous, os.path.expanduser(value)))


def _executable_dir(previous: str, part: str, *, expand_home: bool = True) -> str:
    """A search path entry as an absolute directory from ``previous``. A leading ``~`` is the
    operator's home for ``PATH``, as the shells that start programs read it, and a name like any
    other for the lists that Python, Node and Java read."""
    if expand_home and part.startswith("~"):
        part = os.path.expanduser(part)
    return part if os.path.isabs(part) else os.path.abspath(os.path.join(previous, part))


def _absolutise_typed_paths(args: Any, kept: Dict[str, Any], previous: str) -> None:
    """Make what the operator typed absolute from ``previous``, the folder it was typed in."""
    # Absolute from the folder the operator typed them in (``previous``).
    for flag in ("bundle", "provider_config", "state_file"):
        given = kept.get(flag)
        if given:
            setattr(args, flag, type(given)(os.path.abspath(os.path.join(previous, given))))
    report = kept.get("report")
    if report and report != _DEFAULT_REPORT:
        args.report = os.path.abspath(os.path.join(previous, report))
    workspace = kept.get("workspace_dir")
    if workspace is not None and str(workspace) != ".":
        args.workspace_dir = type(workspace)(os.path.abspath(os.path.join(previous, workspace)))
    for var in _PATH_ENV_VARS:
        if os.environ.get(var):
            os.environ[var] = _typed_path(previous, os.environ[var])
    for var in _PATH_LIST_ENV_VARS:
        if os.environ.get(var):
            os.environ[var] = os.pathsep.join(
                _typed_path(previous, part) if part else part
                for part in os.environ[var].split(os.pathsep)
            )
    for var in (_EXECUTABLE_PATH_ENV_VAR, *_SEARCH_PATH_ENV_VARS):
        if os.environ.get(var):
            os.environ[var] = os.pathsep.join(
                (
                    part
                    if not part and var in _EMPTY_ENTRY_IGNORED
                    else _executable_dir(
                        previous, part, expand_home=var == _EXECUTABLE_PATH_ENV_VAR
                    )
                )
                for part in os.environ[var].split(os.pathsep)
            )


def _restore_executable_path(saved_env: Dict[str, str], applied: Optional[str]) -> None:
    """Put ``PATH`` back, keeping what the run added in front of it.

    The run may put a directory first (``ensure_opentofu`` does, for the ``tofu`` it installed),
    and a later stage of the same process still needs it: that front part stays, and the part this
    function made absolute (``applied``) goes back to what the operator typed, and so does what the
    run added after it. A ``PATH`` the run replaced outright, or set when there was none, is the
    run's own and stays.
    """
    if _EXECUTABLE_PATH_ENV_VAR not in saved_env:
        return  # unset before the run: nothing of ours to take out, and the run's own stays
    current = os.environ.get(_EXECUTABLE_PATH_ENV_VAR)
    typed = saved_env[_EXECUTABLE_PATH_ENV_VAR]
    if current == applied:
        os.environ[_EXECUTABLE_PATH_ENV_VAR] = typed
    elif current and applied and current.endswith(applied):
        os.environ[_EXECUTABLE_PATH_ENV_VAR] = current[: -len(applied)] + typed
    elif current and applied and current.startswith(applied):
        os.environ[_EXECUTABLE_PATH_ENV_VAR] = typed + current[len(applied) :]


def _restore_state(
    args: Any,
    kept: Dict[str, Any],
    saved_env: Dict[str, str],
    previous: str,
    applied_path: Optional[str] = None,
) -> None:
    """Put the environment, the working directory and the arguments back as they were."""
    # The environment first: it cannot fail, and a restore that raises further down must not
    # leave the absolute paths in the process.
    for var in _RESTORED_ENV_VARS:
        if var == _EXECUTABLE_PATH_ENV_VAR:
            _restore_executable_path(saved_env, applied_path)
        elif var in saved_env:
            os.environ[var] = saved_env[var]
        else:
            os.environ.pop(var, None)
    with contextlib.suppress(OSError):
        os.chdir(previous)
    for key in list(vars(args)):
        if key not in kept:
            delattr(args, key)
    for key, value in kept.items():
        setattr(args, key, value)


def _refuse_signer_flags_for_other_input(args: Any) -> None:
    """``--require-signed`` and the flags that name its signer are for a sealed release folder:
    on a contract, a plan or a bundle there is no signature to check, so the run is refused
    before it starts instead of going on unchecked (exit 2, ``apply_require_signed_input``). So is
    a run that names the release it expects (``apply_expect_release_digest_input``)."""
    from fluid_build.cli._release_signature import refuse_pin_without_release, signer_flags_given

    if signer_flags_given(args):
        raise CLIError(
            2,
            "apply_require_signed_input",
            {
                "error": "--require-signed checks the signature of a sealed release folder, and "
                "this input is not one",
                "hint": "Apply the release folder 'fluid ship --release-dir DIR --sign' wrote, "
                "or leave out --require-signed and the flags that name its signer.",
            },
        )
    refuse_pin_without_release(args)


def _is_release_directory(path: str) -> bool:
    """A sealed release folder (it holds a ``release.json``) is an input, not a contract file,
    whatever it is called: a folder named ``r.yaml`` does not move the run next to it."""
    from fluid_build.forge.core.plan_digest import is_release_dir

    return is_release_dir(path)


@contextlib.contextmanager
def _project_directory(args: Any, logger: logging.Logger) -> Iterator[None]:
    """Run in the contract's directory when that is not the working directory or below it.

    ``runtime/``, ``.fluid/`` and the contract's relative files (``data/customers.csv`` in its
    SQL) all resolve from the working directory, so ``fluid apply /abs/contract.fluid.yaml`` from
    anywhere else wrote into the wrong folder, or failed with "file system operations are
    disabled". As ``fluid ship`` does (``util.project_location``), a contract below the
    working directory keeps it as the project root; any other contract is the project.

    What the operator typed keeps its meaning: the path flags and the path-valued environment
    variables are made absolute from where they were typed first, the operator's own ``.env`` is
    still the one read (the invocation directory), and everything this changes is put back
    afterwards. Only a contract file moves the run, and only on the main thread: ``os.chdir`` is
    process-wide, so a library caller on a worker thread (``fluid_build.engine``) keeps its cwd.
    """
    contract = str(getattr(args, "contract", None) or "")
    if (
        not contract.lower().endswith((".yaml", ".yml"))
        or threading.current_thread() is not threading.main_thread()
        or _is_release_directory(contract)
    ):
        yield
        return
    from fluid_build.util.project_location import project_location

    directory, name = project_location(contract)
    here = os.path.realpath(os.getcwd())
    if os.path.realpath(directory) == here and not os.access(here, os.W_OK):
        # Every contract is "below" a working directory such as ``/``, and nothing can be written
        # there: the project is the contract's own folder.
        given = os.path.join(here, contract)
        directory, name = os.path.realpath(os.path.dirname(given)), os.path.basename(given)
    if not os.path.isdir(directory) or os.path.realpath(directory) == here:
        yield
        return
    kept = dict(vars(args))
    saved_env = {var: os.environ[var] for var in _RESTORED_ENV_VARS if var in os.environ}
    previous = os.getcwd()
    applied_path: Optional[str] = None
    try:
        os.chdir(directory)
    except OSError as exc:
        logger.warning(
            "apply: could not enter %s (%s); running where it was started", directory, exc
        )
        yield
        return
    try:
        _absolutise_typed_paths(args, kept, previous)
        applied_path = os.environ.get(_EXECUTABLE_PATH_ENV_VAR)
        args.contract = name
        setattr(args, _INVOCATION_DIR, previous)
        logger.info("apply: running in %s (the contract's directory)", directory)
        yield
    finally:
        _restore_state(args, kept, saved_env, previous, applied_path)


@_traced_stage("apply")
@reports_apply_run
@_scopes_dbt_binding
@environment_scoped(_applied_env_of)
def run(args, logger: logging.Logger) -> int:
    """Apply a contract (or a built plan): the project is the contract's directory."""
    with _project_directory(args, logger):
        return _run_in_project(args, logger)


def _run_in_project(args, logger: logging.Logger) -> int:
    """
    Main execution function for the apply command

    This is the heart of the FLUID platform - the orchestration engine that
    transforms declarative contracts into deployed data products.
    """
    # Bare ``fluid apply`` auto-finds ``contract.fluid.yaml`` in CWD.
    from fluid_build.cli._common import auto_find_contract

    if not auto_find_contract(args):
        from fluid_build.cli._common import CLIError as _CE

        raise _CE(
            1,
            "contract_required",
            {
                "message": (
                    "No contract path supplied and no ``contract.fluid.yaml`` "
                    "found in the current directory."
                )
            },
        )

    # F1 / F6: validate every operator-supplied path argument (traversal,
    # forbidden system paths, symlink) before any of them reach
    # ``read_json`` / ``load_contract_with_overlay`` / ``open()``. The
    # positional argument may be a contract OR a pre-built ``.json``
    # plan; ``--bundle`` is a ``.tgz``; ``--report`` / ``--state-file``
    # are write targets; ``--provider-config`` is an input file.
    from fluid_build.cli.security import validate_cli_path
    from fluid_build.forge.core.plan_digest import is_release_dir

    if is_release_dir(str(args.contract)):
        # A sealed release: verified and unpacked first, then applied as its plan and bundle.
        from fluid_build.cli import _apply_release

        args.contract = str(validate_cli_path(args.contract, mode="read", file_type="release"))
        placed = _apply_release.prepare(args, logger)
        if placed is None:
            return 0  # a dry run: verified and checked, nothing unpacked, nothing written
        _apply_release.note(placed)
    else:
        _refuse_signer_flags_for_other_input(args)
    args.contract = str(validate_cli_path(args.contract, mode="read", file_type="contract"))
    if getattr(args, "bundle", None):
        args.bundle = str(validate_cli_path(args.bundle, mode="read", file_type="bundle"))
    if getattr(args, "provider_config", None):
        args.provider_config = str(
            validate_cli_path(args.provider_config, mode="read", file_type="provider config")
        )
    if getattr(args, "report", None):
        args.report = str(
            validate_cli_path(args.report, mode="write", must_exist=False, file_type="report")
        )
    if getattr(args, "state_file", None):
        args.state_file = validate_cli_path(
            args.state_file, mode="write", must_exist=False, file_type="state file"
        )

    start_time = time.time()
    execution_id = f"fluid_apply_{int(time.time())}_{os.getpid()}"

    # Cross-CLI run-id correlation — read or create the workspace's
    # shared id so OTel spans emitted here group with the upstream
    # bundle / plan stages and the downstream verify / publish stages.
    # See ``observability/run_id.py`` for the resolution order.
    from fluid_build.observability.run_id import get_or_create_run_id

    run_id = get_or_create_run_id()

    # Mirror verify/publish: hydrate os.environ from project dotenv +
    # FLUID_SECRETS_FILE before anything that reads SNOWFLAKE_*, DMM_*, etc.
    # Must happen before the --build branch delegates to execute.run, since
    # the dbt subprocess launched there reads os.environ for its profile.
    # The operator's own ``.env`` is the one read, wherever the run is anchored.
    hydrate_dotenv(
        Path(getattr(args, _INVOCATION_DIR, None) or Path.cwd()),
        environment=getattr(args, "env", None),
    )

    # --- Resolve apply mode (11-stage pipeline stage 7) ---
    # ``--mode`` is canonical (amend / amend-and-build / replace /
    # replace-and-build / dry-run / create-only). Default is ``amend``.
    from fluid_build.forge.core.apply_modes import (
        ApplyMode,
        check_data_loss_gate,
        is_dry_run,
        needs_build,
        parse_mode,
    )

    try:
        resolved_mode = parse_mode(getattr(args, "mode", None))
    except ValueError as exc:
        raise CLIError(1, "apply_mode_invalid", {"error": str(exc)})

    resolved_build_id = getattr(args, "build_id", None)
    _check_build_id_mode(resolved_build_id, resolved_mode)
    resolved_expose_id = getattr(args, "expose_id", None)
    _check_expose_id_mode(resolved_expose_id, resolved_mode)

    # ``--dry-run`` flag still supported as a CLI ergonomic alias for
    # ``--mode dry-run``; the canonical form is the mode value. Normalize
    # the two so the downstream code sees one signal.
    #
    # Stomp the resolved value back onto ``args.dry_run`` so the rest of
    # the apply path (which checks ``args.dry_run`` at the gate sites)
    # honours ``--mode dry-run`` too. Without this, ``--mode dry-run``
    # was passing through the dry-run gate and reaching the provider's
    # apply() — for the Snowflake provider that meant attempting to
    # connect with credentials it didn't have.
    effective_dry_run = bool(getattr(args, "dry_run", False)) or is_dry_run(resolved_mode)
    args.dry_run = effective_dry_run

    # Log operation start — include resolved mode + run_id so
    # observability surfaces both. ``run_id`` correlates this apply
    # stage's spans with the upstream bundle / plan stages and the
    # downstream verify / publish stages.
    log_operation_start(
        logger,
        "apply_contract",
        execution_id=execution_id,
        run_id=run_id,
        source=args.contract,
        env=args.env,
        dry_run=effective_dry_run,
        mode=resolved_mode.value,
    )

    from fluid_build.forge.core.apply_modes import is_maintain, is_reconcile

    if is_reconcile(resolved_mode):
        return _run_reconcile_mode(
            args,
            logger,
            start_time=start_time,
            build_id=resolved_build_id,
            dry_run=effective_dry_run,
        )
    if is_maintain(resolved_mode):
        return _run_maintain_mode(
            args,
            logger,
            start_time=start_time,
            expose_id=resolved_expose_id if isinstance(resolved_expose_id, str) else None,
            dry_run=effective_dry_run,
        )

    # --- Plan gates (11-stage pipeline stage 7) ---
    # A ``plan.json`` input is digest-verified and mode-checked HERE, ahead
    # of engine dispatch and of the ``needs_build`` early returns on both
    # engine paths. Every later consumer uses ``verified_plan_data``.
    verified_plan_data: Optional[Dict[str, Any]] = None
    if args.contract.endswith(".json"):
        verified_plan_data = _load_verified_plan(args, resolved_mode, logger)
    # The build runner takes the attested plan instead of re-reading the file.
    plan_kwargs: Dict[str, Any] = (
        {"plan_data": verified_plan_data} if verified_plan_data is not None else {}
    )

    # --- Data-loss safety gate (11-stage pipeline stage 7) ---
    # Destructive modes (``replace*``) require ``--allow-data-loss`` in any
    # env where FLUID_ENV != dev OR the target has rows. This gate MUST run
    # BEFORE the apply-engine dispatch below, because BOTH dispatch paths
    # short-circuit into ``run_builds_from_args`` and RETURN for the
    # build-augmented modes: the OpenTofu branch at its ``needs_build``
    # return and the native branch at its ``needs_build`` return. Since
    # ``replace-and-build`` is in BOTH ``DESTRUCTIVE_MODES`` and
    # ``BUILD_MODES`` — and the dbt path appends a destructive
    # ``--full-refresh`` — a gate placed after either early-return would
    # never fire for ``replace-and-build``. Placing it here, ahead of every
    # early-return, gates ``replace`` and ``replace-and-build`` identically
    # on both paths so no DDL / build ever runs when the gate blocks. Like
    # ``parse_mode`` above, this raises ``CLIError`` straight to ``main()``.
    #
    # ``target_row_count=None`` signals "unknown" — the gate treats that as
    # populated (fail-safe). Future enhancement: providers can implement
    # a cheap ``estimate_row_count()`` and pass it in. For now, the gate's
    # default behavior is "non-dev + replace → require --allow-data-loss
    # unless you can prove the target is empty."
    #
    # Apply-engine resolution is automatic and per-provider — no user switch.
    # It is resolved HERE, before the gate, so that a contract no engine can take is
    # refused first. No engine takes a snapshot before a replace, and the gate says so.
    from fluid_build.cli._apply_opentofu_engine import (
        apply_via_opentofu,
        resolve_apply_engine,
    )

    # The contract is loaded ONCE, here, and that copy drives everything
    # below: the engine choice, the schema gate, ``tofu``, the build runner
    # and the native provider (see ``_load_apply_source``).
    try:
        source_contract = _load_apply_source(args, verified_plan_data, logger)
        # A bundle given directly: its packed dbt projects against the checkout,
        # as a plan's are checked by ``_load_verified_plan``.
        _verify_bundle_dbt_projects(args, source_contract, logger)
    except CLIError as exc:
        _log_apply_failure(logger, start_time, exc)
        raise
    except KeyboardInterrupt:
        _log_apply_failure(logger, start_time, Exception("User interrupted"))
        logger.warning("⚠️ Execution interrupted by user")
        return 130
    from fluid_build.cli.plan import check_managed_streaming_placement, compile_managed_streaming

    streaming = compile_managed_streaming(source_contract, logger, command="apply")
    from fluid_build.streaming.compiler import has_unmanaged_work

    # A contract with a batch build or an expose of its own beside the managed builds:
    # the managed half is reconciled below, once the contract, build, data-loss and
    # --config-override checks have passed and the user has confirmed both halves once,
    # and the rest goes on through the engines as for any contract.
    mixed = bool(streaming) and has_unmanaged_work(source_contract)
    if streaming:
        _gate_managed_plan_binding(verified_plan_data, streaming, mixed=mixed)
    if streaming and not mixed:
        from fluid_build.streaming.runtime import reconcile

        _gate_contract_for_apply(source_contract, logger)
        if getattr(args, "build_id", None):
            raise CLIError(
                1,
                "apply_streaming_build_selection",
                {
                    "error": "Apply the whole managed streaming contract; partial build selection is not supported",
                },
            )
        # Before the hooks, kubectl and the SQL gateway.
        check_managed_streaming_placement(source_contract, logger)
        _ask_whose_default_bucket(
            source_contract, writes=True, creates=False, dry_run=effective_dry_run
        )
        hook_rc = _run_apply_hooks_for_source(args, source_contract, logger)
        if hook_rc:
            return hook_rc
        try:
            results = reconcile(
                source_contract,
                mode=resolved_mode.value,
                dry_run=effective_dry_run,
                workspace=_spark_workspace(args, verified_plan_data),
            )
        except (ValueError, OSError) as exc:
            raise CLIError(1, "apply_streaming_failed", {"error": str(exc)}) from exc
        for result in results:
            cprint(
                f"Flink {result['build']}: {result['status']} (delivery requires fluid verify)",
                markup=False,
            )
        return 0
    # The cloud of a table that a managed job writes is no question for the engine: it applies
    # the contract without that job, as ``fluid plan`` checks it.
    engine_contract = source_contract
    if mixed:
        from fluid_build.streaming.compiler import without_managed

        engine_contract = without_managed(source_contract)
    try:
        apply_engine = resolve_apply_engine(
            args, logger, contract=engine_contract, builds_only=needs_build(resolved_mode)
        )
    except CLIError:
        # What is wrong with the contract itself comes before the question which cloud to apply.
        _gate_contract_for_apply(
            source_contract, logger, local_masking=not needs_build(resolved_mode)
        )
        raise
    _note_unprovisioned_topics(source_contract, args, engine_contract)

    gate = check_data_loss_gate(
        resolved_mode,
        env=args.env,
        target_row_count=None,  # unknown until provider check added
        allow_data_loss=bool(getattr(args, "allow_data_loss", False)),
    )
    if gate.blocked:
        raise CLIError(
            1,
            "apply_mode_data_loss_blocked",
            {"mode": resolved_mode.value, "env": args.env, "reason": gate.reason},
        )

    # --- Pre-apply contract gate (11-stage pipeline stage 7) ---
    # Pre-0.7 rejection + JSON-schema validation, the gate ``fluid plan`` and
    # ``fluid validate`` run. Like the data-loss gate it sits above EVERY
    # early return: the OpenTofu branch (aws / gcp / snowflake / confluent /
    # IaC plugin clouds) and both engines' ``needs_build`` returns used to
    # skip it, so a schema-invalid contract reached ``tofu`` or the build
    # runner and could exit 0. One call per run, on the one loaded copy.
    # A build mode also checks the ids the build phase turns into paths, which
    # the schema admits more of, and then that ``--build-id`` names a build, in
    # the runner's order: on the OpenTofu engine the runner would only refuse
    # either after ``tofu apply``.
    try:
        # A build mode's runner refuses a masked SQL build in its own words, so the check of
        # the files the default apply writes is left to the modes that write them.
        _gate_contract_for_apply(
            source_contract, logger, local_masking=not needs_build(resolved_mode)
        )
        from fluid_build.cli.plan import print_governance_notes

        print_governance_notes(source_contract)
        if needs_build(resolved_mode):
            _gate_build_ids_for_apply(source_contract)
            _gate_selected_build_for_apply(source_contract, resolved_build_id)
            _gate_spark_builds_for_apply(source_contract, resolved_build_id)
            _gate_unwritten_job_models_for_apply(source_contract, args.contract, resolved_build_id)
            _gate_databricks_sdk_for_apply(
                source_contract,
                resolved_build_id,
                bool(getattr(args, "dry_run", False)),
                apply_engine,
            )
            _gate_compute_for_apply(args, engine_contract, verified_plan_data, resolved_build_id)
        if not (mixed and resolved_build_id in {a.build_id for a in streaming}):
            # Else the managed job alone runs.
            _check_where_it_writes(
                args,
                engine_contract,
                logger,
                opentofu=apply_engine == "opentofu",
                builds=needs_build(resolved_mode),
                build_id=resolved_build_id,
                job_first=mixed and not resolved_build_id,
                plan=verified_plan_data,
            )
        if mixed and (
            not resolved_build_id or resolved_build_id in {a.build_id for a in streaming}
        ):
            # Not for a build of the engines alone: the managed half is not touched then.
            check_managed_streaming_placement(source_contract, logger)
        on_aws = apply_engine != "opentofu" or not _leaves_aws_alone(args)
        # Without --provider the contract has one cloud, so nothing is left out.
        one_cloud = (
            apply_engine == "opentofu" and (getattr(args, "provider", None) or "auto") != "auto"
        )
        applied = _exposes_on(source_contract, args.provider) if one_cloud else None
        every_table = applied is None or mixed or needs_build(resolved_mode)
        _ask_whose_default_bucket(
            source_contract,
            writes=mixed,
            builds=needs_build(resolved_mode),
            # An apply of one cloud touches its own tables, and what a Spark job writes on AWS:
            # those start whatever --provider names.
            only=None if every_table else _spark_exposes(source_contract) | applied,
            creates=on_aws,
            applied=applied,
            dry_run=effective_dry_run,
        )
    except CLIError as exc:
        _log_apply_failure(logger, start_time, exc)
        raise
    # Warn-only, on every engine (OpenTofu, the build modes, the native engine).
    _warn_on_federated_consumes_drift(args, source_contract, logger)
    if mixed:
        if getattr(args, "config_override", None):
            # Read before the managed half starts: an invalid override must refuse the whole
            # apply, not follow a job that is already deployed.
            _read_config_override(args)
        if not _confirm_mixed_apply(args, streaming, resolved_mode, logger):
            return 0  # declined: neither half was touched
        managed_rc = _apply_managed_half(
            args,
            source_contract,
            streaming,
            verified_plan_data,
            resolved_mode,
            effective_dry_run,
            logger,
        )
        if managed_rc is not None:
            return managed_rc
        # The engines see the contract without the managed builds and the tables they
        # write, as plan gave them: derived from the checked contract, never re-read.
        from fluid_build.streaming.compiler import without_managed

        source_contract = without_managed(source_contract)
        if verified_plan_data is not None:
            from fluid_build._forge_extensions import as_written

            verified_plan_data["contract"] = as_written(source_contract)
    # Simple mode plans its actions from this copy: the contract exactly as
    # the gate above checked it (for a plan.json, its verified embedded
    # contract). ``source_contract`` is shared and can still change before
    # dispatch: the apply hooks get it, and ``--config-override`` is merged
    # into it after the gate.
    import copy as _copy

    gated_contract = _copy.deepcopy(source_contract)
    # A YAML source hands the build runner the gated contract; a plan.json
    # keeps handing it the attested plan (``plan_kwargs``), which embeds it.
    build_kwargs: Dict[str, Any] = plan_kwargs or {"contract": source_contract}

    # Spark job runs (``cli/_spark_apply.py``): compiled and checked against the bound plan
    # before anything is applied, reconciled after. Local runs (runtime: local) live in the
    # source contract's directory.
    from fluid_build.cli import _spark_apply as _spark

    spark_workspace = _spark_workspace(args, verified_plan_data)
    if apply_engine != "opentofu":
        # A Spark build on AWS is provisioned and run by the OpenTofu engine only; a local
        # one needs nothing provisioned, and this engine reconciles it the same way.
        _spark.refuse_without_opentofu(source_contract, apply_engine)
        local_spark_runs = _spark.prepare(
            source_contract,
            build_id=resolved_build_id,
            verified_plan=verified_plan_data,
            dry_run=effective_dry_run,
            workspace=spark_workspace,
            run_id=run_id,
        )
    if apply_engine == "opentofu":
        # Apply-time plugin hooks run on EVERY engine. They used to be
        # invoked only from the native path's YAML branch, several hundred
        # lines below this early return — so for aws / gcp / snowflake /
        # confluent (i.e. every cloud in ``OPENTOFU_DEFAULT_PROVIDERS``) a
        # registered scaffold-drift / lockfile / env-aware deploy guard
        # silently never ran and ``--force-pattern-drift`` had nothing to
        # override. A guard that fires on the toy local target and no-ops
        # against production clouds is a fail-open control, so the dispatch
        # is mirrored here, ahead of ``tofu init/plan/apply``.
        _hook_rc = _run_apply_hooks_for_source(args, source_contract, logger)
        if _hook_rc != 0:
            return _hook_rc
        engine_kwargs = _state_for_job_runs(source_contract, resolved_mode, resolved_build_id)
        spark_runs = _spark.prepare(
            source_contract,
            build_id=resolved_build_id,
            verified_plan=verified_plan_data,
            dry_run=effective_dry_run,
            workspace=spark_workspace,
            run_id=run_id,
        )
        _spark.warn_cluster_posture(spark_runs, logger, dry_run=effective_dry_run)
        rc = apply_via_opentofu(args, logger, contract=source_contract, **engine_kwargs)
        if rc == 0:
            rc = _spark.reconcile_after_apply(
                spark_runs,
                logger,
                dry_run=effective_dry_run,
                workspace=spark_workspace,
                # A contract that runs builds here also stops its removed local runs; an
                # apply of AWS builds alone leaves this machine's runs to the local env.
                contract=source_contract if any(r.local for r in spark_runs) else None,
                build_id=resolved_build_id,
            )
        # The OpenTofu engine provisions infrastructure only. Build-augmented
        # modes (amend-and-build / replace-and-build) still need their build
        # phase to run — mirror the native dispatch below so ``--build`` is
        # not silently dropped on the cloud-provider path.
        if rc == 0 and needs_build(resolved_mode):
            args.build_id = resolved_build_id
            from fluid_build.cli._apply_opentofu_engine import build_after_apply

            jobs = _jobs_from_state(engine_kwargs, source_contract)
            return build_after_apply(args, logger, source_contract, {**build_kwargs, **jobs})
        return rc

    try:
        # --- Build execution mode (absorbed from legacy 'fluid execute') ---
        # ``--mode amend-and-build`` / ``--mode replace-and-build`` delegate
        # to build_runners. Three paths in:
        #   1. Legacy ``--build <id>`` (auto-upgrades to amend-and-build).
        #   2. ``--mode amend-and-build --build <id>`` (explicit pair).
        #   3. ``--mode amend-and-build`` alone — the runner runs every
        #      build in the contract. Previously this branch required
        #      ``resolved_build_id`` to be set, which made bare
        #      ``--mode amend-and-build`` a silent no-op when the user
        #      forgot ``--build``. Now we delegate unconditionally for
        #      build-augmented modes; ``run_builds_from_args`` handles
        #      the "no filter → run all builds" case cleanly.
        # force_run=True mirrors the historical ``_from_apply=True`` semantic.
        if needs_build(resolved_mode):
            # Local Spark streams first, as the OpenTofu engine reconciles them before its
            # build phase.
            rc = _spark.reconcile_after_apply(
                local_spark_runs,
                logger,
                dry_run=effective_dry_run,
                workspace=spark_workspace,
                contract=source_contract,
                build_id=resolved_build_id,
            )
            if rc:
                return rc
            # Forward the resolved build_id (may be None — that's fine,
            # the runner iterates all builds when unfiltered).
            args.build_id = resolved_build_id
            from fluid_build.build_runners import run_builds_from_args

            return run_builds_from_args(args, logger, force_run=True, **build_kwargs)

        # Load contract or execution plan
        if verified_plan_data is not None:
            # The plan was loaded, digest-verified (plan-binding) and
            # mode-checked by ``_load_verified_plan`` at the top of ``run()``,
            # before engine dispatch and before the build early returns.
            #
            # SECURITY (TOCTOU): ``verified_plan_data`` is the deep copy of
            # exactly the structure the planDigest covered. Provider dispatch
            # derives the contract from it (``contract = plan_data.get(...)``
            # below) and simple mode takes its ``actions`` from it, so what
            # drives DDL is provably what was digest-checked, never a re-read
            # of the file. Operator-supplied ``--config-override`` is still
            # applied afterwards (an explicit apply-time input, not plan
            # tampering) and mutates a child of this copy only; the actions,
            # and a destructive mode's re-plan of ``gated_contract``, never
            # see it.
            plan_data = verified_plan_data

            contract = read_extensions(plan_data.get("contract", {}))
            # The embedded contract was schema-gated above the engine
            # dispatch (a plan minted by an older fluid, before the plan-time
            # gate existed, is still refused there).

            # --- Plan-format detection ---
            # Two plan.json shapes exist today:
            #
            # 1. plan.py output (Phase-6C canonical form): flat dict with
            #    top-level ``actions`` + ``total_actions`` + full ``contract``.
            #    Route to SIMPLE mode — provider detection + action dispatch
            #    walks the embedded contract the same way yaml-loaded contracts
            #    do.
            # 2. Legacy orchestration format: nested ``plan`` sub-key with
            #    ``contract_path`` + ``environment`` + ``phases``. Route to
            #    COMPLEX mode — FluidOrchestrationEngine consumes the
            #    ExecutionPlan dataclass directly.
            #
            # Heuristic: presence of ``plan_data["plan"]["phases"]`` identifies
            # the legacy format. Anything else is the flat plan.py shape.
            legacy_nested_plan = plan_data.get("plan")
            has_legacy_orchestration_plan = (
                isinstance(legacy_nested_plan, dict) and "phases" in legacy_nested_plan
            )

            if has_legacy_orchestration_plan:
                plan = ExecutionPlan(**legacy_nested_plan)
                use_simple_mode = False
            else:
                # plan.py flat format. Simple-mode path handles actions via
                # ``_actions_from_source``, which takes the verified plan's
                # ``actions`` (``plan_data`` below), never the file's.
                plan = None
                use_simple_mode = True
        else:
            # Loaded and schema-gated above the engine dispatch; apply exactly
            # that contract, never a re-read.
            contract = source_contract

            # Run plugin-registered apply-time hooks (entry-point group
            # ``fluid_build.apply_hooks``). Plugins can use these to verify
            # apply-time invariants — e.g. scaffold bundle digest drift,
            # lockfile freshness. ``--force-pattern-drift`` overrides any
            # reported drift.
            _hook_rc = _run_apply_hooks(
                contract,
                Path(args.contract).resolve().parent,
                logger,
                force=bool(getattr(args, "force_pattern_drift", False)),
                # The resolved apply env (the ``--env`` flag value). Forwarded
                # to opt-in hooks so env-aware guards see it directly instead
                # of depending on a CI-exported DEPLOY_ENV env var.
                env=getattr(args, "env", None),
            )
            if _hook_rc != 0:
                logger.error(
                    "apply aborted by an apply-time plugin hook. "
                    "Pass --force-pattern-drift to override."
                )
                return _hook_rc

            # Determine if this is a simple local execution (no orchestration engine needed)
            has_complex_config = any(
                key in contract
                for key in [
                    "infrastructure",
                    "terraform",
                    "sources",
                    "ingestion",
                    "monitoring",
                    "governance_policies",
                    "quality_expectations",
                    "catalog",
                    "service_registry",
                    "notifications",
                ]
            )

            use_simple_mode = not has_complex_config

            if use_simple_mode:
                # Simple mode - direct provider execution
                logger.info("Using simple execution mode (local provider)")
                plan = None
            else:
                # Complex mode - full orchestration
                plan_generator = FluidPlanGenerator(contract, args.env)
                plan = plan_generator.generate_execution_plan(args.contract)
                plan.global_timeout_minutes = args.timeout
                plan.dry_run = args.dry_run
                plan.parallel_phases = args.parallel_phases
                plan.rollback_strategy = RollbackStrategy(args.rollback_strategy)

        # Apply configuration overrides
        if args.config_override:
            contract.update(_read_config_override(args))

        # NOTE: the data-loss safety gate (``check_data_loss_gate``) used to
        # live here. It was hoisted to run BEFORE the apply-engine dispatch
        # so it also covers the build-augmented destructive mode
        # (``replace-and-build``), whose ``needs_build`` early-return
        # delegated to the build runner and returned before this point.
        # See the gate block above ``resolve_apply_engine``.

        try:
            # Simple mode execution
            if use_simple_mode:
                rc = _run_simple_apply(
                    args=args,
                    contract=contract,
                    gated_contract=gated_contract,
                    resolved_mode=resolved_mode,
                    execution_id=execution_id,
                    start_time=start_time,
                    logger=logger,
                    plan_data=verified_plan_data,
                )
            else:
                # Complex orchestration mode — extracted to _run_orchestrated_apply().
                rc = _run_orchestrated_apply(
                    args=args,
                    contract=contract,
                    plan=plan,
                    execution_id=execution_id,
                    start_time=start_time,
                    logger=logger,
                )
        except _ApplyDeclined:
            return 0  # declined at the prompt: nothing was applied, and nothing starts
        if rc:
            return rc
        # Local Spark streams, after the apply that succeeded, as after tofu apply.
        return _spark.reconcile_after_apply(
            local_spark_runs,
            logger,
            dry_run=effective_dry_run,
            workspace=spark_workspace,
            contract=source_contract,
            build_id=resolved_build_id,
        )

    except CLIError:
        duration = time.time() - start_time
        log_operation_failure(logger, "apply_contract", error="CLI error", duration=duration)
        raise
    except KeyboardInterrupt:
        duration = time.time() - start_time
        log_operation_failure(logger, "apply_contract", error="User interrupted", duration=duration)
        logger.warning("⚠️ Execution interrupted by user")
        return 130
    except Exception as e:
        # Let typed user errors bubble straight to main() for the rich
        # five-field Panel render — wrapping them in CLIError loses the
        # structured shape the catalog provides.
        from fluid_build.cli._errors import FluidUserError as _FUE

        if isinstance(e, _FUE):
            raise
        logger.error(f"💥 Unexpected error during execution: {e}")
        if args.debug:
            import traceback

            logger.error(traceback.format_exc())
        raise CLIError(1, "apply_execution_failed", {"error": str(e)})


# Plan-display + report-generation helpers — physically extracted to
# ``cli/_apply_reports.py``. ~240 LOC of post-execution renderers
# lifted without behaviour change. Re-exported here so existing test
# patches on ``fluid_build.cli.apply.<helper>`` flow through to the
# moved functions via the module-attribute-access indirection.
from fluid_build.cli._apply_reports import (  # noqa: E402,F401
    _confirm_execution,
    _display_dry_run_summary,
    _display_execution_plan,
    _export_metrics,
    _generate_final_report,
    _generate_html_report,
    _generate_json_report,
    _generate_markdown_report,
    _send_notifications,
)
