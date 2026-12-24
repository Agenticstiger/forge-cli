# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract generation and reporting for the Terraform and SQL scan of ``fluid import --dir``."""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from fluid_build.cli.console import cprint

try:
    from rich.console import Console

    RICH_AVAILABLE = True
    console = Console()
except ImportError:
    RICH_AVAILABLE = False
    console = None


def _latest_fluid_version() -> str:
    """Return the newest bundled FLUID schema version.

    Imported lazily so the heavy ``jsonschema`` dependency stays off the
    ``fluid --help`` / ``build_parser()`` cold path.
    """
    from fluid_build.schema_manager import FluidSchemaManager

    return FluidSchemaManager.latest_bundled_version()


_KNOWN_PLATFORMS = {"gcp", "snowflake", "aws", "azure", "databricks", "local"}
_PLATFORM_DEFAULT_FORMAT = {
    "gcp": "bigquery_table",
    "snowflake": "snowflake_table",
    "aws": "parquet",
    "azure": "parquet",
    "databricks": "delta_table",
    "local": "parquet",
}


def _normalize_scan_platform(raw: str) -> str:
    """Map arbitrary scan platform strings to bundled FLUID platforms."""
    if not raw:
        return "local"
    lowered = raw.lower()
    if lowered in _KNOWN_PLATFORMS:
        return lowered
    if lowered in {"bigquery", "gbq"}:
        return "gcp"
    if lowered in {"redshift", "s3"}:
        return "aws"
    if lowered == "duckdb":
        return "local"
    return "local"


def _scan_target_kind(metadata: Dict[str, Any], platform: str) -> str:
    """Return the discovered physical target kind for scan output mapping."""
    raw_target = str(metadata.get("target_platform") or "").strip().lower()
    if raw_target:
        return raw_target
    return platform


def _resolve_scan_format(platform: str, metadata: Dict[str, Any]) -> str:
    """Choose the closest truthful FLUID binding format for a scanned target."""
    target_kind = _scan_target_kind(metadata, platform)
    if target_kind == "redshift":
        return "other"
    return _PLATFORM_DEFAULT_FORMAT[platform]


def _build_scan_location(platform: str, metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Construct a 0.7.2 ``binding.location`` dict from scan metadata."""
    target_kind = _scan_target_kind(metadata, platform)
    if platform == "gcp":
        return {
            # The user's own setting when the scan names no project: never one made up here.
            "project": metadata.get("target_database") or "{{ env.GOOGLE_CLOUD_PROJECT }}",
            "dataset": metadata.get("target_schema", "analytics"),
            "table": metadata.get("target_table", "output"),
        }
    if platform == "snowflake" or target_kind == "redshift":
        return {
            "database": metadata.get("target_database", "ANALYTICS"),
            "schema": metadata.get("target_schema", "PUBLIC"),
            "table": metadata.get("target_table", "OUTPUT"),
        }
    return {"path": metadata.get("target_path", "data/output.parquet")}


def _model_to_expose(
    model: Dict[str, Any], platform: str, metadata: Dict[str, Any]
) -> Dict[str, Any]:
    """Convert a scanned output into a FLUID 0.7.2 ``expose`` entry."""
    return {
        "exposeId": model["name"],
        "kind": "table",
        "description": f"Imported output: {model['name']}",
        "binding": {
            "platform": platform,
            "format": _resolve_scan_format(platform, metadata),
            "location": _build_scan_location(platform, metadata),
        },
        "contract": {
            "schema": [
                {"name": col["name"], "type": col.get("type", "string")}
                for col in (model.get("columns") or [])[:10]
            ]
        },
    }


def generate_contracts_from_scan(
    results: Dict[str, Any], provider: str, logger: logging.Logger
) -> List[Dict[str, Any]]:
    """Generate FLUID 0.7.2-shaped contracts from scan results."""
    del logger
    contracts: List[Dict[str, Any]] = []
    project_type = results["project_type"]
    metadata = results.get("metadata", {})

    if RICH_AVAILABLE:
        console.print("\n⚙️  [bold]Generating FLUID contracts...[/bold]\n")

    fluid_version = _latest_fluid_version()
    target_platform = _normalize_scan_platform(metadata.get("target_platform") or provider)

    if project_type == "terraform":
        contracts.append(
            {
                "fluidVersion": fluid_version,
                "kind": "DataProduct",
                "id": "scan.terraform.import",
                "name": "terraform-import",
                "description": "Imported from Terraform configuration",
                "domain": "imported",
                "metadata": {"owner": {"team": "data-team"}},
                "exposes": [
                    _model_to_expose(
                        {"name": "terraform_output", "columns": []},
                        target_platform,
                        metadata,
                    )
                ],
            }
        )

    elif project_type == "sql":
        contracts.append(
            {
                "fluidVersion": fluid_version,
                "kind": "DataProduct",
                "id": "scan.sql.import",
                "name": "sql-import",
                "description": "Imported from SQL files",
                "domain": "imported",
                "metadata": {"owner": {"team": "data-team"}},
                "exposes": [
                    _model_to_expose(
                        {"name": "sql_output", "columns": []},
                        _normalize_scan_platform(provider),
                        metadata,
                    )
                ],
            }
        )

    return contracts


def show_migration_summary(
    contracts: List[Dict[str, Any]], results: Dict[str, Any], logger: logging.Logger
) -> None:
    """Show a scan migration summary after contract generation.

    Emits a ``logger.warning`` for any legacy ``produces[]``-only contract
    since the migration summary only enumerates ``exposes[]``.
    """
    del results
    for contract in contracts:
        if not contract.get("exposes") and contract.get("produces"):
            logger.warning(
                "show_migration_summary received a legacy 'produces[]' "
                "contract (name=%s); summary will list 0 exposes. Migrate "
                "the caller to the 0.7.2 'exposes[]' shape.",
                contract.get("name", "<unnamed>"),
            )
    if not RICH_AVAILABLE:
        cprint(f"\n✅ Generated {len(contracts)} FLUID contract(s)")
        return

    console.print("━" * 70)
    console.print("✅ [green bold]Migration Complete![/green bold]\n")
    console.print(f"Generated: [bold]{len(contracts)} FLUID contract(s)[/bold]")

    for contract in contracts:
        name = contract.get("name", "contract")
        version = contract.get("fluidVersion") or contract.get("version", "?")
        ports = contract.get("exposes") or []
        platform = "?"
        if ports:
            first_binding = ports[0].get("binding") if isinstance(ports[0], dict) else None
            if isinstance(first_binding, dict) and first_binding.get("platform"):
                platform = first_binding["platform"]

        console.print(
            f"  • [bold]{name}[/bold] — FLUID {version}, "
            f"{len(ports)} expose(s), provider [cyan]{platform}[/cyan]"
        )
