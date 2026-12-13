# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""CLI command ``fluid generate`` — unified entry point for artifact generation.

Subcommands:
    fluid generate transformation         Generate transformation artifacts (dbt, SQL, ...)
    fluid generate schedule               Generate schedule artifacts (Airflow, Dagster, Prefect)
    fluid generate ci                     Generate CI/CD pipelines (GitHub Actions, GitLab CI)
    fluid generate standard               Export to data product standards
                                          (Bitol ODPS v1.0.0 via ``--format odps-bitol``; ODCS;
                                          Open Data Product Specification v4.1 via
                                          ``--format odps-v4.1``)
"""

from __future__ import annotations

import argparse
import logging
from typing import Any

from fluid_build.cli.console import cprint

COMMAND = "generate"


def register(subparsers: argparse._SubParsersAction):
    """Register the generate command with its subcommands."""
    p = subparsers.add_parser(
        COMMAND,
        help="Generate artifacts from FLUID contract",
        description="""
        Unified artifact generation from FLUID contracts.

        Subcommands:
          speed-transformation   Generate transformation engine artifacts (dbt, SQL, etc.)
          transformation         Friendly alias for speed-transformation
          dbt                    Alias for transformation when generating dbt projects
          schedule               Generate schedule/orchestration artifacts (Airflow, Dagster, Prefect)
          ci                     Generate CI/CD pipelines (GitHub Actions, GitLab CI)
          standard               Export to data product standards
                                 (Bitol ODPS v1.0.0 ``--format odps-bitol``; ODCS;
                                 Open Data Product Specification v4.1 ``--format odps-v4.1``)
          iac                    Compile a contract to an OpenTofu .tf.json module
          vector                 Compile a contract to a pgvector embeddings target
                                 (DDL + RAG manifest for the ai-embeddable columns)
          flink                  Compile preview managed Flink SQL and operator resources
          pyspark-schema         Generate a PySpark StructType module for each output port
          artifacts              Stage-3 fanout: bundle → ODCS, Bitol ODPS,
                                 Open Data Product Specification v4.1, schedule, policies

        When called without a subcommand, shows available subcommands.
        """,
        epilog="""
Examples:
  # Generate transformation artifacts
  fluid generate transformation

  # Generate schedule artifacts
  fluid generate schedule

  # Generate CI/CD pipeline
  fluid generate ci --system github

  # Export Bitol's Open Data Product Standard v1.0.0
  fluid generate standard contract.fluid.yaml --format odps-bitol

  # Export the Open Data Product Specification v4.1 (Linux Foundation)
  fluid generate standard contract.fluid.yaml --format odps-v4.1

  # List available engines/schedulers/formats
  fluid generate transformation --list
  fluid generate schedule --list
  fluid generate standard --list
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Register subcommands
    sub = p.add_subparsers(dest="generate_sub", help="Generation target")

    from . import (
        generate_artifacts,
        generate_ci,
        generate_dbt_tests,
        generate_flink,
        generate_iac,
        generate_pyspark_schema,
        generate_schedule,
        generate_speed_transformation,
        generate_standard,
        generate_vector,
    )

    generate_speed_transformation.register_subcommand(sub)
    generate_schedule.register_subcommand(sub)
    generate_ci.register_subcommand(sub)
    generate_standard.register_subcommand(sub)
    generate_artifacts.register_subcommand(sub)
    generate_dbt_tests.register_subcommand(sub)
    generate_iac.register_subcommand(sub)
    generate_vector.register_subcommand(sub)
    generate_flink.register_subcommand(sub)
    generate_pyspark_schema.register_subcommand(sub)

    # Default handler (backward compat: no subcommand → transformation)
    p.set_defaults(cmd=COMMAND, func=run)

    # Legacy flags so bare `fluid generate --list` still works
    p.add_argument("--output", "-o", help=argparse.SUPPRESS)
    p.add_argument("--build-index", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--overwrite", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--env", help=argparse.SUPPRESS)
    p.add_argument("--list", dest="list_engines", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--verbose", "-v", action="store_true", help=argparse.SUPPRESS)


def run(args: Any, logger: logging.Logger) -> int:
    """Route to the appropriate subcommand."""
    sub = getattr(args, "generate_sub", None)

    if sub in {"speed-transformation", "transformation", "dbt"}:
        from . import generate_speed_transformation

        return generate_speed_transformation.run(args, logger)

    if sub == "schedule":
        from . import generate_schedule

        return generate_schedule.run(args, logger)

    if sub == "ci":
        from . import generate_ci

        return generate_ci.run(args, logger)

    if sub == "standard":
        from . import generate_standard

        return generate_standard.run(args, logger)

    if sub == "iac":
        from . import generate_iac

        return generate_iac.run(args, logger)

    if sub == "artifacts":
        from . import generate_artifacts

        return generate_artifacts.run(args, logger)

    if sub == "vector":
        from . import generate_vector

        return generate_vector.run(args, logger)

    if sub == "pyspark-schema":
        from . import generate_pyspark_schema

        return generate_pyspark_schema.run(args, logger)

    # No subcommand specified — default to speed-transformation.
    if sub is None:
        # Check if user passed --list
        if getattr(args, "list_engines", False):
            from . import generate_speed_transformation

            return generate_speed_transformation.run(args, logger)

        # Bare `fluid generate` — show help
        cprint("Usage: fluid generate <subcommand>\n")
        cprint("Subcommands:")
        cprint("  transformation         Generate transformation artifacts (dbt, SQL, etc.)")
        cprint("  schedule               Generate schedule artifacts (Airflow, Dagster, Prefect)")
        cprint("  ci                     Generate CI/CD pipelines (GitHub Actions, GitLab CI)")
        cprint(
            "  standard               Export to standards (Bitol ODPS v1.0.0 via --format odps-bitol; "
            "ODCS; Open Data Product Specification v4.1 via --format odps-v4.1)"
        )
        cprint("  iac                    Compile a contract to an OpenTofu .tf.json module")
        cprint("  vector                 Compile a contract to a pgvector embeddings target")
        cprint("  pyspark-schema         Generate a PySpark StructType module for each output port")
        cprint("")
        cprint("Examples:")
        cprint("  fluid generate transformation")
        cprint("  fluid generate schedule")
        cprint("  fluid generate ci --system github")
        cprint("  fluid generate standard contract.fluid.yaml --format odps-bitol   # Bitol ODPS")
        cprint("  fluid generate standard contract.fluid.yaml --format odps-v4.1     # ODPS v4.1")
        return 0

    cprint(f"Unknown subcommand: {sub}")
    return 1
