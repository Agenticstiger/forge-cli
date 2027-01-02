# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""FLUID Plan Command (v0.7.x).

Reads a v0.7.x contract and produces an execution plan via the
:class:`ProviderActionParser` (provider actions with dependency
resolution). Pre-0.7 contracts (0.4.0, 0.5.x) are no longer supported.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build._errors import spell
from fluid_build.attribution.keys import environment_scoped
from fluid_build.cli.console import cprint, cprint_literal, warning

from .. import _written_places
from .._contract_loader import refuse_unknown_contract
from .._errors import AwsScheduleRunsNoBuildError, FluidUserError
from .._schema_versions import at_least, from_08_on

# 11-stage pipeline: stage-6 → stage-7 plan-binding. ``plan.json`` carries
# ``bundleDigest`` (pins input bundle) + ``planDigest`` (catches an accidental
# edit of the plan file). Both are unkeyed SHA-256: integrity against accident,
# not authenticity. ``fluid apply`` re-verifies both before any DDL.
from ..forge.core.plan_digest import TOFU_PLAN_FIELD as _TOFU_PLAN_FIELD
from ..forge.core.plan_digest import (
    CollidingKeysError,
    coerce_keys_to_str,
    inject_digests,
    is_bundle_path,
)
from ..observability.tracing import traced_stage as _traced_stage
from ._common import (
    CLIError,
    build_provider,
    load_contract_with_overlay,
    resolve_provider_from_contract,
)
from ._logging import error, info, warn

# Path-B scheduling engines. When ``orchestration.engine`` matches one of
# these, plan.py invokes the provider-native scheduler planner so the
# scheduling resources (Snowflake tasks, an MWAA environment) land
# inside ``plan.json`` and get applied alongside DDL in stage 7. Path-A
# engines (airflow/prefect/dagster) go through ``fluid generate schedule``
# + ``fluid schedule-sync`` and do not need plan-time action emission.
_PATH_B_ENGINES = {"eventbridge", "snowflake_tasks", "mwaa", "step-functions"}


# Try to import 0.7.1 provider action support
try:
    from ..forge.core.provider_actions import ProviderActionParser

    PROVIDER_ACTIONS_AVAILABLE = True
except ImportError:
    PROVIDER_ACTIONS_AVAILABLE = False

# Try Rich for better output
try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

COMMAND = "plan"


def _default_fluid_version() -> str:
    """Return the latest bundled FLUID schema version (dynamic lookup).

    Used as the fallback when a contract doesn't declare ``fluidVersion``
    — instead of hardcoding a number that goes stale every release, we
    ask ``SchemaManager`` which version is the newest bundled schema on
    disk. When we ship 0.8.x, the fallback tracks it automatically.

    Lazy-imported so ``plan.py``'s module load doesn't pull the full
    schema_manager graph for ``--help`` invocations.
    """
    from fluid_build.schema_manager import SchemaManager

    return SchemaManager.latest_bundled_version()


def write_json_idempotent(path: str, obj: Any) -> None:
    """
    Idempotent file write - only writes if content changed.

    This follows declarative infrastructure principles:
    - Same input → same output (deterministic)
    - No unnecessary filesystem changes
    - Preserves timestamps if content unchanged
    - Better for CI/CD (doesn't trigger unnecessary rebuilds)
    """
    # Serialize to string with consistent formatting. Coerce non-str dict
    # keys to str first: a contract with a YAML magic-word key (on/off/
    # yes/no) yields a Python bool key, and ``sort_keys=True`` cannot
    # order a mixed bool/str key set (TypeError). See plan_digest.py.
    new_content = json.dumps(
        coerce_keys_to_str(obj), indent=2, sort_keys=True
    )  # sort_keys for determinism

    # Check if file exists and content is identical (a link at the name is always replaced)
    if Path(path).exists() and not Path(path).is_symlink():
        try:
            with open(path, encoding="utf-8") as f:
                existing_content = f.read()

            if existing_content == new_content:
                # Content unchanged - skip write (preserves timestamp)
                return
        except OSError:
            # If we can't read the file, proceed with write
            pass

    # Write only if new or changed, where the path is named and never through a link
    # (util/own_files makes the folders, as mkdir -p did).
    from fluid_build.util.own_files import write_text

    write_text(path, new_content)


def register(subparsers: argparse._SubParsersAction):
    """Register the plan command (v0.7.x)."""
    p = subparsers.add_parser(
        COMMAND,
        help="Generate execution plan from FLUID contract",
        description="""
Generate an execution plan from a FLUID v0.7.x data product contract.

Uses :class:`ProviderActionParser` with dependency resolution to walk
``builds[]`` / ``exposes[]`` and emit ordered actions per provider.
Pre-0.7 contracts (0.4.0, 0.5.x) are no longer supported.

The plan shows the sequence of operations needed to build and deploy
the data product, including infrastructure provisioning, data
transformations, access grants, and orchestration tasks.
        """.strip(),
        epilog="""Examples:
  # Plan a contract (generates execution plan)
  fluid plan contract.fluid.yaml
  fluid plan contract.fluid.yaml --verbose

  # Custom output locations
  fluid plan contract.fluid.yaml --out my-plan.json
  fluid plan contract.fluid.yaml --env prod --out production-plan.json

  # Environment-specific planning
  fluid plan contract.fluid.yaml --env staging
  fluid plan contract.fluid.yaml --env test --out test-plan.json

  # Verbose output with detailed action information
  fluid plan contract.fluid.yaml --verbose

  # Proof gate: save the OpenTofu plan; `fluid apply plan.json` applies exactly it
  fluid plan contract.fluid.yaml --tofu --state-backend s3://bucket/key""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "contract",
        nargs="?",
        default=None,
        help=(
            "Path to the contract.fluid.yaml file. When omitted, "
            "auto-finds it in the current directory."
        ),
    )
    p.add_argument("--env", help="environment overlay (dev, staging, prod)")
    from fluid_build.forge.core.apply_modes import PLAN_CHOICES

    p.add_argument(
        "--mode",
        choices=PLAN_CHOICES,
        default=None,
        help=(
            "Apply mode the plan is being generated FOR. Stamped into "
            "plan.json so a subsequent ``fluid apply plan.json --mode X`` "
            "can detect a mismatch and refuse rather than running an "
            "additive apply when the operator asked for replace. "
            f"Choices: {' | '.join(PLAN_CHOICES)}. "
            "When unset, the plan is generated mode-less and apply must "
            "use the same."
        ),
    )
    p.add_argument(
        "--out",
        "--output",
        dest="out",
        default="plan.json",
        help="output file for the execution plan (default: plan.json in the current directory). "
        "The plan carries digests that `fluid apply` checks; they catch an accidental edit, "
        "not a deliberate one, and do not show who made the plan.",
    )
    p.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="show detailed action information with Rich formatting",
    )
    p.add_argument(
        "--validate-actions",
        action="store_true",
        help="validate generated actions against ProviderAction schema (SDK)",
    )
    p.add_argument(
        "--estimate-cost",
        action="store_true",
        # Hidden until a provider implements ``estimate_cost``: none does, so the flag has
        # nothing to ask for. It stays accepted (callers pass it) and says so.
        help=argparse.SUPPRESS,
    )
    # Three states: unset (the default check), --check-sovereignty (the provider hook
    # too, and the verdict printed) and --no-check-sovereignty (skipped, logged).
    p.add_argument(
        "--check-sovereignty",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "the contract's sovereignty policy is checked before the plan is "
            "written (the check fluid validate runs), and a blocking verdict "
            "(enforcementMode 'strict', or an explicitly denied region) exits 1 "
            "and writes no plan. --check-sovereignty also asks the provider's "
            "own hook and prints the verdict; --no-check-sovereignty skips the "
            "check, logged at WARNING (apply keeps its own checks)"
        ),
    )
    # ``default=SUPPRESS`` so a global ``fluid --provider X plan ...`` is not
    # silently overwritten by this subparser's default (see cli/apply.py).
    p.add_argument(
        "--provider",
        default=argparse.SUPPRESS,
        help="override provider name (default: from contract)",
    )
    p.add_argument("--project", help="override project/account (default: from contract)")
    p.add_argument("--region", help="override region/location (default: from contract)")
    p.add_argument(
        "--tofu",
        action="store_true",
        help=(
            "also run `tofu plan` as `fluid apply` would (OpenTofu-engine providers) "
            "and bind the saved plan into plan.json: `fluid apply plan.json` then "
            "applies exactly that plan, on the target (account, project, region) it was "
            "made for. Next to it, mode 0600: plan.tfplan, plan.tfplan.json, the GitLab "
            "terraform report plan.gitlab-tofu.json and the provider lock "
            "plan.terraform.lock.hcl (named after --out); hand plan.json, the .tfplan and "
            "the lock to the runner that applies"
        ),
    )
    p.add_argument(
        "--state-backend",
        default=None,
        help="with --tofu: the OpenTofu state `fluid apply` will use (as on apply)",
    )
    p.add_argument(
        "--state-owner-env",
        metavar="ENV",
        default=None,
        help=argparse.SUPPRESS,
    )
    p.add_argument(
        "--adopt-shared-container",
        action="store_true",
        default=False,
        help="with --tofu: as on apply (take ownership of a shared pool; audited)",
    )
    p.add_argument(
        "--adopt-tables",
        action="store_true",
        default=False,
        help=(
            "with --tofu: as on apply (take over the existing objects the contract names; on "
            "AWS, only a Glue table that matches the contract; the saved plan imports them)"
        ),
    )
    p.add_argument(
        "--allow-iceberg-update",
        action="store_true",
        default=False,
        help="with --tofu: as on apply (the saved plan updates live Iceberg tables in place)",
    )
    p.add_argument(
        "--ensure-opentofu",
        action="store_true",
        default=False,
        help="with --tofu: provision a pinned, verified `tofu` if it is missing (as on apply)",
    )
    p.add_argument(
        "--html",
        dest="html_output",
        nargs="?",
        const="plan.html",
        default=None,
        help="generate HTML visualization (default path: plan.html in the current directory)",
    )
    p.add_argument(
        "--odps",
        dest="odps_path",
        default=None,
        metavar="PATH",
        help=(
            "an ODPS 4.3 development draft document that pins the bundle: verify the bundle "
            "being planned against its contract profile's checksum, and stop on a mismatch"
        ),
    )
    p.add_argument(
        "--odps-contract",
        dest="odps_contract",
        default=None,
        metavar="NAME",
        help="with --odps: the contract profile that names the bundle (default: default)",
    )
    p.set_defaults(cmd=COMMAND, func=run)


def _refuse_flags_that_need_tofu(args) -> None:
    """The flags whose decision is made in OpenTofu's plan, which a plan without ``--tofu``
    does not make: it must not look as if it had."""
    if getattr(args, "tofu", False):
        return
    # The tables are compared with the contract in OpenTofu's plan of them.
    if getattr(args, "adopt_tables", False):
        raise CLIError(
            1,
            "plan_adopt_tables_needs_tofu",
            {
                "error": "--adopt-tables checks each existing table against the contract "
                "in OpenTofu's plan of it, so it needs --tofu",
                "remediation": ["fluid plan <contract> --tofu --adopt-tables"],
            },
        )
    # A plan without --tofu is planned again by ``fluid apply``, which takes the flag itself.
    if getattr(args, "allow_iceberg_update", False):
        raise CLIError(
            1,
            "plan_allow_iceberg_update_needs_tofu",
            {
                "error": "--allow-iceberg-update decides what OpenTofu's plan updates in "
                "place, so it needs --tofu; a plan without it is planned again by "
                "`fluid apply`, which takes the flag itself",
                "remediation": [
                    "fluid plan <contract> --tofu --allow-iceberg-update",
                    "or: fluid apply plan.json --allow-iceberg-update",
                ],
            },
        )


def _planned_env_of(args: argparse.Namespace) -> Optional[str]:
    """:func:`_planned_env` for a command line: its contract argument, a bundle or not."""
    contract = getattr(args, "contract", None)
    return _planned_env(args, Path(contract) if contract and is_bundle_path(contract) else None)


def _planned_env(args: argparse.Namespace, bundle_path: Optional[Path]) -> Optional[str]:
    """The overlay env the planned contract carries: a bundle's own, else ``--env``.

    A bundle is never re-overlaid (``load_contract_with_overlay``), so its
    MANIFEST's env is the one its contract carries; ``check_bundle_env`` has
    already refused an ``--env`` that contradicts it.
    """
    requested = getattr(args, "env", None) or None
    if bundle_path is not None:
        try:
            from fluid_build.forge.core.bundle import read_bundle_source

            source = read_bundle_source(bundle_path)
        except Exception:  # noqa: BLE001 - inject_digests reports an unreadable bundle
            source = None
        if source and source.get("env"):
            return str(source["env"])
    return str(requested) if requested else None


def _verify_odps_contract(args: argparse.Namespace, logger: logging.Logger) -> None:
    """``--odps``: the bundle being planned is the one the document's contract profile pins."""
    from fluid_build.cli.security import validate_cli_path
    from fluid_build.forge.core import odps_contract

    if not is_bundle_path(args.contract):
        raise CLIError(
            1,
            "plan_odps_needs_bundle",
            {"error": "--odps checks the bytes of a bundle: plan the .tgz that was published."},
        )
    if not args.odps_path.strip():
        raise CLIError(1, "plan_odps_needs_document", {"error": "--odps names no document."})
    document = validate_cli_path(args.odps_path, mode="read", file_type="ODPS document")
    try:
        odps_contract.verify_archive(
            odps_contract.load_document(Path(document)),
            Path(args.contract),
            "default" if args.odps_contract is None else args.odps_contract,
        )
    except odps_contract.OdpsContractError as exc:
        raise CLIError(
            1,
            exc.event,
            {
                "odps": str(document),
                "message": str(exc),
                "expected": exc.expected,
                "actual": exc.actual,
            },
        ) from exc
    logger.info("odps_contract_verified", extra={"odps": str(document)})


@_traced_stage("plan")
@environment_scoped(_planned_env_of)
def run(args, logger: logging.Logger) -> int:
    """
    Main entry point — accepts a v0.7.x contract path or pre-built
    ``plan.json``, dispatches to ``ProviderActionParser`` for the
    canonical action graph, and writes the merged plan + binding
    digest to ``plan.json`` in the current directory (or the path
    given by ``--out``).
    """
    try:
        _refuse_flags_that_need_tofu(args)
        # ``is not None``: ``--odps ""`` (an unset variable) must not skip the check.
        if isinstance(getattr(args, "odps_path", None), str):
            _verify_odps_contract(args, logger)  # before anything is loaded or written
        elif isinstance(getattr(args, "odps_contract", None), str):
            # A named profile with no document would be a check that does not run.
            raise CLIError(
                1,
                "plan_odps_contract_needs_odps",
                {"error": "--odps-contract names a profile of a document: give it with --odps."},
            )

        # UX hardening — accept bare ``fluid plan`` when CWD has a contract.
        from fluid_build.cli._common import auto_find_contract

        if not auto_find_contract(args):
            raise CLIError(
                1,
                "contract_required",
                {
                    "message": (
                        "No contract path supplied and no ``contract.fluid.yaml`` "
                        "found in the current directory."
                    )
                },
            )

        # F1 / F6: validate the operator-supplied contract/plan path
        # (traversal, forbidden system paths, symlink) before it reaches
        # the loader. ``.tgz`` bundles and ``.json`` plans are accepted.
        from fluid_build.cli.security import validate_cli_path

        args.contract = str(validate_cli_path(args.contract, mode="read", file_type="contract"))

        # F1: validate the ``--out`` plan write target.
        if getattr(args, "out", None):
            args.out = str(
                validate_cli_path(args.out, mode="write", must_exist=False, file_type="output")
            )

        # F1: validate the ``--html`` write target when set.
        if getattr(args, "html_output", None):
            args.html_output = str(
                validate_cli_path(
                    args.html_output, mode="write", must_exist=False, file_type="HTML report"
                )
            )

        # Load contract with environment overlay
        contract = load_contract_with_overlay(args.contract, getattr(args, "env", None), logger)
        fluid_version = contract.get("fluidVersion", _default_fluid_version())

        # --- Pre-plan contract gate ---------------------------------------
        # ``fluid plan`` used to plan ANY contract — including a pre-0.7
        # end-of-life contract or a structurally-broken one — and emit a
        # signed ``plan.json`` with exit 0. That let an invalid contract
        # slip into stage-7 apply. Run the same gates ``fluid validate``
        # runs (pre-0.7 rejection + JSON-schema validation) BEFORE any
        # plan generation or write. A failure raises ``CLIError`` →
        # non-zero exit, no plan.json written.
        _gate_contract_for_plan_or_apply(contract, logger, command="plan")
        refuse_credential_variables(contract)
        refuse_unchosen_dbt_warehouse(contract)
        _warn_unusable_build_ids(contract)
        _note_local_masking(contract)
        _warn_unapplied_masking(contract)
        print_governance_notes(contract)
        _warn_local_urls(contract, args)
        from fluid_build.cli._snowflake_build_role import build_role_notes

        _print_notes(build_role_notes(contract))

        # --- --provider gate -------------------------------------------------
        # ``--provider`` reaches ``build_provider`` only on the legacy planner
        # path and the opt-in cost/sovereignty hooks; the ``providerActions[]``
        # path never reads it. So ``fluid plan c.yaml --provider nosuchcloud``
        # printed a normal plan and exited 0 — an accepted-and-discarded
        # option, while ``fluid apply`` and ``fluid test`` both reject the same
        # value. Validate it here, on every plan path, with the same registry
        # and the same ``provider_unknown`` error apply raises.
        _gate_provider_flag(getattr(args, "provider", None), logger)

        # --- Sovereignty gate ------------------------------------------------
        # ``fluid validate`` refuses a contract whose own sovereignty policy blocks
        # where it puts data, and ``fluid plan`` wrote a plan for it anyway unless
        # ``--check-sovereignty`` was passed. Now the built-in policy engine (the
        # checker validate runs) decides by default, before any plan is generated
        # or written: a blocking verdict raises and no plan.json is written. It
        # builds no provider, so a plain plan stays off the cloud SDKs.
        # ``--check-sovereignty`` runs it too and then asks the provider's hook,
        # before the write below: a hook that reports nothing must not make the
        # explicit check weaker than the default. ``--no-check-sovereignty`` skips
        # the check, said on the console and logged at WARNING for audit, as
        # ``fluid apply --no-verify-plan-binding`` is.
        check_sovereignty = getattr(args, "check_sovereignty", None)
        if check_sovereignty is not False:
            _gate_sovereignty(contract, args.contract, logger, say=not check_sovereignty)
        else:
            warning(
                "Sovereignty check skipped (--no-check-sovereignty): the plan is written "
                "whatever the contract's sovereignty policy says."
            )
            warn(
                logger,
                "--no-check-sovereignty: the sovereignty check was SKIPPED. The plan "
                "is written whatever the contract's sovereignty policy says; fluid "
                "apply keeps its own checks. Make sure this is recorded in the change "
                "log.",
                event="sovereignty_check_skipped",
                contract=args.contract,
            )

        info(
            logger,
            "plan_start",
            contract=args.contract,
            version=fluid_version,
            env=getattr(args, "env", None),
        )

        # Version-aware routing
        from fluid_build.streaming.compiler import (
            compile_contract,
            has_unmanaged_work,
            without_managed,
        )

        streaming = compile_contract(contract)
        # A contract that also holds a batch build, or an expose no managed build writes,
        # is planned twice over: the managed actions first, then everything else as usual.
        mixed = bool(streaming) and has_unmanaged_work(contract)
        pure_streaming = bool(streaming) and not mixed
        # The engines plan the contract without the managed builds and the tables they
        # write: the job creates and commits that table, and it runs on its own.
        rest = without_managed(contract) if mixed else contract
        # What fluid apply refuses in the OpenTofu emitter, before any plan is written.
        # A purely managed contract never reaches the emitter, and ``--tofu`` emits it again below.
        if not pure_streaming and not getattr(args, "tofu", False):
            _gate_apply_emitter(rest, args, logger)
        if pure_streaming:
            plan = {
                "format_version": fluid_version,
                "generated_at": time.time(),
                "mode": getattr(args, "mode", None),
                "contract": contract,
                "contract_metadata": {
                    "id": contract.get("id"),
                    "version": fluid_version,
                    "source_path": str(Path(args.contract).resolve()),
                },
                "actions": [
                    artifact.plan_action(step) for step, artifact in enumerate(streaming, 1)
                ],
                "total_actions": len(streaming),
            }
        else:
            if _should_use_provider_actions(rest, logger):
                plan = _plan_with_provider_actions(rest, args, logger)
            else:
                plan = _plan_legacy(rest, args, logger)
            if mixed:
                plan["contract"] = contract  # apply derives the same view from it
                _put_managed_actions_first(plan, streaming)

        # --- Path-B scheduling (stage 6 ⇒ stage 7 pipeline) -----------------
        # When ``orchestration.engine`` selects a provider-native scheduler
        # (Snowflake Tasks / MWAA; an AWS schedule nothing runs is refused), merge the
        # schedule actions into ``plan["actions"]`` so stage-7 apply creates
        # them alongside DDL. Path-A engines (airflow/prefect/dagster) emit
        # DAG files via ``fluid generate schedule`` — handled in stage 3, not
        # here — so schedule wiring is a no-op for them.
        schedule_actions = _plan_schedule_actions(rest, args, logger)
        if schedule_actions:
            existing = plan.get("actions") or []
            plan["actions"] = list(existing) + schedule_actions
            plan["total_actions"] = len(plan["actions"])

        # What the apply makes outside OpenTofu (a Databricks Genie space), before the digests.
        if not pure_streaming:
            _append_output_port_actions(plan, rest, args, logger)

        # --- Packaging truthfulness (RFC-packaging-modes.md file 8) ---------
        # plan.json is the digest-bound artifact the human reviews, and
        # untouched it would list container-*creation* actions for containers
        # the emit path (correctly) refuses to own under `packaging.mode:
        # shared` — an approved plan claiming it will create a pool it must
        # never own. Drop those actions and stamp the effective ownership so
        # the approver reads it off the plan instead of recomputing the
        # two-level precedence.
        #
        # Runs BEFORE inject_digests so planDigest covers both. One
        # chokepoint here rather than per-provider, so it holds for the
        # abstract-op path and the native planner path alike. A contract with
        # no `packaging` block is returned untouched — no new key, no digest
        # churn. Function-local import: `iac` pulls every provider plugin and
        # must stay off the `fluid --help` cold path.
        # Consumed Kafka subjects, read from their registry and checked against the
        # declared stream schema (online: `fluid validate` stays offline). Before the
        # digests, which cover the subject versions checked. Function-local: httpx/boto3.
        from fluid_build.schema_registry.verify import attach_registry_checks

        plan = attach_registry_checks(plan, contract, provider=getattr(args, "provider", None))
        # What the apply's state holds against the schema a Kafka topic's subject is about
        # to get, under the subject's mode: from the state alone, no registry is read.
        from fluid_build.cli import _plan_schema_compat

        _plan_schema_compat.report(_plan_schema_compat.check(contract, args, logger))
        from fluid_build.iac.plan_packaging import apply_packaging_to_plan

        plan = apply_packaging_to_plan(plan, contract)

        # --- Plan-binding digests (stage 6 ⇒ stage 7 pipeline) --------------
        # ``bundleDigest`` pins the input bundle when the contract is a tgz;
        # ``planDigest`` catches an accidental edit of plan.json between stages 6
        # and 7. Both are unkeyed, so they do not show who made the plan. Both are
        # verified by ``fluid apply`` before any DDL runs.
        bundle_path: Path | None = Path(args.contract) if is_bundle_path(args.contract) else None
        if bundle_path is not None:
            # ``contract_metadata.source_path`` names the BUNDLE, whose
            # directory is not where its relative ``location.path`` values
            # belong. Record the source contract the bundle's MANIFEST names,
            # under planDigest, so apply anchors a bundle-planned build where
            # a contract-planned one lands (``source_contract_path``).
            from fluid_build._contract_loader import resolve_source_contract

            source_contract, why = resolve_source_contract(bundle_path)
            meta = plan.get("contract_metadata")
            if source_contract is not None and isinstance(meta, dict):
                meta["source_contract"] = str(source_contract)
            elif source_contract is None:
                logger.warning(
                    "source_contract_unresolved: bundle %s %s; the plan records no "
                    "source contract, so relative binding paths will be anchored at "
                    "the bundle's directory when it is applied",
                    bundle_path,
                    why,
                )
        # The overlay env the embedded contract was loaded with, under
        # planDigest. ``fluid apply plan.json`` builds that contract, and a
        # build's consumes[] upstreams must be read with the same overlay
        # (``build_runners.base._run_env``); it used to read their base
        # bindings unless apply was given --env again. No env, no key.
        planned_env = _planned_env(args, bundle_path)
        plan_meta = plan.get("contract_metadata")
        if planned_env and isinstance(plan_meta, dict):
            plan_meta["env"] = planned_env
        # What the cost-attribution keys are and which resources carry them, under planDigest
        # so an approved plan.json names the keys apply will write. Function-local: the block
        # builds from the IaC emitters, which stay off the `fluid --help` cold path.
        from fluid_build.attribution.block import build_attribution_block, untagged_warning

        from ._common import contract_for_attribution
        from .generate_iac import _resolve_provider

        try:
            attribution_provider: Optional[str] = _resolve_provider(
                contract, getattr(args, "provider", None) or "auto"
            )
        except CLIError:
            attribution_provider = None
        attribution_notes: list = []
        plan["attribution"] = build_attribution_block(
            contract_for_attribution(contract, stage="plan"),
            plan.get("actions") or [],
            planned_env or getattr(args, "env", None),
            source=getattr(args, "contract", None),
            provider=attribution_provider,
            notes=attribution_notes,
        )
        for note in attribution_notes:
            logger.warning("attribution: %s", note)
        # The class, warehouse and source of each Snowflake build, under planDigest too.
        from fluid_build import compute_policy, compute_snapshot

        try:
            compute_snapshot.record_on_plan(
                plan, rest, args.contract, planned_env or getattr(args, "env", None), logger
            )
        except compute_policy.ComputePolicyError as exc:
            raise CLIError(
                1, "plan_bundle_invalid", {"bundle": str(bundle_path), "error": str(exc)}
            )
        untagged = untagged_warning(plan["attribution"])
        if untagged:
            logger.warning("attribution: %s", untagged)
        if bundle_path is None:
            _bind_dbt_projects_of_checkout(plan, contract, args.contract, logger)
        # plan.json holds the contract as written, and so does each step that repeats a piece
        # of it. Once, before the digests are made.
        from fluid_build._forge_extensions import as_written

        plan = as_written(plan)
        try:
            plan = inject_digests(plan, bundle_path=bundle_path)
        except FileNotFoundError as exc:
            raise CLIError(
                1,
                "plan_bundle_missing",
                context={"bundle": str(bundle_path), "error": str(exc)},
            )
        except CollidingKeysError as exc:
            raise CLIError(1, "plan_keys_collide", {"error": str(exc)}) from None
        except ValueError as exc:
            # ``read_bundle_digest`` raises ValueError on malformed MANIFEST
            # or broken tarball. Surface as a dedicated event so CI logs
            # don't blur bundle tamper with generic planner failure.
            raise CLIError(
                1,
                "plan_bundle_invalid",
                context={"bundle": str(bundle_path), "error": str(exc)},
            )

        # --check-sovereignty: the provider's hook, else the built-in engine, with
        # the verdict printed. Before the write, like the default gate, so a
        # blocking verdict leaves no plan behind. The *contract* decides what
        # blocks: ``_report_sovereignty`` reports True only when its
        # ``sovereignty.enforcementMode`` is strict, a finding is an error (an
        # explicitly denied region), or a provider hook reported violations.
        hook_provider = None
        provider_flag: Optional[str] = None
        if check_sovereignty or getattr(args, "estimate_cost", False):
            provider_flag, hook_provider = _hook_provider(args, contract, logger)
        # NB: deliberately *not* gated on ``hook_provider`` — a provider that
        # failed to build must not silently swallow an explicitly requested
        # governance check. ``_report_sovereignty`` handles ``None``.
        if check_sovereignty and _report_sovereignty(
            contract, hook_provider, provider_flag, logger
        ):
            raise CLIError(1, "sovereignty_violation", {"contract": args.contract})

        # --- The saved OpenTofu plan (proof gate) ---------------------------
        # After every gate that can refuse the plan (the bundle, sovereignty), so a
        # refusal leaves no saved plan behind; re-bound (``force``: a mutation made
        # here, as for ``cost_estimate``) so planDigest covers the saved plan's
        # sha256 and an approval of plan.json is an approval of the exact `tofu apply`.
        if getattr(args, "tofu", False):
            plan[_TOFU_PLAN_FIELD] = _plan_tofu(rest, pure_streaming, args, logger)
            plan = inject_digests(plan, bundle_path=bundle_path, force=True)

        # Write plan to file (idempotent - only if changed)
        write_json_idempotent(args.out, plan)

        # Validate actions against SDK schema if requested
        if getattr(args, "validate_actions", False):
            _validate_plan_actions(plan, logger)

        # Display plan
        if RICH_AVAILABLE and getattr(args, "verbose", False):
            _display_plan_rich(plan, contract)
        else:
            _display_plan_simple(plan, logger, output_path=args.out)

        # A build that names nothing to run is valid and in the plan, and nothing runs for it.
        from fluid_build._open_names import builds_that_run_nothing

        for idle in builds_that_run_nothing(contract):
            cprint_literal(idle.note)

        # A Spark build's EMR on EC2 cluster where Spot can take its driver or application
        # master: warned, never refused, and not in plan.json (the cluster is its owner's).
        from fluid_build.cli._spark_apply import plan_posture

        plan_posture(contract, logger)

        # --- Advanced hook: cost estimation ---
        if getattr(args, "estimate_cost", False) and not hook_provider:
            cprint("\nCost estimation is not available: the provider could not be loaded.")
        elif getattr(args, "estimate_cost", False):
            from fluid_build.cli.hooks import run_estimate_cost

            actions_list = plan.get("actions", [])
            estimate = run_estimate_cost(hook_provider, actions_list, logger)
            if estimate is not None:
                cprint(
                    f"\nEstimated cost: ${estimate.monthly:.2f}/month"
                    f" + ${estimate.one_time:.2f} one-time"
                    f" ({estimate.currency})"
                )
                if estimate.notes:
                    cprint(f"  Note: {estimate.notes}")
                plan["cost_estimate"] = estimate.to_dict()
                # Re-inject digests — cost_estimate was added AFTER the
                # first inject, so planDigest no longer covers the plan
                # body. Recompute to keep the stage-7 digest gate honest.
                # ``force=True``: the plan is already bound from the
                # injection above; this is a deliberate, in-process
                # re-bind over a mutation we just made ourselves, so we
                # opt past inject_digests' overwrite guard (J7).
                plan = inject_digests(plan, bundle_path=bundle_path, force=True)
                write_json_idempotent(args.out, plan)
            else:
                cprint("\nCost estimation is not available: this provider does not implement it.")

        # --- HTML visualization (--html flag, absorbs preview/viz-plan) ---
        html_path = getattr(args, "html_output", None)
        if html_path:
            try:
                from .viz_plan import render_plan_html

                render_plan_html(args.out, html_path, logger)
                cprint(f"HTML report: {html_path}")
            except Exception:
                warn(logger, "plan visualizer not available", event="html_render_skipped")

        info(
            logger,
            "plan_success",
            output=args.out,
            actions=plan.get("total_actions", 0),
            version=fluid_version,
        )

        return 0

    except CLIError:
        raise
    except AwsScheduleRunsNoBuildError:
        # Typed, with its own why and fix, and the same text `generate iac` and `apply` show.
        raise
    except Exception as e:
        raise CLIError(1, "planner_failed", context={"error": str(e)})


def _put_managed_actions_first(plan: Dict[str, Any], streaming: Any) -> None:
    """Put the managed Flink actions ahead of the plan of everything else, renumbering it.

    The managed actions keep the shape and step numbers a purely managed plan gives them,
    so apply binds them by recompiling; the rest follow with their steps shifted. Each
    build lands in exactly one of the two halves, and a managed action is told apart by its
    ``provider``.
    """
    managed = [artifact.plan_action(step) for step, artifact in enumerate(streaming, 1)]
    rest = [dict(action) for action in plan.get("actions") or []]
    for action in rest:
        if isinstance(action.get("step"), int):
            action["step"] += len(managed)
    plan["actions"] = managed + rest
    plan["total_actions"] = len(plan["actions"])
    graph = plan.get("dependency_graph")
    if isinstance(graph, dict) and isinstance(graph.get("nodes"), list):
        graph["nodes"] = [a["action_id"] for a in managed] + graph["nodes"]


def _plan_tofu(
    contract: Dict[str, Any], streaming: bool, args: argparse.Namespace, logger: logging.Logger
) -> Dict[str, Any]:
    """``--tofu``: ``tofu plan -out`` for an OpenTofu-engine contract, kept next to the
    plan (``cli/_apply_opentofu_engine.py::plan_with_opentofu``). Returns the record
    bound into plan.json."""
    from fluid_build.cli._apply_opentofu_engine import plan_with_opentofu, resolve_apply_engine

    engine = "streaming" if streaming else resolve_apply_engine(args, logger, contract=contract)
    if engine != "opentofu":
        raise CLIError(
            1,
            "plan_tofu_unsupported",
            {
                "error": "--tofu saves an OpenTofu plan, and `fluid apply` does not run "
                f"OpenTofu for this contract (its apply engine is {engine!r})",
                "remediation": ["Plan it without --tofu."],
            },
        )
    return plan_with_opentofu(args, logger, contract, args.out)


def _bind_dbt_projects_of_checkout(
    plan: Dict[str, Any], contract: Dict[str, Any], contract_path: str, logger: logging.Logger
) -> None:
    """Record ``dbtProjects`` in a plan made from a contract file: the files each dbt build reads.

    Read from the checkout where the dbt runner will find them (anchored at the
    contract file), under ``planDigest``; ``fluid apply plan.json`` refuses a project
    that differs. Planning never fails over a project: one that cannot be bound is
    recorded as ``{"unbound": <why>}`` with a WARNING, and the apply refuses it. A
    contract with no dbt build adds no key. Function-local imports keep the dbt
    runner off the ``fluid --help`` cold path.
    """
    from fluid_build.build_runners.dbt.project_files import (
        collect_plan_projects,
        unnamed_dbt_builds,
    )

    embedded = plan.get("contract")
    planned = embedded if isinstance(embedded, dict) else contract
    for index in unnamed_dbt_builds(planned):
        warn(
            logger,
            f"builds[{index}]: a dbt build needs an id for fluid plan to bind its project; "
            "give it one. fluid apply of this plan will refuse it until it has one.",
            event="plan_dbt_project_unnamed",
            build_index=index,
        )
    record = collect_plan_projects(planned, Path(contract_path).resolve())
    if not record:
        return
    plan["dbtProjects"] = record
    for build_id, entry in record.items():
        if "unbound" in entry:
            warn(
                logger,
                f"fluid plan could not bind the dbt project of build {build_id!r}: "
                f"{entry['unbound']}. fluid apply of this plan will refuse it until "
                "fluid plan runs where the project is.",
                event="plan_dbt_project_unbound",
                build=build_id,
            )


def _report_sovereignty(
    contract: Dict[str, Any],
    hook_provider: Any,
    provider_name: Optional[str],
    logger: logging.Logger,
) -> bool:
    """Render the ``--check-sovereignty`` verdict. Returns True to block.

    The invariant this function exists to hold: **the word ``PASS`` is printed
    only when a check actually ran and found nothing.** Absence of a check is
    never rendered as a pass — previously ``AwsProvider`` (which has no public
    ``validate_sovereignty`` hook) produced an empty violation list, and an
    empty list printed ``PASS`` on a contract ``fluid validate`` rejects with
    two residency errors. Fail-open on a governance control.

    Order of resolution:

    1. The provider's ``validate_sovereignty`` hook, when it yields a verdict.
    2. Otherwise the built-in policy engine — the same checker ``fluid
       validate`` runs — so a provider without a hook still gets a real answer
       rather than a shrug. The output names which one spoke.
    3. When the contract declares no ``sovereignty`` block there is nothing to
       check; that is reported as NOT CHECKED, not as a pass.

    Prior art. The three-way vocabulary is SARIF 2.1.0's ``result.kind``, which
    separates ``pass`` (rule evaluated, clean) from ``notApplicable`` (rule did
    not apply) and ``open`` (tool could not determine) — exactly the axis the
    bug collapsed. We diverge from ``open`` deliberately: where SARIF would
    report "undetermined" for a provider with no hook, the CLI *can* answer via
    its own policy engine, so it answers and attributes the source rather than
    shrugging. The exit-code rule ("an opt-in check that fails exits non-zero")
    follows conftest/OPA. ``run_estimate_cost``'s ``None`` sentinel is the
    in-repo precedent for "this provider has no verdict".

    Blocking follows the contract's declared ``enforcementMode``: ``strict``
    blocks, ``advisory``/``audit`` report only. That is the policy engine's own
    rule (see ``policy.sovereignty.SovereigntyValidator.validate``), not a new
    one invented here.
    """
    pname = getattr(hook_provider, "name", None) or provider_name or "unknown"

    if hook_provider is not None:
        from fluid_build.cli.hooks import run_validate_sovereignty

        violations = run_validate_sovereignty(hook_provider, contract, logger)
        if violations is not None:
            if violations:
                cprint(
                    f"\nSovereignty check: {len(violations)} violation(s)"
                    f"  — source: {pname} provider hook"
                )
                for v in violations:
                    cprint_literal(f"  - {v}")
                warn(
                    logger,
                    "sovereignty violations reported by provider hook",
                    event="sovereignty_violations",
                    source="provider_hook",
                    provider=pname,
                    count=len(violations),
                )
                return True
            cprint(f"\nSovereignty check: PASS  — source: {pname} provider hook")
            return False

    # No usable provider verdict — fall back to the built-in policy engine.
    if hook_provider is None:
        reason = "no provider could be built for this contract"
    else:
        from fluid_build.cli.hooks import has_hook

        reason = (
            f"the {pname} provider's sovereignty hook gave no verdict"
            if has_hook(hook_provider, "validate_sovereignty")
            else f"the {pname} provider has no sovereignty hook"
        )

    sovereignty = contract.get("sovereignty") or {}
    if not isinstance(sovereignty, dict) or not sovereignty:
        cprint(
            "\nSovereignty check: NOT CHECKED — the contract declares no "
            f"'sovereignty' policy, and {reason}."
        )
        info(
            logger,
            "sovereignty check skipped — contract declares no policy",
            event="sovereignty_not_checked",
            provider=pname,
        )
        return False

    blocked, mode, messages = _policy_engine_verdict(contract)
    source = f"source: built-in policy engine, enforcementMode={mode}; {reason}"

    if messages:
        cprint(f"\nSovereignty check: {len(messages)} finding(s)  — {source}")
        for m in messages:
            cprint_literal(f"  - {m}")
    else:
        cprint(f"\nSovereignty check: PASS  — {source}")

    if blocked:
        _report_blocked(mode, len(messages), logger)
        return True
    return False


def _policy_engine_verdict(contract: Dict[str, Any]) -> Tuple[bool, str, List[str]]:
    """The built-in policy engine's verdict: ``(blocks, enforcementMode, findings)``.

    It blocks on the engine's own verdict OR on any error-severity finding.
    ``is_valid`` alone is not enough: it returns True under advisory/audit even
    for findings the engine itself classified as errors (an explicitly denied
    region is always an error, whatever the mode). ``fluid validate`` blocks on
    those — see cli/validate.py, which routes every "❌" message to
    ``add_error`` — so plan must too, or the same contract would pass one stage
    and fail the next. enforcementMode still does real work: under advisory it
    downgrades an allowedRegions mismatch to a warning, and warnings do not block.
    """
    from .._build_region import VIEW_KEY
    from ..policy.sovereignty import DEFAULT_ENFORCEMENT_MODE, placement_view
    from ..policy.sovereignty import validate_sovereignty as _policy_check

    sovereignty = contract.get("sovereignty") or {}
    # Read the default from the engine, never re-hardcode it — the mode shown
    # to the operator must be the mode the verdict was computed under.
    mode = sovereignty.get("enforcementMode", DEFAULT_ENFORCEMENT_MODE)
    view = placement_view(contract)
    named_by_builds = json.dumps(view.get(VIEW_KEY), default=str)
    if "{{" in json.dumps(view, default=str) or "${" in named_by_builds:
        # The region an apply would use, not the placeholder: a variable set here is filled in,
        # one that is not stays as written, and the finding says so.
        from ._common import resolve_env_templates_in_contract

        filled = resolve_env_templates_in_contract(view, purpose=_PLAN_EMIT_PURPOSE, unset="defer")
        is_valid, messages = _policy_check(filled, as_written=view)
    else:
        is_valid, messages = _policy_check(contract)
    has_error_finding = any("❌" in m for m in messages)
    return (not is_valid or has_error_finding), mode, messages


def _env_region_findings(contract: Dict[str, Any], messages: List[str]) -> List[str]:
    """The first line of each finding about an expose, or a build, whose region is a placeholder."""
    from .._build_region import VIEW_KEY
    from ..policy.sovereignty import placement_view

    view = placement_view(contract)
    templated = [
        f"[{expose['exposeId']}] "
        for expose in view["exposes"]
        if "{{" in json.dumps(expose["binding"]["location"], default=str)
    ]
    templated += [
        f" of build {build['id']}] "
        for build in view.get(VIEW_KEY, ())
        if any(mark in json.dumps(build, default=str) for mark in ("{{", "${"))
    ]
    return [m.split("\n", 1)[0] for m in messages if any(name in m for name in templated)]


def _report_blocked(mode: str, count: int, logger: logging.Logger) -> None:
    cprint(f"\n❌ Sovereignty check FAILED — enforcementMode is '{mode}'.")
    warn(
        logger,
        "sovereignty check failed",
        event="sovereignty_violations",
        source="policy_engine",
        enforcement_mode=mode,
        count=count,
    )


def _gate_sovereignty(
    contract: Dict[str, Any], where: str, logger: logging.Logger, *, say: bool = True
) -> None:
    """``fluid plan``'s default sovereignty check: refuse what ``fluid validate`` refuses, a
    region from the environment by its value.

    The built-in policy engine decides (:func:`_policy_engine_verdict`); no provider
    is built. Silent when nothing blocks, and when the contract declares no policy,
    so a plan prints what it always printed. On a blocking verdict it prints the
    findings and raises, before any plan is generated or written.

    One finding that does not block is said (unless ``say`` is off, for a run that prints the
    whole verdict later): one about a region written as ``{{ env.* }}``. ``fluid validate``
    cannot know its value, so nothing else tells the operator. A local expose in a bucket whose
    region the contract does not name is always said: ``fluid apply`` may refuse it.

    Raises:
        CLIError: ``sovereignty_violation`` (exit 1).
    """
    sovereignty = contract.get("sovereignty")
    if not isinstance(sovereignty, dict) or not sovereignty:
        return
    blocked, mode, messages = _policy_engine_verdict(contract)
    if not blocked:
        from ..policy.sovereignty import unplaced_bucket_warnings

        unplaced = [
            " ".join(message.split())
            for message in unplaced_bucket_warnings(filled_placement_view(contract))
        ]
        for message in (_env_region_findings(contract, messages) if say else []) + unplaced:
            cprint_literal(f"Sovereignty (enforcementMode={mode}): {message}")
        return
    cprint(
        f"\nSovereignty check: {len(messages)} finding(s)  — source: built-in policy "
        f"engine, enforcementMode={mode}"
    )
    for m in messages:
        # Literal: a finding names its expose as ``[id]``, which Rich would take for markup.
        cprint_literal(f"  - {m}")
    _report_blocked(mode, len(messages), logger)
    # ``errors`` and ``message``, as ``local_plan_validation_failed`` carries them: a caller
    # of the engine API (Command Center's plan endpoint) shows a refusal that has them
    # instead of falling back to a plan this gate never saw.
    errors = [m.split("\n", 1)[0].split(" ", 1)[-1].strip() for m in messages if "❌" in m]
    raise CLIError(
        1,
        "sovereignty_violation",
        {
            "command": "plan",
            "contract": where,
            "errors": errors or [m.split("\n", 1)[0] for m in messages],
            "message": (
                f"The contract's sovereignty policy (enforcementMode {mode}) blocks where it "
                "puts data, so fluid plan wrote no plan."
            ),
        },
    )


def _hook_provider(
    args: argparse.Namespace, contract: Dict[str, Any], logger: logging.Logger
) -> Tuple[Optional[str], Any]:
    """The provider the cost and sovereignty hooks ask, with its name.

    The provider is ``None`` when it cannot be built; the name is what the
    contract or ``--provider`` says, for the report.
    """
    provider_flag = getattr(args, "provider", None)
    project_flag = getattr(args, "project", None)
    region_flag = getattr(args, "region", None)
    if not provider_flag:
        provider_flag, loc = resolve_provider_from_contract(contract)
        if not project_flag:
            project_flag = loc.get("project")
        if not region_flag:
            region_flag = loc.get("region")
    try:
        return provider_flag, build_provider(provider_flag, project_flag, region_flag, logger)
    except Exception:
        return provider_flag, None


def _gate_provider_flag(requested: Optional[str], logger: logging.Logger) -> None:
    """Reject an unknown ``--provider`` value before any plan is generated.

    Mirrors ``_common.build_provider``'s registry lookup and reuses its
    ``provider_unknown`` catalog entry (exit 2, suggestions + docs link), so
    ``plan`` rejects exactly what ``apply`` and ``test`` reject. ``None``
    means "not supplied" — the contract's own binding decides, as before.
    """
    if not requested:
        return
    from fluid_build import providers as registry

    registry.discover_providers(logger)
    name = requested.strip().lower().replace("-", "_")
    if name not in registry.PROVIDERS:
        # A cloud with an OpenTofu plugin and no provider (kafka, confluent) is a valid
        # ``--provider``: the plan is the contract's, and apply resolves the cloud the same way.
        from fluid_build.iac import get_iac_plugin

        if get_iac_plugin(name) is not None:
            return
        hint = registry.retired_provider_hint(name)
        if hint:
            raise CLIError(2, "provider_retired", {"error": hint})
        raise CLIError(
            2, "provider_unknown", {"requested": name, "available": sorted(registry.PROVIDERS)}
        )


def compile_managed_streaming(
    contract: Dict[str, Any], logger: logging.Logger, *, command: str
) -> Any:
    """Compile the contract's managed Flink builds, refusing a malformed one typed.

    ``compile_contract`` runs before ``apply`` and ``verify`` have gated the
    contract, so a schema-invalid shape (a ``null`` trigger, a string
    ``execution``, an integer ``builds``) reaches code that expects the schema's
    shapes and raises ``AttributeError``/``TypeError``/``KeyError``. When it
    does, the schema gate runs and reports the contract's errors as the
    ``<command>_contract_invalid`` panel; if the contract is valid the crash is
    a real defect and propagates.

    Raises:
        CLIError: ``<command>_streaming_invalid`` for a build the compiler
            refuses, ``<command>_contract_invalid`` for a schema-invalid one.
    """
    from fluid_build.streaming.compiler import compile_contract

    try:
        return compile_contract(contract)
    except ValueError as exc:
        raise CLIError(1, f"{command}_streaming_invalid", {"error": str(exc)}) from exc
    except (TypeError, AttributeError, KeyError):
        _gate_contract_for_plan_or_apply(contract, logger, command=command)
        raise


def check_managed_streaming_placement(contract: Dict[str, Any], logger: logging.Logger) -> None:
    """Refuse a contract whose sovereignty policy blocks where a managed Flink build puts data or
    runs (``streaming/placement.py``), and log once what does not refuse. Before anything is
    deployed or written: no module holds these builds, so the check of the modules misses them.

    Raises:
        SovereigntyViolationError: naming each place, the policy and what to write.
    """
    from fluid_build.streaming.placement import check_managed_placement

    if not contract.get("sovereignty"):
        return
    for finding in check_managed_placement(contract, filled_placement_view(contract)):
        logger.warning(finding)


def filled_placement_view(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """What the sovereignty policy reads of ``contract`` (``policy.sovereignty.placement_view``)
    with the regions an apply would use, as in :func:`_policy_engine_verdict`: a variable set here
    is filled in, one that is not stays as written."""
    from fluid_build.policy.sovereignty import placement_view

    from ._common import resolve_env_templates_in_contract

    view = placement_view(contract)
    if "{{" not in json.dumps(view, default=str):
        return view
    filled: Dict[str, Any] = resolve_env_templates_in_contract(
        view, purpose=_PLAN_EMIT_PURPOSE, unset="defer"
    )
    return filled


def _gate_contract_for_plan_or_apply(
    contract: Dict[str, Any],
    logger: logging.Logger,
    *,
    command: str,
    local_iceberg: bool = True,
    local_masking: bool = True,
    served_only: bool = False,
) -> None:
    """Reject pre-0.7 + schema-invalid contracts before plan, apply and generate iac.

    Two gates, run on the loaded contract dict BEFORE any plan generation
    or DDL (a third refuses a ``kind: data_profile`` expose bound where a provider would
    make it a table; a fourth refuses a change-data-capture sink whose ``sink.changes`` is
    missing where it must be declared or would not be read; a fifth, for ``plan`` and
    ``apply``, refuses an Iceberg table the
    local provider cannot publish; ``local_iceberg=False`` skips
    it for an apply mode that writes nothing, ``reconcile`` and ``maintain``;
    ``local_masking=False`` skips the refusal of a masking rule the local apply cannot
    check, and of code in another language beside ``properties.sql``, for a build mode: its
    runner refuses such a build in its own words, and only when it runs it, ``--build-id``).
    ``served_only=True`` is for a command that builds and deploys nothing, an MCP output port:
    the two numbered gates run, the second without what only a build or a provider would meet,
    and every refusal after them is left out, also one that is added later:

    1. **Pre-0.7 rejection.** Shares ``validate.py::_reject_pre_07_contract``
       so a 0.4.x / 0.5.x / 0.6.x contract is rejected here exactly as
       ``fluid validate`` rejects it (raises ``CLIError`` with the
       ``contract_version_unsupported`` event).
    2. **JSON-schema validation.** Runs ``FluidSchemaManager.validate_contract``
       (the same validation ``fluid validate`` runs) so a structurally
       broken contract — missing ``id``, unknown keys, wrong types —
       never reaches a signed ``plan.json`` or a provider apply with
       exit 0. A schema-invalid contract raises ``CLIError`` →
       non-zero exit; no success plan is written.

    Raises:
        CLIError: ``contract_version_unsupported`` for pre-0.7 contracts,
            or ``local_plan_validation_failed`` / ``apply_contract_invalid`` /
            ``generate_iac_contract_invalid`` for schema-invalid contracts.
    """
    # Gate 1 — pre-0.7 rejection (shared with ``fluid validate``).
    from fluid_build.cli.validate import _reject_pre_07_contract

    _reject_pre_07_contract(contract)
    # Before the schema, which a download can have left for a version Forge does not know.
    refuse_unknown_contract(contract)

    # Gate 2 — JSON-schema validation. Auto-detects the contract's own
    # ``fluidVersion`` (offline, bundled schemas) — identical to the
    # ``fluid validate`` default path.
    from fluid_build.schema_manager import FluidSchemaManager

    try:
        result = FluidSchemaManager().validate_contract(
            contract, offline_only=True, served_only=served_only
        )
    except Exception as exc:  # pragma: no cover — defensive
        raise CLIError(
            1,
            "schema_validation_error",
            context={
                "command": command,
                "error": str(exc),
                "message": (
                    f"``fluid {command}`` could not schema-validate the "
                    "contract before proceeding."
                ),
            },
        )

    # Gate 3 — the alert routes (``fluid validate`` runs the same check): a route that names a
    # secret, an unknown kind or a bad connection is refused here, so it is not planned and
    # copied into plan.json. The schema's own errors under ``alerts`` quote the value that was
    # written (``'ops:<secret>@mail.example.org' does not match``), so they are replaced
    # by messages that do not, before anything logs or prints them.
    alert_errors: List[str] = []
    if command in ("plan", "apply", "generate iac"):
        alert_errors = _alert_route_errors(contract, result)
    schema_errors = _without_alert_values(result)

    if not result.is_valid or alert_errors:
        errors = schema_errors + alert_errors
        for err in errors:
            error(logger, "contract_schema_error", command=command, detail=err)
        event = (
            "local_plan_validation_failed"
            if command == "plan"
            else f"{command.replace(' ', '_')}_contract_invalid"
        )
        # From 0.8 on a contract can be refused without being invalid: it is not consistent.
        refused = (
            "a contract that ``fluid validate`` reports errors in. Run it for the full report."
            if from_08_on(contract.get("fluidVersion"))
            else "a schema-invalid contract. Run ``fluid validate`` for the full report."
        )
        raise CLIError(
            1,
            event,
            context={
                "command": command,
                "error_count": len(errors),
                "errors": errors,
                "message": (
                    f"Contract validation failed with {len(errors)} error(s); "
                    f"``fluid {command}`` will not proceed on {refused}"
                ),
            },
        )

    if served_only:
        return  # what follows is about what a build or a provider would make of the contract

    # A task that asks for an approval, where something is declared to start by itself: what
    # plan and apply would create starts it without one.
    if command in ("plan", "apply", "generate iac"):
        from ..schedulers._approval import ApprovalNotWaitedError, refuse_unapproved_schedule

        try:
            refuse_unapproved_schedule(contract)
        except ApprovalNotWaitedError as exc:
            raise CLIError(1, "task_approval_not_waited", context={"error": str(exc)}) from exc

    # Gate 4 - a data profile the providers would plan as a table: every planner and emitter
    # reads a binding by its platform and format, never by the expose's kind, so this is the
    # one place a kind: data_profile expose is kept from them (``fluid_build.data_profile``).
    refuse_profile_bindings(contract)

    # A bucket written as an address: every reader would put its own scheme in front of it.
    refuse_bucket_addresses(contract)

    # A location field of a 0.8 contract that nothing reads would be ignored without a word.
    refuse_unread_location_fields(contract)

    # Gate 5 - a change-data-capture sink whose sink.changes is missing where it must be
    # declared, or names an ``apply`` nothing would read (``build_runners/_sink_changes``,
    # which ``fluid validate`` reports too): such a sink would append changes silently.
    refuse_sink_changes(contract)
    refuse_dropped_masks(contract)

    # Gate 6 - an Iceberg table the local provider cannot publish. ``fluid plan`` on a 0.7.x
    # contract never reaches the local planner (it lists abstract actions), and apply would
    # write a plain file and report success, so both stop here, as ``fluid validate`` does.
    # So do two objects at one OpenTofu address: ``apply`` asks AWS about a bucket before it
    # writes the module, and a contract that cannot be applied needs no sign-in to hear it.
    if local_iceberg and command in ("plan", "apply"):
        _refuse_shared_addresses(contract)
        _refuse_local_iceberg(contract)
        if local_masking:
            _refuse_local_masking(contract)
            _refuse_code_beside_sql(contract)


def refuse_unread_location_fields(contract: Dict[str, Any]) -> None:
    """Refuse a location field of a FLUID 0.8 contract that no code reads for its platform and
    format (``_location_fields``). ``fluid validate`` names the same fields."""
    from fluid_build._location_fields import unread

    found = [message for _pointer, message in unread(contract)]
    if found:
        raise CLIError(
            1,
            "contract_location_field_not_read",
            {"message": " ".join(found), "errors": found},
        )


def _refuse_shared_addresses(contract: Dict[str, Any]) -> None:
    """Refuse two objects of the contract at one OpenTofu address, in the words of the emitters
    (``iac/shared_addresses.py``). A packaging block that cannot be read has its own refusal."""
    from fluid_build.iac.packaging import PackagingError
    from fluid_build.iac.shared_addresses import CLOUDS, shared_address_refusals

    for cloud in CLOUDS:
        try:
            found = shared_address_refusals(contract, cloud)
        except PackagingError:
            return
        if found:
            from fluid_build.cli._apply_opentofu_engine import _binding_error

            raise _binding_error(found[0])


def refuse_sink_changes(contract: Any) -> None:
    """Exit 1 (``sink_changes_refused``) when a build's ``sink.changes`` is missing where it
    must be declared, names an ``apply`` nothing would read, or meets an override that
    contradicts it (:func:`fluid_build.build_runners._sink_changes.change_errors`)."""
    if not isinstance(contract, dict):
        return
    from fluid_build.build_runners._sink_changes import change_errors
    from fluid_build.observability.secret_redactor import redact_secret_text

    errors = [redact_secret_text(e) for e in change_errors(contract)]
    if errors:
        raise CLIError(
            1,
            "sink_changes_refused",
            {
                "error": "; ".join(errors),
                "hint": "each message names the build and what to change; run "
                "`fluid validate` for the full report",
            },
        )


def refuse_unchosen_dbt_warehouse(contract: Any) -> None:
    """Exit 1 (``dbt_warehouse_refused``) when a dbt build names no warehouse and forge does not
    choose one for it (``engines/dbt/_types.py::warehouse_refusal``), as ``fluid validate`` does.

    ``fluid plan`` and ``fluid apply`` call this beside :func:`_gate_contract_for_plan_or_apply`,
    not in it: ``fluid diff``, ``generate iac`` and others read a contract through that gate, and
    they start no dbt. A build that dbt does not run (``build_runners/base.py::starts_dbt``) is
    not judged."""
    if not isinstance(contract, dict):
        return
    from fluid_build.build_runners.base import starts_dbt

    builds = contract.get("builds")
    by_dbt = [
        b
        for b in (builds if isinstance(builds, list) else [])
        if isinstance(b, dict) and starts_dbt(b)
    ]
    if not by_dbt:
        return
    # The dbt engine is about twenty modules, which a contract without dbt does not need.
    from fluid_build.engines.dbt._types import warehouse_refusal

    errors = [refusal for refusal in (warehouse_refusal(b, contract) for b in by_dbt) if refusal]
    if errors:
        raise CLIError(
            1,
            "dbt_warehouse_refused",
            {
                "error": "; ".join(errors),
                "hint": "each message names the build and the line to write; run "
                "`fluid validate` for the full report",
            },
        )


def refuse_dropped_masks(contract: Any) -> None:
    """Exit 1 (``masking_unapplied``) when a build would not apply a masking rule that one of its
    outputs declares (:func:`fluid_build.iac.masking_gate.masking_errors`)."""
    from fluid_build.iac.masking_gate import masking_errors

    errors = masking_errors(contract)
    if errors:
        raise CLIError(1, "masking_unapplied", {"error": "; ".join(errors)})


def refuse_profile_bindings(contract: Any) -> None:
    """Exit 1 (``data_profile_binding_refused``) when a ``kind: data_profile`` expose is bound
    where a planner or emitter would make it a table, or a build writes it
    (``data_profile.provider_refusals``).

    Called by :func:`_gate_contract_for_plan_or_apply`, by ``fluid generate iac`` and by the
    drift mode of ``fluid diff``: every path that hands a contract to the providers. A contract with no profile passes untouched.
    """
    from fluid_build import data_profile

    refusals = data_profile.provider_refusals(contract)
    if refusals:
        raise CLIError(
            1,
            "data_profile_binding_refused",
            {
                "error": "; ".join(f.display for f in refusals),
                "hint": "bind each data_profile to "
                + ", ".join(data_profile.PROFILE_PLATFORMS)
                + " with format: json",
            },
        )


def refuse_bucket_addresses(contract: Any) -> None:
    """Exit 1 (``bucket_is_an_address``) when a ``binding.location.bucket`` of ``contract`` has
    a scheme, a slash or outer spaces (``iac/bucket_names.py``). A message repeats what the
    contract writes, never what a variable holds.

    ``fluid plan``, ``fluid apply`` and ``fluid generate iac`` ask through
    :func:`_gate_contract_for_plan_or_apply`.
    """
    from fluid_build.iac.bucket_names import bucket_addresses

    found = bucket_addresses(contract)
    if found:
        raise CLIError(
            1,
            "bucket_is_an_address",
            {
                "error": "; ".join(address.problem for address in found),
                "remediation": list(dict.fromkeys(f"{address.fix}." for address in found)),
            },
        )


def refuse_credential_variables(contract: Any, *, sql: bool = True) -> None:
    """Exit 1 (``credential_variable_refused``) when a name, a location, a SQL text or a
    setting that is no sign-in of ``contract``, as loaded, needs a credential-shaped variable
    (``iac/unfilled_names.py``).

    ``fluid plan`` and ``fluid apply`` ask here, whatever engine the contract applies with: one
    that lands on a cloud and runs its SQL on this machine, or spans two clouds, builds no
    module. ``fluid generate iac`` and the module's build ask again, on the rendered contract.
    ``sql=False`` is for an apply mode that runs and deploys no SQL, ``reconcile`` and
    ``maintain``: they still look a table up by its name.
    """
    from fluid_build.iac.base import UnsupportedBindingError
    from fluid_build.iac.unfilled_names import refuse_unfilled_names

    try:
        refuse_unfilled_names(contract, sql=sql)
    except UnsupportedBindingError as exc:
        raise CLIError(
            1,
            "credential_variable_refused",
            {"kind": exc.kind, "error": str(exc), "remediation": list(exc.remediation)},
        ) from exc


def _refuse_local_iceberg(contract: Dict[str, Any]) -> None:
    """Refuse an Iceberg expose the local provider writes and cannot publish."""
    # Function-local: the local planner is off the ``fluid --help`` cold path.
    from fluid_build.providers.local.planner import (
        local_iceberg_landing_error,
        local_iceberg_plan_error,
        local_iceberg_refused,
        runner_landing_refusals,
    )

    found = local_iceberg_refused(contract)
    if found:
        _raise_local_refusal("local_iceberg_unsupported", local_iceberg_plan_error(found))
    unlanded = runner_landing_refusals(contract)
    if unlanded:
        _raise_local_refusal("local_iceberg_unsupported", local_iceberg_landing_error(unlanded))


def _refuse_code_beside_sql(contract: Dict[str, Any]) -> None:
    """Refuse a build of a local expose whose ``properties.sql`` is code in another language."""
    from fluid_build.providers.local.planner import local_code_language_error

    refused = local_code_language_error(contract)
    if refused is not None:
        _raise_local_refusal(refused.code, refused)


def _raise_local_refusal(code: str, exc: Any) -> None:
    """Exit 1 with *code* and the text of a local planner refusal (``what``, ``why``, ``fix``)."""
    raise CLIError(
        1, code, {"error": f"{spell(exc.what)}. {spell(exc.why)}", "hint": spell(exc.fix)}
    )


def _refuse_local_masking(contract: Dict[str, Any]) -> None:
    """Refuse a masking rule on an expose the local provider writes and cannot check.

    A rule with a value shape is checked when the apply writes the file, so it is no
    refusal here (:func:`_note_local_masking` says so); one with none (a distortion,
    ``k_anonymity``) is refused, as the apply always refuses it.
    """
    # Function-local: the local planner is off the ``fluid --help`` cold path.
    from fluid_build.providers.local.planner import local_masking_plan_error, local_masking_refused

    found = local_masking_refused(contract)
    if found:
        _raise_local_refusal("local_masking_unapplied", local_masking_plan_error(found))


def _note_local_masking(contract: Dict[str, Any]) -> None:
    """Print what the local apply will check of each masked column it writes, as a note.

    Printed as :func:`_warn_unusable_build_ids` is, not logged: a ``warn()`` event would
    print the same text again as a JSON line.
    """
    from fluid_build.providers.local.planner import local_masking_notes

    _print_notes(local_masking_notes(contract))


def _print_notes(messages: List[str]) -> None:
    """Print each message on its own line behind ``Note: `` (the notes ``fluid validate`` gives)."""
    for message in messages:
        cprint_literal(f"\nNote: {message}", highlight=False, soft_wrap=True)


def _alert_route_errors(contract: Dict[str, Any], result: Any) -> List[str]:
    """What the contract's alert routes get wrong, as messages that never quote a value. The
    schema errors ``result`` holds at a place such a message is about are dropped from it (the
    message covers the field and its items). Fails closed: a check that cannot run is an error."""
    from fluid_build._validation_issues import message_pointer
    from fluid_build.alerts import contract_alert_findings

    try:
        found, _warnings = contract_alert_findings(contract)
    except Exception as exc:  # noqa: BLE001 — reported, never swallowed
        return [
            f"Alert route check could not run ({type(exc).__name__}); the contract's alert "
            "routes were NOT checked"
        ]
    for message in found:
        pointer = message_pointer(message, contract)
        if not pointer:
            continue
        # The schema judged the written contract: a route in an extension stands there.
        pointer = _written_places.pointer(pointer, contract)
        for schema_message in list(result.errors):
            _event, at, _fix = result.issue_meta.get(schema_message, ("", "", ""))
            if at == pointer or at.startswith(pointer + "/"):
                result.errors.remove(schema_message)
                result.issue_meta.pop(schema_message, None)
    return list(found)


def _without_alert_values(result: Any) -> List[str]:
    """``result``'s errors with each one under ``alerts``, at either of its places, reduced to
    where it is: an alert option can hold a secret."""
    from fluid_build.schema_manager import holds_alert

    out: List[str] = []
    for message in result.errors:
        _event, at, _fix = result.issue_meta.get(message, ("", "", ""))
        if holds_alert(at.split("/")[1:]):
            out.append(
                f"{at} does not match the contract schema (value not shown); "
                "run `fluid validate` for the check that names it"
            )
        else:
            out.append(message)
    return out


def _warn_unusable_build_ids(contract: Dict[str, Any]) -> None:
    """Warn when the build phase will refuse ``contract.id`` or a ``builds[].id``.

    The schema admits ids the build phase refuses (``1orders``, or one of 129
    characters), and ``fluid apply`` in a build mode refuses such an id before
    it applies anything. Plan only warns, whatever ``--mode`` it plans for, and
    writes the plan. Not part of :func:`_gate_contract_for_plan_or_apply`:
    apply shares that gate and refuses the id with a typed error of its own
    (``cli/apply.py::_gate_build_ids_for_apply``). Printed, not logged: a
    ``warn()`` event would print the same text again as a JSON line.
    """
    from fluid_build.build_runners._ids import build_id_warning

    message = build_id_warning(contract)
    if message is not None:
        # As validate prints its warnings (validate._cprint_literal): literal,
        # because the id is contract data, not markup; the terminal wraps the
        # line, so Rich never breaks one inside the id; and no highlighter.
        cprint_literal(f"\n⚠️  {message}", highlight=False, soft_wrap=True)


def _warn_unapplied_masking(contract: Dict[str, Any]) -> None:
    """Say, for an expose whose declared ``policy.privacy.masking`` a build may or may not
    apply, what ``fluid validate`` notes (``iac/masking_gate.py``).

    Plan writes the plan as it would without it: the text is printed, never recorded in
    ``plan.json``, so no digest moves. Printed with the ``Note: `` prefix.
    Function-local import: the emitters stay off the ``fluid --help`` cold path.
    """
    from fluid_build.iac.masking_gate import masking_notes

    _print_notes(masking_notes(contract))


def print_governance_notes(contract: Dict[str, Any]) -> None:
    """Print what ``fluid validate`` notes about governance the target does not apply
    (``iac/governance_notes.py``), the AWS ``accessPolicy`` warning it gives, and each
    Snowflake build's compute class that the build's runner does not apply.

    Printed by ``fluid plan`` and ``fluid apply``, never recorded in ``plan.json``, so no
    digest moves. Text only: a contract the schema gate let through that these helpers cannot
    read costs the text, never the plan or the apply. Function-local imports: the emitters
    stay off the ``fluid --help`` cold path.
    """
    try:
        from fluid_build.compute_policy import unapplied_class_notes
        from fluid_build.iac.governance_notes import governance_notes
        from fluid_build.iac.governance_validation import aws_access_warnings

        notes = governance_notes(contract) + unapplied_class_notes(contract)
        warnings = aws_access_warnings(contract)
    except Exception:  # noqa: BLE001  # pragma: no cover - defensive
        return
    _print_notes(notes)
    for message in warnings:
        cprint_literal(f"\nWarning: {message}", highlight=False, soft_wrap=True)


def warn_local_url_writes(actions: List[Any]) -> None:
    """Print a warning for each file the local provider's ``actions`` would write at a URL, which
    ``fluid apply`` refuses. Printed by ``fluid plan`` and by a dry run of the apply, which both
    go on; never recorded in ``plan.json``."""
    from fluid_build.providers.local.planner import url_file_write_warning, url_file_writes

    found = url_file_writes(actions)
    if found:
        message = url_file_write_warning(found)
        cprint_literal(f"\nWarning: {message}", highlight=False, soft_wrap=True)


def _warn_local_urls(contract: Dict[str, Any], args: argparse.Namespace) -> None:
    """:func:`warn_local_url_writes` for the steps the apply would run. The local planner runs
    only for a contract the local provider applies with a URL in an expose. A mode that runs the
    builds writes through them, not through it. A contract it cannot plan costs the warning,
    never the plan: the apply names what is wrong with it."""
    from fluid_build.forge.core.apply_modes import needs_build, parse_mode
    from fluid_build.util.location_scheme import url_scheme

    try:
        if needs_build(parse_mode(getattr(args, "mode", None))):
            return
        paths = [
            ((expose.get("binding") or {}).get("location") or {}).get("path")
            for expose in contract.get("exposes") or []
        ]
        if not any(isinstance(p, str) and url_scheme(p.strip()) is not None for p in paths):
            return
        provider = getattr(args, "provider", None) or resolve_provider_from_contract(contract)[0]
        if str(provider).lower() != "local":
            return
        from fluid_build.providers.local.planner import plan_actions

        quiet = logging.getLogger(f"{__name__}.local_urls")
        quiet.disabled = True  # the plan has its own log lines
        actions = plan_actions(contract, logger=quiet, mode=getattr(args, "mode", None))
    except Exception:  # noqa: BLE001 - see the docstring
        return
    warn_local_url_writes(actions)


def _validate_plan_actions(plan: Dict[str, Any], logger: logging.Logger) -> None:
    """Run SDK ``validate_actions()`` over the plan's action list.

    Converts raw action dicts to ``ProviderAction`` instances, validates,
    and prints results.  Non-fatal — logs warnings but does NOT raise.
    """
    try:
        from fluid_provider_sdk import ProviderAction, validate_actions
    except ImportError:
        warn(
            logger,
            "fluid-provider-sdk not installed — skipping action validation",
            event="sdk_not_available",
        )
        return

    raw_actions = plan.get("actions") or []
    if not raw_actions:
        info(logger, "No actions to validate", event="validate_actions_skip")
        return

    typed: list = []
    for raw in raw_actions:
        try:
            typed.append(ProviderAction.from_dict(raw))
        except Exception as exc:
            warn(logger, "action_parse_error", action=raw.get("op", "?"), error=str(exc))

    errors = validate_actions(typed)
    if errors:
        cprint(f"\n⚠  Action validation found {len(errors)} issue(s):")
        for err in errors:
            cprint_literal(f"   • {err}")
    else:
        cprint(f"\n✓  All {len(typed)} actions pass schema validation")


def _append_output_port_actions(
    plan: Dict[str, Any], contract: Dict[str, Any], args, logger: logging.Logger
) -> None:
    """Add to ``plan`` the actions an IaC plugin names for what ``fluid apply`` makes after
    ``tofu apply`` (its ``planned_output_ports`` hook, beside ``converge_output_ports``): the
    Databricks plugin's Genie space (:func:`_output_port_actions`).

    They come last and depend on nothing in the graph, since they run after the whole tofu
    apply; one a planner already listed (the native ``provider.plan``) is kept once. The
    OpenTofu engine applies from the contract, never from plan actions, so they change what is
    reviewed, not what is applied; ``planDigest`` covers them. Never on a managed streaming
    plan, whose apply runs no OpenTofu and checks its actions against its artifacts one for
    one."""
    # The Spark builds' job runs (``spark.reconcile``), which no OpenTofu resource starts.
    from fluid_build.cli._spark_apply import planned_actions as _spark_actions

    actions = list(plan.get("actions") or [])
    present = {a.get("action_id") for a in actions if isinstance(a, dict)}
    added = [
        action
        for action in [*_output_port_actions(contract, args, logger), *_spark_actions(contract)]
        if action.get("action_id") not in present
    ]
    if not added:
        return
    for action in added:
        actions.append({"step": len(actions) + 1, "depends_on": [], **action})
    plan["actions"] = actions
    plan["total_actions"] = len(actions)
    graph = plan.get("dependency_graph")
    if isinstance(graph, dict) and isinstance(graph.get("nodes"), list):
        graph["nodes"] = graph["nodes"] + [a.get("action_id") for a in added]


# What a refused credential-shaped placeholder would have reached in fluid plan: the plan
# resolves the contract only to list a plugin's post-apply actions, which go into plan.json.
_PLAN_RESOLVE_PURPOSE = (
    "fluid plan resolves the contract to list what fluid apply makes after tofu apply, and "
    "those actions are written to plan.json"
)


_PLAN_EMIT_PURPOSE = (
    "fluid plan builds the OpenTofu module in memory to check that fluid apply would not "
    "refuse it; nothing of it is written"
)


def _gate_apply_emitter(contract: Dict[str, Any], args, logger: logging.Logger) -> None:
    """Refuse the contract when ``fluid apply``'s OpenTofu emitter would, before plan.json.

    Builds the module in memory with apply's own ``emit_module`` (offline: no ``tofu``, no
    state, no files, no cloud call), so the refusal is the error apply raises: exit 1, event
    ``unsupported_binding``, the kind and the remediation. It runs for a provider that applies
    through OpenTofu and is silent for the others.

    The plan may run where the apply's environment does not exist, so a refusal that depends
    on it is one warning: a ``{{ env.* }}`` the plan cannot read (the contract the emitter
    sees keeps it as written), a kind the plugin lists in ``environment_refusals``, an
    operator allowlist. Anything that is not a refusal (a crash, a missing plugin) is a
    warning too: apply's own error comes later, and a plan of the rest stays readable.
    """
    try:
        _check_apply_emitter(contract, args, logger)
    except CLIError:
        raise
    except Exception as exc:  # noqa: BLE001 - the plan of everything else still stands
        if _refused_whatever_the_environment(exc):
            raise
        warn(
            logger,
            f"could not check the OpenTofu module at plan time: {type(exc).__name__}",
            event="plan_emitter_check_skipped",
            error=_written_places.said(str(exc)),
        )


def _refused_whatever_the_environment(exc: BaseException) -> bool:
    """A refusal no operator list or variable clears, which apply raises too: a Spark policy
    refusal naming what no list admits, a plan the provider's own validator rejected, a
    contract its planner could not plan, or a schedule or trigger AWS would fire with no build
    behind it (``native_actions`` raises all three, and ``fluid generate iac`` fails on them)."""
    from fluid_build.providers._plan_validation import PlannerFailedError
    from fluid_build.spark.policy import SparkPolicyError

    from .generate_iac import _is_plan_validation_refusal, _is_schedule_refusal

    if isinstance(exc, SparkPolicyError):
        return not exc.listable
    return (
        isinstance(exc, PlannerFailedError)
        or _is_plan_validation_refusal(exc)
        or _is_schedule_refusal(exc)
    )


def _quiet_logger() -> logging.Logger:
    """A logger outside the logging tree, disabled (as ``iac.governance_validation`` builds
    one): what the native provider logs while the check builds it (its placeholder account
    included) is not plan's output."""
    quiet = logging.Logger(f"{__name__}.apply_emitter_check")
    quiet.disabled = True
    return quiet


def _check_apply_emitter(contract: Dict[str, Any], args, logger: logging.Logger) -> None:
    import copy

    # Function-local: ``iac`` pulls every provider plugin, off the ``fluid --help`` cold path.
    from fluid_build.forge.core.apply_modes import needs_build, parse_mode
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.cutover import resolve_engine
    from fluid_build.iac.published_texts import LABEL_REFUSALS
    from fluid_build.iac.source import contract_source, source_contract_file
    from fluid_build.iac.unfilled_names import UNFILLED_NAME
    from fluid_build.spark.policy import SparkPolicyError
    from fluid_build.util.env_templates import missing_fields

    from ._common import resolve_env_templates_in_contract
    from .generate_iac import _resolve_provider

    requested = getattr(args, "provider", None) or "auto"
    builds_only = needs_build(parse_mode(getattr(args, "mode", None)))

    def provider_of(document: Dict[str, Any]) -> Optional[str]:
        from ._mixed_providers import refuse_cloud_beside_local

        try:
            if not builds_only:
                refuse_cloud_beside_local(document, requested)
            return _resolve_provider(document, requested)
        except CLIError as exc:
            # A --provider that contradicts the contract, or none on a contract with two
            # clouds, or a cloud beside local, is apply's error as well; any other contract the
            # provider cannot be told from goes to the native engine there. plan.json is for one
            # mode, and apply refuses it in another.
            if exc.event in (
                "generate_iac_provider_mismatch",
                "generate_iac_ambiguous_provider",
                "apply_mixed_providers",
            ):
                from ._apply_opentofu_engine import asks_for_the_provider

                if asks_for_the_provider(exc, document, logger, builds_only=builds_only):
                    raise
            return None

    # Decided before anything is resolved: a contract that does not apply through OpenTofu
    # has nothing to check, and resolving it would only log a refusal for each
    # credential-shaped placeholder. A templated platform is read after resolving.
    provider = provider_of(contract)
    if provider is not None and resolve_engine(None, provider) != "opentofu":
        return
    if provider is None and not _templated_platform(contract):
        return
    # The contract as apply reads it, except that a variable this machine does not hold stays
    # as written (the named deferring mode): a plan is read where the apply's variables may
    # not be set. plan.json is written from the contract as before.
    resolved = resolve_env_templates_in_contract(
        copy.deepcopy(dict(contract)), purpose=_PLAN_EMIT_PURPOSE, unset="defer"
    )
    pending = sorted(missing_fields(resolved))
    if provider is None:
        provider = provider_of(resolved)
        if provider is None or resolve_engine(None, provider) != "opentofu":
            return
    plugin = get_iac_plugin(provider)
    if plugin is None:
        raise LookupError(f"no OpenTofu plugin for provider {provider!r}")

    from ._apply_opentofu_engine import emit_module

    def skipped(waiting: List[str], why: str) -> None:
        warn(
            logger,
            f"apply refuses unless {' and '.join(waiting)}: {why}",
            event="plan_emitter_refusal_depends_on_environment",
            provider=provider,
        )

    unset = (
        [f"{' and '.join(pending)} {'is' if len(pending) == 1 else 'are'} set"] if pending else []
    )
    # A bundle's local files (a dbt project the upload reads) are read from the checkout it
    # was made in, as apply reads them. Planned where that checkout is not, the check cannot
    # tell what they would be refused for: every refusal is a warning, as for an unset variable.
    contract_arg = getattr(args, "contract", None)
    source = source_contract_file(contract_arg)
    if source is None and contract_arg and is_bundle_path(contract_arg):
        unset.append("it runs in the checkout this bundle was made in")
    try:
        from fluid_build.credentials.resolver import env_only_credentials

        with contract_source(source):
            # Building a native provider (Snowflake) runs the credential chain: the check
            # reads the environment only, never the keyring or the operator's secret store.
            with env_only_credentials():
                # Not the sovereignty policy: plan asks it itself, or was told not to.
                quiet = _quiet_logger()
                _module, actions = emit_module(
                    plugin, resolved, None, quiet, offline=True, check_placement=False
                )
        note_tasks_left_out_before(plugin, resolved, actions)
    except SparkPolicyError as exc:
        if exc.listable:
            # An operator allowlist the contract names something outside of: set where
            # apply runs.
            lists = sorted(set(re.findall(r"FLUID_[A-Z_]*ALLOWLIST", f"{exc.why} {exc.fix}")))
            skipped(
                [f"{', '.join(lists) or 'the operator allowlist'} allows what the contract names"],
                spell(exc.what),
            )
            return
        if not unset:
            # As plan's own Spark step reports a refusal: what, why and the fix.
            raise CLIError(
                1,
                "plan_spark_refused",
                {"error": f"{spell(exc.what)}. {spell(exc.why)}", "hint": spell(exc.fix)},
            ) from exc
        skipped(unset, spell(exc.what))
    except CLIError as exc:
        context = exc.context or {}
        kind = str(context.get("kind") or "")
        needs = (getattr(plugin, "environment_refusals", None) or {}).get(kind)
        if (needs is None and not unset) or kind in {UNFILLED_NAME, *LABEL_REFUSALS}:
            raise  # a refused variable name or label is not waiting for a value
        waiting = list(unset)
        if needs and needs not in waiting:
            waiting.append(needs)
        skipped(waiting, f"{kind or exc.event}: {context.get('error') or exc}")
    except Exception as exc:  # noqa: BLE001 - re-raised unless a placeholder may clear it
        if _schedule_refused_as_written(exc, contract):
            raise  # no placeholder elsewhere, and no other checkout, changes this verdict
        if not unset or not _refused_whatever_the_environment(exc):
            raise
        skipped(unset, f"{type(exc).__name__}: {exc}")


def note_tasks_left_out_before(plugin: Any, contract: Any, actions: List[Any]) -> None:
    """Name each Snowflake task that an earlier release left out of the module and an apply now
    creates: it starts by itself, and each run costs compute. Only for the Snowflake module:
    the actions may be Snowflake's while ``plugin`` builds another one, such as Kafka's."""
    if getattr(plugin, "name", None) != "snowflake" or not actions:
        return
    from fluid_build._console import one_line
    from fluid_build.iac.provider_match import binds_cloud, first_bound_cloud
    from fluid_build.providers.snowflake.plan.planner import tasks_left_out_before

    another_first = (
        binds_cloud(contract, "snowflake") and first_bound_cloud(contract) != "snowflake"
    )
    _print_notes(
        [
            f"the Snowflake task {one_line(task)} is part of this plan. Earlier releases left it "
            f"out without a word, because {one_line(why)}. fluid apply creates "
            "it if it does not exist yet, "
            + (
                "and it starts by itself: each run costs compute. Set enabled: false on the task "
                "to create it suspended."
                if starts
                else "suspended, as enabled: false asks."
            )
            for task, why, starts in tasks_left_out_before(
                actions, another_platform_first=another_first
            )
        ]
    )


def _schedule_refused_as_written(exc: BaseException, contract: Dict[str, Any]) -> bool:
    """A schedule or trigger AWS would run no build for, refused from ``orchestration`` as
    written: only a placeholder in ``orchestration`` itself could change it."""
    from .generate_iac import _is_schedule_refusal

    if not _is_schedule_refusal(exc):
        return False
    return "{{" not in json.dumps(contract.get("orchestration"), default=str)


def _templated_platform(contract: Dict[str, Any]) -> bool:
    """Whether an expose's ``binding.platform`` is an ``{{ env.* }}`` placeholder."""
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, dict) else None
        platform = binding.get("platform") if isinstance(binding, dict) else None
        if isinstance(platform, str) and "{{" in platform:
            return True
    return False


def _output_port_actions(
    contract: Dict[str, Any], args, logger: logging.Logger
) -> List[Dict[str, Any]]:
    """The hook's actions, from the contract as the apply reads it: its ``{{ env.* }}``
    resolved, the one provider ``_resolve_provider`` picks (``--provider``, or the contract's
    only cloud: an ambiguous or mismatched one lists nothing, since the apply refuses it too),
    and the contract's directory known, where a local dbt build's project is read from. The
    plugin is the one the apply runs: ``_resolve_provider`` loads an operator-allowed
    entry-point plugin as the apply does. A hook that fails lists nothing, with a warning:
    ``fluid validate`` and ``fluid apply`` refuse the contract with the reason, and the plan of
    the rest stays readable."""
    import copy

    # Function-local: ``iac`` pulls every provider plugin, off the ``fluid --help`` cold path.
    from fluid_build.iac import IAC_PLUGINS
    from fluid_build.iac.source import contract_source, source_contract_file

    from ._common import resolve_env_templates_in_contract
    from .generate_iac import _resolve_provider

    requested = getattr(args, "provider", None) or "auto"
    # Look for the hook before resolving anything: only a plugin that plans output ports
    # reads the resolved contract, and resolving every other one did nothing but log a
    # refusal for each credential-shaped placeholder (#869 resolved first). A provider the
    # unresolved contract cannot name (a templated platform) is looked up after resolving.
    try:
        unresolved_provider: Optional[str] = _resolve_provider(contract, requested)
    except CLIError:
        # Refused as written (a local target, two clouds): resolving can only change that
        # when a platform is itself a placeholder.
        if not _templated_platform(contract):
            return []
        unresolved_provider = None
    if unresolved_provider is not None and not callable(
        getattr(IAC_PLUGINS.get(unresolved_provider), "planned_output_ports", None)
    ):
        return []
    try:
        resolved = resolve_env_templates_in_contract(
            copy.deepcopy(dict(contract)), purpose=_PLAN_RESOLVE_PURPOSE
        )
    except Exception as exc:  # noqa: BLE001 - the plan of everything else still stands
        warn(logger, "plan_output_ports_skipped", error=f"{type(exc).__name__}: {exc}")
        return []
    try:
        provider = _resolve_provider(resolved, requested)
    except CLIError:
        return []
    hook = getattr(IAC_PLUGINS.get(provider), "planned_output_ports", None)
    if not callable(hook):
        return []
    try:
        with contract_source(source_contract_file(getattr(args, "contract", None))):
            return [dict(action) for action in hook(resolved)]
    except Exception as exc:  # noqa: BLE001 - the plan of everything else still stands
        warn(
            logger,
            "plan_output_ports_skipped",
            provider=provider,
            kind=getattr(exc, "kind", None),
            error=f"{type(exc).__name__}: {exc}",
        )
        return []


def _plan_schedule_actions(
    contract: Dict[str, Any], args, logger: logging.Logger
) -> List[Dict[str, Any]]:
    """Return Path-B scheduling actions for the contract, or ``[]``.

    Path B (provider-native scheduling) puts schedule resources into
    ``plan.json`` so stage-7 apply creates them alongside DDL. Today only
    the AWS provider's ``SchedulePlanner`` is wired up; Snowflake-Tasks
    lands when the Snowflake planner gains a schedule method. Other engines
    (airflow/prefect/dagster — Path A) emit DAG files at stage 3 and get
    synced at stage 11; they return ``[]`` here.

    The helper degrades gracefully to "no schedule actions" with a warning on
    an import or unexpected runtime failure. A typed refusal
    (``FluidUserError``) is not such a failure and propagates.
    """
    orchestration = contract.get("orchestration") or {}
    engine = str(orchestration.get("engine") or "").strip().lower()
    if engine not in _PATH_B_ENGINES:
        return []

    # Today only AWS has a SchedulePlanner. Snowflake Tasks path is in
    # scope but not yet implemented — log + skip so the plan still emits.
    if engine == "snowflake_tasks":
        warn(
            logger,
            "schedule_planner_not_implemented",
            engine=engine,
            detail="Snowflake Tasks scheduling is not yet wired into plan.py",
        )
        return []

    try:
        from ..providers.aws.plan.schedule import SchedulePlanner
    except ImportError:
        warn(
            logger,
            "schedule_planner_unavailable",
            engine=engine,
            detail="AWS schedule planner not importable — skipping schedule actions",
        )
        return []

    # Resolve account + region for the planner. Fall back to placeholders
    # so plan-time rendering works even without AWS creds; apply re-resolves
    # against STS at execution time.
    account_id = (
        getattr(args, "project", None)
        or contract.get("project")
        or "000000000000"  # placeholder; apply resolves via STS
    )
    # Region resolution order (most-specific → least-specific):
    #   1. --region CLI flag
    #   2. contract.region (top-level declaration)
    #   3. contract.binding.location.region (per-expose binding)
    #   4. FLUID_DEFAULT_REGION env (project-wide override)
    #   5. AWS_REGION / AWS_DEFAULT_REGION env (standard boto3 chain)
    #   6. ``eu-west-1`` as a neutral EU default (GDPR-friendly; Dublin
    #      is within the EEA). us-east-1 was the prior default but made
    #      EU-first workflows hostile to inspect; operators who want us-east
    #      export AWS_REGION=us-east-1 and get the old behaviour.
    region_from_contract = contract.get("region")
    if not region_from_contract:
        for _expose in contract.get("exposes", []) or []:
            _loc = (_expose.get("binding") or {}).get("location") or {}
            if _loc.get("region"):
                region_from_contract = _loc["region"]
                break
    region = (
        getattr(args, "region", None)
        or region_from_contract
        or os.environ.get("FLUID_DEFAULT_REGION")
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
        or "eu-west-1"
    )

    try:
        planner = SchedulePlanner(account_id=str(account_id), region=str(region), logger=logger)
        actions = planner.plan_schedule_actions(contract)
    except FluidUserError:
        # A typed refusal (a schedule or trigger AWS would fire with no build behind it)
        # carries its own why and fix, and `generate iac` and `apply` refuse the same
        # contract: let it reach the user instead of planning without the schedule.
        raise
    except Exception as exc:
        # Non-fatal for an unexpected failure: the contract will still apply, but
        # operators need to set up schedules manually.
        warn(
            logger,
            "schedule_planner_failed",
            engine=engine,
            error=str(exc),
            detail="Schedule planner raised; schedule actions omitted from plan",
        )
        return []

    return actions or []


def _should_use_provider_actions(contract: Dict[str, Any], logger: logging.Logger) -> bool:
    """
    Determine if we should use ProviderActionParser (0.7.1+) or legacy flow.

    Returns True if:
    - Explicit providerActions array exists, OR
    - Version is 0.7.0+ and parser is available
    """
    # Check for explicit provider actions
    if "providerActions" in contract:
        return True

    # Check version and parser availability
    version = contract.get("fluidVersion", _default_fluid_version())
    if at_least(version, "0.7.0") and PROVIDER_ACTIONS_AVAILABLE:
        return True

    return False


def _plan_with_provider_actions(
    contract: Dict[str, Any], args, logger: logging.Logger
) -> Dict[str, Any]:
    """Generate plan using the v0.7.x ``ProviderActionParser``.

    Handles both:
    - Explicit ``providerActions[]`` arrays (when present)
    - Inferred actions from ``exposes[]`` / ``builds[]`` (the common path)

    Returns plan dict with actions, dependencies, and execution order.
    """
    if not PROVIDER_ACTIONS_AVAILABLE:
        raise CLIError(
            1,
            "provider_actions_not_available",
            context={"message": "ProviderActionParser not available. Install 0.7.x dependencies."},
        )

    parser = ProviderActionParser(logger)

    # Parse provider actions (handles both explicit and inferred)
    actions = parser.parse(contract)

    info(logger, "provider_actions_parsed", count=len(actions))

    if not actions:
        warn(
            logger,
            "no_actions_generated",
            contract_id=contract.get("id"),
            detail="No actions could be parsed or inferred from contract",
        )
        return {
            "format_version": contract.get("fluidVersion", _default_fluid_version()),
            "generated_at": time.time(),
            # Stage-7 apply needs the FULL contract to dispatch (provider
            # platform, binding.location, exposes, builds). Stripping it
            # here broke the canonical ``fluid plan → fluid apply plan.json``
            # flow because apply couldn't resolve the provider. Keep the
            # stripped metadata as ``contract_metadata`` for consumers that
            # only want identity (viz-plan, audit logs).
            "contract": contract,
            "contract_metadata": {
                "id": contract.get("id"),
                "name": contract.get("name")
                or contract.get("metadata", {}).get("name")
                or "Unknown",
                "version": contract.get("fluidVersion", _default_fluid_version()),
                # Absolute path of the source contract file. Used by the
                # build runner (run_builds_from_args) to anchor relative
                # paths like ``repository: ../../reference-assets/...``
                # when invoked via ``fluid apply <plan>.json --mode
                # amend-and-build``. Without this, the runner would anchor
                # against runtime/plan.json's parent dir and resolve
                # relatives wrong.
                "source_path": (
                    str(Path(args.contract).resolve()) if getattr(args, "contract", None) else None
                ),
            },
            "actions": [],
            "total_actions": 0,
        }

    # Build dependency graph
    graph = parser.build_dependency_graph(actions)

    # Check for circular dependencies
    if graph.get("has_cycles"):
        raise CLIError(1, "dependency_cycle_detected", context={"cycles": graph.get("cycles", [])})

    # Get execution order (topological sort)
    execution_levels = parser.get_execution_order(actions)

    # Flatten to ordered list
    ordered = []
    for level in execution_levels:
        for action_id in level:
            for action in actions:
                if action.action_id == action_id:
                    ordered.append(action)
                    break

    # Convert to plan format.
    # Emit BOTH ``op`` AND ``action_type`` for each action:
    #   - ``op`` is what ``fluid apply``'s provider dispatcher reads
    #     (see cli/apply.py::_actions_from_source which emits op=action.action_type.value
    #     on the yaml-contract → provider path). stage-7 apply fails loud
    #     with "Action missing required 'op' field" if omitted.
    #   - ``action_type`` is preserved for display/viz tooling
    #     (plan.py::_display_plan_*, viz_provider_actions.py) that still
    #     keys on action_type first (with op fallback). Dropping it would
    #     silently change plan.html labels.
    # Both hold the same string — ``action.action_type.value`` — so this
    # is just schema surface, not extra data.
    plan_actions = []
    for i, action in enumerate(ordered):
        op_value = action.action_type.value
        plan_actions.append(
            {
                "step": i + 1,
                "action_id": action.action_id,
                "op": op_value,
                "action_type": op_value,
                "provider": action.provider,
                "params": action.params,
                "depends_on": action.depends_on,
                "description": action.description or f"{op_value} on {action.provider}",
            }
        )

    return {
        "format_version": contract.get("fluidVersion", _default_fluid_version()),
        "generated_at": time.time(),
        # ``mode`` records the apply mode the operator generated this
        # plan FOR (None = mode-unaware plan). ``fluid apply plan.json
        # --mode X`` uses this to detect a mismatch and refuse rather
        # than silently running an additive apply when the operator
        # asked for replace.
        "mode": getattr(args, "mode", None),
        # Embed full contract so stage-7 apply can resolve provider,
        # binding, exposes, builds without re-reading the source file.
        # ``contract_metadata`` preserved for identity-only consumers.
        "contract": contract,
        "contract_metadata": {
            "id": contract.get("id"),
            "name": contract.get("name") or contract.get("metadata", {}).get("name") or "Unknown",
            "version": contract.get("fluidVersion", _default_fluid_version()),
            # See ``source_path`` rationale at the actions=[] branch above.
            "source_path": (
                str(Path(args.contract).resolve()) if getattr(args, "contract", None) else None
            ),
        },
        "actions": plan_actions,
        "total_actions": len(plan_actions),
        "has_dependencies": any(a["depends_on"] for a in plan_actions),
        "dependency_graph": {
            "nodes": [a["action_id"] for a in plan_actions],
            "edges": [(a["action_id"], dep) for a in plan_actions for dep in a["depends_on"]],
        },
    }


def _plan_legacy(contract: Dict[str, Any], args, logger: logging.Logger) -> Dict[str, Any]:
    """Generate plan via the provider's ``plan()`` method directly.

    Used for v0.7.x contracts whose providers haven't migrated to
    ``providerActions[]`` yet (Snowflake / GCP / AWS still emit their
    plans through this path). The function name is preserved for
    git-blame continuity but the "legacy" framing is gone — this is
    the standard plan path for class-based providers.

    Provider is resolved from: --provider flag > contract
    binding.platform > FLUID_PROVIDER env.
    """
    provider_flag = getattr(args, "provider", None)
    project_flag = getattr(args, "project", None)
    region_flag = getattr(args, "region", None)

    # If no --provider flag, read it from the contract schema
    if not provider_flag:
        contract_provider, contract_location = resolve_provider_from_contract(contract)
        provider_flag = contract_provider or None
        if not project_flag:
            project_flag = contract_location.get("project")
        if not region_flag:
            region_flag = contract_location.get("region")

    provider = build_provider(provider_flag, project_flag, region_flag, logger)

    # --- Lifecycle hooks: pre_plan ---
    from fluid_build.cli.hooks import run_on_error, run_post_plan, run_pre_plan

    contract = run_pre_plan(provider, contract, logger)

    if hasattr(provider, "plan"):
        from fluid_build.iac.source import contract_source, source_contract_file

        try:
            # A planner that lists a build's local files reads them from the
            # contract's directory (iac/source.py).
            with contract_source(source_contract_file(getattr(args, "contract", None))):
                actions = provider.plan(contract)
        except Exception as exc:
            run_on_error(provider, exc, "plan", logger)
            raise
    else:
        # Ultimate fallback - basic stub actions
        warn(
            logger,
            "provider_plan_not_implemented",
            provider=type(provider).__name__,
            detail="Provider does not implement plan() method. Using basic fallback.",
        )
        actions = [
            {"op": "ensure_dataset", "description": "Create dataset/database"},
            {"op": "ensure_table", "description": "Create tables/schemas"},
        ]

    # --- Lifecycle hooks: post_plan ---
    actions = run_post_plan(provider, actions, logger)

    return {
        "format_version": contract.get("fluidVersion", _default_fluid_version()),
        "generated_at": time.time(),
        # Embed full contract (see rationale in _plan_with_provider_actions).
        "contract": contract,
        "contract_metadata": {
            "id": contract.get("id"),
            "name": contract.get("name") or contract.get("metadata", {}).get("name") or "Unknown",
            "version": contract.get("fluidVersion", _default_fluid_version()),
            # See ``source_path`` rationale in _plan_with_provider_actions.
            "source_path": (
                str(Path(args.contract).resolve()) if getattr(args, "contract", None) else None
            ),
        },
        "actions": actions,
        "total_actions": len(actions),
    }


def _display_plan_rich(plan: Dict[str, Any], contract: Dict[str, Any]):
    """Display plan with Rich formatting (verbose mode)."""
    console = Console()

    # Header
    console.print(
        Panel.fit(
            f"[bold cyan]FLUID Execution Plan[/bold cyan]\n"
            f"Contract: {contract.get('name') or contract.get('metadata', {}).get('name') or 'Unknown'}\n"
            f"Version: {plan.get('contract', {}).get('version', plan.get('format_version', 'Unknown'))}\n"
            f"Total Actions: {plan['total_actions']}",
            border_style="cyan",
        )
    )

    # Actions table
    table = Table(title="Execution Steps", show_header=True, header_style="bold magenta")
    table.add_column("Step", style="dim", width=6)
    table.add_column("Action ID", style="cyan")
    table.add_column("Type", style="green")
    table.add_column("Provider", style="yellow")
    table.add_column("Dependencies", style="blue")

    for action in plan["actions"]:
        table.add_row(
            str(action.get("step", "?")),
            action.get("action_id", action.get("op", "unknown")),
            action.get("action_type", action.get("op", "unknown")),
            action.get("provider", "N/A"),
            ", ".join(action.get("depends_on", [])) or "None",
        )

    console.print(table)

    packaging_lines = _packaging_summary_lines(plan)
    if packaging_lines:
        console.print(
            Panel("\n".join(packaging_lines), border_style="cyan", title="Packaging", expand=False)
        )

    # Dependency graph info
    if plan.get("has_dependencies"):
        console.print(
            "\n[yellow]⚠️  This plan has dependencies. Actions will execute in dependency order.[/yellow]"
        )


def _packaging_summary_lines(plan: Dict[str, Any]) -> List[str]:
    """Reviewer-facing ownership lines from ``plan["packaging"]``, or ``[]``.

    RFC-packaging-modes.md file 8 stamps the effective ownership into
    ``plan.json`` "so approvers see effective ownership without recomputing
    precedence" — but nothing rendered it, so ``fluid plan`` printed byte-identical
    output for a contract that creates a database + schema + warehouse and one
    that owns nothing but a leaf table. The whole signal existed and was invisible.

    Empty list for a contract with no ``packaging`` block, so legacy output is
    unchanged.

    Only kinds the contract's bound platforms actually map are reported as
    owned or referenced (``packaging.applicableContainers``). ``containers``
    is total — the resolver folds a decision for all six kinds because the
    providers index it by their own — so rendering it verbatim told the
    operator a Snowflake-only contract owned "bucket, cluster, database,
    dataset, schema, warehouse". Four of those six were containers Snowflake
    has no notion of, in the one artifact an approver reads to decide what
    this apply will take ownership of. The rest are named on their own line
    rather than dropped, so a declaration about a kind the platform does not
    map is answered instead of silently swallowed.
    """
    packaging = plan.get("packaging")
    if not isinstance(packaging, dict):
        return []

    containers = packaging.get("containers") or {}
    raw_applicable = packaging.get("applicableContainers")
    # Absent (a plan written by an older build) ⇒ report everything, exactly
    # as before. Narrowing is never applied on a guess.
    applicable = (
        set(raw_applicable) if isinstance(raw_applicable, (list, tuple)) else set(containers)
    )
    owned = sorted(k for k, v in containers.items() if v == "owned" and k in applicable)
    referenced = sorted(k for k, v in containers.items() if v == "referenced" and k in applicable)
    vacuous = sorted(k for k in containers if k not in applicable)

    lines = ["Packaging (effective container ownership):"]
    lines.append(f"  owned by this product:  {', '.join(owned) if owned else 'none'}")
    pool = packaging.get("pool")
    referenced_text = ", ".join(referenced) if referenced else "none"
    if referenced and pool:
        referenced_text += f"  (pool: {pool})"
    lines.append(f"  referenced (not owned): {referenced_text}")
    if vacuous:
        lines.append(
            f"  not applicable here:    {', '.join(vacuous)}  " "(no bound platform maps these)"
        )

    dropped = packaging.get("droppedActions") or []
    if dropped:
        lines.append(
            f"  {len(dropped)} container-creation action(s) dropped — "
            "referenced containers are never created by this plan:"
        )
        for record in dropped:
            lines.append(
                f"    - {record.get('actionId') or record.get('op', 'action')} "
                f"({record.get('container', 'container')})"
            )
    return lines


def _dbt_project_lines(plan: Dict[str, Any]) -> List[str]:
    """One line per dbt project the plan binds: ``fluid apply`` refuses a checkout whose
    files differ from these."""
    lines = []
    for build_id, bound in sorted((plan.get("dbtProjects") or {}).items()):
        bound = bound if isinstance(bound, dict) else {}
        if "unbound" in bound:
            lines.append(f"dbt project NOT bound: {build_id} ({bound['unbound']})")
            continue
        files = bound.get("files") or {}
        lines.append(f"dbt project bound: {build_id} ({len(files)} files, {bound.get('digest')})")
    return lines


def _display_plan_simple(plan: Dict[str, Any], logger: logging.Logger, output_path: str = None):
    """Display plan with simple text output."""
    version = plan.get("contract", {}).get("version", plan.get("format_version", "Unknown"))
    name = plan.get("contract", {}).get("name") or "Unknown"
    total = plan["total_actions"]

    cprint(f"\n{'=' * 60}")
    cprint("FLUID Execution Plan")
    cprint(f"{'=' * 60}")
    cprint(f"Contract: {name}")
    cprint(f"Version: {version}")
    cprint(f"Total Actions: {total}")
    cprint(f"{'=' * 60}\n")

    packaging_lines = _packaging_summary_lines(plan)
    if packaging_lines:
        for line in packaging_lines:
            cprint(line)
        cprint()

    dbt_lines = _dbt_project_lines(plan)
    for line in dbt_lines:
        cprint_literal(line)
    if dbt_lines:
        cprint()

    if total > 0:
        for action in plan["actions"]:
            step = action.get("step", "?")
            action_id = action.get("action_id", action.get("op", "unknown"))
            action_type = action.get("action_type", action.get("op", "unknown"))
            deps = action.get("depends_on", [])

            cprint(f"{step}. {action_id} ({action_type})")
            if deps:
                cprint(f"   → Depends on: {', '.join(deps)}")

        cprint(f"\n✅ Plan saved to: {output_path or 'output file'}")
    else:
        warning("No actions generated")

    cprint()
