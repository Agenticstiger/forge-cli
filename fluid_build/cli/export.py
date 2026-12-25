# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
CLI command to export FLUID contracts as orchestration DAGs/pipelines.

Universal export for Airflow, Dagster, Prefect, and other orchestration engines.

Usage:
    fluid export contract.yaml --engine airflow -o dags/
    fluid export contract.yaml --engine dagster -o pipelines/
    fluid export contract.yaml --engine prefect -o flows/
"""

import argparse
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ._common import CLIError, build_provider, load_contract_with_overlay
from ._logging import error, info
from ._schedule_target import (
    SETTINGS,
    named_by_the_environment,
    refuse_an_unnamed_region,
    schedule_target,
)

COMMAND = "export"
#: The engines whose file `generate schedule` writes with the same function.
_ONE_RENDERER = ("dagster", "prefect")


def register(subparsers: argparse._SubParsersAction):
    """Register the export command."""
    p = subparsers.add_parser(
        COMMAND,
        help="Export FLUID contract as orchestration code (DAG/pipeline/flow)",
        description="""
        Export FLUID contract as executable orchestration code.
        
        Generates ready-to-run code for orchestration engines:
        - Airflow/MWAA: Python DAG files
        - Dagster: Pipeline definitions with resources
        - Prefect: Flow definitions with deployments
        - Step Functions: State machine definitions (future)
        
        The export command uses the provider's export() method to generate
        engine-specific code from orchestration.tasks in the contract.
        """,
        epilog="""
Examples:
  # Export as Airflow DAG
  fluid export contract.yaml --engine airflow -o dags/
  
  # Export as Dagster pipeline
  fluid export contract.yaml --engine dagster -o pipelines/
  
  # Export as Prefect flow
  fluid export contract.yaml --engine prefect -o flows/
  
  # Export with provider override
  fluid export contract.yaml --provider aws --engine airflow -o dags/
  
  # Export with environment overlay
  fluid export contract.yaml --engine airflow --env prod -o dags/prod/
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Required arguments
    p.add_argument("contract", help="Path to FLUID contract file (YAML or JSON)")

    # Export options
    p.add_argument(
        "--engine",
        choices=["airflow", "mwaa", "dagster", "prefect"],
        default="airflow",
        help="Orchestration engine (default: airflow)",
    )

    p.add_argument(
        "--output-dir",
        "-o",
        default=".",
        help="Output directory for generated files (default: current directory)",
    )

    # Provider override
    p.add_argument(
        "--provider",
        # No argparse ``choices``: the value is checked against the live provider
        # registry after the parse (cli/__init__.py), so a retired name gets its
        # hint and a plugin provider is accepted.
        help=(
            "Override provider (default: auto-detect from contract.provider; "
            "see `fluid providers`)"
        ),
    )

    # Environment and customization
    p.add_argument("--env", help="Environment overlay to apply (dev/test/prod)")

    p.add_argument("--verbose", "-v", action="store_true", help="Verbose output")

    p.set_defaults(cmd=COMMAND, func=run)


def run(args, logger: logging.Logger) -> int:
    """Execute orchestration code export."""
    try:
        # Load contract
        contract_path = Path(args.contract)
        if not contract_path.exists():
            raise CLIError(1, "contract_not_found", {"path": str(contract_path)})

        if args.verbose:
            info(logger, f"Loading contract from {contract_path}")

        contract = load_contract_with_overlay(args.contract, args.env, logger)

        # Validate orchestration section
        orchestration = contract.get("orchestration")
        if not orchestration:
            raise CLIError(
                1,
                "missing_orchestration",
                {
                    "message": "Contract missing orchestration section - cannot export DAG",
                    "hint": "Add orchestration.tasks to your contract",
                },
            )

        # Determine provider
        provider_name = args.provider
        if not provider_name:
            # Auto-detect from contract: the key first, then the cloud its bindings name
            from fluid_build.providers import resolve_retired_platform

            provider_name = resolve_retired_platform(
                contract.get("provider") or schedule_target(contract, skip=SETTINGS)[0] or "aws"
            )
            if args.verbose:
                info(logger, f"Auto-detected provider: {provider_name}")

        # Get provider instance
        cloud = str(provider_name).lower()
        project, region, settings = _places(args, contract, cloud)
        provider = build_provider(provider_name, project, region, logger)
        if cloud == "snowflake":
            _set_snowflake_defaults(provider, settings, args.engine)

        if not hasattr(provider, "export"):
            raise CLIError(
                1,
                "export_not_supported",
                {
                    "provider": provider_name,
                    "message": f"Provider '{provider_name}' does not support export() method",
                    "hint": "Supported providers: AWS, GCP, Snowflake",
                },
            )

        # Prepare output directory
        output_dir = Path(args.output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)

        # Export DAG
        if args.verbose:
            info(logger, f"Exporting {args.engine} code...")

        # The environment is part of a Prefect deployment's name.
        made_for = {"env": args.env} if args.env and args.engine == "prefect" else {}
        output_path = provider.export(
            contract=contract, engine=args.engine, output_dir=str(output_dir), **made_for
        )

        # Success
        info(logger, f"✅ {args.engine.capitalize()} code exported to: {output_path}")

        if args.verbose:
            # Show file stats
            output_file = Path(output_path)
            if output_file.exists():
                file_size = output_file.stat().st_size
                with open(output_file, encoding="utf-8") as f:
                    line_count = len(f.readlines())

                info(logger, f"   Contract ID: {contract.get('id', 'unknown')}")
                info(logger, f"   Engine: {args.engine}")
                info(logger, f"   Lines: {line_count}")
                info(logger, f"   Size: {file_size} bytes")

                # Show next steps
                _print_next_steps(args.engine, output_path, logger)

        return 0

    except CLIError as e:
        error(logger, f"❌ {e.event}: {e.context}")
        return e.exit_code
    except Exception as e:
        error(logger, f"❌ Error exporting orchestration code: {e}")
        if args.verbose:
            from fluid_build._console import print_masked_traceback

            print_masked_traceback()
        return 1


def _places(
    args: Any, contract: Dict[str, Any], cloud: str
) -> Tuple[Optional[str], Optional[str], Dict[str, str]]:
    """The project and the region the file is written for, and the settings of the bindings.

    `generate schedule` writes the same file, so both read the same places: what was typed, then
    the bindings, then the environment. For a contract that writes its provider, what the
    environment names comes before the bindings. Raises ``ValueError`` for a Dagster or
    Prefect file whose region nobody named."""
    typed, from_environment = _global_places(args)
    clouds_own = named_by_the_environment(cloud)
    in_environment = clouds_own | set(from_environment)
    skip = set(typed) | (in_environment if contract.get("provider") else set())
    if cloud == "snowflake":  # `--project` names the database there
        skip |= {"database"} if "project" in skip else set()
        clouds_own |= {"project"} if "database" in clouds_own else set()
    settings = schedule_target(contract, cloud, skip=skip)[1]
    # The cloud's own variables come before these, in the order `generate schedule` reads them.
    fallback = {k: v for k, v in from_environment.items() if k not in clouds_own}
    bound = settings if cloud == "gcp" else {}  # on aws `project` is the account id
    project = typed.get("project") or bound.get("project") or fallback.get("project")
    region = typed.get("region") or settings.get("region") or fallback.get("region")
    named = bool(region) or "region" in in_environment
    if args.engine in _ONE_RENDERER:
        refuse_an_unnamed_region(cloud, contract, named)
    asked_for = cloud == "gcp" and args.engine in _ONE_RENDERER
    own_defaults = cloud in ("aws", "snowflake") or asked_for
    if not named and not own_defaults:
        region = getattr(args, "region", None)  # the command's own default, a GCP region
    return project, region, settings


def _global_places(args: Any) -> Tuple[Dict[str, str], Dict[str, str]]:
    """The global ``--project`` and ``--region`` that were typed, and those of ``FLUID_PROJECT``
    and ``FLUID_REGION``. The root command fills in a region nobody named: that one is in
    neither. What the parser filled in is told from the same text typed by being the very object
    the parser holds."""
    from . import DEFAULT_REGION

    typed: Dict[str, str] = {}
    from_environment: Dict[str, str] = {}
    region, project = getattr(args, "region", None), getattr(args, "project", None)
    if region and region is not DEFAULT_REGION:
        typed["region"] = region
    elif region and os.environ.get("FLUID_REGION"):
        from_environment["region"] = os.environ["FLUID_REGION"]
    if project:
        filled_in = project is getattr(args, "project_default", None)
        (from_environment if filled_in else typed)["project"] = project
    return typed, from_environment


def _set_snowflake_defaults(provider: Any, settings: Dict[str, str], engine: str) -> None:
    """The database and warehouse of the bindings, before those of the environment. A Dagster or
    Prefect file is not written with the warehouse the provider fills in when nobody names one."""
    provider.database = settings.get("database") or provider.database
    sources = (getattr(provider, "_resolved_config", None) or {}).get("_sources") or {}
    if settings.get("warehouse"):
        provider.warehouse = settings["warehouse"]
    elif engine in _ONE_RENDERER and sources.get("warehouse") == "default":
        raise ValueError(
            "No Snowflake warehouse is named, so the job would run in one nobody chose. Set "
            "location.warehouse of the bindings, or SNOWFLAKE_WAREHOUSE."
        )


def _print_next_steps(engine: str, output_path: str, logger: logging.Logger):
    """Print next steps for deploying the generated code."""
    info(logger, "\n📝 Next steps:")

    if engine in ["airflow", "mwaa"]:
        info(logger, "   1. Review the generated DAG file")
        info(logger, "   2. Install Airflow providers: pip install apache-airflow-providers-amazon")
        info(logger, "   3. Copy DAG to Airflow dags/ folder or MWAA S3 bucket")
        info(logger, "   4. DAG will be auto-discovered by Airflow/MWAA")

    elif engine == "dagster":
        info(logger, "   1. Review the generated pipeline file")
        info(logger, "   2. Install Dagster: pip install dagster dagster-aws")
        info(logger, "   3. Run: dagster dev -f " + output_path)
        info(logger, "   4. Access Dagster UI at http://localhost:3000")

    elif engine == "prefect":
        info(logger, "   1. Review the generated flow file")
        info(logger, "   2. Install Prefect 3.2 or later and the client library of your cloud")
        info(logger, "   3. Start the Prefect server: prefect server start")
        info(logger, "   4. Keep this running, it starts the flow: python " + output_path)
