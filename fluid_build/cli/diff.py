# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import copy
import logging
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Set

from fluid_build.attribution.keys import command_environment, environment_scoped

from .._console import _redact_str
from .._errors import FluidUserError
from ..observability.secret_redactor import redact_secret_text
from ..observability.tracing import traced_span as _traced_span
from ..observability.tracing import traced_stage as _traced_stage
from ..util.masked_values import mask_emitted
from ._common import (
    CLIError,
    build_provider,
    load_contract_with_overlay,
    read_json,
    resolve_env_templates_in_contract,
    resolve_provider_from_contract,
    write_json,
)
from ._logging import error, info, warn
from .console import cprint, warning

if TYPE_CHECKING:
    from fluid_build.iac.drift import StateDriftReport

    from ..api.changelog import ContractValidationError
    from ..api.changelog_types import Change, ChangelogReport
    from ._diff_live import LiveDriftReport

COMMAND = "diff"

#: ``--exit-on-drift`` exit codes. They follow diff(1) ("0 means no differences
#: were found, 1 means some differences were found, and 2 means trouble") and
#: ``fluid mission`` (1 red, 2 harness error): 0 no drift, 1 drift, 2 a live
#: target could not be inspected. OpenTofu's ``-detailed-exitcode`` spells
#: drift 2 and errors 1; this command keeps the 1 that ``--state`` drift has
#: always returned, so one flag means one thing whichever baseline it compared
#: against, and an argparse usage error (also 2) never reads as drift.
EXIT_DRIFT = 1
EXIT_INSPECTION_FAILED = 2


def register(subparsers: argparse._SubParsersAction):
    p = subparsers.add_parser(
        COMMAND,
        help="Compare contract-vs-live (drift) or contract-vs-contract (version)",
        description=(
            "Two modes: (1) drift detection — compares the desired state from "
            "the contract against actual provider resources (default). With "
            "--state it compares against that prior apply report; without it, "
            "it reads each expose's live target (local file, Glue table, "
            "BigQuery table) and compares its columns with the contract, and, "
            "for a cloud contract whose `fluid apply` state is reachable, "
            "refreshes that state and reports what changed outside the apply "
            "(drift) apart from what the next apply will change (pending); "
            "(2) version diff — when --baseline is set, compares the positional "
            "contract (new) against the baseline contract (old) for breaking-"
            "change classification; --fail-on-id-change fails when the product "
            "id differs between the two. The two modes are mutually exclusive."
        ),
    )
    p.add_argument("contract", help="contract.fluid.yaml (new version when --baseline is set)")
    p.add_argument(
        "--state",
        help=(
            "previous apply_report.json (drift mode, optional). A path that does "
            "not exist falls back to the live comparison"
        ),
    )
    p.add_argument("--env", help="environment overlay (dev, staging, prod) — drift mode only")
    p.add_argument("--out", default="runtime/diff.json", help="output file for the diff report")
    p.add_argument(
        "--exit-on-drift",
        action="store_true",
        help=(
            "exit 1 if drift is detected (against --state when given, else "
            "against the live targets); exit 2 if a live target could not be "
            "inspected"
        ),
    )
    # Its own ``dest``: a subcommand flag sharing ``dest="region"`` with the
    # global ``--region`` overwrites the global value with its default, so
    # ``fluid --region X diff`` and ``FLUID_REGION`` were dropped.
    p.add_argument(
        "--region",
        dest="diff_region",
        metavar="REGION",
        help=(
            "override region/location for the provider plan (default: the "
            "binding's, then the global --region / FLUID_REGION); the live check "
            "reads each target where apply puts it"
        ),
    )
    p.add_argument(
        "--last-applied",
        metavar="PLAN",
        help=(
            "drift mode: the plan.json the last successful apply ran (or that "
            "contract). A column the contract changed since then, where the "
            "target still matches it, is reported as pending, not drift. A path "
            "that does not exist is ignored (first run)"
        ),
    )
    p.add_argument(
        "--no-live",
        dest="live",
        action="store_false",
        help=(
            "drift mode: do not read the live targets. Without --state there is "
            "then no baseline, and --exit-on-drift is downgraded to a warning"
        ),
    )
    # The live check also refreshes the state ``fluid apply`` keeps for a
    # cloud contract, when that state is reachable from here; these name it
    # the way ``fluid apply`` does.
    p.add_argument(
        "--state-backend",
        default=None,
        help=(
            "the remote state `fluid apply` used (s3://bucket/key, gcs://bucket/"
            'prefix; default $FLUID_STATE_BACKEND, else local; "" forces local)'
        ),
    )
    p.add_argument(
        "--workspace-dir",
        metavar="DIR",
        default=None,
        help="the directory `fluid apply` ran in, for its local state (default: .)",
    )
    p.add_argument(
        "--no-state-drift",
        dest="state_drift",
        action="store_false",
        help="drift mode: compare the live targets only, not the apply's state",
    )
    p.add_argument(
        "--ensure-opentofu",
        action="store_true",
        help=(
            "if the apply's state is reachable and `tofu` is missing, provision the "
            "pinned, SHA-256-verified build `fluid apply --ensure-opentofu` uses"
        ),
    )

    # Version-diff mode flags. ``--baseline`` toggles the new mode; the other
    # two are no-ops without it.
    p.add_argument(
        "--baseline",
        metavar="OLD_CONTRACT",
        help=(
            "Path to a baseline (old) contract.fluid.yaml. When set, switches "
            "from drift mode to contract-vs-contract version diff and emits a "
            "breaking-change classification. Both contracts must be schema-valid: "
            "an invalid one exits 2 (diff_contract_invalid) before any output."
        ),
    )
    p.add_argument(
        "--fail-on-breaking",
        action="store_true",
        help=(
            "Version-diff mode only: exit with code 1 if any breaking change "
            "is detected. Use in CI to gate on contract version compatibility."
        ),
    )
    p.add_argument(
        "--fail-on-id-change",
        action="store_true",
        help=(
            "Version-diff mode only: exit with code 1 (product_id_changed) if the contract's "
            "product id differs from the baseline's, once the report is printed and written to "
            "--out (stdout holds the report, then the error). A new id is another product, not "
            "a new version of the old one, so this guards a migration while every other change "
            "stays free. --fail-on-breaking also fails on an id change, as on any breaking "
            "change, but without this message"
        ),
    )
    p.add_argument(
        "--format",
        choices=["text", "json", "markdown"],
        default="text",
        help="Version-diff mode only: stdout rendering format (default: text)",
    )
    p.add_argument(
        "--impact",
        action="store_true",
        help=(
            "Version-diff mode only: add an impact report for a pull request, in three "
            "sections: consumer interface (with the workspace products that read this one), "
            "governance and target (grants, platform, location, partitioning), and resource "
            "impact (from --plan). What cannot be seen reads 'unknown', with the reason"
        ),
    )
    p.add_argument(
        "--plan",
        metavar="PLAN_JSON",
        help=(
            "Version-diff mode only (implies --impact): the plan.json of `fluid plan --tofu`, "
            "or the `tofu show -json` of a saved plan, for the resource impact"
        ),
    )
    p.set_defaults(cmd=COMMAND, func=run)


@_traced_stage("diff")
@environment_scoped(command_environment)
def run(args, logger: logging.Logger) -> int:
    # Managed Flink builds beside other work are compared in their own half; its drift
    # is kept here and the run exits with the worse of the two halves.
    managed_half: Dict[str, Any] = {}
    rc = _run(args, logger, managed_half)
    return max(rc, int(managed_half.get("rc", 0)))


def _run(args, logger: logging.Logger, managed_half: Dict[str, Any]) -> int:
    try:
        # F1 / F6: validate every operator-supplied path argument
        # (traversal, forbidden system paths, symlink) before it reaches
        # ``load_contract_with_overlay`` / ``read_json`` / ``write_json``.
        # Covers both diff modes: positional ``contract`` (always),
        # ``--baseline`` (version mode), ``--state`` (drift mode), and
        # the ``--out`` write target.
        from fluid_build.cli.security import validate_cli_path

        args.contract = str(validate_cli_path(args.contract, mode="read", file_type="contract"))
        if getattr(args, "baseline", None):
            args.baseline = str(
                validate_cli_path(args.baseline, mode="read", file_type="baseline contract")
            )
        # ``must_exist=False``: a missing --state (the first run, before any
        # apply report exists) falls back to the live comparison below
        # (``diff_state_not_found``) instead of failing with exit 1, which
        # would read as drift. Traversal and symlink checks still apply.
        if getattr(args, "state", None):
            args.state = str(
                validate_cli_path(args.state, mode="read", must_exist=False, file_type="state file")
            )
        if getattr(args, "last_applied", None):
            args.last_applied = str(
                validate_cli_path(
                    args.last_applied, mode="read", must_exist=False, file_type="last-applied plan"
                )
            )
        if getattr(args, "out", None):
            args.out = str(
                validate_cli_path(args.out, mode="write", must_exist=False, file_type="output")
            )
        if getattr(args, "plan", None):
            args.plan = str(validate_cli_path(args.plan, mode="read", file_type="plan"))

        # Version-diff mode (contract-vs-contract). When ``--baseline`` is
        # supplied we bypass provider lookup entirely — the comparison is
        # pure structural diff between two parsed contracts.
        baseline_path = getattr(args, "baseline", None)
        if baseline_path:
            return _run_version_diff(args, logger)
        if getattr(args, "impact", False) or getattr(args, "plan", None):
            raise CLIError(
                2,
                "diff_modes_mutually_exclusive",
                {
                    "detail": (
                        "--impact and --plan report what a contract change reaches, so they "
                        "need --baseline (the contract before the change)."
                    ),
                },
            )

        # Drift mode (contract-vs-live-warehouse) — the original behaviour.
        # Load contract and generate desired state
        contract = load_contract_with_overlay(args.contract, getattr(args, "env", None), logger)
        # ``{{ env.* }}`` resolved once, here, before the provider is built from
        # the binding and plans the contract: as ``fluid plan`` and ``fluid
        # apply`` read it. Resolved only for the live check (0.18.1), a gcp
        # binding whose project is ``{{ env.FLUID_GCP_PROJECT }}`` still built
        # the GCP provider with the placeholder as its project, and the planner
        # refused it ("Invalid GCP project ID") wrapping an embedded-SQL build
        # into ``CREATE OR REPLACE TABLE <project>...``: every silver and gold.
        contract = resolve_env_templates_in_contract(copy.deepcopy(dict(contract)))
        # A data_profile bound as a table would be planned as one and read as drift.
        # Refused here as ``fluid plan`` refuses it, before any provider reads the
        # contract.
        from fluid_build.cli.plan import refuse_profile_bindings

        refuse_profile_bindings(contract)

        from fluid_build.streaming.compiler import (
            has_unmanaged_work,
            managed_builds,
            without_managed,
        )

        if managed_builds(contract) and has_unmanaged_work(contract):
            managed_half.update(_diff_managed_half(args, contract, logger))
            # Their outputs are compared with their build, so the rest sees the other exposes.
            contract = without_managed(contract)
        elif managed_builds(contract):
            from fluid_build.cli.plan import _gate_contract_for_plan_or_apply
            from fluid_build.streaming.runtime import StreamingError, inspect_drift

            _gate_contract_for_plan_or_apply(contract, logger, command="plan")
            flavour = _managed_flavour(contract)
            if getattr(args, "state", None) or not getattr(args, "live", True):
                raise CLIError(
                    1,
                    "flink_diff_requires_live",
                    {
                        "error": f"Managed Flink drift requires live {flavour.reads} reads; omit --state/--no-live",
                    },
                )
            try:
                results = inspect_drift(contract)
            except StreamingError as exc:
                raise CLIError(
                    EXIT_INSPECTION_FAILED, "flink_diff_inspection_failed", {"error": str(exc)}
                ) from exc
            has_drift = any(result["has_drift"] for result in results)
            write_json(
                args.out,
                mask_emitted(
                    {
                        "contract": args.contract,
                        "drift_source": flavour.source,
                        "summary": {"has_drift": has_drift},
                        "builds": results,
                        "scope": flavour.scope,
                    }
                ),
            )
            cprint(f"Managed Flink: {'drift detected' if has_drift else 'no deployment drift'}")
            return EXIT_DRIFT if has_drift and args.exit_on_drift else 0

        # Bug 5a: infer the provider from ``binding.platform`` when the
        # operator didn't pass ``--provider`` and ``FLUID_PROVIDER`` env
        # isn't set. Every other FLUID command auto-detects this way
        # (apply, plan, verify); ``diff`` was the odd one out — it
        # raised ``provider_not_specified`` and forced operators to
        # re-run with the env var. The inferred name is passed to
        # :func:`build_provider` which still honours explicit
        # ``--provider`` / ``FLUID_PROVIDER`` (either wins over the
        # contract inference, matching the existing precedence).
        provider_arg = getattr(args, "provider", None) or os.environ.get("FLUID_PROVIDER")
        project_arg = getattr(args, "project", None)
        binding_region = None
        inferred_platform, inferred_location = resolve_provider_from_contract(contract)
        if not provider_arg and inferred_platform:
            info(
                logger,
                "diff_provider_inferred",
                platform=inferred_platform,
                source="contract.binding.platform",
            )
            provider_arg = inferred_platform
        if inferred_platform and _same_provider(provider_arg, inferred_platform):
            # The binding's project and region, as ``fluid plan`` takes them,
            # whether the provider was inferred or named: ``--provider aws``
            # does not make an EU binding's region any less where the table
            # is. Without this the AWS provider was built in the global
            # default, a GCP region, and a contract whose sovereignty block
            # denies it failed with "data residency violation" before
            # anything was compared.
            project_arg = project_arg or inferred_location.get("project")
            binding_region = inferred_location.get("region")
        region_arg = getattr(args, "diff_region", None) or binding_region or _global_region(args)

        # An IaC-only cloud (kafka, confluent) has no provider to plan with: its resources are
        # what the state refresh below compares, and its schemas what the live pass reads.
        provider = (
            None
            if _iac_only_cloud(provider_arg, logger)
            else build_provider(provider_arg, project_arg, region_arg, logger)
        )

        info(logger, "diff_planning", contract_kind=contract.get("kind", "unknown"))
        # Before anything is compared, as the GCP planner's own check does.
        from fluid_build.iac.placement import refuse_blocked_placements
        from fluid_build.iac.provider_match import canonical_cloud

        for finding in refuse_blocked_placements(contract, canonical_cloud(provider_arg)):
            logger.warning(finding)
        from fluid_build.iac.source import contract_source, source_contract_file

        # A planner that lists a build's local files reads them from the contract's
        # directory (iac/source.py).
        if provider is None:
            desired_actions = []
        else:
            with contract_source(source_contract_file(getattr(args, "contract", None))):
                desired_actions = provider.plan(contract)

        # Extract resource identifiers from desired state
        desired_resources = _extract_resource_ids(desired_actions)

        # Load previous state if provided
        actual_resources: Set[str] = set()
        has_baseline = False
        live_report = None
        state_report = None
        # An IaC-only cloud has no apply report to read: its baseline is the apply's state.
        if provider is not None and args.state and Path(args.state).exists():
            info(logger, "diff_loading_state", state_file=args.state)
            state = read_json(args.state)
            actual_resources = _extract_resource_ids(state.get("results", []))
            has_baseline = True
        elif getattr(args, "live", True):
            # No baseline file: read each expose's target as it exists now
            # and compare it with the contract (see ``_diff_live``).
            if args.state:
                info(logger, "diff_state_not_found", state_file=args.state, fallback="live")
            live_report = _compare_live(contract, _load_last_applied(args, logger), args, logger)
            state_report = _compare_state(contract, args, logger)
        elif provider is None:
            # ``--no-live`` and no provider to plan with: nothing is compared, which a gate
            # must hear, not read as "no drift".
            warning(
                "Nothing was compared: this cloud has no plan to diff, and --no-live skips the "
                "live and state checks. Run fluid diff without --no-live."
            )
        else:
            # Bug 5b: ``info(logger, message, **payload)`` — the second
            # positional param is named ``message``. Passing
            # ``message=...`` as a kwarg here collided with Python's
            # argument binding: ``TypeError: info() got multiple values
            # for argument 'message'``. Rename to ``detail`` (lands in
            # the JSON payload as a structured field, same semantics).
            #
            # Note: Most providers don't implement live-inventory yet.
            # Without ``--state``, ``actual_resources`` stays empty and
            # every desired resource shows up as "added" — which the
            # drift summary would otherwise hard-fail on under
            # ``--exit-on-drift``. That's wrong: the drift gate should
            # detect UNEXPECTED changes, not "we don't know the
            # baseline." The ``has_baseline`` flag below downgrades
            # the exit-on-drift check to a warning-only path in the
            # no-state case (see summary logic below).
            info(
                logger,
                "diff_no_state",
                detail=(
                    "No previous state file and --no-live; treating this "
                    "as a fresh baseline — exit-on-drift will NOT fire "
                    "without something to compare against. Pass --state "
                    "<path-to-prior-apply-report.json>, or drop --no-live "
                    "to compare against the live targets."
                ),
            )

        # Compare and categorize changes
        added = desired_resources - actual_resources
        removed = actual_resources - desired_resources
        unchanged = desired_resources & actual_resources

        # Build diff report. ``added`` / ``removed`` / ``unchanged`` keep
        # their meaning (plan resources against the --state baseline);
        # ``has_drift`` comes from whichever comparison ran, named by
        # ``drift_source``.
        if live_report is not None:
            drift_source = "live"
            has_drift = live_report.has_drift or bool(state_report and state_report.has_drift)
        else:
            drift_source = "state" if has_baseline else "none"
            has_drift = len(added) > 0 or len(removed) > 0
        drift_report = {
            "timestamp": time.time(),
            "contract": args.contract,
            "env": getattr(args, "env", None),
            "drift_source": drift_source,
            "summary": {
                "added": len(added),
                "removed": len(removed),
                "unchanged": len(unchanged),
                "has_drift": has_drift,
            },
            "changes": {
                "added": sorted(list(added)),
                "removed": sorted(list(removed)),
                "unchanged": sorted(list(unchanged)),
            },
            "desired_actions": desired_actions,
        }
        if live_report is not None:
            drift_report["live"] = live_report.to_dict()
        if state_report is not None:
            drift_report["state_drift"] = state_report.to_dict()

        if managed_half:
            drift_report["streaming"] = managed_half["block"]
            drift_report["summary"]["has_drift"] = has_drift or bool(managed_half["has_drift"])
        # Write report. It stays on disk and names the contract's resources. A planned step
        # repeats parts of the contract: as its author wrote them.
        from fluid_build._forge_extensions import as_written

        write_json(args.out, mask_emitted(as_written(drift_report)))

        if live_report is not None:
            return _finish_live(live_report, args, logger, state_report)

        # Log summary
        if drift_report["summary"]["has_drift"]:
            info(
                logger, "diff_drift_detected", added=len(added), removed=len(removed), out=args.out
            )
            # ``--exit-on-drift`` only fires when we had an actual
            # baseline to compare against. Without ``--state``, the
            # whole desired set counts as "added" — gating on that
            # would make the first-ever Jenkins build of a product
            # always fail at the drift stage. Closes the gap where
            # the Jenkins template defaulted DIFF_EXIT_ON_DRIFT=true
            # and every fresh pipeline run hit exit 1.
            if args.exit_on_drift and has_baseline:
                return EXIT_DRIFT
            if args.exit_on_drift and not has_baseline:
                info(
                    logger,
                    "diff_exit_on_drift_skipped",
                    detail=(
                        "--exit-on-drift requested with --no-live and no "
                        "--state baseline; there is nothing to compare "
                        "against, so the gate is DOWNGRADED to a warning. "
                        "Drop --no-live, or wire the last apply-report.json "
                        "as --state, to re-enable hard-fail drift gating."
                    ),
                )
        else:
            info(logger, "diff_no_drift", resources=len(unchanged), out=args.out)

        return 0

    except (CLIError, FluidUserError):
        # A typed error already says what happened and how to fix it (the
        # managed Flink policy names the variables to set); flattening it into
        # diff_failed would keep only its first line.
        raise
    except Exception as e:
        from fluid_build.iac.base import UnsupportedBindingError

        if isinstance(e, UnsupportedBindingError):
            # An emitter refusal repeats contract values, ``{{ env.X }}`` ones resolved
            # from the environment included: name its kind, and let fluid validate,
            # which reads the contract, give the reason.
            raise CLIError(
                1,
                "diff_failed",
                {
                    "error": f"fluid apply refuses this contract ({e.kind})",
                    "fix": "Run fluid validate on the contract for the reason.",
                },
            ) from None
        raise CLIError(1, "diff_failed", {"error": str(e)})


@dataclass(frozen=True)
class _Flavour:
    """What a managed Flink drift check reads, by the targets the contract's builds use."""

    source: str
    reads: str
    scope: str


def _managed_flavour(contract: Dict[str, Any]) -> _Flavour:
    from fluid_build.streaming.compiler import compile_contract

    providers = sorted({artifact.provider for artifact in compile_contract(contract)})
    if providers == ["flink-session"]:
        return _Flavour(
            "flink-session",
            "gateway",
            "job name and plan digest; use verify for Iceberg commit health",
        )
    scope = "operator specification; use verify for Iceberg schema and commit health"
    if "flink-session" in providers:
        return _Flavour(
            ",".join(providers),
            "Kubernetes and gateway",
            scope + "; session builds: job name and plan digest",
        )
    return _Flavour("flink-operator", "Kubernetes", scope)


def _diff_managed_half(args, contract: Dict[str, Any], logger: logging.Logger) -> Dict[str, Any]:
    """The managed Flink builds of a mixed contract, compared with the live cluster.

    ``--state`` and ``--no-live`` belong to the other half, so under either this one
    is reported unchecked, with the reason; a half nobody looked at never reads as no
    drift. A cluster that cannot be read is reported the same way, and gates under
    ``--exit-on-drift`` as an uninspectable target does.
    """
    from fluid_build.cli.console import cprint
    from fluid_build.cli.plan import _gate_contract_for_plan_or_apply
    from fluid_build.streaming.runtime import StreamingError, inspect_drift

    _gate_contract_for_plan_or_apply(contract, logger, command="plan")
    flavour = _managed_flavour(contract)
    block: Dict[str, Any] = {"drift_source": flavour.source, "scope": flavour.scope}
    if getattr(args, "state", None) or not getattr(args, "live", True):
        block.update(
            checked=False,
            reason=f"requires live {flavour.reads} reads; omit --state and --no-live to check it",
            builds=[],
        )
        cprint(f"Managed Flink: not checked (requires live {flavour.reads} reads)", markup=False)
        return {"block": block, "has_drift": False, "rc": 0}
    try:
        results = inspect_drift(contract)
    except StreamingError as exc:
        block.update(checked=False, reason=f"inspection failed: {exc}", builds=[])
        from fluid_build.cli.console import cprint_literal

        cprint_literal(f"Managed Flink: not checked ({exc})")
        return {
            "block": block,
            "has_drift": False,
            "rc": EXIT_INSPECTION_FAILED if args.exit_on_drift else 0,
        }
    has_drift = any(result["has_drift"] for result in results)
    block.update(checked=True, builds=results)
    cprint(f"Managed Flink: {'drift detected' if has_drift else 'no deployment drift'}")
    return {
        "block": block,
        "has_drift": has_drift,
        "rc": EXIT_DRIFT if has_drift and args.exit_on_drift else 0,
    }


def _same_provider(provider: Optional[str], platform: str) -> bool:
    """Do a provider name and a binding platform name the same cloud?"""
    from fluid_build.iac.provider_match import canonical_cloud

    def _norm(token: Optional[str]) -> str:
        raw = str(token or "").strip().lower().replace("-", "_")
        return canonical_cloud(raw) or raw

    return bool(provider) and _norm(provider) == _norm(platform)


def _global_region(args: argparse.Namespace) -> Optional[str]:
    """The global ``--region`` / ``FLUID_REGION``, or ``None`` for its built-in default.

    The built-in default is a GCP region, so passing it to any other
    provider is what failed EU-only AWS contracts on residency. A value the
    operator set (``FLUID_REGION``, or a ``--region`` that differs from the
    default) is kept, as it is on ``main``; otherwise the provider resolves
    its own (the AWS provider reads the AWS environment).
    """
    from . import DEFAULT_REGION

    region = getattr(args, "region", None)
    if not region:
        return None
    if os.environ.get("FLUID_REGION") or region != DEFAULT_REGION:
        return str(region)
    return None


def _load_last_applied(
    args: argparse.Namespace, logger: logging.Logger
) -> Optional[Dict[str, Any]]:
    """The contract ``--last-applied`` names, or ``None`` when there is none.

    A plan.json is read as written; a contract given instead is composed, so
    what it keeps in fragments is compared too.

    A path that does not exist is the first run, before any apply: logged
    and ignored. A file that exists but holds no contract is an error, never
    a silent two-way comparison, because the gate would then read a pending
    change as drift, or the other way round.
    """
    path = getattr(args, "last_applied", None)
    if not path:
        return None
    if not Path(path).exists():
        info(logger, "diff_last_applied_not_found", last_applied=path, baseline="contract")
        return None
    from fluid_build.loader import RefResolutionError, load_contract

    from ._diff_live import last_applied_contract

    try:
        import yaml

        document = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - reported as the typed error below
        document = None
        reason = f"{type(exc).__name__}: not JSON or YAML"
    else:
        reason = "no 'contract' with 'exposes' in it"
        # No ``contract`` key: not a plan.json, so a contract.
        if isinstance(document, dict) and not isinstance(document.get("contract"), dict):
            try:
                document = load_contract(path)
            except RefResolutionError as exc:
                document, reason = None, str(exc)
            except Exception as exc:  # noqa: BLE001 - reported as the typed error below
                document, reason = None, f"{type(exc).__name__}: {exc}"
    applied = last_applied_contract(document)
    if applied is None:
        raise CLIError(
            EXIT_INSPECTION_FAILED,
            "diff_last_applied_invalid",
            {
                "last_applied": path,
                "detail": (
                    f"--last-applied must be the plan.json an apply ran, or a contract ({reason})"
                ),
            },
        )
    info(
        logger,
        "diff_last_applied_loaded",
        last_applied=path,
        exposes=len(applied.get("exposes") or []),
    )
    return dict(applied)


def _iac_only_cloud(name: Optional[str], logger: logging.Logger) -> bool:
    """Whether ``name`` is a cloud with an OpenTofu plugin and no provider (``kafka``,
    ``confluent``): ``fluid diff`` has no provider to plan with, and compares the state."""
    if not name:
        return False
    from fluid_build import providers as registry
    from fluid_build.iac import get_iac_plugin
    from fluid_build.iac.provider_match import canonical_cloud

    registry.discover_providers(logger)
    cloud = canonical_cloud(str(name).strip().lower().replace("-", "_")) or ""
    return bool(cloud) and cloud not in registry.PROVIDERS and get_iac_plugin(cloud) is not None


def _compare_live(
    contract: Dict[str, Any],
    last_applied: Optional[Dict[str, Any]],
    args: argparse.Namespace,
    logger: logging.Logger,
) -> "LiveDriftReport":
    """Read every expose's live target and compare it with the contract."""
    from fluid_build._contract_loader import source_contract_dir

    from ._diff_live import compare_live

    # ``{{ env.* }}`` resolved first, as ``fluid apply`` resolves the contract
    # before it emits, ``fluid verify`` before it reads, and the state check
    # here before it compares (``_diff_state``). Unresolved, a BigQuery binding
    # whose project is ``{{ env.FLUID_GCP_PROJECT }}`` was read with the
    # placeholder as its project, refused as an invalid id, and failed
    # ``--exit-on-drift`` on every build of a product whose apply had just
    # read the real table.
    contract = resolve_env_templates_in_contract(copy.deepcopy(dict(contract)))
    if last_applied is not None:
        last_applied = resolve_env_templates_in_contract(copy.deepcopy(dict(last_applied)))
    exposes = contract.get("exposes") or []
    info(logger, "diff_live_comparing", exposes=len(exposes))
    # Relative local paths are anchored at the SOURCE contract's directory,
    # where the build writes them: the contract itself, or the one a bundle's
    # MANIFEST records. The bundle's own directory (runtime/) would read an
    # absent file, "to be created", and let a drifted target pass the gate.
    anchor_dir = source_contract_dir(args.contract, logger)
    with _traced_span("diff.live", attributes={"fluid.diff.mode": "live"}) as span:
        report = compare_live(
            contract,
            anchor_dir,
            last_applied=last_applied,
            default_project=getattr(args, "project", None),
        )
        for status, count in report.counts().items():
            span.set_attribute(f"fluid.diff.live.{status}", count)
    return report


def _compare_state(
    contract: Dict[str, Any], args: argparse.Namespace, logger: logging.Logger
) -> "StateDriftReport":
    """Refresh the apply's OpenTofu state and classify it (see ``_diff_state``).

    ``not_checked`` with the reason when there is no state to read, or when
    ``--no-state-drift`` asked for the live comparison alone.
    """
    from fluid_build.iac.drift import NOT_CHECKED
    from fluid_build.iac.drift import StateDriftReport as _Report

    from ._diff_state import check_state_drift

    if not getattr(args, "state_drift", True):
        return _Report(status=NOT_CHECKED, detail="--no-state-drift")
    with _traced_span("diff.state", attributes={"fluid.diff.mode": "state"}) as span:
        report = check_state_drift(contract, args, logger)
        span.set_attribute("fluid.diff.state.status", report.status)
        for status, count in report.counts().items():
            span.set_attribute(f"fluid.diff.state.{status}", count)
    return report


def _raise_if_state_failed(state: Optional["StateDriftReport"], args: argparse.Namespace) -> None:
    """``--exit-on-drift`` over a state pass that could not compare: exit 2.

    Checked after the live targets' own failures and before any drift, for
    the reason ``_finish_live`` gives: a comparison that could not finish
    might have found drift too.
    """
    if state is None or not state.has_errors:
        return
    raise CLIError(
        EXIT_INSPECTION_FAILED,
        "diff_state_inspection_failed",
        {
            "state": state.state,
            "detail": (
                "--exit-on-drift could not refresh the apply's state, so it "
                "cannot say there is no drift; see the report's state_drift"
            ),
            "out": args.out,
        },
    )


def _finish_live(
    report: "LiveDriftReport",
    args: argparse.Namespace,
    logger: logging.Logger,
    state: Optional["StateDriftReport"] = None,
) -> int:
    """Print and log the live comparison, then decide the exit code.

    Without ``--exit-on-drift`` the comparison is informational and exits 0.
    With it: a target that could not be inspected exits
    :data:`EXIT_INSPECTION_FAILED` (``diff_live_inspection_failed``), checked
    before drift the way OpenTofu returns a failed operation's status before
    it looks at ``-detailed-exitcode``, because a target that could not be
    read might have drifted too; drift exits :data:`EXIT_DRIFT`
    (``diff_live_drift_detected``). A target that does not exist yet ("to be
    created"), one that differs only as its ``schemaPolicy`` allows
    (``evolved``), and one the contract changed since the last apply
    (``pending``) are not drift.

    ``state`` is the pass over the apply's OpenTofu state. Its drift and its
    failure count exactly as a live target's do; ``not_checked`` changes
    nothing, so a contract with no reachable state gates as it always did.
    """
    from fluid_build.cli.console import cprint
    from fluid_build.util.excerpt import printable

    from . import _diff_live as live
    from . import _diff_state

    # Expose ids and paths come from the contract, column names and inspector
    # errors from the target, which someone other than the contract's author can
    # change: a column named with a newline or an ANSI escape would forge lines
    # (``... match``) in the CI log under the gate's own output. So they are
    # printed as plain text (never Rich markup) with control characters replaced.
    def _say(text: str) -> None:
        cprint(printable(text), markup=False, soft_wrap=True)

    _say(f"Live drift check: {len(report.exposes)} expose(s)")
    labels = {
        live.ABSENT: "absent (to be created)",
        live.PENDING: "pending (apply will change it)",
        live.EVOLVED: "evolved (allowed by schemaPolicy)",
    }
    for result in report.exposes:
        status = labels.get(result.status, result.status)
        line = f"  {result.expose_id} [{result.platform or 'unset'}] {status}"
        if result.target:
            line += f"  {result.target}"
        _say(line)
        for col in result.columns:
            _say(f"      - {col.human()}")
        if result.detail and result.status not in (live.MATCH, live.ABSENT):
            _say(f"      {result.detail}")
    if state is not None:
        _diff_state.render(state, _say)
        _diff_state.log(state, logger, out=args.out)
    state_clean = _diff_state.is_clean(state)

    for result in report.with_status(live.ABSENT):
        info(logger, "diff_live_target_absent", expose=result.expose_id, target=result.target)
    for result in report.with_status(live.PENDING):
        info(
            logger,
            "diff_live_changes_pending",
            expose=result.expose_id,
            columns=[c.column for c in result.columns if c.classification == live.COLUMN_PENDING],
        )
    for result in report.exposes:
        allowed = [c for c in result.columns if c.classification == live.COLUMN_ALLOWED]
        if allowed:
            info(
                logger,
                "diff_live_evolved_by_policy",
                expose=result.expose_id,
                schema_policy=result.schema_policy,
                columns=[f"{c.column}:{c.event}->{c.action}" for c in allowed],
            )
    for result in report.with_status(live.NOT_CHECKED):
        warn(
            logger,
            "diff_live_not_checked",
            expose=result.expose_id,
            platform=result.platform,
            detail=result.detail,
        )
    errors = report.with_status(live.ERROR)
    for result in errors:
        warn(
            logger,
            "diff_live_inspection_failed",
            expose=result.expose_id,
            target=result.target,
            detail=result.detail,
        )
    drifted = report.with_status(live.DRIFT)
    if drifted:
        warn(
            logger,
            "diff_live_drift_detected",
            exposes=[r.expose_id for r in drifted],
            columns=sum(
                1 for r in drifted for c in r.columns if c.classification == live.COLUMN_DRIFT
            ),
            out=args.out,
        )
    elif not errors and state_clean:
        info(
            logger,
            "diff_no_drift",
            drift_source="live",
            compared=report.compared,
            out=args.out,
        )

    if not args.exit_on_drift:
        return 0
    if errors:
        raise CLIError(
            EXIT_INSPECTION_FAILED,
            "diff_live_inspection_failed",
            {
                "exposes": [r.expose_id for r in errors],
                "detail": (
                    "--exit-on-drift could not read every live target, so it "
                    "cannot say there is no drift; see the report's live.exposes"
                ),
                "out": args.out,
            },
        )
    _raise_if_state_failed(state, args)
    if drifted or not state_clean:
        return EXIT_DRIFT
    if report.compared == 0 and not (state and state.checked):
        warn(
            logger,
            "diff_exit_on_drift_skipped",
            detail=(
                "--exit-on-drift requested but no expose has a live target "
                "forge can inspect, so nothing was compared and the gate is "
                "DOWNGRADED to a warning."
            ),
        )
    return 0


def _extract_resource_ids(actions: List[Dict[str, Any]]) -> Set[str]:
    """Extract unique resource identifiers from action list."""
    resources = set()
    for action in actions:
        # Generate resource ID from action properties
        op = action.get("op", "unknown")
        resource_type = action.get("resource_type", action.get("type", ""))
        resource_id = action.get("resource_id", action.get("id", action.get("name", "")))
        # A copy of an input table has its own action id; it is still the expose in the report.
        payload = action.get("payload")
        resource_id = (
            action.get("expose_id")
            or (payload.get("expose_id") if isinstance(payload, dict) else None)
            or resource_id
        )

        if resource_id:
            resources.add(f"{resource_type}:{resource_id}")
        elif op:
            # Fallback: use operation name if no specific ID
            resources.add(f"action:{op}")

    return resources


def _run_version_diff(args, logger: logging.Logger) -> int:
    """Contract-vs-contract version diff branch (``--baseline`` mode).

    Loads two contracts, runs the changelog engine, prints in the requested
    format, optionally writes a JSON envelope to ``--out``, and returns a
    non-zero exit code when ``--fail-on-breaking`` is set and any breaking
    change was detected. A contract that is not schema-valid exits 2 (diff(1)'s
    "trouble") before anything is printed or written, so it never reads as 0
    (no changes) or 1 (breaking).

    A product id that differs between the two contracts is a breaking change
    like any other. ``--fail-on-id-change`` fails on it alone, with the typed
    ``product_id_changed`` error (exit 1), so a migration can require the id to
    stay while every other change is free. The report is printed and written
    first, as the drift mode does for its own failures, so the error comes with
    the full list of changes.
    """
    from ..api.changelog import ContractValidationError, compare_contracts
    from ..api.changelog_types import KIND_PRODUCT_ID_CHANGED

    if getattr(args, "env", None):
        # Environment overlays are a drift-mode concept (they shape the
        # desired state for live comparison). Combining --baseline + --env
        # would silently pick the overlay applied to "new" but not the
        # baseline, which is more confusing than helpful. Reject up front.
        raise CLIError(
            2,
            "diff_modes_mutually_exclusive",
            {
                "detail": (
                    "--baseline and --env are mutually exclusive: --baseline "
                    "selects contract-vs-contract version diff, --env selects "
                    "contract-vs-live drift. Pick one."
                ),
            },
        )
    if getattr(args, "state", None):
        raise CLIError(
            2,
            "diff_modes_mutually_exclusive",
            {
                "detail": (
                    "--baseline and --state are mutually exclusive: --state is "
                    "the prior apply_report.json (drift mode), --baseline is an "
                    "older contract (version mode)."
                ),
            },
        )

    baseline_path = args.baseline
    new_path = args.contract
    info(logger, "version_diff_loading", baseline=baseline_path, new=new_path)

    # Load both contracts the same way as the rest of the CLI does for
    # consistency (auto-bundle, alias normalization, etc.). ``env=None``
    # because environment overlays don't apply to a version compare.
    # ``acts=False``: ``compare_contracts`` refuses a contract Forge does not know, as one it
    # cannot compare (exit 2; 1 here means breaking changes).
    baseline = load_contract_with_overlay(baseline_path, None, logger, acts=False)
    new = load_contract_with_overlay(new_path, None, logger, acts=False)

    # Open a child span for the version-diff sub-mode so operators can
    # filter on ``fluid.diff.mode=version`` in OTel exporters. The outer
    # ``@traced_stage("diff")`` span stays generic; this attribute set
    # distinguishes the two modes inside it.
    with _traced_span(
        "diff.version",
        attributes={
            "fluid.diff.mode": "version",
            "fluid.diff.baseline_path": baseline_path,
            "fluid.diff.new_path": new_path,
            "fluid.diff.fail_on_breaking": bool(getattr(args, "fail_on_breaking", False)),
            "fluid.diff.format": getattr(args, "format", "text") or "text",
        },
    ) as span:
        try:
            report = compare_contracts(baseline, new)
        except ContractValidationError as exc:
            raise _invalid_contracts_error(
                exc, {"baseline": baseline_path, "new": new_path}, logger
            ) from exc
        span.set_attribute("fluid.diff.breaking_count", len(report.breaking))
        span.set_attribute(
            "fluid.diff.product_id_changed",
            any(c.kind == KIND_PRODUCT_ID_CHANGED for c in report.breaking),
        )
        span.set_attribute("fluid.diff.non_breaking_count", len(report.non_breaking))
        span.set_attribute("fluid.diff.info_count", len(report.info))

    # Render to stdout in the requested format, then always write the same
    # envelope to --out so CI runners that don't parse stdout still get a
    # machine-readable artifact. Both get the redacted report.
    safe = _safe_report(report)
    impact = (
        _impact(baseline, new, safe, new_path, args.plan)
        if getattr(args, "impact", False) or getattr(args, "plan", None)
        else None
    )
    _print_version_diff(safe, getattr(args, "format", "text") or "text", impact)

    from ._common import write_json

    document = safe.to_dict()
    if impact is not None:
        document["impact"] = impact
    write_json(args.out, document)

    info(
        logger,
        "version_diff_done",
        breaking=len(report.breaking),
        non_breaking=len(report.non_breaking),
        info_count=len(report.info),
        out=args.out,
    )

    renamed = next((c for c in safe.breaking if c.kind == KIND_PRODUCT_ID_CHANGED), None)
    if renamed is not None and getattr(args, "fail_on_id_change", False):
        raise _product_id_changed_error(renamed, args.out)
    if getattr(args, "fail_on_breaking", False) and report.has_breaking:
        return 1
    return 0


def _product_id_changed_error(change: "Change", out: str) -> CLIError:
    """``product_id_changed``: the two contracts describe two products, not two versions of one.

    ``change`` is the redacted entry of the safe report, so the ids in the
    message are as safe to print as the report itself.
    """
    return CLIError(
        1,
        "product_id_changed",
        {
            "message": (
                f"the contract's id is {change.after!r} but the baseline's is {change.before!r}. "
                "A new id is another product, not a new version of the old one"
            ),
            "out": out,
        },
    )


def _safe_report(report: ChangelogReport) -> ChangelogReport:
    """``report`` with every value redacted and made JSON-safe, for stdout and ``--out``.

    A string goes through both redactors, as the CLI's error renderer does
    (``cli/__init__.py``): ``redact_secret_text`` (JWTs, provider keys,
    credentialed URLs, ``key=value``) and the console's pattern, which alone
    catches ``api key: x``. A value JSON cannot hold, such as a date, bytes or
    a set that YAML put in a column's quality rule, becomes text, so the
    envelope always serialises: ``json.dump`` raised on it after the text
    report had printed, and left ``--out`` cut short.
    """
    import dataclasses

    from fluid_build.observability.secret_redactor import redact_value

    from ..api.changelog_types import ChangelogReport as _Report

    safe = _Report()
    for change in (*report.breaking, *report.non_breaking, *report.info):
        safe.add(
            dataclasses.replace(
                change,
                **{
                    field: _jsonable(redact_value(getattr(change, field), short_values=False))
                    for field in ("path", "description", "before", "after")
                },
            )
        )
    return safe


def _jsonable(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_str(value)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Mapping):
        # A key is contract text too: a free-form ``labels`` key can hold a credential.
        return {
            _jsonable(redact_secret_text(str(key), short_values=False)): _jsonable(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(item) for item in value), key=repr)
    return _redact_str(str(value))


def _impact(
    baseline: Mapping[str, Any],
    new: Mapping[str, Any],
    safe: "ChangelogReport",
    new_path: str,
    plan_path: Optional[str],
) -> Dict[str, Any]:
    """The ``--impact`` document for ``safe`` (redacted), with every value redacted too."""
    from fluid_build.observability.secret_redactor import redact_value

    from ..api.impact import build_impact, find_consumers, read_plan

    plan, plan_reason, plan_source = None, None, None
    if plan_path:
        plan_source = Path(plan_path).name
        plan, plan_reason = read_plan(Path(plan_path))
    product = new.get("id")
    impact = build_impact(
        baseline,
        new,
        safe,
        consumers=find_consumers(
            [str(i) for i in (product, baseline.get("id")) if isinstance(i, str)],
            Path(new_path),
            new,
        ),
        plan=plan,
        plan_reason=plan_reason,
        plan_source=plan_source,
    )
    safe_impact: Dict[str, Any] = _jsonable(redact_value(impact))
    return safe_impact


def _print_version_diff(
    report: ChangelogReport, fmt: str, impact: Optional[Mapping[str, Any]] = None
) -> None:
    """Print a version-diff ``report`` (already made safe) to stdout as ``fmt``.

    JSON and Markdown are documents a program reads, so they are written
    verbatim: a regex pass over the finished document cut through its
    structure (a name ending in ``token=x`` lost the closing quote of its JSON
    string, or the closing fence of its Markdown code span, which let the rest
    of the line render as Markdown), and Rich would wrap a long line at the
    terminal width and read ``[...]`` in a name as markup. Each value was
    redacted before (:func:`_safe_report`). Text is printed literally, so a
    name cannot style it, swap in an emoji or (``[/]``) crash it, and
    soft-wrapped, as the drift report is, so each entry stays one greppable
    line.
    """
    from fluid_build.cli.console import cprint_literal

    from ..api.changelog import render_markdown, render_text
    from ..api.impact import render_impact_markdown, render_impact_text

    if fmt == "json":
        import json as _json

        document = report.to_dict()
        if impact is not None:
            document["impact"] = impact
        sys.stdout.write(_json.dumps(document, indent=2) + "\n")
    elif fmt == "markdown":
        sys.stdout.write(render_markdown(report) + "\n")
        if impact is not None:
            sys.stdout.write("\n" + render_impact_markdown(impact))
    else:
        cprint_literal(render_text(report), soft_wrap=True, highlight=False)
        if impact is not None:
            cprint_literal(render_impact_text(impact), soft_wrap=True, highlight=False)


def _invalid_contracts_error(
    exc: ContractValidationError, paths: Dict[str, str], logger: logging.Logger
) -> CLIError:
    """``diff_contract_invalid`` for the contracts ``compare_contracts`` refused.

    Each error is logged as ``fluid plan`` logs its schema errors, and the
    message names every invalid file with the command that reports on it.
    """
    for side, errors in exc.errors.items():
        for err in errors:
            error(logger, "diff_contract_schema_error", side=side, path=paths[side], detail=err)
    invalid = list(exc.errors)
    named = "; ".join(
        f"the {side} contract {paths[side]} has {len(exc.errors[side])} error(s)"
        for side in invalid
    )
    commands = " and ".join(f"``fluid validate {paths[side]}``" for side in invalid)
    return CLIError(
        2,
        "diff_contract_invalid",
        {
            "invalid": invalid,
            "errors": {side: exc.errors[side] for side in invalid},
            "message": (
                f"``fluid diff --baseline`` compares valid contracts only: {named}. "
                f"Run {commands} for the full report."
            ),
        },
    )
