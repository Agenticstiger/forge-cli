# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Deprecated alias of ``fluid generate schedule --scheduler airflow``.

Usage:
    fluid generate-airflow contract.yaml -o dags/

Both commands render a contract's DAGs through one code path
(``fluid_build.schedulers.airflow``): a DAG per scheduled build, or one DAG for
a hand-written ``orchestration`` section. The command used to carry two
generators of its own (a provider-action DAG of placeholder ``echo`` tasks, and
a hand-off to ``fluid export``) that disagreed with each other and with
``generate schedule``; it now only forwards.
"""

import argparse
import contextlib
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

from ._common import CLIError
from ._logging import error, info, warn

COMMAND = "generate-airflow"
SUCCESSOR = "fluid generate schedule --scheduler airflow"


def register(subparsers: argparse._SubParsersAction):
    """Register the generate-airflow command."""
    p = subparsers.add_parser(
        COMMAND,
        help=f"Deprecated: use '{SUCCESSOR}'",
        description=f"""
        Deprecated alias of '{SUCCESSOR}'.

        Generates the Airflow DAGs for a FLUID contract: one per build that
        declares a cron trigger, or one for a hand-written 'orchestration'
        section. Output is identical to the successor command.
        """,
        epilog="""
Examples:
  # Generate DAGs into ./dags
  fluid generate-airflow contract.fluid.yaml

  # Specify the output directory
  fluid generate-airflow contract.yaml -o dags/

  # Write the one DAG file to a path of your choosing
  fluid generate-airflow contract.yaml -o dags/sales_pipeline.py
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    p.add_argument("contract", help="Path to FLUID contract file (YAML or JSON)")
    p.add_argument(
        "--output",
        "-o",
        help="Output directory, or a .py path when the contract renders one DAG "
        "(default: print the one DAG to stdout)",
    )
    p.add_argument("--env", help="Environment overlay to apply (dev/test/prod)")
    p.add_argument(
        "--dag-id",
        dest="dag_id",
        default=None,
        help="Override the DAG id (default: the contract id)",
    )
    p.add_argument(
        "--schedule",
        dest="dag_schedule",
        default=None,
        help="Override the schedule (cron or an Airflow keyword)",
    )
    p.add_argument(
        "--contract-path",
        dest="contract_path",
        default=None,
        help="Contract path relative to $FLUID_PROJECT_DIR on the Airflow worker "
        "(see 'fluid generate schedule --help')",
    )
    p.add_argument(
        "--allow-unmapped",
        dest="allow_unmapped",
        action="store_true",
        help="Render a task whose action the provider cannot map as a log-only task "
        "(with a WARNING) instead of refusing",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Replace a file at a DAG's name that forge did not write",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose output")

    p.set_defaults(cmd=COMMAND, func=run)


def run(args, logger: logging.Logger) -> int:
    """Forward to ``fluid generate schedule --scheduler airflow``."""
    warn(logger, f"'generate-airflow' is deprecated. Use '{SUCCESSOR}' instead.")
    output = getattr(args, "output", None)
    if not getattr(args, "allow_unmapped", False):
        return _forward(args, logger, output)
    from fluid_build.schedulers.airflow import ALLOW_UNMAPPED_ENV

    prior = os.environ.get(ALLOW_UNMAPPED_ENV)
    os.environ[ALLOW_UNMAPPED_ENV] = "1"
    try:
        return _forward(args, logger, output)
    finally:
        if prior is None:
            os.environ.pop(ALLOW_UNMAPPED_ENV, None)
        else:
            os.environ[ALLOW_UNMAPPED_ENV] = prior


def _forward(args, logger: logging.Logger, output) -> int:
    try:
        from . import generate_schedule

        force = getattr(args, "force", False)
        # A file, or no -o at all (the DAG goes to stdout): render into a
        # scratch directory, then move or print the one DAG.
        to_file = not output or Path(output).suffix == ".py"
        scratch = Path(tempfile.mkdtemp(prefix="fluid-dag-")) if to_file else None
        try:
            with contextlib.redirect_stdout(sys.stderr) if scratch else contextlib.nullcontext():
                code = generate_schedule.run(
                    argparse.Namespace(
                        contract=args.contract,
                        output=str(scratch) if scratch else output,
                        scheduler="airflow",
                        # Re-running into a populated dags/ folder is the normal use, and a
                        # file there that forge did not write is someone's own.
                        overwrite=True,
                        keep_others=not force,
                        env=getattr(args, "env", None),
                        dag_env=None,
                        dag_contract_path=getattr(args, "contract_path", None),
                        dag_id=getattr(args, "dag_id", None),
                        dag_schedule=getattr(args, "dag_schedule", None),
                        list_schedulers=False,
                        verbose=getattr(args, "verbose", False),
                    ),
                    logger,
                )
            if code == 0 and scratch is not None:
                dags = sorted(scratch.rglob("*.py"))
                if not dags:  # nothing to schedule: generate schedule said so
                    return code
                if len(dags) != 1:
                    raise CLIError(
                        2,
                        "generate_airflow_output_not_a_file",
                        {
                            "output": output,
                            "dags": len(dags),
                            "hint": f"this contract renders {len(dags)} DAG files; "
                            "pass an output directory to -o",
                        },
                    )
                if output:
                    if not force:
                        from fluid_build.schedulers._whose_file import refuse_the_place_of_another

                        target = Path(output)
                        generate_schedule.refuse_files_of_others([target])
                        source = dags[0].read_text(encoding="utf-8")
                        refuse_the_place_of_another(
                            target.parent,
                            {target.name: source},
                            place="another file with -o",
                            named_by_hand=True,
                            can_force=True,
                        )
                    Path(output).parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(dags[0]), output)
                    info(logger, f"DAG written to: {output}")
                else:
                    sys.stdout.write(dags[0].read_text(encoding="utf-8"))
            return code
        finally:
            if scratch is not None:
                shutil.rmtree(scratch, ignore_errors=True)
    except CLIError as e:
        error(logger, f"❌ {e.event}: {e.context}")
        return e.exit_code
    except (OSError, ValueError) as e:  # a ValueError: the file is another contract's
        error(logger, f"❌ Could not write the DAG: {e}")
        return 1
