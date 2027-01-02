# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID Publish Command - Register Data Products to Catalogs

This command publishes FLUID contracts as assets to enterprise data catalogs,
making them discoverable for other teams and data consumers.

Workflow:
1. Load and validate FLUID contract
2. Map contract to catalog asset format
3. Publish to configured catalog(s)
4. Verify publication success
5. Display catalog URL

Features:
- Upsert logic (create or update existing)
- Retry with exponential backoff
- Circuit breaker for fault tolerance
- Health checking before publish
- Metrics collection
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from fluid_build._env_names import ENV_NAME_RULE, is_env_name
from fluid_build.cli.console import (
    cprint,
    cprint_json,
    cprint_literal,
    literal_error_text,
)
from fluid_build.observability.tracing import traced_stage as _traced_stage

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

from ..config_manager import FluidConfig
from ..providers.common import metrics_collector
from ._common import (
    CLIError,
    hydrate_dotenv,
    load_contract_with_overlay,
    resolve_contract_env_templates,
)

if TYPE_CHECKING:  # resolve annotation names for ruff/type-checkers only
    from ..providers.catalogs import PublishResult

# NOTE: ``providers.catalogs`` pulls ``httpx`` (the FLUID Command Center catalog
# provider). ``register`` only needs argparse, so ``PublishResult`` /
# ``get_catalog_provider`` are resolved lazily via ``__getattr__`` below and stay
# off the ``fluid --help`` / ``build_parser()`` cold path. The handler body binds
# them as function-locals (which trips ``__getattr__``) at call time. Annotations
# referencing ``PublishResult`` are safe at module scope because
# ``from __future__ import annotations`` keeps them as lazy strings.

_DEFERRED_CATALOG_IMPORTS = {"PublishResult", "get_catalog_provider"}


def __getattr__(name: str):
    """Lazily resolve the catalog-provider exports (PEP 562).

    Keeps ``httpx`` off the ``fluid --help`` path while exposing the symbols as
    module attributes so handler-local imports (and any
    ``patch("…cli.publish.<symbol>")`` seam) keep working.
    """
    if name in _DEFERRED_CATALOG_IMPORTS:
        import fluid_build.providers.catalogs as _catalogs

        return getattr(_catalogs, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


COMMAND = "publish"
logger = logging.getLogger(__name__)

# An ``--env`` names an overlay file (``overlays/<env>.yaml`` next to the
# contract) and is recorded in the catalog, so it must be a plain name: no path
# separator can walk the overlay lookup out of the contract's directory. The
# grammar lives in ``fluid_build._env_names``, where the pipeline generator
# reads it too: a generated pipeline's FLUID_ENV default is held to it.


def _env_name(value: str) -> str:
    """argparse ``type`` for ``--env``: a plain environment name."""
    if not is_env_name(value):
        raise argparse.ArgumentTypeError(f"invalid environment name {value!r}: {ENV_NAME_RULE}")
    return value


def register(subparsers: argparse._SubParsersAction):
    """Register the publish command"""
    p = subparsers.add_parser(
        COMMAND,
        help="Publish data products to enterprise catalogs",
        epilog="""
📤 FLUID Publish - Register Data Products to Catalogs

The publish command registers your FLUID data products in enterprise catalogs,
making them discoverable for other teams, AI agents, and data consumers.

Examples:
  # Publish to the FLUID Command Center (name a target: there is no default)
  fluid publish contract.fluid.yaml --target fluid-command-center

  # Publish with the aws overlay (overlays/aws.yaml), as apply --env aws does
  fluid publish contract.fluid.yaml --target command-center --env aws

  # Publish multiple contracts
  fluid publish customer-*.fluid.yaml --target fluid-command-center

  # Dry run (any target): every request, body and lineage edge, no network call
  fluid publish contract.fluid.yaml --target fluid-command-center --dry-run --format json

  # Verify publication without publishing again
  fluid publish contract.fluid.yaml --target fluid-command-center --verify-only

  # Publish with custom endpoint
  FLUID_CC_ENDPOINT=https://catalog.company.com \\
    fluid publish contract.fluid.yaml --target fluid-command-center

Workflow:
  1. validate → Ensure contract is valid
  2. apply    → Deploy infrastructure (optional, can be separate)
  3. publish  → Register in catalog
  4. market   → Verify discoverability

Configuration:
  Set catalog config in ~/.fluid/config.yaml:
  
  catalogs:
    fluid-command-center:
      endpoint: https://catalog.company.com
      auth:
        type: api_key
      enabled: true

  Or use environment variables:
    FLUID_CC_ENDPOINT=https://catalog.company.com
    FLUID_CC_ORG_ID=<org id>   (unset: the key's only org; several or blank: error)
    and set FLUID_API_KEY to your Command Center API key

Authentication:
  Use an API key by setting the FLUID_API_KEY environment variable
  Use a token by setting the FLUID_BEARER_TOKEN environment variable
  Use a user name and password from the config file

The publish command enables the full data product lifecycle: develop → deploy → register → discover.
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Contract file(s)
    p.add_argument(
        "contract_files",
        nargs="+",
        help="FLUID contract file(s) to publish (supports glob patterns)",
    )

    # Catalog / target selection
    catalog_group = p.add_argument_group("Catalog / Target Selection")
    catalog_group.add_argument(
        "--target",
        "-t",
        action="append",
        default=None,
        metavar="NAME[:ENDPOINT]",
        help=(
            "Target catalog to publish to. Format: ``<name>`` or "
            "``<name>:<endpoint>`` (endpoint override for this target only). "
            "Repeatable — ``--target command-center --target datahub`` "
            "publishes to both. Required: with neither --target nor "
            "--catalog nothing is published and nothing is sent anywhere. "
            "The Command Center targets (fluid-command-center, fluid_cc, "
            "command-center) are refused when FLUID_COMMAND_CENTER_ENABLED "
            "is off. Per the 11-stage pipeline design (perfect-pipeline.html), "
            "this is the canonical flag going forward; ``--catalog`` is a "
            "deprecated alias kept for one release."
        ),
    )
    catalog_group.add_argument(
        "--catalog",
        "-c",
        default=None,
        help=(
            "DEPRECATED: use --target instead (single-catalog form only). "
            "Kept for one release for back-compat. A warning is logged when "
            "used."
        ),
    )
    catalog_group.add_argument(
        "--list-catalogs", action="store_true", help="List configured catalogs and exit"
    )

    # Operation modes
    mode_group = p.add_argument_group("Operation Modes")
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be sent (each request, lineage edges); no network call",
    )
    mode_group.add_argument(
        "--verify-only",
        action="store_true",
        help="Only verify if contract is already published (no create/update)",
    )
    mode_group.add_argument(
        "--force",
        action="store_true",
        help="Record a contract version even if unchanged (Command Center)",
    )
    mode_group.add_argument(
        "--env",
        type=_env_name,
        default=None,
        help="Environment overlay to publish, as fluid apply --env loads it",
    )

    # Output options
    output_group = p.add_argument_group("Output Options")
    output_group.add_argument(
        "--format",
        "-f",
        choices=["text", "json", "yaml"],
        default="text",
        help="Output format (default: text)",
    )
    output_group.add_argument(
        "--verbose", "-v", action="store_true", help="Verbose output with detailed metrics"
    )
    output_group.add_argument(
        "--quiet", "-q", action="store_true", help="Minimal output (only errors and final result)"
    )

    # Advanced options
    advanced_group = p.add_argument_group("Advanced Options")
    advanced_group.add_argument(
        "--skip-health-check",
        action="store_true",
        help="Skip catalog health check before publishing",
    )
    advanced_group.add_argument(
        "--show-metrics", action="store_true", help="Show detailed metrics after publish"
    )
    advanced_group.add_argument(
        "--auto-approve-access",
        action="store_true",
        default=False,
        help=(
            "(DMM only) Auto-approve Access agreements so DMM renders lineage "
            "immediately; without this, edges stay 'pending'. Same as "
            "DMM_AUTO_APPROVE_ACCESS=true. Sandboxes only."
        ),
    )

    p.set_defaults(cmd=COMMAND, func=run)


async def _unsettled_command_center(
    provider: object, catalog_name: str, asset_id: str
) -> Optional[PublishResult]:
    """The failed verify result for a Command Center whose organization (or
    credential) cannot be settled, with the error_code a publish carries.

    ``None`` when it can be settled or the target is another catalog. Without
    this, ``verify()`` answers False and the asset is reported as missing.
    """
    from fluid_build.providers.catalogs import PublishResult
    from fluid_build.providers.catalogs.fluid_cc import (
        CommandCenterOrganizationError,
        FluidCommandCenterProvider,
    )

    if not isinstance(provider, FluidCommandCenterProvider):
        return None
    try:
        await provider.resolve_organization_id()
    except CommandCenterOrganizationError as e:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=asset_id,
            error=e.message,
            details={"verified": False, "operation": "verify", **e.result_details()},
        )
    return None


def _command_center_dry_run(
    provider: object,
    catalog_name: str,
    asset: object,
    details: Dict[str, Any],
    error_msg: Optional[str],
) -> PublishResult:
    """The dry-run result for a Command Center target: what would be sent.

    No request is made. An organization setting a publish would refuse
    without asking the server (a blank ``FLUID_CC_ORG_ID``) fails the dry run
    with the same ``error_code``.
    """
    from fluid_build.providers.catalogs import PublishResult
    from fluid_build.providers.catalogs.fluid_cc import CommandCenterOrganizationError

    asset_id = str(getattr(asset, "id", ""))
    try:
        preview = provider.preview(asset)  # type: ignore[attr-defined]
    except CommandCenterOrganizationError as e:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=asset_id,
            error=e.message,
            details={**details, **e.result_details()},
        )
    return PublishResult(
        success=bool(details.get("valid")),
        catalog_id=catalog_name,
        asset_id=asset_id,
        error=error_msg,
        details={**details, **preview},
    )


def _registrar_dry_run(
    provider: object,
    catalog_name: str,
    asset: object,
    details: Dict[str, Any],
    error_msg: Optional[str],
) -> PublishResult:
    """The dry-run result for a catalog registrar: every request a publish sends.

    The requests come from the publish code itself, run against a recorder instead
    of the network (``RegistrarBackedCatalogProvider.preview``), so what is printed
    is what a publish sends. A publish that would refuse before sending anything (no
    endpoint it may send the key to, say) fails the dry run with the same reason.
    """
    from fluid_build.build_runners.catalog_registrars._request_plan import PlanRefused
    from fluid_build.providers.base import ProviderError
    from fluid_build.providers.catalogs import PublishResult

    asset_id = str(getattr(asset, "id", ""))
    preview = getattr(provider, "preview", None)
    if not callable(preview):
        return PublishResult(
            success=bool(details.get("valid")),
            catalog_id=catalog_name,
            asset_id=asset_id,
            error=error_msg,
            details=details,
        )
    try:
        planned = preview(asset)
    except Exception as exc:  # noqa: BLE001 - as a publish, a contract that cannot go is a result
        # A refusal the publish makes before sending anything, or an id the publish
        # cannot form a request for: either way this contract fails and the rest go on.
        refused = isinstance(exc, (PlanRefused, ProviderError))
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=asset_id,
            error=(
                f"A publish would refuse: {exc}"
                if refused
                else f"The dry run could not plan this publish ({type(exc).__name__}): {exc}"
            ),
            details={**details, "refused": refused},
        )
    return PublishResult(
        success=bool(details.get("valid")),
        catalog_id=catalog_name,
        asset_id=asset_id,
        error=error_msg,
        details={**details, **planned},
    )


def _no_target_message(config: FluidConfig, contract: str = "contract.fluid.yaml") -> str:
    """Why ``fluid publish`` with no target does nothing, and how to name one.

    The commands it suggests run as written: ``contract`` is the first contract
    the user passed (``--list-catalogs`` needs one too).
    """
    import shlex

    import fluid_build.build_runners.catalog_registrars  # noqa: F401  (registers every backend)
    from fluid_build.api.catalog_backend import all_catalog_backend_specs

    names = sorted(
        {"fluid-command-center"}
        | set(config.get_catalog_config())
        | {spec.name for spec in all_catalog_backend_specs()}
    )
    return (
        "No publish target given, so nothing was published and nothing was sent. "
        "Name one with --target NAME (repeatable), for example "
        f"'fluid publish {shlex.quote(contract)} --target fluid-command-center'. "
        f"Available targets: {', '.join(names)}. "
        f"'fluid publish {shlex.quote(contract)} --list-catalogs' shows the configured ones."
    )


def _command_center_switch_off() -> bool:
    """True while ``FLUID_COMMAND_CENTER_ENABLED`` is off.

    The same switch, and the same off values, ``fluid apply`` honours before its
    Command Center report (``cli/_apply_cc_report.py``).
    """
    from fluid_build.cli._apply_cc_report import _OFF_VALUES

    enabled = os.environ.get("FLUID_COMMAND_CENTER_ENABLED")
    return enabled is not None and enabled.strip().lower() in _OFF_VALUES


def _command_center_disabled(catalog_name: str) -> bool:
    """True for a Command Center target while ``FLUID_COMMAND_CENTER_ENABLED`` is off."""
    from fluid_build.config_manager import COMMAND_CENTER_CATALOG_NAMES

    return catalog_name in COMMAND_CENTER_CATALOG_NAMES and _command_center_switch_off()


def _command_center_disabled_result(catalog_name: str, asset_id: str) -> "PublishResult":
    from fluid_build.providers.catalogs import PublishResult

    return PublishResult(
        success=False,
        catalog_id=catalog_name,
        asset_id=asset_id,
        error=(
            "FLUID_COMMAND_CENTER_ENABLED is off, so nothing was sent to the Command "
            "Center. Unset it (or set it to true) to publish there, or name another "
            "target with --target."
        ),
        details={"error_code": "cc_disabled"},
    )


def _command_center_alias_refusal(
    is_command_center: bool, catalog_name: str, asset_id: str
) -> "Optional[PublishResult]":
    """The refusal for a backend that is the Command Center provider under another
    name while the switch is off, before anything is sent; else ``None``."""
    if is_command_center and _command_center_switch_off():
        return _command_center_disabled_result(catalog_name, asset_id)
    return None


def _command_center_credential_refusal(
    provider: Any, is_command_center: bool, catalog_name: str, asset_id: str
) -> "Optional[PublishResult]":
    """A Command Center publish without a credential fails here, by name, before
    the health check sends anything (the credential-less probe goes nowhere)."""
    if not is_command_center:
        return None
    from fluid_build.providers.catalogs import PublishResult
    from fluid_build.providers.catalogs.fluid_cc import CommandCenterCredentialMissingError

    try:
        provider.require_credential()
    except CommandCenterCredentialMissingError as e:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=asset_id,
            error=e.message,
            details=e.result_details(),
        )
    return None


async def publish_contract(
    contract_path: Path,
    catalog_name: str,
    config: FluidConfig,
    dry_run: bool = False,
    verify_only: bool = False,
    skip_health_check: bool = False,
    verbose: bool = False,
    endpoint_override: Optional[str] = None,
    env: Optional[str] = None,
    force: bool = False,
) -> PublishResult:
    """Publish a single contract to catalog

    Args:
        contract_path: Path to contract file
        catalog_name: Name of target catalog
        config: Configuration manager
        dry_run: If True, validate only without publishing
        verify_only: If True, only verify existence
        skip_health_check: If True, skip pre-publish health check
        verbose: If True, show detailed progress
        endpoint_override: When set, overrides the ``endpoint`` in the
            catalog config for this call only. Sourced from the
            ``--target name:endpoint`` CLI form.
        env: The ``--env`` overlay to load the contract with, as ``fluid
            apply`` does. Recorded on the asset (``metadata.fluid_env`` in the
            Command Center); the catalog entry's identity does not change.
        force: Command Center only: record a contract version even when the
            stored ``contract_hash`` says it is unchanged.

    Returns:
        PublishResult with success/failure details
    """
    # Bind the heavy catalog-provider deps as locals (resolves via the module
    # ``__getattr__`` lazy-import seam) so the bare-name constructor / call sites
    # below keep working off the light ``fluid --help`` cold path.
    from fluid_build.cli.publish import PublishResult, get_catalog_provider

    if verbose:
        logger.info(f"📄 Loading contract: {contract_path}")

    # The CLI checks --env in argparse; a programmatic caller gets the same rule.
    if env is not None and not is_env_name(env):
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=str(contract_path),
            error=f"Invalid environment name {env!r}: use letters, digits, '.', '_' and '-'",
        )

    # Refused before the contract is read or a provider built, whatever the mode:
    # a switch that is off means nothing reaches the Command Center.
    if _command_center_disabled(catalog_name):
        return _command_center_disabled_result(catalog_name, str(contract_path))

    # Load contract, merged with its --env overlay the way ``fluid apply``
    # loads it, so an ``--env aws`` publish describes the aws binding.
    try:
        contract = load_contract_with_overlay(str(contract_path), env, logger)
    except Exception as e:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=str(contract_path),
            error=f"Failed to load contract: {e}",
        )

    catalog_config, config_error = _publish_catalog_config(
        config, catalog_name, endpoint_override, verbose
    )
    if config_error:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=contract.get("id", str(contract_path)),
            error=config_error,
        )

    # Resolve {{ env.VAR }} templates across the whole contract before the
    # catalog adapter forwards it downstream. Without this, raw placeholders
    # land in the DMM server block (plan/apply resolve them per-string at the
    # Snowflake boundary — publish has no such boundary). Not for an endpoint
    # the checkout named: the runner's environment is not the checkout's to send.
    project_file = getattr(catalog_config, "project_endpoint_file", None)
    if project_file:
        _warn_env_templates_kept(catalog_name, project_file, contract)
    else:
        contract = resolve_contract_env_templates(contract)

    # Create provider instance
    try:
        provider = get_catalog_provider(catalog_name, catalog_config)
    except Exception as e:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=contract.get("id", str(contract_path)),
            error=f"Failed to create catalog provider: {e}",
        )

    from fluid_build.providers.catalogs.fluid_cc import FluidCommandCenterProvider

    is_command_center = isinstance(provider, FluidCommandCenterProvider)
    refused = _command_center_alias_refusal(is_command_center, catalog_name, str(contract_path))
    if refused is not None:
        return refused
    if force and is_command_center:
        provider.force_contract_sync = True
    # The Command Center gets the contract as written; a catalog gets no extension's content.
    if is_command_center:
        from fluid_build._forge_extensions import as_written

        contract = as_written(contract)
    else:
        from fluid_build._extension_content import leave_out_extensions

        contract = leave_out_extensions(contract, "The catalog entry")

    # Map contract to asset
    try:
        import yaml as _yaml

        asset = provider.map_contract_to_asset(contract)
        # Attach the env-resolved contract YAML so downstream catalogs parse the
        # same values the dict pass has — reading contract_path.read_text()
        # would re-introduce the raw ``{{ env.VAR }}`` placeholders.
        asset.contract_yaml = _yaml.safe_dump(contract, sort_keys=False)
        asset.environment = env
        if is_command_center and not verify_only:
            from ._publish_provenance import contract_provenance

            asset.provenance = contract_provenance(contract_path)
            asset.location = _reported_location(asset, contract, contract_path, project_file)
    except Exception as e:
        return PublishResult(
            success=False,
            catalog_id=catalog_name,
            asset_id=contract.get("id", str(contract_path)),
            error=f"Failed to map contract to asset: {e}",
        )

    if verbose:
        logger.info(f"📦 Mapped contract to asset: {asset.name} (ID: {asset.id})")

    # Verify-only mode
    if verify_only:
        unsettled = await _unsettled_command_center(provider, catalog_name, asset.id)
        if unsettled is not None:
            return unsettled
        exists = await provider.verify(asset.id)
        return PublishResult(
            success=exists,
            catalog_id=catalog_name,
            asset_id=asset.id,
            error=None if exists else "Asset not found in catalog",
            details={"verified": exists, "operation": "verify"},
        )

    # Dry-run mode
    if dry_run:
        is_valid, error_msg = provider.validate_asset(asset)
        details: Dict[str, Any] = {"dry_run": True, "valid": is_valid}
        if is_command_center:
            return _command_center_dry_run(provider, catalog_name, asset, details, error_msg)
        return _registrar_dry_run(provider, catalog_name, asset, details, error_msg)

    refused = _command_center_credential_refusal(
        provider, is_command_center, catalog_name, asset.id
    )
    if refused is not None:
        return refused

    # Health check (unless skipped)
    if not skip_health_check:
        if verbose:
            logger.info("🏥 Checking catalog health...")

        is_healthy = await provider.health_check()
        if not is_healthy:
            return PublishResult(
                success=False,
                catalog_id=catalog_name,
                asset_id=asset.id,
                error="Catalog health check failed - endpoint not accessible",
            )

    # Publish!
    if verbose:
        logger.info(f"🚀 Publishing to {catalog_name}...")

    result = await provider.publish(asset)
    return result


def _reported_location(
    asset: Any, contract: Dict[str, Any], contract_path: Path, project_file: Optional[str]
) -> Any:
    """The ``metadata.location`` a Command Center publish reports for ``asset``.

    The Command Center shows a local deployment's location as it is sent, and a
    relative ``location.path`` names a file only together with the directory
    the engine anchors it at: the source contract's
    (``fluid_build.util.binding_paths``). So a local path is anchored there and
    cleaned to one spelling (``x/../shared`` is ``shared``), under the local
    provider's file name when that provider writes the expose
    (``local_provider_landing``, the rule the ``consumes[]`` reader applies),
    the way ``docker compose config`` resolves a relative path against the
    Compose file's directory. Only this report changes: the contract, and the
    ``contract_yaml`` sent with it, keep the path as written, and a changed
    location is a new dict.

    ``asset.location`` is returned as it is for any other platform; for an
    endpoint the checkout named (``project_file``), which is not sent the
    runner's own layout, as it is not sent its ``{{ env.* }}`` values; for a
    remote URI; and for a path that still holds a ``{{ env.NAME }}``:
    ``resolve_binding_path`` would fill it from the environment, including the
    credential-shaped names :func:`resolve_contract_env_templates` leaves literal.
    """
    from fluid_build._contract_loader import source_contract_dir
    from fluid_build.build_runners._embedded_sql_io import _landed_by_local_provider
    from fluid_build.util.binding_paths import (
        ENV_PLACEHOLDER_RE,
        is_remote_uri,
        local_provider_landing,
        resolve_binding_path,
    )

    location = asset.location
    path = location.get("path") if isinstance(location, dict) else None
    if (
        asset.platform != "local"
        or project_file
        or not path
        or not isinstance(path, str)
        or ENV_PLACEHOLDER_RE.search(path)
        or is_remote_uri(path)
    ):
        return location
    anchored = resolve_binding_path(path, source_contract_dir(contract_path, logger))
    landed = os.path.normpath(anchored)
    expose = contract["exposes"][0]
    try:
        if _landed_by_local_provider(contract, expose):
            # The format as the writer reads it (``LocalProvider._derive_actions_from_contract``).
            fmt = expose["binding"].get("format") or expose.get("format")
            landed, _ = local_provider_landing(landed, fmt)
    except (AttributeError, TypeError, ValueError) as exc:
        # Only a contract nothing can build gets here: one the schema refuses
        # (``builds[].engine: 5``) or a path the writer cannot name a file at
        # (``/``). Reporting the file must not fail the publish: its name stays
        # as declared.
        logger.debug(
            "reported location keeps the declared file name: %s: %s", type(exc).__name__, exc
        )
    return {**location, "path": landed}


def _publish_catalog_config(
    config: FluidConfig, catalog_name: str, endpoint_override: Optional[str], verbose: bool
) -> Tuple[Dict[str, Any], Optional[str]]:
    """The catalog configuration to publish with, or why there is none.

    An endpoint named by the project config (a file in the checkout) gets only
    the credentials that file carries itself: refuse, saying what to do, rather
    than publish without the credential the operator expects. Such an endpoint
    must also pass the host gate ``fluid apply`` applies before its Command
    Center report. A ``--target name:endpoint`` override, the environment and
    the user config are the operator's own and trusted as they are.
    """
    from fluid_build.config_manager import UntrustedCatalogEndpoint

    try:
        catalog_config = config.get_catalog_config(catalog_name, endpoint=endpoint_override)
    except UntrustedCatalogEndpoint as exc:
        return {}, f"Catalog '{catalog_name}': {exc}"
    if not catalog_config and not endpoint_override:
        return {}, f"Catalog '{catalog_name}' not configured"

    # Apply per-invocation endpoint override (from ``--target name:endpoint``).
    # Copy so we don't mutate the shared config dict across targets. The
    # override is intentionally allowed to seed an otherwise-empty config so
    # ``--target datahub:https://datahub.company.com`` works without a prior
    # YAML / env-var setup.
    if endpoint_override:
        catalog_config = dict(catalog_config) if catalog_config else {}
        catalog_config["endpoint"] = endpoint_override
        if verbose:
            from fluid_build.observability.reporter import endpoint_origin

            logger.info(
                f"🔧 {catalog_name}: endpoint overridden to {endpoint_origin(endpoint_override)}"
            )

    if not catalog_config.get("enabled", True):
        return catalog_config, f"Catalog '{catalog_name}' is disabled in configuration"
    if getattr(catalog_config, "project_endpoint_file", None):
        from fluid_build.observability.reporter import project_endpoint_refusal

        return catalog_config, project_endpoint_refusal(catalog_name, catalog_config)
    return catalog_config, None


def _warn_env_templates_kept(catalog_name: str, project_file: str, contract: Any) -> None:
    """Say that ``{{ env.* }}`` stays literal for an endpoint the checkout named."""
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    names: List[str] = []

    def _walk(value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                _walk(item)
        elif isinstance(value, list):
            for item in value:
                _walk(item)
        elif isinstance(value, str):
            names.extend(m.strip() for m in ENV_TEMPLATE_RE.findall(value))

    _walk(contract)
    if names:
        logger.warning(
            "Catalog %s: the endpoint comes from the project config %s, so %s in the "
            "contract are sent as written, not filled from the environment. To fill "
            "them, set the endpoint through its environment variable or in "
            "~/.fluid/config.yaml.",
            catalog_name,
            project_file,
            ", ".join("{{ env.%s }}" % n for n in dict.fromkeys(names)),
        )


def _display_url(url: Optional[str]) -> Optional[str]:
    """``url`` without userinfo, query or fragment, where a credential can ride."""
    if not url:
        return url
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return url
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def format_results(
    results: List[PublishResult], format: str = "text", console: Optional[Console] = None
) -> str:
    """Format publish results

    Args:
        results: List of publish results
        format: Output format (text, json, yaml)
        console: Rich console for formatted output

    Returns:
        Formatted output string
    """
    if format == "json":
        import json

        return json.dumps(
            [
                {
                    "success": r.success,
                    "catalog_id": r.catalog_id,
                    "asset_id": r.asset_id,
                    "catalog_url": r.catalog_url,
                    "error": r.error,
                    "details": r.details,
                    "timestamp": r.timestamp.isoformat(),
                }
                for r in results
            ],
            indent=2,
        )

    elif format == "yaml":
        import yaml

        return yaml.dump(
            [
                {
                    "success": r.success,
                    "catalog_id": r.catalog_id,
                    "asset_id": r.asset_id,
                    "catalog_url": r.catalog_url,
                    "error": r.error,
                    "details": r.details,
                    "timestamp": r.timestamp.isoformat(),
                }
                for r in results
            ]
        )

    else:  # text format
        if console and RICH_AVAILABLE:
            table = Table(title="📤 Publish Results")
            table.add_column("Asset ID", style="cyan")
            table.add_column("Status", style="bold")
            table.add_column("Catalog", style="magenta")
            table.add_column("Details")

            for r in results:
                status = "✅ Success" if r.success else "❌ Failed"
                details = (
                    (_display_url(r.catalog_url) or r.details.get("summary"))
                    if r.success
                    else r.error
                )
                table.add_row(r.asset_id, status, r.catalog_id, literal_error_text(details or ""))

            console.print(table)
            return ""
        else:
            # Plain text output
            output = []
            output.append("=" * 80)
            output.append("📤 Publish Results")
            output.append("=" * 80)
            for r in results:
                output.append(f"\nAsset: {r.asset_id}")
                output.append(f"  Status: {'✅ Success' if r.success else '❌ Failed'}")
                output.append(f"  Catalog: {r.catalog_id}")
                if r.success and r.catalog_url:
                    output.append(f"  URL: {_display_url(r.catalog_url)}")
                elif r.success and r.details.get("summary"):
                    output.append(f"  {r.details['summary']}")
                if r.error:
                    output.append(f"  Error: {r.error}")
            output.append("=" * 80)
            return "\n".join(output)


def _print_results(output: str, format: str) -> None:
    """Print formatted results. A JSON or YAML document is written verbatim:
    through the Rich console it was hard-wrapped at 80 columns inside string
    literals when piped, and a CI step could not parse it."""
    if format in ("json", "yaml"):
        cprint_json(output)
    else:
        cprint(output)


def _run_catalog_adapters(contract_paths, args, logger: logging.Logger) -> List[PublishResult]:
    """Dispatch installed ``fluid_build.catalog_adapters`` plugins per contract.

    Additive to the configured-catalog publish above: an external
    :class:`fluid_sdk.CatalogAdapter` plugin (role ``"catalog"``) syncs the
    contract's metadata to its own catalog. A no-op (zero overhead, no plugin
    code loaded) when none is installed. ``--dry-run`` plans without applying.
    Discovery, the allow/block policy, and per-plugin fail-isolation live in the
    unified :mod:`fluid_build.plugin_manager`.

    Returns one :class:`PublishResult` per (contract, plugin) pair so the
    caller folds adapter outcomes into the results table AND the exit code.
    Returning nothing here used to mean an adapter whose ``plan()`` raised
    left ``fluid publish`` at exit 0 under a ✅ Success table, so a CI
    pipeline reported a green publish while the catalog was never updated.
    """
    from fluid_build.plugin_manager import ROLE_GROUPS, dispatch_catalog_adapters, has_plugins

    from ..providers.catalogs import PublishResult

    adapter_results: List[PublishResult] = []
    if not has_plugins(ROLE_GROUPS["catalog"]):
        return adapter_results  # backward-compatible no-op: nothing installed

    dry_run = getattr(args, "dry_run", False)
    env = getattr(args, "env", None)
    for cp in contract_paths:
        try:
            contract = load_contract_with_overlay(str(cp), env, logger)
        except Exception as e:  # noqa: BLE001 - skip an unreadable contract, typed
            logger.warning("catalog-adapter step: could not load %s: %s", cp, type(e).__name__)
            adapter_results.append(
                PublishResult(
                    success=False,
                    catalog_id="catalog-adapter",
                    asset_id=str(cp),
                    error=f"could not load contract: {type(e).__name__}",
                )
            )
            continue
        asset_id = str(contract.get("id") or cp)
        for s in dispatch_catalog_adapters(contract, dry_run=dry_run, logger=logger):
            verb = "would sync" if dry_run else "synced"
            ok = bool(s.get("ok", True))
            status = "" if ok else f" (FAILED: {s.get('error', 'error')})"
            logger.info(
                "🗂️  catalog adapter %s: %s %d action(s)%s",
                s.get("plugin", "?"),
                verb,
                s.get("planned", 0),
                status,
            )
            plugin = str(s.get("plugin", "?"))
            adapter_results.append(
                PublishResult(
                    success=ok,
                    catalog_id=f"adapter:{plugin}",
                    asset_id=asset_id,
                    catalog_url=f"{verb} {s.get('planned', 0)} action(s)" if ok else None,
                    error=(
                        None
                        if ok
                        else f"catalog adapter {plugin} failed: {s.get('error', 'error')}"
                    ),
                    details=dict(s),
                )
            )
    return adapter_results


async def run_async(args, logger: logging.Logger) -> int:
    """Async main execution logic"""
    # Hydrate os.environ from project dotenv files and FLUID_SECRETS_FILE before
    # FluidConfig reads catalog credentials. fluid apply gets this for free via
    # the credential resolver chain; publish has no such chain, so a subprocess
    # that only sources a launchpad (which exports only FLUID_SECRETS_FILE)
    # would otherwise see empty DMM_API_KEY and fail the health check.
    hydrate_dotenv(Path.cwd(), environment=getattr(args, "env", None))

    # Wire --auto-approve-access into DMM_AUTO_APPROVE_ACCESS so the
    # DataMeshManagerRegistrar (which __post_init__ reads the env) picks it
    # up. Setting the env var here is the minimal-surface way to thread
    # the flag through to the registrar without modifying every layer of
    # the catalog provider dataclass construction.
    if getattr(args, "auto_approve_access", False):
        import os

        os.environ["DMM_AUTO_APPROVE_ACCESS"] = "true"

    config = FluidConfig()
    console = Console() if RICH_AVAILABLE else None

    # Handle --list-catalogs
    if args.list_catalogs:
        catalogs = config.get_catalog_config()
        if console:
            table = Table(title="🗂️ Configured Catalogs")
            table.add_column("Name", style="cyan")
            table.add_column("Endpoint", style="magenta")
            table.add_column("Enabled", style="bold")
            table.add_column("Auth Type")

            for name, conf in catalogs.items():
                enabled = "✅ Yes" if conf.get("enabled", True) else "❌ No"
                auth_type = conf.get("auth", {}).get("type", "none")
                table.add_row(
                    name, literal_error_text(conf.get("endpoint", "N/A")), enabled, auth_type
                )

            console.print(table)
        else:
            cprint("\n🗂️ Configured Catalogs:")
            cprint("=" * 80)
            for name, conf in catalogs.items():
                cprint(f"\n{name}:")
                cprint(f"  Endpoint: {conf.get('endpoint', 'N/A')}")
                cprint(f"  Enabled: {'Yes' if conf.get('enabled', True) else 'No'}")
                cprint(f"  Auth: {conf.get('auth', {}).get('type', 'none')}")
        return 0

    # Expand glob patterns in contract files
    from glob import glob

    contract_paths = []
    for pattern in args.contract_files:
        matches = glob(pattern)
        if matches:
            contract_paths.extend([Path(m) for m in matches])
        else:
            contract_paths.append(Path(pattern))

    if not contract_paths:
        logger.error("No contract files specified")
        return 1

    # Validate contract files exist. Raised as the same stable slug every
    # other command uses for this condition (``fluid publish`` used to emit
    # a bare log line with no slug, no suggestion and no docs link).
    invalid_paths = [p for p in contract_paths if not p.exists()]
    if invalid_paths:
        raise CLIError(
            1,
            "contract_file_not_found",
            {"path": ", ".join(str(p) for p in invalid_paths)},
        )

    # F1 / F6: validate every (glob-expanded) contract path through the
    # platform-aware path validator — traversal, forbidden system paths,
    # symlink — before ``load_contract`` / ``load_contract_with_overlay``
    # touches it. Glob *patterns* are expanded above; the concrete paths
    # they resolve to are screened here.
    from fluid_build.cli.core import FluidCLIError as _FluidCLIError
    from fluid_build.cli.security import validate_cli_path

    try:
        contract_paths = [
            validate_cli_path(p, mode="read", file_type="contract") for p in contract_paths
        ]
    except _FluidCLIError as exc:
        logger.error(f"Rejected contract path: {exc.message}")
        return 1

    # Resolve the target list from --target (new) + --catalog (deprecated).
    # Format: list of (name, endpoint_override or None). Neither flag set is an
    # error, not a Command Center publish: no setting names a default target
    # (the project config is the checkout's, and a checkout does not choose
    # where the operator's credential goes).
    targets: List[Tuple[str, Optional[str]]] = []
    if args.target:
        for raw in args.target:
            if not raw:
                continue
            name, sep, endpoint = raw.partition(":")
            targets.append((name.strip(), endpoint.strip() or None))
    if args.catalog:
        logger.warning(
            "--catalog is deprecated; use --target instead. "
            "--catalog will be removed in the next release."
        )
        targets.append((args.catalog, None))
    if not targets:
        logger.error(_no_target_message(config, str(contract_paths[0])))
        return 1

    if not args.quiet:
        target_summary = ", ".join(f"{n}{':' + e if e else ''}" for n, e in targets)
        logger.info(
            f"📤 Publishing {len(contract_paths)} contract(s) "
            f"to {len(targets)} target(s): {target_summary}"
        )

    # Publish each contract to every target. Endpoint overrides (from the
    # ``--target name:endpoint`` form) apply to that target only; other
    # targets resolve their endpoint via the normal config lookup.
    results = []
    for contract_path in contract_paths:
        for target_name, endpoint_override in targets:
            result = await publish_contract(
                contract_path=contract_path,
                catalog_name=target_name,
                config=config,
                dry_run=args.dry_run,
                verify_only=args.verify_only,
                skip_health_check=args.skip_health_check,
                verbose=args.verbose,
                endpoint_override=endpoint_override,
                env=getattr(args, "env", None),
                force=bool(getattr(args, "force", False)),
            )
            results.append(result)

    # Additionally run any installed fluid_sdk CatalogAdapter plugins
    # (entry-point group ``fluid_build.catalog_adapters``) against each contract.
    # Their outcomes join ``results`` so a failed adapter shows up in the
    # results table AND degrades the exit code — an adapter that synced
    # nothing must never be reported as a green publish.
    results.extend(_run_catalog_adapters(contract_paths, args, logger))

    # Display results
    output = format_results(results, args.format, console)
    if output:
        _print_results(output, args.format)

    # Show metrics if requested
    if args.show_metrics:
        metrics = metrics_collector.get_summary()
        if console:
            panel = Panel.fit(
                f"Total Requests: {metrics['total_requests']}\n"
                f"Success Rate: {metrics['success_rate']}%\n"
                f"Total Failures: {metrics['total_failures']}\n"
                f"Health Score: {metrics_collector.get_health_score():.2%}",
                title="📊 Metrics",
                border_style="blue",
            )
            console.print(panel)
        else:
            cprint("\n📊 Metrics:")
            cprint(f"  Total Requests: {metrics['total_requests']}")
            cprint(f"  Success Rate: {metrics['success_rate']}%")
            cprint(f"  Total Failures: {metrics['total_failures']}")

    # ── Acquisition pattern: catalog auto-registration ─────────────────
    # Bronze contracts with ``properties.catalog.register`` push their
    # exposes through the acquisition catalog dispatcher in addition to
    # the standard publish flow above. Failures don't block publish
    # exit code — they're surfaced via the warning channel because
    # catalog auto-registration is observability, not correctness.
    try:
        from fluid_build.cli._acquisition_stage_ext import (
            acquisition_builds,
            is_acquisition_contract,
            publish_acquisition,
        )

        # The registrars write to the catalog unconditionally, so a
        # planning-only invocation must not reach them.
        plan_only = bool(getattr(args, "dry_run", False) or getattr(args, "verify_only", False))

        for cp in contract_paths:
            try:
                contract = load_contract_with_overlay(str(cp), getattr(args, "env", None), logger)
            except Exception as exc:  # noqa: BLE001 — one bad contract must not
                # abort the others, but the skip has to be visible: a silent
                # ``continue`` here turned a declared ``properties.catalog.register``
                # into a zero-output no-op with exit 0.
                logger.warning(
                    "Acquisition catalog dispatch skipped for %s: %s: %s",
                    cp,
                    type(exc).__name__,
                    exc,
                )
                continue
            if not is_acquisition_contract(contract):
                continue
            if plan_only:
                product_id = contract.get("id", "unknown")
                for build in acquisition_builds(contract):
                    targets = (build.get("properties", {}).get("catalog", {}) or {}).get(
                        "register", []
                    )
                    for target in targets:
                        cprint(
                            f"  🔎 acquisition publish (plan only) "
                            f"{product_id}/{build.get('id', 'unknown')} → {target}"
                        )
                continue
            acq_results = publish_acquisition(contract, Path.cwd())
            for r in acq_results:
                icon = "✅" if r.succeeded else "⚠️"
                cprint_literal(
                    f"  {icon} acquisition publish "
                    f"{r.product_id}/{r.expose_id} → {r.target}"
                    + (f"  [{r.error}]" if r.error else "")
                )
    except Exception as exc:  # noqa: BLE001 — publish must not crash the CLI
        logger.warning(f"Acquisition catalog dispatch skipped: {exc}")

    # Determine exit code
    success_count = sum(1 for r in results if r.success)
    if success_count == 0:
        return 1
    elif success_count < len(results):
        return 2  # Partial success
    else:
        return 0  # All success


@_traced_stage("publish")
def run(args, logger: logging.Logger) -> int:
    """Main entry point for publish command"""
    try:
        return asyncio.run(run_async(args, logger))
    except CLIError:
        # Already typed — the entry point renders the stable slug +
        # suggestions + docs URL. Collapsing it here would drop all three.
        raise
    except KeyboardInterrupt:
        logger.warning("\nInterrupted by user")
        return 130
    except Exception as e:
        logger.error(f"Publish failed: {e}")
        if args.verbose:
            from fluid_build._console import print_masked_traceback

            print_masked_traceback()
        return 1
