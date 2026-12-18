# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Airflow schedule engine.

Generates Airflow DAG Python files from FLUID contracts.  Provider-aware:
dispatches to GCP, AWS, or Snowflake operator emitters
(:mod:`fluid_build.schedulers.airflow._operators`) based on the ``provider``
parameter. This is the one renderer for a contract's ``orchestration`` section:
``fluid generate schedule``, ``fluid export --engine airflow`` and the
providers' ``export()`` all come through :func:`render_dag`.  A scheduled
build's own DAG is :mod:`fluid_build.schedulers.airflow.fluid_apply`.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.alerts.routes import AlertPlan
from fluid_build.engines.base import Severity, ValidationIssue
from fluid_build.providers.common.codegen_utils import (
    airflow_dag_import,
    airflow_standard_import,
    convert_schedule_to_airflow,
    detect_circular_dependencies,
    generate_file_header,
    py_str_literal,
    sanitize_identifier,
    task_edges,
    task_upstream_ids,
    unique_task_identifiers,
)
from fluid_build.schedulers.airflow._alerts import (
    RenderedAlerts,
    alert_plan_or_none,
    render_alerts,
)
from fluid_build.schedulers.airflow._operators import (
    EMITTERS,
    HELPER_NAMES,
    HELPERS,
    IMPORTS,
    RESERVED_NAMES,
    UNMAPPED,
    TaskContext,
    generic_task,
)
from fluid_build.schedulers.base import ScheduleEngine, ScheduleGenerationResult, ScheduleIntent
from fluid_build.schedulers.registry import register_scheduler

#: Set to 1 to render tasks no emitter maps as log-only tasks instead of refusing.
ALLOW_UNMAPPED_ENV = "FLUID_AIRFLOW_ALLOW_UNMAPPED"

#: Header lines each provider adds to the DAG docstring, as
#: ``{provider_config key: header key}``.
_HEADER_FIELDS: Dict[str, Dict[str, str]] = {
    "aws": {"account_id": "aws_account", "region": "aws_region"},
    "gcp": {"project": "gcp_project", "region": "gcp_region"},
    "snowflake": {"account": "snowflake_account", "database": "database", "warehouse": "warehouse"},
}


@register_scheduler
class AirflowScheduler(ScheduleEngine):
    """Airflow DAG generator — works with any cloud provider."""

    name = "airflow"
    supported_platforms = None  # platform-agnostic

    def generate(
        self,
        contract: Dict[str, Any],
        *,
        provider: Optional[str] = None,
        provider_config: Optional[Dict[str, Any]] = None,
        schedule_intent: Optional[ScheduleIntent] = None,
    ) -> ScheduleGenerationResult:
        orchestration = contract.get("orchestration", {})
        tasks = orchestration.get("tasks", [])
        contract_id = contract.get("id", "unknown")
        contract_name = contract.get("name", contract_id)
        # `or`: a null or empty value in the YAML is "not set", not a schedule.
        schedule = orchestration.get("schedule") or "0 2 * * *"
        timezone = orchestration.get("timezone") or "UTC"

        if schedule_intent:
            schedule = schedule_intent.schedule or schedule
            timezone = schedule_intent.timezone or timezone
            if schedule_intent.tasks:
                tasks = schedule_intent.tasks

        provider = provider or contract.get("provider", "")
        provider_config = dict(provider_config or {})
        # Per-run overrides ride in provider_config (the base signature is fixed):
        # the DAG id and the schedule a caller asked for on the command line.
        dag_id = provider_config.pop("dag_id", None)
        schedule = provider_config.pop("schedule", None) or schedule
        allow_unmapped = bool(provider_config.pop("allow_unmapped", False)) or (
            os.environ.get(ALLOW_UNMAPPED_ENV, "").strip().lower() in ("1", "true", "yes")
        )
        _refuse_unrendered_tasks(tasks)
        provider_tasks = list(tasks)

        dag_code = _render(
            contract_id,
            contract_name,
            schedule,
            timezone,
            provider,
            provider_config,
            provider_tasks,
            allow_unmapped=allow_unmapped,
            dag_id=dag_id,
            alerts=alert_plan_or_none(contract),
        )
        dag_filename = f"{sanitize_identifier(dag_id or contract_id)}_dag.py"
        return {dag_filename: dag_code}

    def validate(
        self,
        contract: Dict[str, Any],
    ) -> List[ValidationIssue]:
        issues: List[ValidationIssue] = []
        orchestration = contract.get("orchestration")
        if not orchestration:
            issues.append(
                ValidationIssue(
                    message="Contract missing 'orchestration' section",
                    severity=Severity.ERROR,
                    field="orchestration",
                )
            )
            return issues

        tasks = orchestration.get("tasks")
        if not tasks:
            issues.append(
                ValidationIssue(
                    message="Orchestration has no tasks",
                    severity=Severity.WARNING,
                    field="orchestration.tasks",
                )
            )

        for _index, task_id, kind in _unrendered_tasks(tasks or []):
            issues.append(
                ValidationIssue(
                    message=_cannot_render(task_id, kind),
                    severity=Severity.ERROR,
                    field=f"orchestration.tasks[{task_id}].type",
                )
            )

        # Check for duplicate task IDs
        task_ids = [t.get("taskId") for t in (tasks or [])]
        if len(task_ids) != len(set(task_ids)):
            issues.append(
                ValidationIssue(
                    message="Duplicate task IDs found in orchestration",
                    severity=Severity.ERROR,
                    field="orchestration.tasks",
                )
            )

        # Validate dependencies reference existing tasks
        task_id_set = set(task_ids)
        for task in tasks or []:
            for dep, key in task_edges(task):
                if dep not in task_id_set:
                    issues.append(
                        ValidationIssue(
                            message=f"Task '{task.get('taskId')}' depends on non-existent task '{dep}'",
                            severity=Severity.ERROR,
                            field=f"orchestration.tasks[{task.get('taskId')}].{key}",
                        )
                    )

        return issues

    def render_refusals(self, contract: Dict[str, Any]) -> List[str]:
        """A message for each ``orchestration.tasks`` entry that is not a ``provider_action``:
        the only kind this renderer makes an operator of, and ``fluid generate schedule`` refuses
        a contract that names another."""
        orchestration = contract.get("orchestration")
        tasks = orchestration.get("tasks") if isinstance(orchestration, dict) else None
        if not isinstance(tasks, list):
            return []
        return [
            f"orchestration.tasks[{index}].type: {_cannot_render(task_id, kind)} "
            "Until then `fluid generate schedule` refuses this contract."
            for index, task_id, kind in _unrendered_tasks(tasks)
        ]


def render_dag(
    contract: Dict[str, Any],
    *,
    provider: Optional[str] = None,
    provider_config: Optional[Dict[str, Any]] = None,
    allow_unmapped: bool = False,
) -> str:
    """The DAG source for ``contract``'s ``orchestration`` section.

    ``provider`` defaults to ``contract["provider"]``. ``provider_config`` takes
    ``project`` / ``region`` (gcp), ``account_id`` / ``region`` (aws) and
    ``connection_id`` / ``account`` / ``database`` / ``warehouse`` (snowflake).
    Raises ``ValueError`` when a task names an action the provider cannot render
    (``allow_unmapped=True``, or ``FLUID_AIRFLOW_ALLOW_UNMAPPED=1``, renders those as
    log-only tasks and logs a WARNING), when a task is not a ``provider_action`` (it is named,
    never left out), when the contract has no ``orchestration`` section or it has no tasks:
    callers (a provider's ``export()``) turn that into their own error.
    """
    orchestration = contract.get("orchestration")
    if not orchestration:
        raise ValueError("Contract missing orchestration section")
    if not orchestration.get("tasks"):
        raise ValueError("Orchestration has no tasks")
    config = dict(provider_config or {})
    if allow_unmapped:
        config["allow_unmapped"] = True
    (files,) = (
        AirflowScheduler().generate(contract, provider=provider, provider_config=config).values()
    )
    return files


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _unrendered_tasks(tasks: List[Any]) -> List[Tuple[int, str, str]]:
    """``(index, task id, "type 'x'" or "no type")`` for every task that is not a
    ``provider_action``: the only kind this renderer makes an operator of. A task that is not a
    mapping is named by its place in the list."""
    out: List[Tuple[int, str, str]] = []
    for index, task in enumerate(tasks):
        if isinstance(task, dict) and task.get("type") == "provider_action":
            continue
        if not isinstance(task, dict):
            out.append((index, f"#{index + 1}", f"no task mapping ({type(task).__name__})"))
            continue
        kind = task.get("type")
        out.append(
            (
                index,
                str(task.get("taskId") or f"#{index + 1}"),
                f"type {str(kind)!r}" if kind is not None else "no type",
            )
        )
    return out


def _cannot_render(task_id: str, kind: str) -> str:
    """Why the renderer refuses one task: said in these words by ``fluid validate`` and by
    ``fluid generate schedule``."""
    return (
        f"Task {task_id!r} has {kind}, which the Airflow scheduler cannot render: it makes "
        "operators of provider_action tasks only, so no DAG can hold it, and one that left it "
        "out would still run green. Remove the task, or run it outside the DAG."
    )


def _refuse_unrendered_tasks(tasks: List[Any]) -> None:
    """Refuse a section with a task this renderer cannot make an operator of, naming each.

    Leaving them out wrote a DAG with the other tasks (or none), succeeded, and never ran what
    the contract declared; the task a ``dependsOn`` named was then skipped with a comment."""
    unrendered = _unrendered_tasks(tasks)
    if not unrendered:
        return
    listing = ", ".join(f"{task_id} ({kind})" for _index, task_id, kind in unrendered)
    if len(unrendered) == len(tasks):
        lead = (
            "The orchestration section has no provider_action task to render, so the DAG "
            "would be empty and still run green."
        )
    else:
        lead = (
            "The orchestration section has tasks the Airflow scheduler cannot render, so the "
            "DAG would leave them out and still run green."
        )
    raise ValueError(
        f"{lead} Only provider_action tasks are rendered here; these are not: {listing}. "
        "Remove them, or run them outside the DAG."
    )


def _render(
    contract_id: str,
    contract_name: str,
    schedule: str,
    timezone: str,
    provider: Optional[str],
    provider_config: Dict[str, Any],
    tasks: List[Dict[str, Any]],
    *,
    allow_unmapped: bool = False,
    dag_id: Optional[str] = None,
    alerts: Optional[AlertPlan] = None,
) -> str:
    """Assemble one DAG file: header, imports, alerts, DAG, helpers, tasks, edges.

    A task whose action no emitter maps would render as a log line and run green
    without doing what the contract says. That is refused (``ValueError`` naming
    every such task) unless ``allow_unmapped``, which renders the log lines and
    logs a WARNING listing them. ``alerts`` is the product's alert plan
    (:mod:`fluid_build.schedulers.airflow._alerts`).
    """
    provider_lower = (provider or "").lower()
    emit = EMITTERS.get(provider_lower)
    # One task per id: the DAG is keyed by task id, and two blocks with one id fail
    # Airflow's import with DuplicateTaskIdFound. The last declaration wins.
    tasks = list({t.get("taskId") or "": t for t in tasks}.values())
    if not tasks:
        raise ValueError(
            "The orchestration section has no provider_action task to render, so the DAG "
            "would be empty and still run green. Other task types are not rendered here."
        )
    identifiers = unique_task_identifiers(tasks, reserved=RESERVED_NAMES)

    task_blocks: List[str] = []
    uses: set = set()
    unmapped: List[str] = []
    for task in tasks:
        ctx = TaskContext(
            task=task, var=identifiers[task.get("taskId") or ""], config=provider_config
        )
        code, used = (emit or generic_task)(ctx)
        task_blocks.append(code)
        uses |= used
        if UNMAPPED in used:
            unmapped.append(f"{ctx.task_id} ({ctx.action or 'no action'})")
    if unmapped:
        listing = ", ".join(unmapped)
        if not allow_unmapped:
            raise ValueError(
                f"{len(unmapped)} task(s) name an action {provider or 'no provider'!r} cannot "
                f"render, so the DAG would run them as a log line and still succeed: {listing}. "
                f"Fix the action, or set {ALLOW_UNMAPPED_ENV}=1 "
                "(generate-airflow --allow-unmapped) to render them as log-only tasks."
            )
        logging.getLogger(__name__).warning(
            "Airflow DAG %s: %d task(s) are log-only, they do not run their action: %s",
            contract_id,
            len(unmapped),
            listing,
        )

    header_kwargs = {
        header_key: provider_config[config_key]
        for config_key, header_key in _HEADER_FIELDS.get(provider_lower, {}).items()
        if provider_config.get(config_key)
    }
    dag_code = generate_file_header(
        contract_id=contract_id,
        contract_name=contract_name,
        provider=provider or "generic",
        schedule=schedule,
        timezone=timezone,
        **header_kwargs,
    )
    rendered = RenderedAlerts()
    if alerts is not None:
        rendered = render_alerts(
            alerts,
            dag_id=sanitize_identifier(dag_id or contract_id),
            product_id=_plain_product_id(contract_id),
        )
    dag_code += "\n\n" + _generate_imports(uses, extra=rendered.imports)
    if rendered.active:
        notes = "\n#\n".join(
            "\n".join(f"# {line}" for line in _comment_lines(note)) for note in rendered.notes
        )
        dag_code += "\n\n" + notes + "\n\n" + rendered.definitions.rstrip("\n")
    dag_code += "\n\n" + _generate_dag_definition(
        contract_id, contract_name, schedule, timezone, provider, dag_id, alerts=rendered.active
    )
    helpers = [HELPERS[name] for name in HELPER_NAMES if name in uses]
    if helpers:
        dag_code += "\n\n# Helper functions\n\n" + "\n\n".join(h.rstrip() for h in helpers)
    dag_code += "\n\n# Task definitions\n" + "\n\n".join(task_blocks)
    dag_code += "\n\n" + _generate_dependencies(tasks, identifiers)
    return dag_code


def _generate_imports(uses: set, extra: str = "") -> str:
    """The shared imports plus one line per operator the tasks use, then ``extra`` (the
    alerts' notifier imports)."""
    base = (
        "from datetime import datetime, timedelta\n"
        "from zoneinfo import ZoneInfo\n"
        + airflow_dag_import()
        + airflow_standard_import("PythonOperator")
        + "import json\nimport logging\n"
    )
    operators = [IMPORTS[name] for name in IMPORTS if name in uses]
    if operators:
        base += "\n".join(operators) + "\n"
    if extra:
        base += "\n" + extra.rstrip("\n") + "\n"
    return base + "\nlogger = logging.getLogger(__name__)"


def _generate_dependencies(tasks: List[Dict[str, Any]], identifiers: Dict[str, str]) -> str:
    """``upstream >> downstream`` for every edge between two tasks in this DAG.

    A dependency on a task that is not in the DAG (one the section never declares: a task of
    another type is refused before it gets here) is skipped with a comment. Emitting a name for it would
    either leave an undefined name that fails the whole DAG at import, or, since
    sanitising is not injective, wire the edge to a different task.
    """
    lines = ["# Task dependencies"]
    for task in tasks:
        depends_on = task_upstream_ids(task)
        downstream = identifiers[task.get("taskId") or ""]
        present = [identifiers[d] for d in depends_on if d in identifiers]
        for dep in depends_on:
            if dep not in identifiers:
                lines.append(f"# dependency on non-DAG task {dep!r} skipped".replace("\n", " "))
        if len(present) == 1:
            lines.append(f"{present[0]} >> {downstream}")
        elif present:
            lines.append(f"[{', '.join(present)}] >> {downstream}")
    if len(lines) == 1:
        lines.append("# No dependencies defined")
    return "\n".join(lines)


def _plain_product_id(contract_id: str) -> str:
    """``contract_id`` when it is a plain identifier, else its sanitised form: alert text puts
    it into Jinja templates, which nothing but an identifier may reach."""
    from fluid_build.build_runners._ids import IdentifierViolation, validate_identifier

    try:
        return validate_identifier(contract_id, kind="contract.id")
    except IdentifierViolation:
        return sanitize_identifier(contract_id)


def _comment_lines(text: str, width: int = 76) -> List[str]:
    """``text`` wrapped into comment lines (no ``#``), at most ``width`` wide."""
    lines: List[str] = []
    current = ""
    for word in text.split():
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}" if current else word
    if current:
        lines.append(current)
    return lines


def _generate_dag_definition(
    contract_id: str,
    contract_name: str,
    schedule: str,
    timezone: str,
    provider: Optional[str],
    dag_id: Optional[str] = None,
    *,
    alerts: bool = False,
) -> str:
    """Generate DAG definition with default arguments.

    ``dag_id`` overrides only the id; the tags and the description keep the contract id.
    ``alerts``: the file defines ``ALERT_TASK_ARGS`` and ``ALERT_DAG_ARGS``, which this merges
    into ``default_args`` and passes to ``DAG``.
    """
    airflow_schedule = convert_schedule_to_airflow(schedule)
    tags = ["fluid", "auto-generated"]
    if provider:
        tags.append(provider.lower())
    tags.append(contract_id)

    task_args = "    **ALERT_TASK_ARGS,\n" if alerts else ""
    dag_args = "    **ALERT_DAG_ARGS,\n" if alerts else ""
    # All contract-derived values are emitted as repr()-escaped literals so a
    # malicious name/timezone/schedule cannot break out and inject code that
    # Airflow would run at DAG-parse time. dag_id is an identifier (no quotes).
    return f"""# Default DAG arguments
default_args = {{
    'owner': 'fluid-forge',
    'depends_on_past': False,
    'email_on_failure': False,
    'email_on_retry': False,
    'retries': 3,
    'retry_delay': timedelta(minutes=5),
    'execution_timeout': timedelta(hours=2),
{task_args}}}

# DAG definition
dag = DAG(
    dag_id={py_str_literal(sanitize_identifier(dag_id or contract_id))},
    default_args=default_args,
    description={py_str_literal(contract_name)},
    schedule={py_str_literal(airflow_schedule)},
    start_date=datetime(2026, 1, 1, tzinfo=ZoneInfo({py_str_literal(timezone)})),
    catchup=False,
    max_active_runs=1,
    tags={tags!r},
{dag_args})"""
