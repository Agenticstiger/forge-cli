# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate iac`` subcommand.

Compiles a FLUID contract into an OpenTofu ``.tf.json`` module — the
autogenerator path. The module is emitted for review; this command never
provisions anything (apply it yourself, or run ``fluid apply``, which
provisions cloud contracts through the OpenTofu engine). Pass ``--validate``
to additionally run ``tofu validate`` on the emitted module.
"""

from __future__ import annotations

import argparse
import logging
import os
from typing import Any, Dict, List, Optional

from fluid_build._errors import FluidUserError
from fluid_build.attribution.keys import command_environment, environment_scoped
from fluid_build.cli.console import cprint, cprint_literal
from fluid_build.iac import (
    IAC_PLUGINS,
    assemble_tofu_document,
    get_iac_plugin,
    known_iac_platforms,
    provider_config,
    provider_match,
    render_tofu_json,
)
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import (
    plugin_moved,
    plugin_removed,
    required_providers_for,
    write_dependency_lock,
)
from fluid_build.iac.packaging import resolve_packaging
from fluid_build.iac.placement import check_module_placement, refuse_blocked_module_region
from fluid_build.iac.provider_match import canonical_cloud, first_bound_cloud
from fluid_build.iac.registry import iac_plugin_unavailable_reason
from fluid_build.iac.source import contract_source, source_contract_file
from fluid_build.iac.unfilled_names import refuse_unfilled_names
from fluid_build.util.excerpt import excerpt

from ._common import CLIError, load_contract_with_overlay, resolve_env_templates_in_contract
from ._logging import info

#: The AWS account the native planner is given when ``fluid generate iac`` runs
#: without ``AWS_ACCOUNT_ID`` (see :func:`native_actions`). Shaped to pass the
#: planner's own name checks (it becomes part of bucket names), and never an
#: account id, so a module that would carry it is refused rather than written.
UNSET_AWS_ACCOUNT = "fluid-aws-account-id-unset"


def register_subcommand(subparsers: argparse._SubParsersAction):
    """Register as a subcommand of ``fluid generate``."""
    p = subparsers.add_parser(
        "iac",
        help="Compile a contract to an OpenTofu .tf.json module",
        description=(
            "Compile a FLUID contract into an OpenTofu `.tf.json` module.\n\n"
            "The module is emitted for review — apply it with `tofu`.\n"
            "Supported clouds: " + ", ".join(sorted(IAC_PLUGINS)) + ", plus any installed "
            "IaC plugin (entry-point group fluid_build.iac_providers)."
        ),
        epilog="""Examples:
  fluid generate iac contract.fluid.yaml
  fluid generate iac contract.fluid.yaml --provider gcp --out infra/
  fluid generate iac contract.fluid.yaml --validate
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("contract", nargs="?", help="contract.fluid.yaml")
    p.add_argument(
        "--provider",
        # No argparse ``choices``: a retired name gets its hint (checked against the
        # provider registry after the parse, cli/__init__.py) and `run` names the
        # IaC clouds when the provider has no IaC plugin.
        default="auto",
        help=f"Target cloud, one of {', '.join(sorted(IAC_PLUGINS))} (default: auto-detect)",
    )
    p.add_argument("--out", "-o", default="runtime/iac", help="Output directory")
    p.add_argument("--env", help="Environment overlay")
    p.add_argument(
        "--shadow",
        action="store_true",
        help="After emitting, shadow-compare resource parity against the native planner",
    )
    p.add_argument(
        "--validate",
        action="store_true",
        help="After emitting, run `tofu validate` on the module (needs `tofu` on PATH)",
    )
    p.add_argument(
        "--allow-empty",
        action="store_true",
        help=(
            "Emit a module with zero resources instead of failing "
            "(default: a resource-free module is an error)"
        ),
    )
    p.set_defaults(generate_sub="iac", func=_run_from_generate)


def _run_from_generate(args, logger: logging.Logger) -> int:
    """Entry point when called via ``fluid generate iac``."""
    return run(args, logger)


def _without_managed_flink(contract: Dict[str, Any]) -> Dict[str, Any]:
    """The module is the apply's: of the contract without managed Flink builds and their tables.

    A managed job creates and commits its own Iceberg table, so a contract that holds
    other work is emitted without both, as ``fluid apply`` hands it to OpenTofu.
    """
    from fluid_build.streaming.compiler import has_unmanaged_work, without_managed

    try:
        return without_managed(contract) if has_unmanaged_work(contract) else contract
    except (ValueError, KeyError, TypeError):
        return contract  # a malformed managed build is validate's to report


@environment_scoped(command_environment)
def run(args, logger: logging.Logger) -> int:
    contract_path = getattr(args, "contract", None)
    if not contract_path:
        cprint("Error: contract path is required.")
        return 1

    try:
        contract = load_contract_with_overlay(contract_path, getattr(args, "env", None), logger)
        # The contract as written, as plan and apply check it. A module made from one the
        # schema refuses would drop a misspelled field without a word.
        from fluid_build.cli.plan import (
            _gate_contract_for_plan_or_apply,
            refuse_profile_bindings,
        )

        judged = _without_a_google_trigger(contract, getattr(args, "provider", "auto"))
        _gate_contract_for_plan_or_apply(judged, logger, command="generate iac")
        if judged is not contract:
            logger.warning(_GOOGLE_TRIGGER_IS_READ)
        contract = resolve_env_templates_in_contract(contract)
        contract = _without_managed_flink(contract)
        # A data profile bound where an emitter would make it a table is refused, as plan
        # and apply refuse it: by the gate above, and here as it reads once filled in.
        refuse_profile_bindings(contract)
        refuse_unfilled_names(contract)
        # Packaging-modes PR1 (RFC-packaging-modes.md): resolve the packaging
        # block at the entry point. Read-only for now — the resolution is
        # computed (so an invalid `packaging` block fails fast with a typed
        # PackagingError) but nothing consumes it yet; the provider emitters
        # cut over in PR2. tests/iac/test_iac_packaging_default_pin.py pins
        # that this call leaves every legacy contract's module byte-identical.
        packaging = resolve_packaging(contract)
        logger.debug("packaging resolved: legacy=%s pool=%s", packaging.is_legacy, packaging.pool)
        provider = _resolve_provider(contract, getattr(args, "provider", "auto"))
        plugin = _require_plugin(provider)
        with contract_source(source_contract_file(contract_path)):
            # A module written for review is applied with a plain `tofu apply`, which would
            # skip what the plugin binds outside OpenTofu (Unity Catalog masks and row filters).
            refuse = getattr(plugin, "standalone_module_refusal", None)
            refusal = refuse(contract) if callable(refuse) else None
            if refusal is not None:
                raise refusal
            # First, so a refusal carries its fix: the provider's own check words it shorter.
            findings = check_module_placement(contract, plugin.name)
            actions = native_actions(contract, logger, offline=True, target=plugin.name)
            for finding in findings:
                logger.warning(finding)
            resources = plugin.emit(contract, actions)
            for finding in refuse_blocked_module_region(contract, plugin.name, resources):
                logger.warning(finding)
            data = plugin.emit_data(contract, actions)
            removed = plugin_removed(plugin, contract, actions)
            forgotten = getattr(plugin, "standalone_forgotten", None)
            removed += forgotten(contract) if callable(forgotten) else []
            moved = plugin_moved(plugin, contract, actions)
            notices = _module_notices(plugin, contract)
            providers = dict(required_providers_for(plugin, contract))  # the plugin keeps its own
            # What ``fluid apply`` asks the cloud before it runs the module, a module that is
            # applied without it has to ask itself.
            checks = getattr(plugin, "standalone_module_checks", None)
            if callable(checks):
                checks(contract, resources, data, providers)
        count = sum(len(items) for items in resources.values())
        provider_cfg = provider_config(plugin, contract)
        document = assemble_tofu_document(
            required_providers=providers,
            resources=resources,
            data=data,
            removed=removed,
            moved=moved,
            # `.tf.json` keys the provider block by the provider's local name.
            provider={plugin.name: provider_cfg} if provider_cfg else None,
        )
        rendered = render_tofu_json(document)
        _refuse_an_unset_aws_account(rendered)
        from fluid_build.util.own_files import write_text

        out_dir = getattr(args, "out", None) or "runtime/iac"
        out_path = os.path.join(out_dir, "main.tf.json")
        write_text(out_path, rendered)
        # Next to the module, as OpenTofu expects a committed lock: `--validate`
        # and the reviewer's own `tofu init` then install the locked provider.
        write_dependency_lock(plugin, out_dir)
    except CLIError:
        raise
    except UnsupportedBindingError as exc:
        # A binding the provider cannot emit. Typed + actionable rather than
        # collapsed into the generic generate_iac_failed slug, because the
        # remediation is contract-level, not tooling-level.
        from fluid_build import _written_places

        said = _written_places.text(str(exc), contract)
        raise CLIError(
            1,
            "unsupported_binding",
            {"kind": exc.kind, "error": said, "remediation": list(exc.remediation)},
        )
    except FluidUserError as exc:
        # A typed refusal (a sovereignty or residency veto, say) carries its why, fix and doc;
        # the CLI renders all of them. Collapsed into generate_iac_failed it kept only ``what``.
        from fluid_build import _written_places

        exc.what = _written_places.text(exc.what, contract)
        raise
    except Exception as e:
        from fluid_build import _written_places

        said = _written_places.text(str(e), contract)
        raise CLIError(1, "generate_iac_failed", {"error": said})

    info(logger, "generate_iac_ok", provider=provider, resources=count, out=out_path)
    if count == 0 and not getattr(args, "allow_empty", False):
        # A resource-free module provisions nothing, but `tofu validate`
        # calls it valid (verified: "Success! The configuration is valid."),
        # so nothing downstream will catch it — the operator generates,
        # validates, sees green and has provisioned nothing. Fail here, the
        # only layer that can tell "no infrastructure" from "no contract".
        #
        # The provider/binding cross-check in `_resolve_provider` explains
        # every empty module the example corpus produces today; this gate is
        # the backstop for the emit-when-derivable emitters (PR #475), which
        # can legitimately skip a resource on a *matching* provider when a
        # required input is absent.
        raise CLIError(
            1,
            "generate_iac_empty_module",
            {
                "error": (
                    f"emitted no {provider} resources — the module at {out_path} "
                    "would provision nothing.\n"
                    "  Check that the contract's `exposes[].binding` carries the "
                    f"{provider} location fields the emitter needs, then re-run.\n"
                    "  Pass --allow-empty to emit the empty module anyway."
                )
            },
        )
    cprint(f"\nWrote OpenTofu module: {out_path}  (provider: {provider}, {count} resources)")
    if count == 0:
        cprint("Warning: --allow-empty — this module provisions nothing.")

    if getattr(args, "validate", False):
        _validate_with_tofu(out_dir, plugin)

    cprint("\nReview and apply with OpenTofu:")
    cprint(f"  tofu -chdir={out_dir} init")
    cprint(f"  tofu -chdir={out_dir} plan")
    _say_notices(notices, logger)

    if getattr(args, "shadow", False):
        _print_shadow_report(contract, plugin, logger)
    return 0


def _module_notices(plugin: Any, contract: Any) -> List[str]:
    """What the module leaves out that `fluid apply` does make (a Databricks Genie space,
    through its REST API), from the plugin's optional ``standalone_module_notices``: said with
    the module, as AWS CDK's synth prints a construct's ``Annotations.addInfo``, so a reviewer's
    plain `tofu apply` holds no surprise."""
    notes = getattr(plugin, "standalone_module_notices", None)
    return [str(note) for note in notes(contract)] if callable(notes) else []


def _say_notices(notices: List[str], logger: logging.Logger) -> None:
    for notice in notices:
        info(logger, "generate_iac_notice", notice=notice)
        # Literally: a plugin's note may quote contract text, which Rich would read as markup.
        # Unwrapped: a note can hold a command to copy.
        cprint_literal(f"\nNote: {notice}", soft_wrap=True)


def _refuse_an_unset_aws_account(rendered: str) -> None:
    """Refuse a module that would carry :data:`UNSET_AWS_ACCOUNT`.

    The emitter's own account references are ``data.aws_caller_identity``
    lookups that ``tofu`` resolves at plan time; only the native planner's
    actions (Lambda, EventBridge and Step Functions ARNs, for instance) spell
    the account out. When they reach the module and no account was given,
    the module is refused, naming ``AWS_ACCOUNT_ID``, rather than written with
    a placeholder where the account belongs.
    """
    if UNSET_AWS_ACCOUNT not in rendered:
        return
    raise CLIError(
        1,
        "generate_iac_aws_account_required",
        {
            "error": (
                "the module names the AWS account (in the ARNs of the resources the "
                "contract's orchestration plans), and AWS_ACCOUNT_ID is not set.\n"
                "  `fluid generate iac` never asks AWS for the account. Set "
                "AWS_ACCOUNT_ID to the account the module will be applied in, then re-run."
            )
        },
    )


def _validate_with_tofu(out_dir: str, plugin: Any = None) -> None:
    """Run ``tofu init -backend=false`` + ``tofu validate`` on the emitted module.

    ``tofu validate`` needs the provider schemas, so ``init`` (provider
    download, no backend) runs first — registry network access is required
    on the first run; later runs reuse the OpenTofu data directory forge keeps for
    this folder outside it (``iac/data_dir.py``).
    Raises ``CLIError`` when ``tofu`` is absent or either step fails, so
    ``--validate`` is a usable CI gate. ``tofu`` gets the allowlisted
    environment for ``plugin`` (``iac/credentials.py``), as an apply does.
    """
    from fluid_build.iac import runner
    from fluid_build.iac.credentials import build_tofu_env

    if runner.tofu_path() is None:
        raise CLIError(
            1,
            "generate_iac_no_tofu",
            {
                "error": (
                    "--validate needs the `tofu` (OpenTofu) binary on PATH — install "
                    "it from https://opentofu.org/docs/intro/install/"
                )
            },
        )
    cprint("\nValidating with OpenTofu (running tofu init + validate)...")
    env = build_tofu_env(plugin)
    init = runner.tofu_init(out_dir, backend=False, env=env)
    if not init.ok:
        raise CLIError(
            1,
            "generate_iac_validate_failed",
            {"error": f"`tofu init` failed:\n{init.stderr or init.stdout}"},
        )
    result = runner.tofu_validate(out_dir, env=env)
    if not result.ok:
        raise CLIError(
            1,
            "generate_iac_validate_failed",
            {"error": f"`tofu validate` failed:\n{result.stderr or result.stdout}"},
        )
    cprint("OpenTofu validation passed.")


# Cloud detection + the ``--provider``/binding cross-check live in
# ``iac.provider_match`` so ``fluid apply`` shares one table with this
# command (PR #475's desync lesson). These thin wrappers keep the historical
# private names importable and patchable from this module.
def _canonical_cloud(token: object) -> str:
    """Map a raw contract platform/provider token to a canonical cloud name."""
    return provider_match.canonical_cloud(token)


def _detect_clouds(contract) -> list[str]:
    """Collect every canonical cloud declared anywhere in the contract."""
    return provider_match.detect_clouds(contract)


def _candidate_regions(contract) -> list[str]:
    """Region strings declared on the top-level / expose bindings."""
    return provider_match.candidate_regions(contract)


#: Said when the module is made from a top-level ``execution``.
_GOOGLE_TRIGGER_IS_READ = (
    "The contract has `execution` at its top level, which no version of the schema knows. "
    "`fluid plan` and `fluid apply` refuse the contract; `fluid generate iac` is the only command "
    "that reads it, for Google Cloud, and a later version may stop reading it."
)


def _without_a_google_trigger(contract, requested: str):
    """What the schema is asked about: ``contract``, without a top-level ``execution`` when the
    module is for Google Cloud. Nothing else makes a Cloud Run service and its schedule."""
    if not isinstance(contract, dict) or "execution" not in contract:
        return contract
    rest = {key: value for key, value in contract.items() if key != "execution"}
    try:
        provider = _resolve_provider(rest, requested)
    except CLIError:
        return contract  # refused below in any case
    return rest if canonical_cloud(provider) == "gcp" else contract


def _resolve_provider(contract, requested: str) -> str:
    """Return the IaC plugin name for the contract, or raise ``CLIError``.

    With an explicit ``--provider`` the request is honoured verbatim. With
    ``auto`` (the default) the cloud is detected from the contract's binding
    declarations — ``binding.provider``/``binding.platform`` (top-level or per
    expose), ``builds[].provider``, or an unambiguous region — so the common
    ``binding.provider: aws`` shape resolves instead of erroring.
    """
    if requested and requested != "auto":
        # `--provider` disambiguates; it does not retarget. A request that
        # contradicts every cloud the contract declares would emit an empty
        # module — or, when a binding is shape-compatible across clouds, the
        # wrong cloud's resources (a `google_storage_bucket` named after an
        # S3 bucket, with an AWS region as its `location`). Reject it before
        # anything is written. Contracts that declare no cloud at all fall
        # through untouched: that is the documented
        # `generate_iac_no_provider` escape hatch, where `--provider` is the
        # only way to name a target.
        try:
            provider_match.check_provider_matches_contract(contract, requested)
        except provider_match.ProviderBindingMismatch as exc:
            raise CLIError(
                1,
                "generate_iac_provider_mismatch",
                {"error": str(exc)},
            )
        return requested

    found = _detect_clouds(contract)
    supported = "/".join(known_iac_platforms())

    if not found:
        raise CLIError(
            1,
            "generate_iac_no_provider",
            {
                "error": (
                    "could not detect a target cloud from the contract — declare "
                    "`binding.provider` (or `binding.platform`) as one of "
                    f"{supported}, or pass --provider ({supported})"
                )
            },
        )

    if len(found) > 1:
        raise CLIError(
            1,
            "generate_iac_ambiguous_provider",
            {"error": f"contract spans multiple clouds {found} — pass --provider explicitly"},
        )

    cloud = found[0]
    if get_iac_plugin(cloud) is None:
        # ``local``/DuckDB is a real, detected target but runs in-process — it
        # has no OpenTofu module to emit. Say so explicitly instead of the
        # misleading "no supported cloud".
        raise CLIError(
            1,
            "generate_iac_local_target",
            {
                "error": (
                    f"contract targets `{cloud}`, which runs in-process and has no "
                    f"infrastructure to provision — `generate iac` supports {supported}. "
                    "Run it with `fluid apply` (local engine) instead."
                )
            },
        )
    return cloud


def _require_plugin(provider: str):
    """The IaC plugin for ``provider``, or a ``CLIError`` saying why there is none."""
    plugin = get_iac_plugin(provider)
    if plugin is not None:
        return plugin
    why = iac_plugin_unavailable_reason(provider) or "no IaC plugin serves it"
    raise CLIError(
        1,
        "generate_iac_failed",
        {"error": f"no OpenTofu plugin for provider {provider!r}: {why}"},
    )


def native_actions(
    contract, logger: logging.Logger, *, offline: bool = False, target: Optional[str] = None
) -> list:
    """Best-effort native ``provider.plan()`` actions for the contract.

    The OpenTofu emitter consumes these to translate the schedule /
    orchestration ops the planner interprets (see ``iac.base``); shadow-
    compare diffs them against the emitter's output. Returns ``[]`` when
    the native provider is not available (not installed, not allowed, no
    credentials); the emitter then falls back to the ``exposes[]``
    data-plane only. A contract that cannot be planned for AWS, GCP or Snowflake
    raises ``PlannerFailedError``: what the plan holds (a Snowflake task, a refusal)
    would otherwise be left out without a word.

    Container-creation ops for containers the contract declares ``shared``
    are dropped here (RFC-packaging-modes.md file 8, "a plan that lists
    creations that won't happen is worse than a changed count").
    ``apply_packaging_to_plan`` did this for ``plan.json`` only, so the
    apply path kept announcing three actions for a contract that owns
    exactly one leaf table — while ``tofu`` correctly planned ``+1``.
    This is the apply-side chokepoint, matching ``cli/plan.py``'s.

    ``offline`` is set by ``fluid generate iac``, which must reach no cloud
    API. The AWS provider resolves a missing account with
    ``sts:GetCallerIdentity`` over whatever credentials the machine has, so
    without ``AWS_ACCOUNT_ID`` it is given :data:`UNSET_AWS_ACCOUNT` instead:
    the planner (and its sovereignty check) still runs, and :func:`run`
    refuses a module that would carry the placeholder. ``fluid apply`` leaves
    it unset and resolves the account as before.

    ``target`` is the cloud the module is for (the IaC plugin's name). The first expose's
    provider plans on every contract, as before; its failure stops only a run for its own cloud,
    or one that names none. When that expose is on another platform, the cloud asked for plans
    as well, and the module gets its actions, such as a Snowflake task.
    """
    asked = _asked_beside_the_first(contract, target)
    if asked is None:
        return _planned_actions(contract, logger, offline, target)
    # Offline: these actions reach no module, so its account is not looked up for them.
    _planned_actions(contract, logger, True, target)
    return _planned_actions(contract, logger, offline, target, asked)


def _asked_beside_the_first(
    contract, target: Optional[str]
) -> Optional[tuple[str, Dict[str, Any]]]:
    """``(target, location)`` of the first expose on ``target`` when the contract's first expose
    is on another platform, else ``None``."""
    if target not in _PLANNED_CLOUDS or first_bound_cloud(contract) == target:
        return None
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, dict) else None
        if provider_match.is_cloud(binding, target):
            return target, binding.get("location") or {}
    return None


def _planned_actions(
    contract,
    logger: logging.Logger,
    offline: bool,
    target: Optional[str],
    asked: Optional[tuple[str, Dict[str, Any]]] = None,
) -> list:
    """:func:`native_actions` with ``asked``, a ``(provider, location)``, or the first expose's."""
    provider = None  # until the contract's provider is read
    planning = False
    try:
        from ._common import build_provider, resolve_provider_from_contract

        name, loc = asked or resolve_provider_from_contract(contract)
        # The provider name as ``build_provider`` resolves it.
        provider = (name or os.getenv("FLUID_PROVIDER") or "").strip().lower().replace("-", "_")
        if canonical_cloud(provider) in ("aws", "gcp"):
            # ``platform: glue`` (or ``athena``, ``s3``) is AWS to the emitter, and ``bigquery``
            # (or ``gcs``) GCP, so each is that cloud to the planner and its refusals too; no
            # provider is registered by that name.
            name = provider = canonical_cloud(provider)
        account = loc.get("project")
        if offline and provider == "aws" and not account and not os.getenv("AWS_ACCOUNT_ID"):
            account = UNSET_AWS_ACCOUNT
        native = build_provider(name, account, loc.get("region"), logger)
        planning = True
        if hasattr(native, "plan"):
            return _drop_referenced_container_actions(contract, list(native.plan(contract)), logger)
    except Exception as exc:  # noqa: BLE001 — native planner is best-effort
        # "Best-effort" covers a planner that could not RUN. It must not cover
        # a planner that ran and REFUSED: the provider's sovereignty check is
        # the only place AWS enforces jurisdiction/residency, and swallowing
        # its verdict at DEBUG meant `fluid generate iac` on a contract bound
        # outside its declared jurisdiction logged the violation and then
        # emitted the module anyway, exit 0. Absence of a check and a failed
        # check are different things; only the first is best-effort.
        # The same holds for a plan its own provider's validator rejected
        # (``PlanValidationError``): a dotted contract id made the AWS planner
        # refuse, and swallowing that left a module with no schedule, exit 0.
        # And for a schedule or trigger the provider refused (forge deploys nothing on AWS
        # that runs a product's builds): a typed verdict, not a missing planner.
        if (
            _is_sovereignty_refusal(exc)
            or _is_plan_validation_refusal(exc)
            or _is_schedule_refusal(exc)
        ):
            raise
        cloud = _cloud_whose_plan_failed(contract, provider, planning, exc)
        if cloud is not None and _needs_the_plan(contract, cloud, target):
            raise _planner_failed(contract, cloud, exc) from exc
        if target in (None, provider) and _trigger_waits_for_a_project(contract, exc):
            logger.warning(
                "The module leaves out what the contract's execution.trigger adds, such as a "
                "Cloud Scheduler job: %s",
                exc,
            )
        logger.debug("shadow: native planner unavailable: %s", exc)
    return []


def _trigger_waits_for_a_project(contract, exc: Exception) -> bool:
    """Is a trigger left out because nothing names the GCP project it would run in?"""
    from fluid_build.providers.gcp.util.config import GcpProjectNotSetError

    execution = contract.get("execution") if isinstance(contract, dict) else None
    trigger = execution.get("trigger") if isinstance(execution, dict) else None
    return bool(trigger) and _in_cause_chain(exc, (GcpProjectNotSetError,))


#: ``build_provider``'s errors for a provider that is not there to plan.
_NO_PROVIDER_EVENTS = frozenset(
    {
        "provider_not_specified",
        "provider_retired",
        "provider_blocked_by_policy",
        "provider_load_failed",
        "provider_unknown",
    }
)


#: The clouds whose planner a module needs, as the messages name them.
_PLANNED_CLOUDS = {"aws": "AWS", "gcp": "GCP", "snowflake": "Snowflake"}


#: What is missing without a plan, by cloud, for the message.
_PLAN_HOLDS = {
    "aws": "refuses was not checked",
    "gcp": "refuses was not checked",
    "snowflake": "adds to the module, such as a scheduled task, would be left out",
}


def _cloud_whose_plan_failed(
    contract, provider: Optional[str], planning: bool, exc: Exception
) -> Optional[str]:
    """The cloud whose planner failed on the contract, so that nothing was planned, or ``None``.

    ``provider`` is the one that was planning, or ``None`` when the contract is too
    malformed to say; it is then the cloud of the first expose that names one, which is the
    one that would have planned. ``planning`` is True once the provider was built. Not a
    failure: a provider that is not installed or not allowed, an account that did not
    resolve, an unknown Iceberg catalog, which the emitter refuses itself with the field
    and the remedy, and a GCP or Snowflake provider that could not be built (GCP without a
    project): the module is then made from the exposes alone, as documented.
    """
    from fluid_build.providers._iceberg_catalog import UnknownIcebergCatalogError
    from fluid_build.providers._plan_validation import PlannerUnavailableError

    cloud = first_bound_cloud(contract) if provider is None else provider
    if cloud not in _PLANNED_CLOUDS:
        return None
    if not planning and (
        cloud != "aws"
        or isinstance(exc, ImportError)
        or (isinstance(exc, CLIError) and exc.event in _NO_PROVIDER_EVENTS)
    ):
        return None
    if _in_cause_chain(exc, (PlannerUnavailableError, UnknownIcebergCatalogError)):
        return None
    return cloud


def _needs_the_plan(contract, cloud: str, target: Optional[str]) -> bool:
    """Whether a run for ``target`` (any cloud when ``None``) stops because ``cloud``'s planner
    failed: not for another cloud's module, nor where the emitter refuses the contract itself."""
    if target is None:
        return True
    return target == cloud and not _emitter_refuses(contract, cloud)


def _emitter_refuses(contract, cloud: str) -> bool:
    """Whether the GCP or Snowflake emitter refuses ``contract`` itself, without a plan. Its
    refusal names the field and the remedy, so the caller, which emits next, is left to raise it.
    The AWS planner's failure is reported first, as before."""
    from fluid_build.iac import get_iac_plugin

    plugin = get_iac_plugin(cloud) if cloud != "aws" else None
    if plugin is None:
        return False
    try:
        plugin.emit(contract, [])
    except UnsupportedBindingError:
        return True
    except Exception:  # noqa: BLE001 - no refusal: the planner's failure is reported
        return False
    return False


def _planner_failed(contract, cloud: str, exc: Exception) -> Exception:
    """The error that stops the command: the product, and what to change.

    The error's own text is not repeated, since it can quote a contract value; its class is.
    When the planner had started, its text is in the ``plan_failed`` log line, behind the
    log's redactor.
    """
    from fluid_build.providers._plan_validation import PlannerFailedError

    name = _PLANNED_CLOUDS[cloud]
    cause = exc.__cause__ or exc  # the provider's plan() wraps what its planner raised
    product = contract.get("id")
    shown = f"product {excerpt(str(product))}" if product else "a product without an `id`"
    if not product and cloud != "snowflake":  # the Snowflake planner names nothing from it
        return PlannerFailedError(
            f"the contract has no `id`, which the {name} planner names resources from, so "
            "nothing was planned or checked. Add an `id` to the contract."
        )
    return PlannerFailedError(
        f"{shown} could not be planned for {name} "
        f"({type(cause).__name__}), so what the {name} planner {_PLAN_HOLDS[cloud]}. "
        + (
            "Usually a field holds a list where the schema takes one value or a mapping: run "
            if cloud == "aws"
            else "Run "
        )
        + "`fluid validate <contract>` and correct the fields it names. If it names none, report "
        "this as a forge-cli bug."
    )


def _is_schedule_refusal(exc: BaseException) -> bool:
    """True when ``exc`` (or its cause) is the refusal of a schedule that would run no build."""
    from fluid_build._errors import AwsScheduleRunsNoBuildError

    return _in_cause_chain(exc, (AwsScheduleRunsNoBuildError,))


def _is_plan_validation_refusal(exc: BaseException) -> bool:
    """True when ``exc`` (or anything it was raised *from*) is a plan-validation refusal.

    Matched on type through the ``__cause__``/``__context__`` chain, never on
    message text, as :func:`_is_sovereignty_refusal` is.
    """
    from fluid_build.providers._plan_validation import PlanValidationError

    return _in_cause_chain(exc, (PlanValidationError,))


def _in_cause_chain(exc: BaseException, types: tuple) -> bool:
    seen: set = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, types):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def _is_sovereignty_refusal(exc: BaseException) -> bool:
    """True when ``exc`` (or anything it was raised *from*) is a sovereignty veto.

    Providers wrap the typed error on the way out — ``AwsProvider._validate_
    sovereignty`` does ``raise ProviderError(str(e)) from e`` — so the verdict
    has to be recognised through the ``__cause__`` chain rather than by the
    outermost type. Matched on type, never on message text.

    Both veto types are matched. ``ResidencyViolationError`` is a *sibling* of
    ``SovereigntyViolationError`` (each derives straight from
    ``FluidUserError``), not a subclass — so catching only the latter silently
    misses every residency refusal, which is half the control.
    """
    from fluid_build._errors import ResidencyViolationError
    from fluid_build.cli._errors import SovereigntyViolationError

    return _in_cause_chain(exc, (SovereigntyViolationError, ResidencyViolationError))


def _drop_referenced_container_actions(contract, actions: list, logger: logging.Logger) -> list:
    """Remove creation ops for REFERENCED containers; announce what left.

    A no-op (identity, no event) for a contract with no ``packaging`` block
    and for one that owns every container, so legacy behaviour is unchanged.
    """
    try:
        from fluid_build.iac.plan_packaging import filter_referenced_container_actions

        kept, dropped = filter_referenced_container_actions(contract, actions)
    except Exception as exc:  # noqa: BLE001 — never let the filter break apply
        logger.debug("packaging: action filter unavailable: %s", exc)
        return actions
    if not dropped:
        return actions
    # The provider's own ``plan_completed`` event reports what its planner
    # produced, which is not what apply will do once REFERENCED containers are
    # excluded. ``actions_count`` here is the effective figure a CI parser
    # should key on.
    info(
        logger,
        "packaging_actions_filtered",
        planner_actions_count=len(actions),
        actions_count=len(kept),
        dropped=dropped,
    )
    cprint(
        f"\n  packaging:   {len(dropped)} container-creation action(s) dropped — "
        f"{', '.join(sorted({str(d.get('container')) for d in dropped}))} "
        "referenced from a shared pool, not created here"
    )
    return list(kept)


def _print_shadow_report(contract, plugin, logger: logging.Logger) -> None:
    """Run shadow-compare and print the native↔OpenTofu parity report."""
    from fluid_build.iac import shadow_compare

    actions = native_actions(contract, logger, offline=True, target=plugin.name)
    if not actions:
        cprint(
            "\nShadow-compare: native planner produced no actions "
            "(no credentials, or provider unavailable) — emitted OpenTofu only."
        )
        return
    report = shadow_compare(contract, plugin=plugin, native_actions=actions)
    cprint(f"\nShadow-compare — {report.summary()}")
    for res in report.native_only:
        cprint(f"  native-only (OpenTofu gap): {res.kind} {res.identity}")
    for res in report.opentofu_only:
        cprint(f"  opentofu-only: {res.kind} {res.identity}")
