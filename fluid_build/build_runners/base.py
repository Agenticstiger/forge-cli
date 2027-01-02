# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Shared base for build_runners: constants, helpers, and the top-level
``run_builds_from_args`` dispatcher.

This module is the runtime-execution counterpart of
``fluid_build.engines.*`` (which generates dbt/SQL project files at
``fluid generate speed-transformation`` time). See
``fluid_build/engines/__init__.py`` for the generation-side framework.

``cli/apply.py`` calls :func:`run_builds_from_args` directly under
``--mode amend-and-build``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from fluid_build._console import cprint, cprint_literal, literal_error_text, one_line, success
from fluid_build._console import error as console_error
from fluid_build._contract_loader import (
    CLIError,
    applied_input_folder,
    contract_for_engines,
    load_contract_with_overlay,
)
from fluid_build._errors import doc_url, spell
from fluid_build._written_places import said
from fluid_build.util.binding_paths import ENV_PLACEHOLDER_RE, resolve_env_placeholders
from fluid_build.util.contract import (
    SCHEDULER_TRIGGER_TYPES,
    code_language_refusal,
    describe_externally_run_build,
    is_continuous_build,
    is_databricks_job_build,
    is_externally_run_build,
    is_lakeflow_build,
    is_spark_job_build,
)

LOG = logging.getLogger("fluid.build_runners")

# ``{{ env.NAME }}`` placeholder substitution — resolved against
# ``os.environ`` at run time. Used by both the dbt profile generator and
# the dbt command builder to expand author-supplied vars/resources
# references.
# The pattern itself lives in fluid_build/util/binding_paths.py, shared with
# the readers of a landed file (verify, diff, the local provider).

# Used by the dbt command-log renderer to decide whether the value of an
# ``-e KEY=VALUE`` pair should be redacted. A structural hack: if the KEY
# looks sensitive (password/token/etc.), the value is replaced with
# ``<redacted>`` before being printed. Keep this in sync with the module
# that owns the renderer (``build_runners.dbt.runner._render_command_for_log``).
SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?i)(password|passphrase|secret|token|api[_-]?key|private[_-]?key|credential|auth)"
)


def _resolve_env_placeholders(value: Any) -> Any:
    """Resolve ``{{ env.NAME }}`` placeholders against the current environment.

    Recurses into lists and dicts. Non-string/list/dict values are returned
    unchanged. A variable that is unset or empty is an error
    (:class:`~fluid_build.util.env_templates.EnvTemplateError`, naming every one):
    a build never runs against a bucket, a host or a path with a name missing.
    The secret policy renders the contract as written the same way
    (``util.binding_paths.resolve_env_placeholders``) to trace a host.
    """
    return resolve_env_placeholders(value)


def is_dbt_build(build: Dict[str, Any]) -> bool:
    """Return True when a build should execute as a dbt project.

    Accepts ``dbt`` plus any ``dbt-<adapter>`` variant (``dbt-bigquery``,
    ``dbt-snowflake``, ``dbt-redshift``, ``dbt-postgres``, ``dbt-duckdb``, …).
    The adapter is selected by dbt itself from ``profiles.yml``; the engine
    name just routes the build into the dbt execute path here.
    """
    engine = (build.get("engine") or "").strip().lower()
    return engine == "dbt" or engine.startswith("dbt-")


def _record_run_elsewhere(build_id: str, report: Any) -> None:
    """Record a build its own platform runs: skipped, ``reason: runs_outside_forge``."""
    if report is not None:
        report.record_build(build_id=build_id, status="skipped", reason="runs_outside_forge")


def _report_externally_run_build(
    build: Dict[str, Any], build_id: str, report: Any, contract: Dict[str, Any]
) -> None:
    """Say that a build runs on its own platform; it is not run here.

    A Flink job runs on the Flink Kubernetes Operator, a Flink SQL Gateway or AWS Managed Service
    for Apache Flink. forge-cli has no runner for it, and its SQL is not
    DuckDB's or a warehouse's. The summary counts it on its own line, apart
    from skips; the run report, whose statuses are succeeded, failed and
    skipped, records it as skipped with ``reason: runs_outside_forge``.

    A build that opts in with ``parameters.flink``, in a ``contract`` whose
    schema has the managed lane, is reported as deployed by ``fluid apply``.
    """
    from fluid_build.streaming.compiler import lane_config

    cfg = lane_config(contract, build)
    if cfg is not None:
        where = (
            "through a Flink SQL Gateway"
            if cfg.get("management") == "session"
            else "on the Flink Operator"
        )
        _show(
            f"\nBuild '{one_line(build_id)}' is managed by fluid apply {one_line(where)}; "
            "no local or batch execution is performed."
        )
        _record_run_elsewhere(build_id, report)
        return
    platform = embedded_sql_platform(build) or "its own platform"
    _show(
        f"\n⏭️  Build '{one_line(build_id)}' - {one_line(describe_externally_run_build(build))} runs on "
        f"{one_line(platform)}, outside forge-cli; there is nothing for forge-cli to run."
    )
    _record_run_elsewhere(build_id, report)


def _report_databricks_job_build(
    contract: Dict[str, Any], build: Dict[str, Any], build_id: str, report: Any
) -> None:
    """Say that a dbt build runs in its Databricks workspace, as a job; not here.

    ``fluid apply`` provisions the job through OpenTofu
    (``iac/providers/databricks_jobs.py``) and Databricks runs dbt on the job's
    trigger, so a local run would be a second, unscheduled copy of it. Said when
    no apply in this process provisioned the job, and for a continuous job, which
    Databricks keeps running (a ``-and-build`` apply starts any other one:
    ``_databricks_job_run.py``). Counted and recorded as
    :func:`_report_externally_run_build` counts a Flink job.
    """
    from fluid_build.iac.providers import databricks_names as names
    from fluid_build.iac.providers.databricks_jobs import job_build_id, job_product

    name = names.build_name(
        job_product(contract), job_build_id(contract, build), names.build_target(contract, build)
    )
    if is_continuous_build(build):
        how = "continuously; Databricks keeps it running, so fluid apply starts no run of it."
    else:
        how = (
            "on its trigger (fluid apply provisions it). An apply to databricks with --mode "
            "amend-and-build starts a run now and waits for it; so do the job's page and: "
            "databricks jobs run-now <job id>."
        )
    _show(
        f"\n⏭️  Build '{one_line(build_id)}' - dbt runs in the Databricks workspace as job '{one_line(name)}' {one_line(how)}"
    )
    _record_run_elsewhere(build_id, report)


def _databricks_job_build(
    contract: Dict[str, Any],
    build: Dict[str, Any],
    report: Any,
    databricks_jobs: Optional[Dict[str, Any]],
    args: argparse.Namespace,
) -> Optional[int]:
    """Run a dbt build that runs as a Databricks job: its exit code, or ``None`` when
    Databricks runs it on its own (no apply here provisioned it, or it is continuous).

    A build that writes no Databricks table has no job, and fails. With the jobs the
    provisioning apply handed over, a run of the build's job starts now and is waited
    for (``_databricks_job_run.run_job_build``).
    """
    build_id = build.get("id", "unknown")
    if not _writes_a_databricks_table(contract, build):
        # No Databricks table: no plugin provisions its job, so nothing would run it.
        return _refuse_unprovisioned_databricks_build(build_id)
    if databricks_jobs is None or is_continuous_build(build):
        _report_databricks_job_build(contract, build, build_id, report)
        return None
    from ._databricks_job_run import run_job_build

    return run_job_build(
        contract, build, databricks_jobs, dry_run=args.dry_run, mode=getattr(args, "mode", None)
    )


def _lakeflow_build(
    contract: Dict[str, Any],
    build: Dict[str, Any],
    report: Any,
    databricks_pipelines: Optional[Dict[str, Any]],
    args: argparse.Namespace,
) -> Optional[int]:
    """Run a lakeflow build (``_databricks_pipeline_run.run_pipeline_build``): a triggered one
    gets an update, waited for; a continuous one, which Databricks keeps running, only its
    tags. Its exit code, or ``None`` when Databricks runs it on its own: no apply here
    provisioned it, or a continuous one's tags were set."""
    build_id = build.get("id", "unknown")
    continuous = is_continuous_build(build)
    if databricks_pipelines is None:
        from fluid_build.iac.providers import databricks_names as names
        from fluid_build.iac.providers.databricks_jobs import job_build_id, job_product

        name = names.build_name(
            job_product(contract),
            job_build_id(contract, build),
            names.build_target(contract, build, table=True),
        )
        how = (
            "continuously; Databricks keeps it running, so fluid apply starts no update of it."
            if continuous
            else "(fluid apply provisions it). An apply to databricks with --mode "
            "amend-and-build starts an update now and waits for it; so does the pipeline's page."
        )
        _show(
            f"\n⏭️  Build '{one_line(build_id)}' - runs in the Databricks workspace as Lakeflow pipeline "
            f"'{one_line(name)}' {one_line(how)}"
        )
        _record_run_elsewhere(build_id, report)
        return None
    from fluid_build.iac.source import source_contract_file

    from ._databricks_pipeline_run import run_pipeline_build

    result = run_pipeline_build(
        contract,
        build,
        databricks_pipelines,
        dry_run=args.dry_run,
        mode=getattr(args, "mode", None),
        contract_file=source_contract_file(getattr(args, "contract", None)),
    )
    if continuous and result == 0:
        _record_run_elsewhere(build_id, report)
        return None
    return result


def _writes_a_databricks_table(contract: Dict[str, Any], build: Dict[str, Any]) -> bool:
    """True when ``build`` writes a Databricks-bound expose, so the Databricks plugin
    provisions its job (``iac/providers/databricks_jobs.py``)."""
    from fluid_build.iac.provider_match import is_cloud
    from fluid_build.util.contract import builds_writing_expose

    builds = [b for b in contract.get("builds") or [] if isinstance(b, dict)]
    return any(
        isinstance(expose, dict)
        and is_cloud(expose.get("binding") or {}, "databricks")
        and any(b is build for b in builds_writing_expose(expose.get("exposeId"), builds))
        for expose in contract.get("exposes") or []
    )


def _refuse_unprovisioned_databricks_build(build_id: str) -> int:
    """Say why a dbt build on Databricks that writes no Databricks expose fails; return 1."""
    cprint(
        f"\n❌ Build '{build_id}' - execution.runtime.platform is databricks, but it writes no "
        "Databricks expose: no job is provisioned for it, so nothing would run it. List its "
        "Databricks expose in builds[].outputs, or name the platform it runs on "
        "(fluid validate reports the same: databricks-job-no-target).",
        markup=False,
    )
    return 1


def is_embedded_sql_build(build: Dict[str, Any]) -> bool:
    """Return True for builds with inline SQL (``engine: sql`` or
    ``pattern: embedded-logic`` + inline ``properties.sql``).

    These builds carry their SQL directly in the contract and are executed
    by the runtime platform the build declares — the local provider's
    DuckDB engine for ``platform: local`` (or an unset platform), the
    warehouse itself for a declared warehouse (see
    :func:`_execute_embedded_sql_build`).  They do NOT require an external
    Python script, so the python-runner's ``resolve_script_path`` lookup
    is the wrong dispatch — it always returns ``None`` and emits the
    confusing "Script not found: ingest.py" warning.

    Bug A4-A: ``--mode amend-and-build`` delegated to ``run_builds_from_args``
    which fell through to the Python-runner branch for embedded-SQL builds.

    A Flink build (``engine: flink``, or ``properties.language: flink_sql``)
    is not one: its SQL is Flink's dialect, and the job runs outside forge-cli.
    """
    if is_externally_run_build(build):
        return False
    engine = (build.get("engine") or "").strip().lower()
    pattern = (build.get("pattern") or "").strip().lower()
    if engine == "sql":
        return True
    if pattern == "embedded-logic":
        props = build.get("properties") or {}
        return bool(props.get("sql"))
    return False


#: ``execution.runtime.platform`` values that mean "run this inline SQL on
#: the operator's machine". An absent platform keeps the historical local
#: behaviour, so contracts that never declared one are unaffected.
LOCAL_SQL_PLATFORMS = frozenset({"", "local", "duckdb"})

#: The platforms :func:`_execute_embedded_sql_build` runs inline SQL on: the
#: local DuckDB engine, and Snowflake. It refuses any other declared platform.
EMBEDDED_SQL_PLATFORMS = LOCAL_SQL_PLATFORMS | {"snowflake"}


def embedded_sql_platform(build: Dict[str, Any]) -> str:
    """Return the lower-cased ``execution.runtime.platform`` of a build.

    Empty string when the build declares no runtime platform.
    """
    execution = build.get("execution") or {}
    runtime = execution.get("runtime") or {} if isinstance(execution, dict) else {}
    if not isinstance(runtime, dict):
        return ""
    return str(runtime.get("platform") or "").strip().lower()


# Engines that ship as acquisition runners under build_runners/<engine>/.
ACQUISITION_ENGINES = frozenset(
    {"duckdb", "airbyte", "meltano", "dlt", "kafka-connect", "debezium"}
)


def _declared_capabilities_for_engine(engine: str):
    """Return the set of capabilities the named engine declares.

    Returns None when we can't import the runner (so the caller skips the
    capability gate rather than failing loudly on an unrelated import
    issue). The lazy import keeps fluid CLI startup fast.
    """
    runner_modpaths = {
        "duckdb": ("fluid_build.build_runners.duckdb.runner", "DuckdbRunner"),
        "dlt": ("fluid_build.build_runners.dlt.runner", "DltRunner"),
        "meltano": ("fluid_build.build_runners.meltano.runner", "MeltanoRunner"),
        "airbyte": ("fluid_build.build_runners.airbyte.runner", "AirbyteRunner"),
        "kafka-connect": (
            "fluid_build.build_runners.kafka_connect.runner",
            "KafkaConnectRunner",
        ),
        "debezium": ("fluid_build.build_runners.debezium.runner", "DebeziumRunner"),
    }
    target = runner_modpaths.get(engine)
    if not target:
        return None
    try:
        import importlib

        mod = importlib.import_module(target[0])
        cls = getattr(mod, target[1], None)
        if cls is None:
            return None
        decl = getattr(cls, "declared_capabilities", None)
        if decl is None:
            return None
        return [str(c.value if hasattr(c, "value") else c) for c in decl]
    except Exception:  # noqa: BLE001
        return None


def is_acquisition_build(build: Dict[str, Any]) -> bool:
    """Return True for builds with ``pattern: acquisition`` AND a known runner."""
    if (build.get("pattern") or "").strip().lower() != "acquisition":
        return False
    engine = (build.get("engine") or "").strip().lower()
    return engine in ACQUISITION_ENGINES


#: What to do instead of a continuous trigger on a batch build, in the
#: ``fluid validate`` warning and in a runner's refusal alike.
CONTINUOUS_REMEDY = (
    "Use trigger.type schedule or manual, or run the job on a platform that keeps it running."
)

#: Acquisition engines whose runner leaves a job running after ``fluid apply``
#: ends: the Kafka Connect or Debezium connector it deploys keeps streaming.
#: They are the runners that declare ``RunnerCapability.STREAMING``; every
#: other runner here runs a build to completion, a batch run.
STREAMING_ACQUISITION_ENGINES = frozenset({"kafka-connect", "debezium"})

#: Engines whose job can run on a platform the build names in
#: ``execution.runtime.platform``, such as a Spark or Glue streaming job on
#: Databricks or AWS Glue. Without such a platform the python runner runs a glue
#: or custom build's script locally, as for any engine without a runner of its
#: own; a spark build goes to forge's Spark runner (:func:`is_spark_job_build`)
#: or is refused (:func:`_refuse_spark_without_runner`).
PLATFORM_RUN_ENGINES = frozenset({"spark", "glue", "custom"})


def _spark_job_runner(build: Dict[str, Any]) -> Optional[Tuple[str, Optional[str]]]:
    """:func:`_batch_runner_for` of a Spark job: forge's Spark runner starts a run that ends
    (batch, availableNow) and waits for it; any other stream is kept running by fluid
    apply's spark.reconcile action, not a batch run."""
    from fluid_build.spark.compiler import runs_to_completion

    return ("spark builds", None) if runs_to_completion(build) else None


def _spark_without_runner(build: Dict[str, Any]) -> bool:
    """True for an ``engine: spark`` build nothing here can run: no ``parameters.spark``
    for forge's Spark runner, and no platform of its own (``execution.runtime.platform``)."""
    return (
        build.get("engine") == "spark"
        and not is_spark_job_build(build)
        and embedded_sql_platform(build) in LOCAL_SQL_PLATFORMS
    )


def _batch_runner_for(build: Dict[str, Any]) -> Optional[Tuple[str, Optional[str]]]:
    """``(builds, refusing_runner)`` when :func:`run_builds_from_args` runs the
    build to completion, else None.

    ``builds`` names the builds that runner takes, for messages. The dbt and
    python runners refuse a continuous trigger, and ``refusing_runner`` names
    them; inline SQL and the duckdb, airbyte, meltano and dlt runners run the
    build each time ``fluid apply`` runs it, with ``refusing_runner`` None.
    The checks follow the dispatcher's order, so they name the runner that gets
    the build. forge's Spark runner takes a Spark job (``parameters.spark``) that
    runs to completion, and refuses a spark build with neither that nor a platform
    of its own (``refusing_runner`` ``spark``). The python runner takes every build
    the others do not: python, no engine, glue, custom, and an ingestion engine
    declared without ``pattern: acquisition``; it runs the build's script locally.

    None for a connector, which stays running, for a Spark stream ``fluid apply``
    keeps running, and for a build forge-cli does not run: inline SQL on a
    platform with no embedded-SQL executor, and a spark, glue or custom build that
    declares a ``runtime.platform`` other than the local one, where that platform
    runs the job. The dispatcher
    leaves a continuous one of those to its platform
    (:func:`_runs_outside_forge_continuously`).
    """
    engine, pattern, props = build.get("engine"), build.get("pattern"), build.get("properties")
    # The dispatch predicates read these shapes, and fluid validate also reads
    # a contract the schema refused.
    if not (
        isinstance(engine, (str, type(None)))
        and isinstance(pattern, (str, type(None)))
        and isinstance(props, (dict, type(None)))
    ):
        return None
    name = (engine or "").strip().lower()
    if is_externally_run_build(build):
        return None
    if is_spark_job_build(build):
        return _spark_job_runner(build)
    if is_acquisition_build(build):
        return None if name in STREAMING_ACQUISITION_ENGINES else (f"{name} builds", None)
    if is_embedded_sql_build(build):
        if embedded_sql_platform(build) not in EMBEDDED_SQL_PLATFORMS:
            return None
        return "inline-SQL builds", None
    if is_databricks_job_build(build):
        return None  # its Databricks job runs it, continuous or not
    if is_dbt_build(build):
        return "dbt builds", "dbt"
    if name in PLATFORM_RUN_ENGINES and embedded_sql_platform(build) not in LOCAL_SQL_PLATFORMS:
        return None
    if _spark_without_runner(build):
        return "spark builds", "spark"
    if not name:
        return "builds with no engine", "python"
    if name in ACQUISITION_ENGINES:
        return f"{name} builds without pattern: acquisition", "python"
    return f"{name} builds", "python"


def starts_dbt(build: Dict[str, Any]) -> bool:
    """Whether :func:`run_builds_from_args` gives the build to the dbt runner. Inline SQL runs as
    such, ``engine: dbt`` or not, and a build with no engine is the python runner's."""
    runner = _batch_runner_for(build)
    return runner is not None and runner[1] == "dbt"


def continuous_trigger_warnings(contract: Dict[str, Any]) -> List[str]:
    """``fluid validate``'s warnings for continuous builds forge-cli runs as batch runs.

    ``trigger.type: continuous`` (schema 0.7.6) says the job's platform keeps
    it running, so no scheduler starts the build
    (:func:`~fluid_build.util.contract.is_unscheduled_build`). A batch run
    ends: the dbt and python runners refuse the trigger, so forge-cli never
    runs such a build (the python runner takes every build no other runner
    does), and an inline-SQL build or a duckdb, airbyte, meltano or dlt
    acquisition runs only when ``fluid apply`` runs builds. A warning, not an
    error: plain ``fluid validate`` passes, and ``--strict`` fails. A
    continuous build that forge-cli does not run gets none: its platform keeps
    it running, and ``fluid apply`` leaves it there
    (:func:`_runs_outside_forge_continuously`).

    Borrowed: Spark checks a continuous trigger against what the query can run
    before it starts (``UnsupportedOperationChecker.checkForContinuous``), and
    Databricks refuses ``Trigger.Continuous`` where it cannot keep a job
    running (``INFINITE_STREAMING_TRIGGER_NOT_SUPPORTED``), naming the trigger.
    """
    builds = contract.get("builds")
    if not isinstance(builds, list):
        return []
    warnings: List[str] = []
    for index, build in enumerate(builds):
        if not isinstance(build, dict) or not is_continuous_build(build):
            continue
        runner = _batch_runner_for(build)
        if runner is None:
            continue
        runs, refuser = runner
        bid = build.get("id")
        where = (
            f"builds[{index}] (id {bid!r})" if isinstance(bid, str) and bid else f"builds[{index}]"
        )
        engine = build.get("engine")
        on = f"engine {engine!r}" if engine else "a build with no engine"
        if refuser:
            outcome = (
                f", and its {refuser} runner refuses a continuous trigger: forge-cli never "
                "runs this build"
            )
        else:
            outcome = (
                ": this build runs only when fluid apply runs builds, and no scheduler starts it"
            )
        remedy = CONTINUOUS_REMEDY
        if refuser in ("python", "spark") and str(engine or "").strip().lower() in (
            PLATFORM_RUN_ENGINES
        ):
            # Naming that platform is what leaves the job to it.
            remedy = remedy[:-1] + ", named in execution.runtime.platform."
        warnings.append(
            f"{where}: trigger.type continuous on {on}: forge-cli runs {runs} as batch runs, "
            f"which end{outcome}. {remedy}"
        )
    return warnings


def leave_to_its_scheduler(build_id: Any, trigger_type: str, cron: Any) -> int:
    """Say a build is left to what starts it (a scheduler or an event); return 0.

    Only a caller that did not ask to run it gets here: ``fluid apply`` runs a
    build of every :data:`SCHEDULER_TRIGGER_TYPES` type once.
    """
    if cron:
        _show(f"   Cron: {one_line(cron)}")
    _show(
        f"   ⏭️  Not run here: a scheduler or an event starts a trigger.type {one_line(trigger_type)} "
        f"build; fluid apply --build-id {one_line(build_id)} runs it now."
    )
    cprint(f"{'=' * 80}")
    return 0


def unknown_trigger(trigger_type: str) -> int:
    """Say a batch runner does not know ``trigger.type``; return exit code 1.

    ``fluid validate`` refuses a type the schema does not name, so this is for a
    contract that skipped it. ``continuous`` has its own refusal
    (:func:`refuse_continuous_trigger`).
    """
    _show(f"   ❌ Unknown trigger type: {one_line(trigger_type)}")
    cprint(f"   Supported types: manual, {', '.join(sorted(SCHEDULER_TRIGGER_TYPES))}")
    cprint(f"{'=' * 80}")
    return 1


def refuse_continuous_trigger(runs: str) -> int:
    """Say why a batch runner refuses ``trigger.type: continuous``; return exit code 1.

    ``runs`` says what the runner runs and that it ends, for example ``"dbt
    builds as batch runs, which end"``. ``fluid validate`` warns about the same
    build (:func:`continuous_trigger_warnings`).
    """
    cprint(
        f"   ❌ trigger.type continuous: forge-cli runs {runs}, and a continuous trigger says "
        "the job's platform keeps it running."
    )
    cprint(f"   {CONTINUOUS_REMEDY}")
    cprint(f"{'=' * 80}")
    return 1


def _runs_outside_forge_continuously(build: Dict[str, Any]) -> bool:
    """True for a continuous build that forge-cli does not run.

    That is inline SQL on a platform with no embedded-SQL executor, or a
    spark, glue or custom build that declares a ``runtime.platform`` other
    than the local one (:func:`_batch_runner_for` is None for each). That
    platform keeps the job running, so :func:`run_builds_from_args` leaves it
    there as it does a Flink job, and ``fluid validate`` gives no warning. A
    Kafka Connect or Debezium connector is not one: its runner deploys it.
    """
    if not is_continuous_build(build) or is_externally_run_build(build):
        return False
    if _batch_runner_for(build) is not None:
        return False
    engine, pattern = build.get("engine"), build.get("pattern")
    connector = isinstance(engine, str) and isinstance(pattern, str) and is_acquisition_build(build)
    return not connector


def _report_continuous_outside_forge(build: Dict[str, Any], build_id: str, report: Any) -> None:
    """Say that a continuous build forge-cli does not run is not run here.

    Counted and recorded as :func:`_report_externally_run_build` counts and
    records a Flink job: on its own summary line, and as skipped with
    ``reason: runs_outside_forge`` in the run report.
    """
    engine = build.get("engine")
    what = f"engine '{engine}'" if engine else "inline SQL"
    platform = embedded_sql_platform(build)
    # A local platform is forge-cli's own, so it cannot be the one that keeps
    # the job running.
    platform = "its own platform" if platform in LOCAL_SQL_PLATFORMS else platform
    _show(
        f"\n⏭️  Build '{one_line(build_id)}' - trigger.type continuous on {one_line(what)}: {one_line(platform)} keeps the job "
        "running, outside forge-cli; there is nothing for forge-cli to run."
    )
    _record_run_elsewhere(build_id, report)


def _execute_spark_build(
    contract: Dict[str, Any],
    build: Dict[str, Any],
    *,
    dry_run: bool,
    workspace: Optional[Path] = None,
    stamp_source: Any = None,
) -> Optional[int]:
    """Run a Spark job build on its runtime (``build_runners/spark``): 0 when its run
    succeeded, 1 when it failed or was refused, None for a stream ``fluid apply`` keeps
    running. A local run (``runtime: local``) keeps its state in ``workspace``, the
    source contract's directory. ``stamp_source`` (``spark._desired.StampSource``) is what
    the runner stamps when ``contract`` is a resolved copy."""
    from fluid_build._errors import FluidUserError
    from fluid_build.observability.run_id import get_or_create_run_id

    from .spark._local import LocalHost
    from .spark._reconcile import run_build

    build_id = build.get("id", "unknown")
    _show(f"\n🚀 Build '{one_line(build_id)}' - forge's Spark runner")
    try:
        return run_build(
            contract,
            build,
            dry_run=dry_run,
            say=lambda text: _show(f"   {text}"),
            local_host=LocalHost(Path(workspace)) if workspace is not None else None,
            # the pipeline's run id, as apply, plan and verify read it: stamped on each commit
            run_id=get_or_create_run_id(),
            stamp_source=stamp_source,
        )
    except FluidUserError as exc:
        _print_typed_error(exc)
    except (ValueError, KeyError, TypeError) as exc:
        _show(f"   ❌ {exc}")
    return 1


def _report_spark_stream(build_id: str, report: Any) -> None:
    """Say that a Spark stream is kept running by ``fluid apply``, not run here; recorded as
    :func:`_report_externally_run_build` records a Flink job."""
    cprint(
        f"\n⏭️  Build '{build_id}' is a Spark stream: fluid apply keeps it running "
        "(its spark.reconcile action); there is no run to start here.",
        markup=False,
    )
    _record_run_elsewhere(build_id, report)


def _refuse_spark_without_runner(build_id: str) -> int:
    """Refuse an ``engine: spark`` build nothing here runs, rather than run it as a local
    python script; return exit code 1."""
    cprint(
        f"\n❌ Build '{build_id}' - engine 'spark' with no runtime platform: forge-cli runs a "
        "Spark build only on forge's Spark runner, which needs properties.parameters.spark "
        "(its runtime: emr-serverless, emr-ec2, emr-eks, glue, or local for a spark-submit "
        "on this machine). Declare it, or name the platform that runs the job in "
        "execution.runtime.platform.",
        markup=False,
    )
    return 1


# Acquisition-engine registry: ``engine name → (module path, callable name)``.
# Adding a new engine is one entry here + a runner module — no edits to
# the dispatcher's switch chain. Modules are imported lazily so a missing
# optional extra (e.g. ``dlt`` not installed) doesn't abort the import
# of this whole module.
_ACQUISITION_RUNNER_REGISTRY: Dict[str, tuple] = {
    "duckdb": (".duckdb.runner", "execute_duckdb_build"),
    "dlt": (".dlt.runner", "execute_dlt_build"),
    "meltano": (".meltano.runner", "execute_meltano_build"),
    "airbyte": (".airbyte.runner", "execute_airbyte_build"),
    "kafka-connect": (".kafka_connect.runner", "execute_kafka_connect_build"),
    "debezium": (".debezium.runner", "execute_debezium_build"),
}


def _execute_acquisition_build(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    *,
    dry_run: bool,
    sample_rows: Any = None,
    as_written: Optional[Dict[str, Any]] = None,
    env: Optional[str] = None,
) -> int:
    """Dispatch an acquisition build to its runner.

    Looks up the engine in ``_ACQUISITION_RUNNER_REGISTRY`` and invokes
    the registered callable. Capability negotiation runs first so a
    contract asking for an unsupported capability fails with the rich
    ``CapabilityMismatchError`` instead of running the wrong shape.

    ``as_written`` is ``contract`` before any ``{{ env.* }}`` resolution, when
    the caller resolved some already (a plan-embedded contract); ``None``
    means ``contract`` is as written. ``env`` is the environment it was loaded
    with, if any.
    """
    engine = (build.get("engine") or "").strip().lower()

    # Capability negotiation: each runner declares the capabilities it
    # supports via ``declared_capabilities``. If the build asks for one
    # the runner doesn't declare, raise the typed catalog error so the
    # user sees the five-field Panel pointing to a runner that does.
    asked = [str(c) for c in (build.get("capabilities") or [])]
    if asked:
        declared = _declared_capabilities_for_engine(engine)
        if declared is not None and not set(asked).issubset(set(declared)):
            from fluid_build._errors import CapabilityMismatchError

            raise CapabilityMismatchError.for_runner(
                runner_name=engine,
                asked=asked,
                declared=list(declared),
            )

    entry = _ACQUISITION_RUNNER_REGISTRY.get(engine)
    if entry is None:
        LOG.error(
            "acquisition.engine_not_implemented engine=%s build=%s",
            engine,
            build.get("id"),
        )
        return 1

    # A hook the contract names must run: only the DuckDB runner starts any, so a build on another
    # engine that names one is refused here too, for a contract that did not pass the contract
    # checks (a plan that was written before they existed), and before its runner is loaded.
    from fluid_build.iac.masking_gate import plain_loader_problem
    from fluid_build.util.image_signatures import image_signature_problem
    from fluid_build.util.pre_land_hooks import pre_land_problem

    # A signature the contract asks for must be checked, and forge checks none.
    problem = (
        pre_land_problem(build)
        or image_signature_problem(build)
        or plain_loader_problem(build, contract)
    )
    if problem is not None:
        cprint_literal(f"   ❌ {problem}")  # names the contract wrote: no markup, controls spelled
        return 1

    # Resolve ``{{ env.X }}`` placeholders across the ENTIRE build + contract
    # before the runner sees them. Some runners do their own per-slice
    # resolution (e.g. dlt source_dict at runner.py:480) — those calls are
    # left in place as a defence-in-depth fallback for runners invoked
    # outside this dispatcher. Doing it once HERE guarantees every runner
    # gets resolved values for every nested field (source.connection.*,
    # properties.<engine>.*, sink.*, delivery.*, schemaEvolution.*, …) so
    # operators don't need to memorise which fields support templating.
    #
    # Secrets policy: this is the runtime path. A value is not written to a
    # catalog or a file, but a connector can send it to a host (an Iceberg sink
    # sends its catalog URI and token there), so the fields that name a host are
    # judged first, below. A connection's ``password: "{{ env.PGPASSWORD }}"``
    # reaches the engine that connects; a credential-shaped variable in a setting
    # that is no sign-in is refused, and stays as written behind that
    # (``util/acquisition_credentials.py``). Catalog-export paths use
    # ``_contract_loader.resolve_contract_env_templates`` instead, which leaves
    # sensitive placeholders literal.
    unresolved_contract = contract if as_written is None else as_written
    unresolved_build = build
    # A host is not the contract's to take from the operator's environment: a template in a
    # URL's authority or a host field renders only for a variable the operator paired with
    # that host, and a credential-shaped one never renders there. Nor is a variable's
    # destination: a variable renders into a source or a sink block only for the endpoints of
    # that block the operator paired it with, whatever the variable is called. Read as written,
    # before anything is expanded. A variable that is unset or empty is refused by the render below.
    from fluid_build.util.acquisition_credentials import resolve_for_runner

    # A client's connect error can quote what it signed in with.
    _register_placeholder_secrets(unresolved_build, unresolved_contract)
    from fluid_build.util.env_templates import (
        EnvTemplateError,
        check_env_pairing,
        check_host_templates,
    )

    try:
        # The whole contract as written, every build in it: a plan renders its contract before it
        # gets here, and two builds may share an id, so no build is matched to its written twin.
        # A build passed on its own is read too.
        check_host_templates(unresolved_contract, stage="fluid apply, acquisition build")
        check_env_pairing(unresolved_contract, stage="fluid apply, acquisition build")
        if as_written is None:
            check_host_templates({"build": build}, stage="fluid apply, acquisition build")
            check_env_pairing({"build": build}, stage="fluid apply, acquisition build")
        # After the two above, which also name the host a value would be sent to.
        _refuse_credential_names(unresolved_contract, unresolved_build)
        _refuse_credential_names(contract, build)
        _refuse_credentials_elsewhere(unresolved_contract, unresolved_build)
        _refuse_credentials_elsewhere(contract, build)
        build = resolve_for_runner(build)
        contract = resolve_for_runner(contract)
    except EnvTemplateError as exc:
        _print_typed_error(exc)
        return 1

    module_path, function_name = entry
    import contextlib
    import importlib

    module = importlib.import_module(module_path, package="fluid_build.build_runners")
    runner_fn = getattr(module, function_name)
    # The Iceberg sink preflight reads a bucket's ``{{ env.X }}`` template as
    # written (``contract_as_written``), not as the resolution above rendered it.
    scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
    if engine in ("kafka-connect", "debezium"):
        from .kafka_connect.iceberg_sink_validation import contract_as_written

        scope = contract_as_written(unresolved_contract)
    # A secret-policy refusal quotes only what the contract wrote, never a value
    # the resolution above rendered. A build passed beside a contract as written
    # may itself be resolved already, so it is left out then.
    from fluid_build.secrets.policy import destinations_as_written

    written = (unresolved_build, unresolved_contract) if as_written is None else as_written
    from ._position import positions_for
    from .hooks.start import PreLandHookError

    try:
        with (
            scope,
            destinations_as_written(written),
            positions_for(env),
        ):
            return runner_fn(
                build,
                contract,
                contract_dir,
                dry_run=dry_run,
                sample_rows=sample_rows,
            )
    except PreLandHookError as exc:
        # A refusal before the build runs, as an environment template that cannot render is:
        # say why and fail this build, so the other builds, the summary and the report stay.
        _print_typed_error(exc)
        return 1


def _execute_embedded_sql_build_snowflake(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    compute: Any = None,
) -> int:
    """Execute an embedded-SQL build's inline SQL on Snowflake.

    The connection is resolved by the same precedence chain every other
    Snowflake surface uses (:func:`get_connection_params`): explicit
    argument → contract binding / ``builds[].execution.runtime.resources``
    → environment / credential adapter. So a build that declares

    .. code-block:: yaml

        execution:
          runtime:
            platform: snowflake
            resources: {warehouse: WH, database: DB, schema: SC, role: R}

    runs against exactly that warehouse context.

    Returns 0 on success, 1 on failure.
    """
    props = build.get("properties") or {}
    sql = (props.get("sql") or "").strip()
    if not sql:
        cprint("   ❌ Build declares platform 'snowflake' but carries no properties.sql")
        return 1

    from fluid_build.providers.snowflake.connection import SnowflakeConnection
    from fluid_build.providers.snowflake.util.config import get_connection_params

    # A policy, a plan's record or --warehouse decided what this build runs on.
    decided: Dict[str, Any] = {}
    if compute is not None:
        _say_compute(compute)
        decided["warehouse"] = compute.warehouse
        if compute.session:
            decided["session_params"] = compute.session_params()

    # ``schema=None`` is deliberate: ``get_connection_params`` defaults the
    # parameter to ``PUBLIC``, and an explicit argument outranks the
    # contract in ``resolve_snowflake_settings`` — passing the default
    # through would silently override the build's declared schema.
    params = get_connection_params(contract=contract, schema=None, **decided)
    resources = ((build.get("execution") or {}).get("runtime") or {}).get("resources") or {}
    for key in ("warehouse", "database", "schema", "role"):
        value = resources.get(key)
        if value:
            params[key] = value
    if compute is not None:
        params["warehouse"] = compute.warehouse

    _show(
        f"   target: {one_line(params.get('database') or '?')}.{one_line(params.get('schema') or '?')} "
        f"(warehouse={one_line(params.get('warehouse') or '?')}, role={one_line(params.get('role') or 'default')})"
    )
    with SnowflakeConnection(**params) as conn:
        conn.executescript(sql)
    return 0


def _say_compute(compute: Any, *, overridden: bool = False) -> None:
    """What a build's run says about its warehouse, when it starts. ``overridden`` leaves out
    what would name a warehouse the build does not run on (a dbt profile names another)."""
    if not overridden:
        if compute.line:
            _show(f"   {compute.line}")
        for warning in compute.warnings:
            LOG.warning("compute: %s", warning)
    for note in compute.notes:
        LOG.warning("compute: %s", note)


def _show(text: str) -> None:
    """Print ``text`` as written: a contract value in it is not markup, a control character is
    spelled out, and a secret is masked. A place of the contract is named as its file has it."""
    cprint(literal_error_text(said(text)))


def _print_typed_error(exc: Any) -> None:
    """A ``FluidUserError`` as the build output shows it: what, where (when it names a place),
    why, fix."""
    cprint(f"   ❌ {spell(said(exc.what), '         ')}", markup=False)
    if getattr(exc, "where", None):
        cprint(f"      in: {spell(said(exc.where), '          ')}", markup=False)
    cprint(f"      why: {spell(said(exc.why), '           ')}", markup=False)
    cprint(f"      fix: {spell(said(exc.fix), '           ')}", markup=False)


def _print_embedded_sql_io(io: Any) -> None:
    """The consumes[] bindings and the landing, printed before the SQL runs.

    This path writes no run record and emits no lineage event, so the build
    output (and the provider's ``runtime/out/local_apply_log.jsonl``, which
    records each input's productId/exposeId/uri) is where the resolved
    lineage is kept.
    """
    for c in io.covered:
        _show(
            f"   ⬅ consumes {one_line(c.product_id)}/{one_line(c.expose_id)}: explicit input "
            f"'{one_line(c.input_name)}' wins (properties.parameters.inputs)"
        )
    for lin in io.lineage_only:
        _show(
            f"   ⬅ consumes {one_line(lin.product_id)}/{one_line(lin.expose_id)}: lineage only, the SQL reads "
            f"no relation named {lin.expose_id!r}, so it is not resolved"
        )
    for r in io.inputs:
        _show(
            f'   ⬅ consumes {one_line(r.product_id)}/{one_line(r.expose_id)} as view "{one_line(r.view)}": {one_line(r.uri)}'
        )
    if io.inputs and io.bigquery_landing is None:
        _show(
            "     (no run record or lineage event on this path: the resolved inputs are "
            "listed here and in runtime/out/local_apply_log.jsonl)"
        )
    if io.landing is not None:
        _show(f"   ➡ lands {one_line(io.landing.uri)}")
    if io.bigquery_landing is not None:
        _show(
            f"   ➡ lands BigQuery table {one_line(io.bigquery_landing.table_id)} "
            f"({one_line(io.bigquery_landing.location)}): staged as Parquet, then one load job "
            "(WRITE_TRUNCATE_DATA), recorded in the build's run record"
        )
    for warning in getattr(io, "warnings", None) or []:
        _show(f"   ⚠️  {warning}")
        LOG.warning("embedded_sql_plan_warning %s", warning)


def _print_action_errors(results: List[Dict[str, Any]], io: Any) -> None:
    """Why each failed provider action failed, and, with resolved inputs, what to check.

    The provider only logs ``local_apply_action_error``; without this the build
    output said "1 action(s) failed" and nothing else. An upstream that has not
    landed yet reads as a missing file (or, in S3, a glob matching nothing).
    """
    from fluid_build.observability.secret_redactor import redact_secret_text

    for r in results:
        if r.get("status") == "error" and r.get("error"):
            # Redacted: an error can quote a value the SQL was templated with.
            _show(f"      {redact_secret_text(str(r['error']), short_values=False)}")
    if io is not None and io.inputs:
        products = ", ".join(sorted({r.product_id for r in io.inputs}))
        _show(
            f"      (if a consumes input above does not exist, its upstream has not landed "
            f"there yet: build {one_line(products)} first, with the same --env)"
        )


def _bind_embedded_sql_io(actions: List[Dict[str, Any]], io: Any) -> None:
    """Give the provider's SQL action the resolved inputs and the landing.

    Explicit ``parameters.inputs`` come first and keep their names; a consumes
    entry they cover was never resolved, so no two inputs share a view.
    """
    for action in actions:
        if (action.get("op") or "").lower() not in {"sql", "query", "execute_sql"}:
            continue
        action["inputs"] = [
            *(action.get("inputs") or []),
            *(r.listed_input_spec() for r in io.inputs),
        ]
        # The landing replaces the first output; a further local output the build
        # names stays, written beside it.
        further = list(action.get("outputs") or [])[1:]
        if io.landing is not None:
            action["outputs"] = [io.landing.as_output_spec(), *further]
        if io.bigquery_landing is not None:
            # The staged file the load reads, never the binding's own
            # location.path (a gs:// staging prefix is not a local file).
            if io.bigquery_landing.staged is None:
                raise RuntimeError("the BigQuery landing was not staged before the SQL ran")
            action["outputs"] = [
                {"path": io.bigquery_landing.staged, "format": "parquet"},
                *further,
            ]


def _local_sql_actions(
    provider: Any,
    contract: Dict[str, Any],
    build: Dict[str, Any],
    io: Any,
    *,
    as_written: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """``(mini_contract, actions)`` the local provider runs for this one build.

    The build is wrapped as a mini-contract so ``_derive_actions_from_contract``
    finds its inputs and outputs. With ``io`` (the DuckDB inline-SQL path),
    every consumes entry the SQL reads was resolved or covered by an explicit
    input; only the lineage-only entries (the SQL reads no relation of their
    name) reach the provider, which warns about them as it always did
    (``local_consumes_not_bound``). Its SQL action is bound to the resolved
    views and the landing. A publish action takes its identity from the whole
    contract ``as_written`` (default ``contract``), as the planner's does.
    """
    consumes = (
        [c.as_consume() for c in io.lineage_only]
        if io is not None
        else contract.get("consumes", [])
    )
    mini_contract = {
        "id": contract.get("id", "product"),
        "builds": [build],
        "consumes": consumes,
        "exposes": contract.get("exposes", []),
    }
    actions = provider._derive_actions_from_contract(mini_contract, prevalidated=True)
    if io is not None:
        _bind_embedded_sql_io(actions, io)
    written = as_written or contract
    _identify_publishes(actions, written, build)
    names = _env_names(written)
    for action in actions:
        if names and action.get("sql"):
            action["env_names"] = names  # an error quotes them, not what they hold
    return mini_contract, actions


def _env_names(as_written: Dict[str, Any]) -> List[str]:
    """The variables that any build of the contract ``as_written`` names: what one build wrote
    can hold a value of its own, and an error of the build that reads it would show that."""
    from fluid_build.util.env_templates import placeholder_names

    return placeholder_names(as_written.get("builds"))


def _identify_publishes(
    actions: List[Dict[str, Any]], contract: Dict[str, Any], build: Dict[str, Any]
) -> None:
    """Stamp each publish from the whole contract as written, not the one-build mini
    contract: its identity, and the variables that would reach it (the build the mini
    contract holds is rendered)."""
    from fluid_build.providers.local.iceberg_publish import (
        PUBLISH_OP,
        publish_variables,
        run_identity,
    )

    exposes = {e.get("exposeId"): e for e in contract.get("exposes") or []}
    for action in actions:
        if action.get("op") == PUBLISH_OP:
            expose_id = action["payload"]["target"]["expose_id"]
            action["payload"]["identity"] = run_identity(contract, build, with_run_id=False)
            action["payload"]["variables"] = publish_variables(
                exposes.get(expose_id) or {}, contract
            )


def _plan_duckdb_io(
    contract: Dict[str, Any],
    build: Dict[str, Any],
    contract_dir: Path,
    *,
    env: Optional[str],
) -> Any:
    """What a DuckDB inline-SQL build reads and lands, printed; ``None`` if refused.

    ``contract`` is the one ``{{ env.* }}`` templates are still in (see
    ``_embedded_sql_io.object_store_landing``). A refusal is printed as the
    typed error's what / why / fix, and the build must then return 1 before
    anything runs.
    """
    from fluid_build._errors import FluidUserError

    from ._embedded_sql_io import plan_embedded_sql_io

    build_id = build.get("id", "unknown")
    try:
        io = plan_embedded_sql_io(contract, build, contract_dir, env=env, logger=LOG)
    except FluidUserError as exc:
        _print_typed_error(exc)
        LOG.error("embedded_sql_io_refused build_id=%s code=%s", build_id, exc.code)
        return None
    _print_embedded_sql_io(io)
    if io.inputs:
        LOG.debug(
            "embedded_sql_consumes_resolved build_id=%s inputs=%s",
            build_id,
            json.dumps([r.record() for r in io.inputs]),
        )
    return io


def _refuse_credential_names(contract: Any, build: Any) -> None:
    """Raise :class:`EnvTemplateError` when a name or a place of ``contract``, or of a ``build``
    passed beside it, names a credential-shaped variable as written. The render for a runner
    fills every variable in, so the value would become a file's, a table's or a dataset's name."""
    from fluid_build.iac.unfilled_names import unfilled_names

    found = unfilled_names(contract if isinstance(contract, Mapping) else {})
    if not found and isinstance(build, Mapping):
        found = unfilled_names({"builds": [build]})
    if found:
        raise _credential_variable_error(
            found,
            why="The value would become a name that is written to the target and to the logs.",
            otherwise="or write the name in the contract.",
        )


#: Says nothing: the contract of a build that runs SQL may hold another build's password, which
#: stays as written there and needs no word. Built outside the logging registry, so no logging
#: configuration can give it a handler or a level.
_SILENT_LOG = logging.Logger("fluid.build_runners.silent", logging.CRITICAL + 1)
_SILENT_LOG.addHandler(logging.NullHandler())
_SILENT_LOG.propagate = False


def _refuse_credentials_elsewhere(contract: Any, build: Any) -> None:
    """Raise :class:`EnvTemplateError` when an acquisition build of ``contract``, or ``build``
    passed beside it, names a credential-shaped variable in a setting that signs in to nothing."""
    from fluid_build.util.acquisition_credentials import (
        SIGN_IN_PLACES,
        credential_variables_elsewhere,
    )

    found = credential_variables_elsewhere(contract if isinstance(contract, Mapping) else {})
    if not found and isinstance(build, Mapping):
        found = credential_variables_elsewhere({"builds": [build]})
    if found:
        raise _credential_variable_error(
            found,
            why="Only a sign-in takes a credential.",
            otherwise=f"or move it. {SIGN_IN_PLACES}",
        )


def _refuse_credentials_in_dbt_vars(build: Any) -> None:
    """Raise :class:`EnvTemplateError` when a dbt build's ``properties.vars`` names a
    credential-shaped variable."""
    from fluid_build.util.acquisition_credentials import (
        DBT_SECRET_PLACE,
        credential_variables_elsewhere,
    )

    found = credential_variables_elsewhere({"builds": [build]})
    if found:
        shown = one_line(str(build.get("id", "unknown")))
        raise _credential_variable_error(
            [(field.replace("builds[0]", f"builds[{shown}]", 1), name) for field, name in found],
            why="dbt hands the variables to every model, so they are no place for a secret.",
            otherwise=f"or read it in the project. {DBT_SECRET_PLACE}",
        )


def _resolve_for_sql(value: Any, *, log: Optional[logging.Logger] = None) -> Any:
    """``value`` with its placeholders filled in, for a build that runs SQL: a credential-shaped
    variable stays as written in every field. No credential is read from the contract there
    (Snowflake signs in from the environment)."""
    from fluid_build.util.env_templates import render_contract

    return render_contract(
        value,
        strip=False,
        purpose="A build that runs SQL reads no credential from the contract",
        logger=log,
    )


def _refuse_credentials_in_sql(build: Any) -> None:
    """Raise :class:`EnvTemplateError` when the SQL of ``build``, or a parameter beside it, names
    a credential-shaped variable."""
    from fluid_build.iac.unfilled_names import credential_variables_in_sql

    found = credential_variables_in_sql({"builds": [build]})
    if found:
        shown = one_line(str(build.get("id", "unknown")))
        raise _credential_variable_error(
            [(field.replace("builds[0]", f"builds[{shown}]", 1), name) for field, name in found],
            why="The value would be part of the SQL.",
            otherwise="and keep a secret out of the SQL.",
        )


def _credential_variable_error(found: List[Tuple[str, str]], *, why: str, otherwise: str) -> Any:
    """The refusal for ``found``, ``(field, variable)`` each; never a value."""
    from fluid_build.iac.unfilled_names import name_the_fields
    from fluid_build.util.env_templates import EnvTemplateError

    return EnvTemplateError(
        what=f"{name_the_fields(found)}, which looks like a credential",
        where=found[0][0],
        why=why,
        fix=(
            "If the value is not a secret, rename the variable outside the "
            f"password/secret/token/key family, {otherwise}"
        ),
        doc=doc_url(),
        extras={
            "fields": [field for field, _name in found],
            "variables": list(dict.fromkeys(name for _field, name in found)),
        },
    )


def _register_placeholder_secrets(*values: Any) -> None:
    """Register the value of every credential-named ``{{ env.X }}`` in ``values``.

    A build that runs SQL fills none of them in (:func:`_resolve_for_sql`), but an
    engine signs in from the same environment, and its error can quote what it
    read. An acquisition signs in with them, and a client's connect error can
    quote the whole connection. Registered, the value is masked by exact match wherever the shared
    redactor runs: the build output, the provider's apply log, and every log
    line the CLI's redacting filter sees. Names follow the redactor's own
    predicate for a variable (``is_credential_variable_name``). A name that only
    names an authentication mode (``AUTH_MODE``, ``SNOWFLAKE_AUTHENTICATOR``) is registered unless its value is a known
    mode word (``is_auth_mode_word``): a mode is a word of ordinary text, which an exact match
    would mask wherever its letters appear.
    """
    from fluid_build.observability.secret_redactor import (
        is_auth_mode_key_name,
        is_auth_mode_word,
        is_credential_variable_name,
        register_secret,
    )
    from fluid_build.util.env_templates import placeholder_names

    names: Set[str] = set()

    def _walk(value: Any) -> None:
        if isinstance(value, str):
            names.update(placeholder_names(value))
        elif isinstance(value, list):
            for item in value:
                _walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                _walk(item)

    for value in values:
        _walk(value)
    for name in sorted(names):
        value = os.environ.get(name)
        if not value or not is_credential_variable_name(name):
            continue
        if is_auth_mode_key_name(name) and is_auth_mode_word(value):
            continue
        register_secret(value)


def _redacted(exc: BaseException) -> str:
    """``exc`` as text for what is stored (``outcome["error"]``, a run record): a registered
    credential value is masked at any length."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    return redact_secret_text(str(exc))


def _printed(exc: BaseException) -> str:
    """``exc`` as text for a line only printed: a registered value shorter than 6 characters stays
    (``AWS_SECRET_ACCESS_KEY=test`` must not blank the column called ``test``), as on every
    printed console path. The stored copy of the same error is :func:`_redacted`'s."""
    from fluid_build.observability.secret_redactor import redact_secret_text

    return redact_secret_text(str(exc), short_values=False)


def _execute_embedded_sql_build(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    dry_run: bool = False,
    *,
    env: Optional[str] = None,
    as_written: Optional[Dict[str, Any]] = None,
    compute: Any = None,
) -> int:
    """Execute an embedded-SQL build on the runtime platform it declares.

    ``as_written`` is the contract before any ``{{ env.* }}`` resolution, when
    ``contract`` is a plan's, already preloaded: an Iceberg publish is judged by
    the variables as they are written.

    Embedded-SQL builds (``engine: sql`` / ``pattern: embedded-logic`` +
    ``properties.sql``) carry their transformation inline and do not ship a
    Python driver script, so the python runner is the wrong dispatch.

    ``execution.runtime.platform`` selects the executor:

    * ``local`` / ``duckdb`` / unset — the local provider's DuckDB engine
      (the historical behaviour, unchanged).
    * ``snowflake`` — the declared warehouse, via
      :func:`_execute_embedded_sql_build_snowflake`.
    * anything else — a hard error. This branch used to fall through to
      DuckDB, so a contract declaring ``platform: snowflake`` had its
      warehouse/database/schema/role accepted and silently discarded: the
      SQL ran against an in-process DuckDB, the rows landed in a local CSV,
      and the declared warehouse was never touched. Refusing beats
      downgrading a declared platform without telling anyone.

    ``{{ env.X }}`` placeholders in the build are resolved before any engine
    sees the SQL, except a credential-shaped one, which is refused in SQL and
    left as written elsewhere — the plan.json input shape resolved them (via
    ``resolve_contract_env_templates`` in :func:`run_builds_from_args`) and
    the YAML shape did not, so the same contract shipped a literal
    ``{{ env.SNOWFLAKE_DATABASE }}`` to the executor depending on which
    documented input the operator used. Resolving here makes both shapes
    identical.

    On the DuckDB engine, ``consumes[]`` is resolved to the relations the
    upstream products land (``_embedded_sql_io.resolve_consumes``): each entry
    the SQL reads becomes a view named by its ``exposeId``, read from the
    upstream's binding under the same ``env`` overlay this run uses. An entry
    the SQL does not read (no relation of that name) is lineage only, as it
    was before, and is not resolved. An explicit
    ``properties.parameters.inputs`` entry with the same name WINS on the
    collision, and the entry is then not resolved at all. An entry the SQL
    reads that is neither resolved nor covered fails the build before the SQL
    runs, and so does one naming this contract's own id. The
    result lands in S3 when the first expose is an AWS object-store binding,
    at the object the duckdb acquisition runner would write for it; a local
    binding is unchanged. An entry resolving to a GCP ``bigquery_table`` is
    read through the BigQuery API into a staged Parquet file first, and a
    first expose bound to one is loaded into that table by one load job after
    the SQL (``_embedded_sql_io.stage_bigquery_io`` /
    ``load_bigquery_landing``); a failed or short load fails the build. Any
    other landing this path cannot write (a ``gs://`` path, a GCS bucket,
    another warehouse) is refused before the SQL runs. An expose declaring
    ``policy.privacy.masking`` is refused on this path, which does not apply
    it.

    Returns 0 on success, 1 on failure.
    """
    import time

    build_id = build.get("id", "unknown")
    # Kept before resolution: the S3 landing judges a bucket or path by its
    # ``{{ env.X }}`` templates as written (an unset one is refused there, and by
    # the resolver below).
    unresolved_contract = contract
    # What a query selects is written to the output, so its SQL, parameters and stage
    # names may name no credential-shaped variable (:func:`_refuse_credentials_in_sql`),
    # and one in any other field stays as written (:func:`_resolve_for_sql`). Its value is
    # registered with the redactor all the same: an engine may quote its environment.
    _register_placeholder_secrets(build, contract)
    from fluid_build.util.env_templates import EnvTemplateError

    try:
        _refuse_credential_names(contract if as_written is None else as_written, build)
        _refuse_credential_names(contract, build)
        _refuse_credentials_in_sql(build)
        build = _resolve_for_sql(build)
        contract = _resolve_for_sql(contract, log=_SILENT_LOG)
    except EnvTemplateError as exc:
        _print_typed_error(exc)
        return 1
    platform = embedded_sql_platform(build)

    cprint(f"\n{'─' * 60}")
    engine_label = "local DuckDB" if platform in LOCAL_SQL_PLATFORMS else platform
    _show(f"🔷 Build '{one_line(build_id)}' (embedded-SQL / {one_line(engine_label)})")

    io = None
    if platform in LOCAL_SQL_PLATFORMS:
        planned, io = _plan_local_sql(unresolved_contract, build, contract_dir, env=env)
        if not planned:
            return 1

    if dry_run:
        props = build.get("properties") or {}
        sql_preview = (props.get("sql") or "").strip()[:200]
        _show(f"   [DRY RUN] Would execute SQL:\n{sql_preview}")
        return 0

    if platform not in LOCAL_SQL_PLATFORMS:
        if platform not in EMBEDDED_SQL_PLATFORMS:
            _show(
                f"   ❌ Build '{one_line(build_id)}' declares "
                f"execution.runtime.platform: '{one_line(platform)}', which has no "
                "embedded-SQL executor. forge-cli will not downgrade a declared "
                "platform to the local DuckDB engine. Supported: "
                f"{', '.join(sorted(EMBEDDED_SQL_PLATFORMS - {''}))}."
            )
            LOG.error(
                "embedded_sql_platform_unsupported build_id=%s platform=%s",
                build_id,
                platform,
            )
            return 1
        try:
            t0 = time.time()
            decided = {} if compute is None else {"compute": compute}
            rc = _execute_embedded_sql_build_snowflake(build, contract, **decided)
            if rc == 0:
                cprint(f"   ✅ Completed in {round(time.time() - t0, 2)}s on Snowflake")
            return rc
        except Exception as exc:
            _show(f"   ❌ Embedded-SQL build '{one_line(build_id)}' error: {_printed(exc)}")
            LOG.exception("embedded_sql_build_error build_id=%s", build_id)
            return 1

    written = unresolved_contract if as_written is None else as_written
    return _run_local_sql(build, contract, contract_dir, io, as_written=written)


def _plan_local_sql(
    unresolved_contract: Dict[str, Any],
    build: Dict[str, Any],
    contract_dir: Path,
    *,
    env: Optional[str],
) -> Tuple[bool, Any]:
    """``(planned, io)`` for a build on the local DuckDB engine; ``planned`` False if refused.

    Only a build carrying inline SQL reads the views (``io``): one without it
    (a multi-stage ``engine: sql`` build, whose stages the provider runs in
    ``dependsOn`` order in this one apply) keeps the provider's handling,
    except that a first expose it would write as a local file of the wrong
    kind (a BigQuery table, a ``gs://`` path) is refused.
    """
    has_inline_sql = bool(str((build.get("properties") or {}).get("sql") or "").strip())
    if has_inline_sql:
        io = _plan_duckdb_io(unresolved_contract, build, contract_dir, env=env)
        return io is not None, io
    from fluid_build._errors import FluidUserError
    from fluid_build._open_names import names_work, why_no_sql
    from fluid_build.providers.local.planner import is_multi_stage_build, validate_stage_build

    from ._embedded_sql_io import refuse_unlandable_first_expose, refuse_unlandable_stage_exposes

    if not names_work(build):
        _show(f"   ❌ {one_line(why_no_sql(unresolved_contract, build))}")
        LOG.error("embedded_sql_build_without_sql build_id=%s", build.get("id"))
        return False, None
    try:
        if is_multi_stage_build(build):
            # Everything that needs no data is checked here, so ``--dry-run`` refuses too
            # and nothing runs before the build is known to be runnable: the stage
            # structure, what the stages would land, and where.
            validate_stage_build(unresolved_contract, build)
            refuse_unlandable_stage_exposes(unresolved_contract, build)
        else:
            refuse_unlandable_first_expose(unresolved_contract, build)
    except FluidUserError as exc:
        _print_typed_error(exc)
        LOG.error("embedded_sql_io_refused build_id=%s code=%s", build.get("id"), exc.code)
        return False, None
    return True, None


def _run_local_sql(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    io: Any,
    *,
    as_written: Optional[Dict[str, Any]] = None,
) -> int:
    """Run the build on the local provider's DuckDB; 0 on success, 1 on failure.

    A BigQuery upstream is staged first and its copy removed afterwards; a
    BigQuery landing is loaded after the SQL, and a failed load fails the build.
    """
    import time

    from ._acquisition_common import utc_now_iso

    build_id = build.get("id", "unknown")
    staged_inputs: List[Path] = []
    # A BigQuery landing is recorded as a run, as the acquisition load is, so
    # ``fluid verify`` holds the table to the rows it landed.
    planned_landing = io.bigquery_landing if io is not None else None
    outcome: Dict[str, Any] = {}
    started_at = utc_now_iso()
    try:
        from fluid_build.providers.local.local import LocalProvider

        if io is not None and (io.bigquery_inputs or io.bigquery_landing is not None):
            io, staged_inputs = _stage_bigquery(io, contract_dir, build_id)

        # ``anchor_dir``: a relative ``location.path`` lands under the
        # source contract's directory, the same place the acquisition
        # runners write and ``fluid verify`` reads (it used to land under
        # whatever directory ``fluid apply`` was launched from).
        provider = LocalProvider(project="local", region="local", anchor_dir=contract_dir)
        mini_contract, actions = _local_sql_actions(
            provider, contract, build, io, as_written=as_written
        )
        t0 = time.time()
        result = provider.apply(actions=actions, plan={"contract": mini_contract})
        elapsed = round(time.time() - t0, 2)

        applied = result.get("applied", 0)
        failed = result.get("failed", 0)
        if failed == 0:
            cprint(f"   ✅ Completed in {elapsed}s — {applied} action(s) executed")
            written_files = []
            for r in result.get("results") or []:
                if r.get("status") == "ok":
                    written_files.extend(r.get("written", []))
            for p in written_files:
                _show(f"   📁 {one_line(p)}")
            if io is not None and io.bigquery_landing is not None:
                return _load_bigquery_result(io.bigquery_landing, build_id, outcome)
            return 0
        else:
            cprint(f"   ❌ Failed: {failed} action(s) failed")
            _print_action_errors(result.get("results") or [], io)
            outcome["error"] = f"{failed} action(s) failed"
            return 1
    except Exception as exc:
        if getattr(exc, "code", None) == "local_iceberg_unsupported":
            _print_typed_error(exc)  # why and how to fix, as the default apply prints it
            LOG.error("embedded_sql_io_refused build_id=%s code=%s", build_id, exc.code)
        else:
            _show(f"   ❌ Embedded-SQL build '{one_line(build_id)}' error: {_printed(exc)}")
            LOG.exception("embedded_sql_build_error build_id=%s", build_id)
        outcome["error"] = _redacted(exc)
        return 1
    finally:
        if staged_inputs:
            from ._embedded_sql_io import remove_staged

            remove_staged(staged_inputs)
        if planned_landing is not None:
            _record_bigquery_run(
                build, contract, contract_dir, planned_landing, started_at, outcome
            )


def _record_bigquery_run(
    build: Dict[str, Any],
    contract: Dict[str, Any],
    contract_dir: Path,
    landing: Any,
    started_at: str,
    outcome: Dict[str, Any],
) -> None:
    """Write the run record of a BigQuery-landing build; never changes the build's result."""
    from ._embedded_sql_io import write_bigquery_run_record

    facts = outcome.get("facts")
    error = outcome.get("error") or (None if facts else "the build did not reach the load")
    try:
        run_id = write_bigquery_run_record(
            contract, build, contract_dir, landing, started_at=started_at, facts=facts, error=error
        )
    except Exception as exc:  # noqa: BLE001 - reported; the load's outcome stands
        _show(f"   ⚠️  the run record could not be written: {_printed(exc)}")
        LOG.warning("embedded_sql_run_record_failed error=%s", type(exc).__name__)
        return
    if run_id is not None:
        LOG.info("embedded_sql_run_recorded build_id=%s run_id=%s", build.get("id"), run_id)


def _stage_bigquery(io: Any, contract_dir: Path, build_id: Any) -> Tuple[Any, List[Path]]:
    """Read every BigQuery upstream into a staged Parquet file, printing each read."""
    from ._embedded_sql_io import stage_bigquery_io

    io, staged, reads = stage_bigquery_io(io, contract_dir, build_id, logger=LOG)
    for read in reads:
        _show(
            f'   ⬇ read {int(read["rows"]):,} row(s) from BigQuery table {one_line(read["table"])} '
            f'for view "{one_line(read["view"])}"'
        )
    return io, staged


def _load_bigquery_result(landing: Any, build_id: Any, outcome: Dict[str, Any]) -> int:
    """Load the staged result into its BigQuery table; 0 only when the rows arrived.

    ``outcome`` gets the load's facts, or its error, for the run record.
    """
    from ._embedded_sql_io import load_bigquery_landing

    try:
        facts = load_bigquery_landing(landing, logger=LOG)
    except Exception as exc:  # noqa: BLE001 - a failed or short load fails the build
        _show(f"   ❌ BigQuery load into {one_line(landing.table_id)} failed: {_printed(exc)}")
        LOG.error("embedded_sql_bigquery_load_failed build_id=%s", build_id)
        outcome["error"] = _redacted(exc)
        return 1
    outcome["facts"] = facts
    _show(
        f"   ⬆ loaded {int(facts['rows']):,} row(s) into BigQuery table {one_line(facts['table'])} "
        f"(job {one_line(facts.get('job_id'))}, rows from {one_line(facts.get('rows_from'))})"
    )
    return 0


def _manifest_env(path: Any) -> Optional[str]:
    """The env a bundle's MANIFEST records (``fluid bundle --env``), or ``None``."""
    if not path or not str(path).lower().endswith((".tgz", ".tar.gz")):
        return None
    try:
        from fluid_build.forge.core.bundle import read_bundle_source

        source = read_bundle_source(Path(str(path)))
    except Exception:  # noqa: BLE001 - an unreadable bundle is reported elsewhere
        return None
    env = source.get("env") if source else None
    return str(env) if env else None


def _plan_env(plan_data: Optional[Dict[str, Any]]) -> Optional[str]:
    """The overlay env a plan's contract was loaded with, as the plan records it.

    ``contract_metadata.env``, which ``fluid plan`` writes under planDigest. A
    plan written before that key existed but made from a bundle links the
    bundle by ``contract_metadata.source_path``: its MANIFEST records the env.
    """
    meta = plan_data.get("contract_metadata") if isinstance(plan_data, dict) else None
    if not isinstance(meta, dict):
        return None
    env = meta.get("env")
    if isinstance(env, str) and env:
        return env
    return _manifest_env(meta.get("source_path"))


def _run_env(args: argparse.Namespace, plan_data: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The overlay env this run loaded its contract with.

    ``--env`` when given. Otherwise, for a ``plan.json`` (``plan_data``), the
    env the plan records (:func:`_plan_env`): the contract embedded in a plan
    was overlaid when it was planned, so ``fluid apply plan.json`` without
    ``--env`` runs in that env. For a bundle input (or ``--bundle``), the env
    its MANIFEST records, because a bundle carries its overlay already applied
    and is never re-overlaid.

    Raises ``CLIError(plan_env_mismatch)`` when ``--env`` disagrees with the env
    the plan records: the plan's contract carries the recorded env's bindings,
    so reading the upstreams with another env would mix two targets.
    """
    requested = getattr(args, "env", None) or None
    recorded = _plan_env(plan_data) if plan_data is not None else None
    if requested and recorded and str(requested) != recorded:
        raise CLIError(
            1,
            "plan_env_mismatch",
            {
                "plan": str(getattr(args, "contract", "")),
                "plan_env": recorded,
                "requested_env": str(requested),
                "hint": (
                    f"the plan was made with --env {recorded} and carries that overlay; "
                    f"apply it with --env {recorded} (or without --env), or re-plan with "
                    f"--env {requested}."
                ),
            },
        )
    if requested:
        return str(requested)
    if recorded:
        return recorded
    for candidate in (getattr(args, "contract", None), getattr(args, "bundle", None)):
        env = _manifest_env(candidate)
        if env:
            return env
    return None


def _runs_dir(contract_dir: Path, product_id: str, build_id: str) -> Optional[Path]:
    """Where a build's run records are (``FileStateStore``), for ids the store accepts."""
    from ._ids import IdentifierViolation, validate_identifier

    try:
        validate_identifier(product_id, kind="contract.id")
        validate_identifier(build_id, kind="build.id")
    except IdentifierViolation:
        return None
    return contract_dir / ".fluid" / "runs" / product_id / build_id / "runs"


def _run_ids(contract_dir: Path, product_id: str, build_id: str) -> Set[str]:
    """The run ids a build has recorded so far."""
    runs = _runs_dir(contract_dir, product_id, build_id)
    try:
        return {p.stem for p in runs.glob("*.json")} if runs and runs.is_dir() else set()
    except OSError:
        return set()


def _report_build(
    report: Any,
    contract_dir: Path,
    product_id: str,
    build_id: str,
    result: int,
    runs_before: Optional[Set[str]],
) -> None:
    """Record one build on ``report``, with the newest run record it wrote, if any.

    Run ids sort by time (``generate_run_id``), so the newest id this build
    added is its run. Nothing is read when no ``fluid apply`` report is open.
    """
    if report is None:
        return
    run: Optional[Dict[str, Any]] = None
    runs = _runs_dir(contract_dir, product_id, build_id)
    added = sorted(_run_ids(contract_dir, product_id, build_id) - (runs_before or set()))
    if runs is not None and added:
        try:
            loaded = json.loads((runs / f"{added[-1]}.json").read_text(encoding="utf-8"))
            run = loaded if isinstance(loaded, dict) else None
        except (OSError, ValueError):
            run = None
    report.record_build(build_id=build_id, status="succeeded" if result == 0 else "failed", run=run)


def _plan_landed_publish(
    contract: Dict[str, Any],
    as_written: Dict[str, Any],
    build: Dict[str, Any],
    contract_dir: Path,
) -> Tuple[Any, bool]:
    """``(publish, ok)`` for a build whose runner lands the file of a local Iceberg expose.

    ``publish`` is ``None`` for any other build. Planned, and its catalogue asked, before
    the build runs: a refusal prints the typed error and ``ok`` is False, and nothing was
    written (:class:`~._runner_iceberg_publish.LandedPublish`).
    """
    from fluid_build._errors import FluidUserError
    from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

    # Stdlib-only: a contract with no local Iceberg expose never loads the local provider.
    if not any(
        isinstance(e, dict) and asks_local_provider_for_iceberg(e.get("binding"))
        for e in as_written.get("exposes") or []
    ):
        return None, True

    from ._runner_iceberg_publish import LandedPublish

    position = next((i for i, b in enumerate(contract.get("builds") or []) if b is build), -1)
    try:
        return LandedPublish.plan(as_written, position, contract_dir), True
    except FluidUserError as exc:
        _print_typed_error(exc)
        LOG.error("landed_publish_refused build_id=%s code=%s", build.get("id"), exc.code)
        return None, False


def _plan_landed_publishes(
    contract: Dict[str, Any],
    as_written: Dict[str, Any],
    builds: List[Dict[str, Any]],
    contract_dir: Path,
) -> Tuple[Dict[int, Any], bool]:
    """``(publishes, ok)``: the publish of each build of ``builds`` whose runner lands the
    file of a local Iceberg expose, by ``id(build)``.

    Planned before any build runs: a refusal (the first one is printed) or a catalogue that
    cannot be reached stops the whole run with nothing written, and ``ok`` is False.
    """
    publishes: Dict[int, Any] = {}
    for build in builds:
        publish, ok = _plan_landed_publish(contract, as_written, build, contract_dir)
        if not ok:
            return {}, False
        if publish is not None:
            publishes[id(build)] = publish
    return publishes, True


def _publish_landed(publish: Any, build_id: str, result: int) -> int:
    """``result``, or 1 when the file the build landed could not be published.

    The build's own failure stands: a failed build publishes nothing.
    """
    if publish is None or result != 0:
        return result
    from fluid_build._errors import FluidUserError

    try:
        publish.publish()
    except FluidUserError as exc:
        _print_typed_error(exc)
        LOG.error("landed_publish_refused build_id=%s code=%s", build_id, exc.code)
        return 1
    except Exception as exc:  # noqa: BLE001 - the failed publish is recorded; the build fails
        _show(
            f"   ❌ Publishing the file landed by build '{one_line(build_id)}' failed: {_printed(exc)}"
        )
        LOG.error("landed_publish_failed build_id=%s error=%s", build_id, type(exc).__name__)
        return 1
    return 0


def run_builds_from_args(
    args: argparse.Namespace,
    logger: logging.Logger,
    *,
    force_run: bool = False,
    plan_data: Optional[Dict[str, Any]] = None,
    contract: Optional[Dict[str, Any]] = None,
    databricks_jobs: Optional[Dict[str, Any]] = None,
    databricks_pipelines: Optional[Dict[str, Any]] = None,
) -> int:
    """Execute builds from a FLUID contract.

    Loads the contract, filters by ``args.build_id`` if present, and
    dispatches each build to the dbt or python engine via
    :func:`is_dbt_build`. Returns 0 if no build failed, 1 otherwise.

    ``force_run=True`` (the default when called from ``fluid apply --build``)
    forces scheduled builds to run once — normally the scheduler owns the
    run, but apply may legitimately kick off a one-shot refresh.

    ``plan_data`` is the plan ``fluid apply`` already digest-verified and
    mode-checked when ``args.contract`` is a ``plan.json``. When given it is
    used as-is and the file is NOT re-read, so the builds that run are the
    ones the plan-binding gate attested.

    ``contract`` is the contract ``fluid apply`` already loaded (with its
    ``--env`` overlay) and schema-gated when ``args.contract`` is a contract
    or a bundle. When given it is used as-is and the file is NOT re-read, so
    the builds that run are the ones the gate validated.

    Every input shape anchors at the SOURCE contract's directory (relative
    ``binding.location.path``, dbt ``repository``, the ``.fluid`` state
    root): the contract itself, the contract a bundle's MANIFEST records, or
    the contract a plan records (through its bundle when it was planned from
    one). See :func:`fluid_build._contract_loader.source_contract_path`.

    Each build is recorded on the running ``fluid apply``'s Command Center
    report, when there is one (``observability.apply_run``): its status and
    the run record it wrote, and why the build phase failed.

    ``databricks_jobs`` (build id to the jobs the OpenTofu state holds) comes from
    the ``fluid apply`` that just provisioned them: a dbt build that runs on
    Databricks then runs its job now (:func:`_databricks_job_build`).
    ``databricks_pipelines`` is the same for the Lakeflow pipelines of lakeflow builds
    (:func:`_lakeflow_build`).
    """
    # Deferred imports to avoid circular import at module-load time:
    # base.py -> python.runner -> base.py (for _resolve_env_placeholders).
    from fluid_build._open_names import names_work, reads_open_names, runs_on_its_own_tool
    from fluid_build.engines.dbt._old_project import ContractSource

    from .dbt.runner import execute_dbt_build, resolve_dbt_project_path
    from .python.runner import execute_build, resolve_script_path

    global LOG
    LOG = logger

    # The bundle a verified plan binds, stamped on each Spark commit; never a plan read below.
    verified_bundle = plan_data.get("bundleDigest") if plan_data is not None else None
    contract_path = Path(args.contract)

    # A plan the caller hands over is run as it is, also when its file is gone by now.
    if plan_data is None and not contract_path.exists():
        raise CLIError(1, "contract_not_found", {"path": str(contract_path)})

    # Two input shapes are supported:
    #   1. ``<contract>.yaml`` — load via the standard FLUID loader
    #      (handles overlays, $ref bundling, alias normalization).
    #   2. ``<plan>.json`` — the build runner is being invoked from
    #      ``fluid apply <plan>.json --mode amend-and-build``. The plan
    #      embeds the FULL FLUID contract under ``plan["contract"]``
    #      (with ``builds[]`` intact) so we extract it directly. Without
    #      this branch the standard "load contract from path" path would
    #      treat plan.json as a contract, find no ``builds`` key, and
    #      log "No builds defined in contract" — leaving acquisition /
    #      hybrid-reference dbt builds as silent no-ops on the canonical
    #      stage-7 path the lab Taskfile uses.
    if str(contract_path).endswith(".json"):
        LOG.info(f"Loading contract from execution plan: {contract_path}")
        if plan_data is None:
            try:
                plan_data = json.loads(contract_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise CLIError(
                    1, "contract_load_failed", {"path": str(contract_path), "error": str(exc)}
                )
        contract = plan_data.get("contract") or {}
        contract_as_written = contract
        if not contract:
            raise CLIError(
                1,
                "plan_missing_contract",
                {
                    "path": str(contract_path),
                    "hint": (
                        "plan.json has no embedded ``contract`` key. "
                        "Re-run ``fluid plan <contract>.yaml --out <plan>.json`` "
                        "with a current forge-cli; older plan generators omit it."
                    ),
                },
            )
        contract = contract_as_written = contract_for_engines(contract)
        # Re-anchor ``contract_path`` at the original source file so build
        # runners can resolve contract-relative paths (e.g.
        # ``repository: ../../reference-assets/dbt_dv2_subscriber360``).
        # Without this, ``contract_path.parent`` below would point at
        # ``runtime/`` (where plan.json lives) and dbt project lookups
        # would resolve wrong. The source path is recorded by ``fluid
        # plan`` in ``contract_metadata.source_path``.
        # A plan made from a bundle records the BUNDLE as its source_path;
        # ``source_contract_path`` follows it to the contract the bundle's
        # MANIFEST records, so a bundle-planned build lands its data where a
        # contract-planned one does (it used to anchor at ``runtime/``).
        from fluid_build._contract_loader import applied_release, resolve_source_contract

        source_path_str = (plan_data.get("contract_metadata") or {}).get("source_path")
        if source_path_str or applied_release() is not None:
            source_path, why = resolve_source_contract(contract_path, plan_data=plan_data)
            if source_path is not None:
                LOG.info(f"Anchoring builds at source contract dir: {source_path.parent}")
                contract_path = source_path
            else:
                LOG.warning(
                    "source_contract_unresolved: plan %s %s; anchoring at plan dir %s "
                    "(relative paths in builds may not resolve)",
                    contract_path,
                    why,
                    contract_path.parent,
                )
        else:
            LOG.warning(
                "plan.json has no contract_metadata.source_path; anchoring at plan "
                "dir %s. Relative paths in builds (e.g. dbt repository) may not "
                "resolve. Re-run ``fluid plan`` with a current forge-cli to embed "
                "the source path.",
                contract_path.parent,
            )
        # Mirror the YAML loader's env-template + alias normalization that
        # ``load_contract_with_overlay`` would have done. Plan-embedded
        # contracts are still authored with ``{{ env.X }}`` placeholders;
        # the build runner needs them resolved before passing to engine
        # SDKs (dlt destination spec, dbt vars, target-snowflake config).
        # Apply the same secret-aware resolver the publish path uses so we
        # don't accidentally exfiltrate secret-named placeholders.
        try:
            from fluid_build._contract_loader import resolve_contract_env_templates

            contract = resolve_contract_env_templates(contract)
        except Exception as exc:  # noqa: BLE001 — defensive
            LOG.debug("env template resolution failed (non-fatal): %s", exc)
    else:
        # Standard YAML contract path (or a bundle).
        if contract is None:
            LOG.info(f"Loading contract: {contract_path}")
            try:
                contract = load_contract_with_overlay(
                    str(contract_path), getattr(args, "env", None), logger
                )
            except CLIError:
                raise
            except Exception as e:
                raise CLIError(
                    1, "contract_load_failed", {"path": str(contract_path), "error": str(e)}
                )
        contract_as_written = contract
        if str(contract_path).lower().endswith((".tgz", ".tar.gz")):
            # A bundle's own directory is not where its contract lives:
            # anchor at the source contract its MANIFEST records.
            from fluid_build._contract_loader import resolve_source_contract

            bundle_source, why = resolve_source_contract(contract_path)
            if bundle_source is not None:
                LOG.info(f"Anchoring builds at source contract dir: {bundle_source.parent}")
                contract_path = bundle_source
            else:
                LOG.warning(
                    "source_contract_unresolved: bundle %s %s; anchoring builds at the "
                    "bundle's directory %s (relative binding paths will not land where "
                    "the contract's author meant)",
                    contract_path,
                    why,
                    contract_path.resolve().parent,
                )

    builds = contract.get("builds", [])

    if not builds:
        LOG.warning("No builds defined in contract")
        return 0

    # ── Identifier guard (fail CLOSED) ───────────────────────────────────
    # This is the single runtime chokepoint for ``fluid apply --mode
    # amend-and-build``, which loads a contract WITHOUT jsonschema
    # validation. ``contract['id']`` and each ``build['id']`` flow into
    # ``RunContext.product_id`` / ``build_id`` (``_acquisition_common``)
    # and then into ``FileStateStore._build_dir`` (``_state``), which
    # joins them as ``<root>/runs/<product_id>/<build_id>`` with
    # ``parents=True`` and (historically) no sanitisation — so an
    # ``id`` like ``../../../../tmp/escape`` would write JSON OUTSIDE the
    # workspace. Validate every id here, BEFORE any runner runs and BEFORE
    # any state-store path is created, so a malicious contract is rejected
    # rather than traversing the filesystem. The parallel pipeline
    # (``cli/_acquisition_stage_ext``) already validates the same fields;
    # this closes the one-sided-guard gap on the runtime path.
    from ._ids import validate_build_ids

    # Only non-empty ids are checked: an absent/empty id cannot traverse
    # (``_build_dir`` falls back to a safe "product" default and
    # ``FileStateStore._confine()`` is the backstop), while a non-empty id
    # like ``../../../../tmp/escape`` is rejected here before any path is made.
    # ``fluid apply`` runs the same check before it applies anything
    # (``cli/apply.py::_gate_build_ids_for_apply``), so on the OpenTofu engine
    # an id is not refused here after ``tofu apply``; this one stays as the
    # backstop for any caller that skips it.
    validate_build_ids(contract)

    # The running ``fluid apply``'s run report, if any: each build is recorded on it.
    from fluid_build.observability.apply_run import current_apply_run

    report = current_apply_run()
    product_id = str(contract.get("id") or "")

    # Filter builds if specific ID requested. ``fluid apply`` refuses an id no
    # build has before it applies anything
    # (``cli/apply.py::_gate_selected_build_for_apply``), so on the OpenTofu
    # engine it is not refused here after ``tofu apply``; this one stays as the
    # backstop for any caller that skips it.
    if args.build_id:
        builds = [b for b in builds if b.get("id") == args.build_id]
        if not builds:
            LOG.error(f"Build not found: {args.build_id}")
            if report is not None:
                report.build_failed(f"build_not_found:{args.build_id}")
            return 1

    # The overlay env the contract above was loaded with, decided once and
    # before any build runs: a plan's recorded env that ``--env`` contradicts
    # is refused here, not after a first build has landed.
    run_env = _run_env(args, plan_data if str(args.contract).endswith(".json") else None)

    cprint(f"\n{'=' * 80}")
    cprint("🚀 FLUID Build Runner")
    cprint(f"{'=' * 80}")
    _show(f"Contract: {one_line(contract_path)}")
    cprint(f"Builds: {len(builds)}")
    if args.dry_run:
        cprint("Mode: DRY RUN")
    cprint(f"{'=' * 80}")

    # The warehouse of each Snowflake build, told before any build runs: a warehouse that
    # cannot be told stops the run before the first build.
    from fluid_build.compute_policy import ComputePolicyError
    from fluid_build.compute_run import prepare_run

    flag = getattr(args, "warehouse", None)
    try:
        computes = prepare_run(
            contract=contract,
            builds=builds,
            source=args.contract,
            plan_data=plan_data if str(args.contract).endswith(".json") else None,
            environment=run_env,
            flag=flag if isinstance(flag, str) else None,
            log=LOG,
        )
    except (ComputePolicyError, ValueError) as exc:
        _show(f"❌ {exc} {getattr(exc, 'remediation', '')}".rstrip())
        LOG.error("compute_refused kind=%s", getattr(exc, "kind", type(exc).__name__))
        if report is not None:
            report.build_failed("compute_refused")
        return 1

    # A runner that lands the file of a local Iceberg expose: its publish is planned and its
    # catalogue asked now, before any build runs, so a refusal leaves nothing written.
    landed_publishes: Dict[int, Any] = {}
    if not args.dry_run:
        landed_publishes, planned = _plan_landed_publishes(
            contract, contract_as_written, builds, contract_path.parent
        )
        if not planned:
            if report is not None:
                report.build_failed("landed_publish_refused")
            return 1

    total_executed = 0
    total_failed = 0
    total_skipped = 0
    # Of the skipped ones, the builds that name nothing to run and that no other tool runs.
    total_unnamed = 0
    # Builds whose engine runs on another platform: not run here, and not a
    # skip either, which means a missing artifact (see the guard below).
    total_external = 0
    # Builds not run because one they wait for did not succeed: counted as skipped, and no
    # missing artifact either. ``--build-id`` runs its one build and asks nothing, as each
    # task of the Airflow DAG calls it.
    total_waiting = 0
    needs: Dict[int, Tuple[str, ...]] = {}
    if not args.build_id:
        from fluid_build.util.build_dependencies import build_graph

        graph = build_graph(builds)
        if graph.warning:
            _show(f"⚠️  {one_line(graph.warning)}")
        needs = {id(builds[position]): ids for position, ids in graph.needs.items()}
        builds = [builds[position] for position in graph.order]
    # Builds that failed or were not run, so nothing that waits for one runs; and the ones not
    # run that --allow-skipped-builds says are made elsewhere, which hold nothing up.
    unsuccessful: Set[str] = set()
    made_elsewhere: Set[str] = set()
    skipped_is_bad = not getattr(args, "allow_skipped_builds", False)
    previous, before = "", (0, 0)
    from fluid_build.providers._duckdb_sandbox import folders_may_have_changed

    for build in builds:
        ended = (total_failed + total_waiting, total_skipped)
        if ended != before:
            bad = ended[0] > before[0] or skipped_is_bad
            (unsuccessful if bad else made_elsewhere).add(previous)
        previous, before = str(build.get("id") or ""), ended
        # A build (dbt, a script, a plugin) makes folders of any name: the next contract SQL has
        # them looked at again, and so has what runs after the last one.
        folders_may_have_changed()
        build_id = build.get("id", "unknown")
        waited = needs.get(id(build), ())
        waits_for = next((u for u in waited if u in unsuccessful), None)
        not_here = next((u for u in waited if u in made_elsewhere), None)
        if waits_for is None and not_here is not None:
            _show(
                f"\n⚠️  Build '{one_line(build_id)}' waits for build '{one_line(not_here)}', which "
                "was not run here: it reads what is there from an earlier run."
            )
        if waits_for is not None:
            _show(
                f"\n⏭️  Build '{one_line(build_id)}' skipped: it waits for build "
                f"'{one_line(waits_for)}', which did not succeed."
            )
            total_waiting += 1
            if report is not None:
                report.record_build(
                    build_id=build_id,
                    status="skipped",
                    reason=f"dependency_not_successful:{waits_for}",
                )
            continue
        runs_before = _run_ids(contract_path.parent, product_id, build_id) if report else None

        if is_lakeflow_build(build) or is_databricks_job_build(build):
            # Runs in the Databricks workspace: a Lakeflow pipeline update or a dbt job run,
            # started now when this apply provisioned it, else reported as run there.
            workspace_result = (
                _lakeflow_build(contract, build, report, databricks_pipelines, args)
                if is_lakeflow_build(build)
                else _databricks_job_build(contract, build, report, databricks_jobs, args)
            )
            if workspace_result is None:
                total_external += 1
                continue
            result = workspace_result
            _report_build(report, contract_path.parent, product_id, build_id, result, runs_before)
            if result == 0:
                total_executed += 1
            else:
                total_failed += 1
                if args.fail_fast:
                    break
            continue

        if is_externally_run_build(build):
            _report_externally_run_build(build, build_id, report, contract)
            total_external += 1
            continue

        if _runs_outside_forge_continuously(build):
            _report_continuous_outside_forge(build, build_id, report)
            total_external += 1
            continue

        landed = landed_publishes.get(id(build))
        if landed is not None:
            landed.arm()

        if is_acquisition_build(build):
            sample_rows = getattr(args, "sample_rows", None)
            # A plan's contract had its ``{{ env.* }}`` templates resolved
            # above (an unset or empty variable stays as written, for the
            # dispatcher to refuse): the Iceberg sink
            # preflight reads the bucket template from the plan as written.
            result = _execute_acquisition_build(
                build,
                contract,
                contract_path.parent,
                dry_run=args.dry_run,
                sample_rows=sample_rows,
                as_written=contract_as_written,
                env=run_env,
            )
            result = _publish_landed(landed, build_id, result)
            _report_build(report, contract_path.parent, product_id, build_id, result, runs_before)
            if result == 0:
                total_executed += 1
            else:
                total_failed += 1
                if args.fail_fast:
                    break
            continue

        if is_spark_job_build(build):
            from .spark._desired import StampSource

            # forge's Spark runner, ahead of inline SQL (a Spark job's SQL is Spark's): one
            # run of a scheduled build, waited for. A stream is kept running by this apply's
            # spark.reconcile action, not run here.
            spark_result = _execute_spark_build(
                contract,
                build,
                dry_run=args.dry_run,
                workspace=applied_input_folder(contract_path),
                # stamped on each commit: the contract's digest as written, and a plan's bundle
                stamp_source=StampSource(contract_as_written, verified_bundle),
            )
            if spark_result is None:
                _report_spark_stream(build_id, report)
                total_external += 1
                continue
            result = spark_result
        elif is_embedded_sql_build(build) and (refusal := code_language_refusal(build)):
            what, why, fix = said(refusal)
            cprint(f"\n❌ {what}\n   {why}\n   {fix}", markup=False)
            result = 1
        elif is_embedded_sql_build(build):
            # An inline-SQL build that ALSO declares a dbt(-adapter) engine
            # still runs via the local DuckDB engine below — NOT dbt. Surface
            # that explicitly so ``engine: dbt`` is never silently ignored.
            if is_dbt_build(build):
                _show(
                    f"\n⚠️  Build '{one_line(build_id)}' sets engine "
                    f"'{one_line(build.get('engine'))}' but carries inline SQL "
                    f"('properties.sql'); running it via the local DuckDB "
                    f"engine, not dbt. To run dbt, point the build at a dbt "
                    f"project (repository + dbt_project.yml) instead of inline "
                    f"SQL."
                )
            # Bug A4-A fix: embedded-SQL builds (engine: sql / pattern:
            # embedded-logic + properties.sql) carry their SQL inline and do
            # NOT have an external Python script.  They are executed via the
            # local provider's DuckDB engine, not the python runner.
            # Previously they fell through to the python-runner branch and
            # emitted the confusing "Script not found: ingest.py" warning.
            result = _execute_embedded_sql_build(
                build,
                contract,
                contract_path.parent,
                dry_run=args.dry_run,
                env=run_env,
                as_written=contract_as_written,
                **({"compute": computes[id(build)]} if id(build) in computes else {}),
            )
        elif is_dbt_build(build):
            project_dir = resolve_dbt_project_path(contract_path, build)
            if not project_dir:
                repository = build.get("repository", "./")
                expected = (contract_path.parent / repository / "dbt_project.yml").resolve()
                _show(
                    f"\n⚠️  Build '{one_line(build_id)}' - dbt project not found: {one_line(expected)}"
                )
                total_skipped += 1
                if report is not None:
                    report.record_build(build_id=build_id, status="skipped")
                continue

            result = execute_dbt_build(
                build,
                project_dir,
                contract_path.parent,
                dry_run=args.dry_run,
                delay=args.delay,
                no_output=args.no_output,
                fail_fast=args.fail_fast,
                force_run=force_run,
                # Forward the apply mode so destructive modes (replace
                # / replace-and-build) append ``--full-refresh`` to dbt.
                apply_mode=getattr(args, "mode", None),
                contract=contract,
                **({"compute": computes[id(build)]} if id(build) in computes else {}),
                source=ContractSource.of(contract_path, run_env),
            )
        elif _spark_without_runner(build):
            result = _refuse_spark_without_runner(build_id)
        elif reads_open_names(contract) and not (build.get("properties") or {}).get("model"):
            # From 0.8 on a script the contract does not name is never run, ``ingest.py`` too.
            if runs_on_its_own_tool(build):
                _show(
                    f"\n⏭️  Build '{one_line(build_id)}' names no script (properties.model): "
                    "its own tool runs it, and forge-cli runs nothing for it."
                )
                _record_run_elsewhere(build_id, report)
                total_external += 1
                continue
            _show(
                f"\n⚠️  Build '{one_line(build_id)}' names no script (properties.model), so "
                "nothing is run for it. A script the contract does not name is not run."
                + (" Its SQL runs in a plain fluid apply." if names_work(build) else "")
            )
            total_skipped += 1
            total_unnamed += 1
            if report is not None:
                report.record_build(build_id=build_id, status="skipped")
            continue
        else:
            # Resolve script path
            script_path = resolve_script_path(contract_path, build)

            if not script_path:
                repository = build.get("repository", "./")
                properties = build.get("properties", {})
                model = properties.get("model", "ingest")
                # The two paths that ``resolve_script_path`` tried.
                folder = contract_path.parent / repository
                tried = f"{one_line(folder / f'{model}.py')} or {one_line(folder / model)}"

                _show(
                    f"\n⚠️  Build '{one_line(build_id)}' - Script not found: {tried}\n"
                    "   Hint: for inline-SQL builds use ``engine: sql`` (or "
                    "``pattern: embedded-logic`` + ``properties.sql``). "
                    "For Python builds, create the script at one of these two paths."
                )
                total_skipped += 1
                if report is not None:
                    report.record_build(build_id=build_id, status="skipped")
                continue

            # Execute build
            result = execute_build(
                build,
                script_path,
                contract_path.parent,
                dry_run=args.dry_run,
                delay=args.delay,
                no_output=args.no_output,
                fail_fast=args.fail_fast,
                force_run=force_run,
            )

        result = _publish_landed(landed, build_id, result)
        _report_build(report, contract_path.parent, product_id, build_id, result, runs_before)
        if result == 0:
            total_executed += 1
        else:
            total_failed += 1
            if args.fail_fast:
                break

    folders_may_have_changed()

    # Final summary
    cprint(f"\n{'=' * 80}")
    cprint("📈 Overall Summary")
    cprint(f"{'=' * 80}")
    cprint(f"Total builds: {len(builds)}")
    success(f"Executed: {total_executed}")
    console_error(f"Failed: {total_failed}")
    cprint(f"⏭️  Skipped: {total_skipped + total_waiting}")
    if total_external:
        cprint(f"🛰️  Run outside forge-cli: {total_external}")
    cprint(f"{'=' * 80}\n")

    if total_failed:
        return 1

    # Such a build is valid, so no gate before this one stops at it: no data must not end green.
    if total_unnamed and not getattr(args, "allow_skipped_builds", False):
        if report is not None:
            report.build_failed("builds_name_nothing")
        console_error(
            f"Nothing was run for {total_unnamed} build(s) that no other tool runs. Name what to "
            "run (properties.sql or properties.model), or pass --allow-skipped-builds if nothing "
            "is meant to run."
        )
        LOG.error("build.names_nothing count=%d total=%d", total_unnamed, len(builds))
        return 1

    # Green-on-nothing guard. A build-augmented apply whose every build was
    # skipped used to exit 0: the DDL landed, no transformation ran, no rows
    # were produced, and CI reported a successful data-product deployment
    # against an empty table. "Nothing ran" is not "success" — a missing dbt
    # project or driver script is a broken deployment, not a no-op.
    # ``--allow-skipped-builds`` is the explicit opt-in for contracts whose
    # build artifacts legitimately live outside the checkout.
    if total_skipped and not total_executed:
        if getattr(args, "allow_skipped_builds", False):
            LOG.warning(
                "build.all_skipped_allowed skipped=%d (--allow-skipped-builds)",
                total_skipped,
            )
            return 0
        if report is not None:
            report.build_failed("builds_all_skipped")
        console_error(
            f"Every build was skipped ({total_skipped + total_waiting}/"
            f"{len(builds) - total_external}) — nothing "
            "was transformed and no rows were produced. Fix the missing build "
            "artifact(s) reported above, or pass --allow-skipped-builds if the "
            "skip is expected."
        )
        LOG.error(
            "build.all_skipped skipped=%d total=%d", total_skipped, len(builds) - total_external
        )
        return 1

    # Nothing failed, so the build they wait for was not run: their tables are missing or old.
    if total_waiting:
        if report is not None:
            report.build_failed("builds_waiting_not_run")
        console_error(
            f"{total_waiting} build(s) were not run, because a build they wait for was not run. "
            "Fix the missing build artifact(s) reported above, write condition: completion where a "
            "build should run all the same, or pass --allow-skipped-builds if the skip is expected."
        )
        LOG.error("build.waiting_not_run count=%d total=%d", total_waiting, len(builds))
        return 1

    return 0
