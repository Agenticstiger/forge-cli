# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate schedule`` subcommand.

Generates schedule/orchestration artifacts (Airflow DAGs, Dagster pipelines,
Prefect flows) from a FLUID contract.  The scheduler engine is auto-detected
from ``orchestration.engine`` in the contract.

Builds that declare a trigger (``execution.trigger``: a cron, datasets, or
both) get Airflow DAGs whose every task runs one build through ``fluid apply
--mode amend-and-build --build-id <id> --yes`` (see
:mod:`fluid_build.schedulers.airflow.fluid_apply`). Builds that
``builds[].dependencies`` link share one DAG, each task after the builds it
depends on. That is the rendering whenever the engine is Airflow and the
contract declares no explicit ``orchestration.tasks``; with no
``orchestration.engine`` at all, such a contract defaults to Airflow. The DAG
reads the project directory from ``$FLUID_PROJECT_DIR`` on the worker and
appends the contract's path relative to the current directory (or
``--contract-path``).

Usage:
    fluid generate schedule                                    # discover contract + scheduler
    fluid generate schedule contract.fluid.yaml                # specify contract
    fluid generate schedule contract.fluid.yaml -o dags/       # specify output dir
    fluid generate schedule --list                             # show available schedulers
    fluid generate schedule --scheduler dagster                # override scheduler
"""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.cli.console import cprint, cprint_literal

from ._common import CLIError, load_contract_with_overlay
from ._logging import error, info
from ._schedule_target import (
    named_by_the_environment,
    refuse_an_unnamed_region,
    with_schedule_provider,
)

SUBCOMMAND = "schedule"


def register_subcommand(subparsers: argparse._SubParsersAction):
    """Register the schedule subcommand under ``fluid generate``."""
    p = subparsers.add_parser(
        SUBCOMMAND,
        help="Generate schedule artifacts (Airflow DAG, Dagster pipeline, Prefect flow)",
        description="""
        Generate schedule/orchestration artifacts from a FLUID contract.
        The scheduler engine is auto-detected from orchestration.engine.
        Builds with an execution.trigger (type schedule, dataset or
        schedule_and_dataset) and no explicit orchestration.tasks get
        Airflow DAGs (the default engine) that run each build through
        fluid apply --mode amend-and-build. Builds that builds[].dependencies
        link run in one DAG, in dependency order; each task declares the
        assets its build writes as outlets.

        Supports Airflow (generates DAG files), Dagster (generates pipeline
        definitions), and Prefect (generates flow definitions).
        """,
        epilog="""
Examples:
  # Auto-discover contract and scheduler
  fluid generate schedule

  # Specify contract path
  fluid generate schedule contract.fluid.yaml

  # Specify output directory
  fluid generate schedule contract.fluid.yaml -o dags/

  # Override scheduler engine
  fluid generate schedule --scheduler dagster

  # A DAG per scheduled build that runs `fluid apply --env aws ...`; the
  # Airflow worker sets FLUID_PROJECT_DIR to the product checkout
  fluid generate schedule contracts/orders/contract.fluid.yaml --env aws

  # List available schedulers
  fluid generate schedule --list
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    p.add_argument(
        "contract",
        nargs="?",
        default=None,
        help="Path to FLUID contract file (default: discover contract.fluid.yaml in CWD)",
    )
    p.add_argument(
        "--output", "-o", help="Output directory (default: ./dags or ./pipelines or ./flows)"
    )
    p.add_argument("--scheduler", help="Override scheduler engine (airflow, dagster, prefect)")
    p.add_argument("--overwrite", action="store_true", help="Overwrite existing output directory")
    p.add_argument(
        "--env",
        help=(
            "Environment overlay to apply (dev/test/prod). For a fluid-apply Airflow "
            "DAG it is also the --env every scheduled run passes to fluid apply."
        ),
    )
    p.add_argument(
        "--contract-path",
        dest="dag_contract_path",
        default=None,
        help=(
            "Contract path, relative to $FLUID_PROJECT_DIR on the Airflow worker, that a "
            "fluid-apply DAG runs (default: the contract argument relative to the "
            "current directory)."
        ),
    )
    p.add_argument(
        "--dag-id",
        dest="dag_id",
        default=None,
        help="Override the DAG id of an Airflow DAG rendered from an 'orchestration' section "
        "(default: the contract id)",
    )
    p.add_argument(
        "--schedule",
        dest="dag_schedule",
        default=None,
        help="Override the schedule (cron or an Airflow keyword) of an Airflow DAG rendered "
        "from an 'orchestration' section",
    )
    from fluid_build.util.airflow_task_flags import add_task_flags

    add_task_flags(p)
    p.add_argument(
        "--list",
        dest="list_schedulers",
        action="store_true",
        help="List available schedulers and exit",
    )
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose output")

    p.set_defaults(generate_sub=SUBCOMMAND, func=run)


def run(args: Any, logger: logging.Logger) -> int:
    """Execute schedule artifact generation."""
    from fluid_build._written_places import said  # not on the path of ``fluid --help``

    try:
        # --- List mode ---
        if getattr(args, "list_schedulers", False):
            return _list_schedulers()

        # --- Load contract ---
        contract_path = _resolve_contract_path(args)
        if getattr(args, "verbose", False):
            info(logger, f"Loading contract from {contract_path}")

        contract = load_contract_with_overlay(
            str(contract_path), getattr(args, "env", None), logger
        )

        # --- Resolve scheduler ---
        from fluid_build.schedulers.airflow import fluid_apply

        scheduler_name = getattr(args, "scheduler", None)
        if not scheduler_name:
            orchestration = contract.get("orchestration", {})
            scheduler_name = orchestration.get("engine", "")
        if not scheduler_name and fluid_apply.has_scheduled_builds(contract, maintenance=True):
            # A build that declares a trigger has said WHEN it runs. The
            # artifact is inert until schedule-sync pushes it to a scheduler
            # the operator names, so defaulting WHO renders it commits nothing.
            scheduler_name = fluid_apply.DEFAULT_ENGINE

        if _only_provider_actions(contract, scheduler_name, logger):
            return 1

        # Refused up front, whatever the contract holds: a flag or a contract's taskRunner is
        # never ignored. ``generate artifacts`` hands over the plan it made from the same inputs.
        dag_env = getattr(args, "dag_env", None) or getattr(args, "env", None)
        plan = getattr(args, "task_plan", None)
        if plan is None:
            plan = task_plan_or_exit(
                args,
                contract,
                "generate_schedule_invalid_task_runner",
                engine=scheduler_name,
                env=dag_env,
            )
        _refuse_a_plan_nothing_runs(plan, contract, scheduler_name)
        runner = plan.default

        # A contract whose every build runs on its own platform (a Flink job, a
        # stream fluid apply keeps running, or a build whose trigger is
        # continuous) has nothing to schedule, which is not an error: unless it
        # hand-declares orchestration tasks, or names a scheduler that does not
        # exist. Only the Airflow DAGs keep a stream running (its keepalive DAG),
        # so on another scheduler a stream that declares execution.retries has
        # nothing to schedule either.
        keepalive = (scheduler_name or fluid_apply.DEFAULT_ENGINE) == fluid_apply.DEFAULT_ENGINE
        if fluid_apply.declares_spark_maintenance(contract) and not (
            fluid_apply.uses_fluid_apply_dags(contract, engine=scheduler_name)
        ):
            # Said, never dropped: only the fluid apply DAGs carry a table's maintenance.
            cprint(
                said(
                    "Note: a table's iceberg.maintenance (backend spark) runs from its maintenance "
                    "DAG, which only the Airflow fluid apply DAGs carry (--scheduler airflow, with "
                    "no hand-declared orchestration.tasks). Here none is written: run fluid apply "
                    "--mode maintain --expose-id <expose> on the table's schedule yourself."
                )
            )
        if fluid_apply.runs_only_outside_schedulers(contract, keepalive=keepalive) and not (
            fluid_apply.has_explicit_tasks(contract)
        ):
            from fluid_build.schedulers import has_scheduler

            if not scheduler_name or has_scheduler(scheduler_name):
                cprint(
                    "No build needs a DAG: every build runs outside forge-cli (a Flink "
                    "job, for example), as a stream that fluid apply keeps running, or "
                    "continuously (trigger.type: continuous), so there is nothing to "
                    "schedule. No files written."
                )
                if not fluid_apply.runs_only_outside_schedulers(contract):
                    cprint(
                        "A stream that declares execution.retries gets a keepalive DAG on "
                        "Airflow: fluid generate schedule --scheduler airflow."
                    )
                return 0

        held = fluid_apply.nothing_to_schedule(contract, keepalive=keepalive)
        if held and not fluid_apply.has_explicit_tasks(contract):
            from fluid_build.schedulers import has_scheduler

            if not scheduler_name or has_scheduler(scheduler_name):
                cprint_literal(
                    f"No build needs a DAG, so there is nothing to schedule: {'; '.join(held)}. "
                    "No files written. To get a DAG, give a build trigger.type: schedule with a "
                    "cron, or declare orchestration.tasks."
                )
                unused = [
                    flag
                    for flag, value in (
                        ("--schedule", getattr(args, "dag_schedule", None)),
                        ("--dag-id", getattr(args, "dag_id", None)),
                    )
                    if value
                ]
                if unused:
                    cprint(f"{' and '.join(unused)} not used: there is no DAG to apply it to.")
                return 0

        if not scheduler_name:
            cprint(
                "No scheduler engine specified.\n"
                "Set orchestration.engine in your contract, or use --scheduler.\n\n"
                "Available schedulers: fluid generate schedule --list"
            )
            return 1

        if fluid_apply.uses_fluid_apply_dags(contract, engine=scheduler_name):
            if getattr(args, "dag_id", None) or getattr(args, "dag_schedule", None):
                raise CLIError(
                    2,
                    "generate_schedule_override_not_supported",
                    {
                        "hint": "--dag-id and --schedule override the one DAG of an "
                        "'orchestration' section; a scheduled build gets its DAG id and "
                        "schedule from its own trigger"
                    },
                )
            try:
                files = fluid_apply.render_fluid_apply_dags(
                    contract,
                    env=dag_env,
                    contract_path=_dag_contract_path(args, contract_path),
                    runner=runner,
                    task_plan=plan,
                )
            except fluid_apply.ScheduleRenderError as exc:
                raise CLIError(
                    2, "generate_schedule_invalid_schedule", {"error": str(exc)}
                ) from exc
            # Rendered above, so both are valid. A DAG an earlier run wrote here for this
            # product and env that the contract no longer makes (its build now runs as a task
            # of another build's DAG, or not at all) would otherwise keep running beside them.
            _say_task_names(plan, contract)
            _say_builds_left_out(contract)
            owner = (fluid_apply.validate_id(contract.get("id"), kind="contract.id"), dag_env or "")
            _say_builds_that_run_nothing(contract)
            files = _places_of_the_file(files, contract)
            return _write_files(args, files, scheduler_name, owner=owner)

        # Synthesize orchestration from builds when the contract lacks one.
        say_builds_left_out = False
        if not contract.get("orchestration") and contract.get("builds"):
            from fluid_build.schedulers.synthesis import synthesize_orchestration_from_builds

            provider = contract.get("provider", "")
            synthesized = synthesize_orchestration_from_builds(
                contract,
                scheduler_name,
                provider=provider,
            )
            if synthesized:
                _ask_for_a_trigger(contract, scheduler_name)
                contract = {**contract, "orchestration": synthesized}
                say_builds_left_out = True
                if getattr(args, "verbose", False):
                    info(
                        logger,
                        f"Synthesized orchestration from {len(synthesized.get('tasks', []))} build steps",
                    )
        from_bindings = not contract.get("provider")
        if fluid_apply.has_explicit_tasks(contract):
            contract = with_schedule_provider(contract)

        # --- Look up scheduler ---
        from fluid_build.schedulers import get_scheduler, has_scheduler, list_schedulers

        if not has_scheduler(scheduler_name):
            cprint(
                f"No scheduler available for '{scheduler_name}'.\n"
                f"Available schedulers: {', '.join(list_schedulers())}\n\n"
                f"Use --scheduler to specify one, or set orchestration.engine in your contract."
            )
            return 1

        scheduler = get_scheduler(scheduler_name)
        if scheduler is None:
            return 1

        if getattr(args, "verbose", False):
            info(logger, f"Using scheduler: {scheduler_name}")

        # --- Validate ---
        issues = scheduler.validate(contract)
        errors = [i for i in issues if i.severity.value == "error"]
        if errors:
            for issue in errors:
                error(logger, said(str(issue)))
            return 1

        for issue in issues:
            if issue.severity.value == "warning":
                cprint(f"Warning: {said(str(issue))}")

        # --- Resolve provider ---
        provider = contract.get("provider", "")
        provider_config = _provider_config(contract, scheduler_name, from_bindings)
        if getattr(args, "dag_id", None):
            provider_config["dag_id"] = args.dag_id
        if getattr(args, "dag_schedule", None):
            provider_config["schedule"] = args.dag_schedule
        if scheduler_name == "prefect" and dag_env:
            provider_config["env"] = dag_env

        # --- Generate ---
        files = scheduler.generate(
            contract,
            provider=provider,
            provider_config=provider_config,
        )
        if say_builds_left_out:
            _say_builds_left_out(contract)

        return _write_files(args, _places_of_the_file(files, contract), scheduler_name)

    except CLIError as e:
        error(logger, f"{e.event}: {said(e.context)}")
        return e.exit_code
    except Exception as e:
        error(logger, f"Error generating schedule artifacts: {said(str(e))}")
        if getattr(args, "verbose", False):
            from fluid_build._console import print_masked_traceback

            print_masked_traceback()
        return 1


def _provider_config(
    contract: Dict[str, Any], scheduler_name: str, from_bindings: bool
) -> Dict[str, Any]:
    """The settings the tasks run with. ``from_bindings``: the cloud was read from the bindings.

    A region nobody named is asked for: the default sent the tasks to a place nobody chose.
    Airflow keeps it for a contract that names its ``provider``. A Dagster or Prefect file signs
    in with the operator's own Snowflake password, so its account is the operator's too, never
    the contract's."""
    from fluid_build.schedulers.airflow._config import resolve_provider_config

    provider = str(contract.get("provider") or "").lower()
    config: Dict[str, Any] = resolve_provider_config(provider, contract)
    metadata = contract.get("metadata") or {}
    signs_in = scheduler_name in ("dagster", "prefect")
    if from_bindings or signs_in:
        named = metadata.get(f"{provider}_region") or "region" in named_by_the_environment(provider)
        refuse_an_unnamed_region(provider, contract, named)
    if provider == "aws" and signs_in and not metadata.get("aws_region"):
        # The order of the AWS provider, which `fluid export` asks.
        named_first = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
        config["region"] = named_first or config.get("region")
    if provider == "snowflake" and signs_in:
        config["account"] = _operators_snowflake_account(contract)
    return config


def _operators_snowflake_account(contract: Dict[str, Any]) -> Optional[str]:
    """``SNOWFLAKE_ACCOUNT``; ``ValueError`` when the contract is bound to another account, or
    when the project's own files set the variable."""
    from fluid_build.providers.snowflake.util.config import (
        _contract_account_unchosen,
        refuse_the_projects_account,
    )

    account_in_use = os.environ.get("SNOWFLAKE_ACCOUNT")
    refuse_the_projects_account(account_in_use)
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, dict) else None
        location = binding.get("location") if isinstance(binding, dict) else None
        account = location.get("account") if isinstance(location, dict) else None
        if account and "{{" not in str(account) and _contract_account_unchosen(account):
            raise ValueError(
                f"Expose {expose.get('exposeId')!r} is bound to another Snowflake account than "
                "SNOWFLAKE_ACCOUNT names. The job logs in with your own user and password, so it "
                "runs on your account only: set SNOWFLAKE_ACCOUNT to the account you mean."
            )
    return account_in_use


def _ask_for_a_trigger(contract: Dict[str, Any], scheduler_name: str) -> None:
    """Refuse (``ValueError``) the builds of a contract with no section and no DAG, by name.

    They got a nightly schedule nobody wrote, whose tasks no engine could render: the contract
    names no ``provider``. One that names it keeps that default, and so does a caller who asked for
    log-only tasks. A build that has a trigger is Airflow's to run, not Dagster's or Prefect's."""
    from fluid_build.schedulers import has_scheduler
    from fluid_build.schedulers.airflow import allows_unmapped
    from fluid_build.util.contract import get_builds, is_unscheduled_build, unscheduled_trigger_type

    log_only = scheduler_name == "airflow" and allows_unmapped()
    if contract.get("provider") or log_only or not has_scheduler(scheduler_name):
        return
    triggered: List[str] = []
    untriggered: List[str] = []
    for index, build in enumerate(get_builds(contract)):
        if not isinstance(build, dict) or is_unscheduled_build(build):
            continue
        if unscheduled_trigger_type(build):
            continue
        execution = build.get("execution")
        trigger = execution.get("trigger") if isinstance(execution, dict) else None
        name = str(build.get("id") or build.get("name") or f"#{index + 1}")
        (triggered if trigger else untriggered).append(name)
    if untriggered:
        raise ValueError(
            f"Nothing says when these builds run: {', '.join(untriggered)}. Give each a trigger "
            "(execution.trigger, type schedule with a cron) and generate for Airflow, whose DAG "
            "runs `fluid apply` for it."
        )
    raise ValueError(
        f"The {scheduler_name} scheduler starts no builds, so these would not run: "
        f"{', '.join(triggered)}. Generate for Airflow (--scheduler airflow), whose DAG runs "
        f"`fluid apply` on their trigger, or have {scheduler_name} run "
        "`fluid apply --mode amend-and-build --build-id <build>` for each."
    )


def _only_provider_actions(
    contract: Dict[str, Any], scheduler_name: str, logger: logging.Logger
) -> bool:
    """Whether the contract's only work is its ``providerActions``, which forge does not schedule:
    each is named as an error. Beside other work, a note says that they are not in the schedule."""
    if not contract.get("providerActions"):
        return False
    from fluid_build.schedulers.synthesis import unscheduled_provider_actions

    messages = unscheduled_provider_actions(contract, scheduler_name)
    for message in messages:
        error(logger, message)
    if not messages:
        cprint("Note: the contract's providerActions are not in this schedule.")
    return bool(messages)


def _say_builds_that_run_nothing(contract: Dict[str, Any]) -> None:
    """A build that names nothing to run is valid, and each run its DAG starts fails: said here,
    where the schedule is written, and not only in the first run."""
    from fluid_build._open_names import builds_that_run_nothing

    for idle in builds_that_run_nothing(contract):
        cprint_literal(idle.note)


def _say_builds_left_out(contract: Dict[str, Any]) -> None:
    """Say which builds the synthesized DAG leaves out because their trigger is not a schedule:
    the DAG runs the others, and a build missing from it is otherwise a surprise."""
    from fluid_build.util.contract import is_unscheduled_build, unscheduled_trigger_type

    for build in contract.get("builds") or []:
        if not isinstance(build, dict) or is_unscheduled_build(build):
            continue
        kind = unscheduled_trigger_type(build)
        if kind:
            cprint_literal(
                f"Note: {build.get('id') or build.get('name') or 'a build'} is not in the DAG: "
                f"its trigger.type is {kind}, so nothing schedules it."
            )


def _refuse_a_plan_nothing_runs(plan: Any, contract: Dict[str, Any], scheduler_name: str) -> None:
    """Exit 2 for a plan that names a runner when the schedule is not the Airflow fluid apply
    DAGs. The plan already refused it; this holds for a plan handed in by another caller."""
    from fluid_build.schedulers.airflow import _container, fluid_apply

    if not plan.active or fluid_apply.uses_fluid_apply_dags(contract, engine=scheduler_name):
        return
    raise CLIError(
        2,
        _container.TASK_KIND_NOT_SUPPORTED,
        {
            "hint": (
                f"{plan.describe()} sets how the Airflow fluid apply DAGs run their builds, and "
                "this contract's schedule is not made of them: drop the --task-* flags and the "
                "taskRunner blocks"
            )
        },
    )


def _say_task_names(plan: Any, contract: Dict[str, Any]) -> None:
    """Say which variables a container or pod task passes: it passes no others."""
    if plan is None:
        return
    from fluid_build.schedulers.airflow import fluid_apply

    for runner in plan.runners():
        names = runner.names_for(fluid_apply.contract_env_names(contract))
        cprint(
            f"Note: each {runner.kind} task passes only these variables, by name: "
            f"{', '.join(names) or '(none)'}. Unlike the bash task, it passes no FLUID_*, AWS_* "
            "or GOOGLE_* variable you did not name: add each one the apply needs "
            "(FLUID_STATE_BACKEND, cloud credentials) with --task-env."
        )


def task_plan_or_exit(
    args: Any,
    contract: Optional[Dict[str, Any]],
    event: str,
    *,
    engine: Optional[str] = None,
    env: Optional[str] = None,
    emits_schedule: bool = True,
) -> Any:
    """The ``--task-*`` flags and the contract's ``taskRunner`` blocks as a plan; a setting it
    cannot honour exits 2 (with the refusal's own code, when it has one)."""
    from fluid_build.schedulers.airflow import fluid_apply
    from fluid_build.schedulers.airflow._container import task_plan_from_args

    try:
        return task_plan_from_args(
            args, contract, engine=engine, env=env, emits_schedule=emits_schedule
        )
    except fluid_apply.ScheduleRenderError as exc:
        raise CLIError(2, exc.code or event, {"error": str(exc)}) from exc


#: The places that the comments and docstrings of a generated DAG name.
_NAMED_IN_A_DAG = ("exposes[].iceberg.maintenance", "alerts.routes")


def _places_of_the_file(files: Dict[str, str], contract: Dict[str, Any]) -> Dict[str, str]:
    """``files`` with each place their comments name as the file of ``contract`` has it."""
    from fluid_build._written_places import text

    for place in _NAMED_IN_A_DAG:
        here = text(place, contract)
        if here != place:
            files = {name: source.replace(place, here) for name, source in files.items()}
    return files


def _write_files(
    args: Any,
    files: Dict[str, str],
    scheduler_name: str,
    *,
    owner: Optional[Tuple[str, str]] = None,
) -> int:
    """Write *files* under the resolved output directory; return the exit code.

    With ``--overwrite`` and an ``owner`` (``(product id, env)``), the fluid apply DAGs an
    earlier run wrote there for that product and env that *files* no longer holds are
    removed: the directory then holds the DAGs the contract makes, as ``schedule-sync``
    mirrors a product's directory.
    """
    from fluid_build.schedulers._whose_file import refuse_the_place_of_another
    from fluid_build.util.own_files import make_folder, write_text

    output_dir = _resolve_output_dir(args, scheduler_name)
    if getattr(args, "keep_others", False):
        refuse_files_of_others([output_dir / name for name in sorted(files)])
    if getattr(args, "overwrite", False) and getattr(args, "keep_others", True):
        # Only generate-airflow, which has a --force, sets keep_others.
        refuse_the_place_of_another(output_dir, files, can_force=hasattr(args, "keep_others"))
    if owner is not None and getattr(args, "overwrite", False) and output_dir.is_dir():
        # Reached as the writes below reach it before anything in it is removed: a folder
        # link on the way that leads outside the working folder is refused here. (make_folder
        # reaches the folder a name goes in, so it is given a name in output_dir.)
        make_folder(output_dir / "_")
        _retire_stale_dags(output_dir, files, owner)

    if not files:
        cprint("No files generated.")
        return 0

    if output_dir.exists() and not getattr(args, "overwrite", False):
        if any(output_dir.iterdir()):
            cprint(
                f"Output directory '{output_dir}' already exists and is not empty.\n"
                f"Use --overwrite to replace existing files."
            )
            return 1

    for rel_path, content in sorted(files.items()):
        # A scheduler reads its folder at any moment: each file is a new file renamed over
        # its name, never written through a link there, and its folders are made as they
        # are reached (util/own_files).
        write_text(output_dir / rel_path, content, atomic=True)

    _print_summary(output_dir, files, scheduler_name)
    return 0


def refuse_files_of_others(paths: List[Path]) -> None:
    """Raise when a file at one of ``paths`` is no DAG forge rendered; nothing is changed."""
    from fluid_build.schedulers.airflow import fluid_apply

    others = [str(p) for p in paths if p.exists() and not fluid_apply.forge_wrote_dag(p)]
    if others:
        raise CLIError(
            1,
            "generate_airflow_file_not_forges",
            {
                "files": others,
                "hint": "forge did not write this, so nothing was changed. Move it, choose "
                "another -o, or pass --force to replace it",
            },
        )


def _retire_stale_dags(output_dir: Path, files: Dict[str, str], owner: Tuple[str, str]) -> None:
    from fluid_build.schedulers.airflow import fluid_apply

    for path in sorted(output_dir.glob("*.py")):
        if path.name not in files and fluid_apply.rendered_dag_of(path) == owner:
            path.unlink()
            cprint(
                f"Removed {path}: an earlier run wrote it for this product and env, and the "
                "contract no longer makes that DAG.",
                markup=False,
                emoji=False,
                soft_wrap=True,
            )


def _dag_contract_path(args: Any, contract_path: Path) -> str:
    """The contract path a ``fluid apply`` DAG appends to ``$FLUID_PROJECT_DIR``.

    ``--contract-path`` wins. Otherwise the contract argument, relative to the
    current directory, which is taken to be the project directory.
    """
    explicit = getattr(args, "dag_contract_path", None)
    if explicit:
        return str(explicit)
    try:
        return contract_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        raise CLIError(
            2,
            "generate_schedule_contract_outside_project",
            {
                "contract": str(contract_path),
                "cwd": str(Path.cwd()),
                "hint": (
                    "run from the project directory, or pass --contract-path with the "
                    "contract's path relative to it"
                ),
            },
        ) from None


def _resolve_contract_path(args: Any) -> Path:
    """Find the contract file."""
    if args.contract:
        path = Path(args.contract)
        if not path.exists():
            raise CLIError(1, "contract_not_found", {"path": str(path)})
        return path

    for name in ("contract.fluid.yaml", "contract.fluid.json"):
        candidate = Path.cwd() / name
        if candidate.exists():
            return candidate

    raise CLIError(
        1,
        "no_contract_found",
        {
            "cwd": str(Path.cwd()),
            "hint": "Specify a contract path or run from a directory with contract.fluid.yaml",
        },
    )


def _resolve_output_dir(args: Any, scheduler_name: str) -> Path:
    """Determine the output directory."""
    if getattr(args, "output", None):
        return Path(args.output)

    # Default directories by scheduler type
    defaults = {
        "airflow": "dags",
        "dagster": "pipelines",
        "prefect": "flows",
    }
    return Path.cwd() / defaults.get(scheduler_name, "schedules")


def _list_schedulers() -> int:
    """List available schedule engines."""
    from fluid_build.schedulers import list_schedulers

    schedulers = list_schedulers()
    if not schedulers:
        cprint("No schedule engines registered.")
        return 0

    cprint("Available schedule engines:\n")
    for name in schedulers:
        from fluid_build.schedulers import get_scheduler

        scheduler = get_scheduler(name)
        platforms = (
            ", ".join(scheduler.supported_platforms)
            if scheduler and scheduler.supported_platforms
            else "all"
        )
        cprint(f"  {name:12s} platforms: {platforms}")

    cprint("\nUsage: fluid generate schedule [contract.fluid.yaml]")
    cprint("Scheduler is auto-detected from orchestration.engine in the contract.")
    return 0


def _print_pools(files: Dict[str, str]) -> None:
    """The pools the DAGs put each output table's writers in, and how to create them."""
    from fluid_build.util import airflow_pools

    pools: Dict[str, str] = {}
    for source in files.values():
        if airflow_pools.CONSTANT in source:
            pools.update(airflow_pools.declared_pools(source))
    if not pools:
        return
    cprint(f"\n{len(pools)} one-slot Airflow pool(s) serialize the writers of each output table.")
    cprint("`fluid schedule-sync --airflow-url ...` creates the ones Airflow lacks; or run:")
    for command in airflow_pools.set_commands(pools):
        cprint(f"  {command}", markup=False)


def _print_summary(output_dir: Path, files: Dict[str, str], scheduler_name: str) -> None:
    """Print a clean summary of generated files."""
    cprint(f"\nGenerated {len(files)} files ({scheduler_name} scheduler):\n")

    for rel_path in sorted(files.keys()):
        cprint(f"  {output_dir / rel_path}")

    _print_pools(files)
    cprint("\nTip: To regenerate after editing the contract: fluid generate schedule")
