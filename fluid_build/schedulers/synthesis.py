# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Synthesize an ``orchestration`` section from a contract's ``builds`` entries.

When the LLM generates a contract, it produces ``builds`` (transformations)
but not ``orchestration`` (scheduling).  The scheduler generators require
``orchestration.tasks`` to produce DAG files.  This module bridges the gap
by deriving a reasonable default orchestration from the build steps.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from fluid_build.schedulers.base import named_action
from fluid_build.util.contract import is_unscheduled_build, unscheduled_trigger_type
from fluid_build.util.dbt_engine import is_dbt_engine

# Provider + engine → scheduler action mapping.
# Keys are (provider, engine) tuples; values are the action string used
# by the scheduler generators to pick the right operator.
_ACTION_MAP: Dict[tuple, str] = {
    ("gcp", "sql"): "gcp.bigquery.query",
    ("gcp", "python"): "gcp.dataflow.run",
    ("gcp", "dataform"): "gcp.dataform.run",
    ("aws", "sql"): "aws.athena.run_query",
    ("aws", "python"): "aws.glue.run_job",
    ("aws", "glue"): "aws.glue.run_job",
    ("snowflake", "sql"): "snowflake.sql.execute_sql",
    ("snowflake", "python"): "snowflake.task.execute",
    ("local", "sql"): "local.duckdb.query",
    ("local", "python"): "local.python.run",
}


def _sanitize_task_id(name: str) -> str:
    """Convert a build name/id into a valid task identifier."""
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    sanitized = re.sub(r"_+", "_", sanitized).strip("_").lower()
    if not sanitized:
        return "task_unnamed"
    if sanitized[0].isdigit():
        sanitized = f"task_{sanitized}"
    return sanitized


def _resolve_action(provider: str, engine: str) -> str:
    """Resolve the scheduler action for a provider+engine combination.

    A dbt build (``dbt`` or ``dbt-<adapter>``) is ``<provider>.dbt.run``. It has models and no SQL
    text of its own, so an SQL action would carry none. No engine has an operator for it, and each
    refuses it by name.
    """
    if is_dbt_engine(engine):
        return f"{provider.lower() or 'generic'}.dbt.run"
    key = (provider.lower(), engine.lower())
    if key in _ACTION_MAP:
        return _ACTION_MAP[key]
    # Fallback: generic action
    return f"generic.{engine.lower()}.run"


def _build_to_task(
    build: Dict[str, Any],
    index: int,
    provider: str,
    prev_task_id: Optional[str],
) -> Dict[str, Any]:
    """Convert a single ``builds[]`` entry into an orchestration task."""
    build_id = build.get("id") or build.get("name") or f"step_{index}"
    task_id = _sanitize_task_id(build_id)
    engine = build.get("engine", "sql")

    # Extract params from build properties
    params: Dict[str, Any] = {}
    properties = build.get("properties", {})
    if properties.get("sql"):
        params["query"] = properties["sql"]
    elif properties.get("query"):
        params["query"] = properties["query"]
    if properties.get("model"):
        params["model"] = properties["model"]
    if properties.get("destination"):
        params["destination"] = properties["destination"]

    task: Dict[str, Any] = {
        "taskId": task_id,
        "type": "provider_action",
        "action": _resolve_action(provider, engine),
        "params": params,
        "dependsOn": [prev_task_id] if prev_task_id else [],
    }
    return task


def synthesize_orchestration_from_builds(
    contract: Dict[str, Any],
    scheduler_name: str,
    provider: str = "",
) -> Dict[str, Any]:
    """Derive an ``orchestration`` dict from the contract's ``builds`` list.

    Returns an empty dict if the contract has no builds, so callers can
    use ``if synthesized:`` as a guard.

    The returned dict is suitable for injection into the contract before
    calling a scheduler's ``validate()`` and ``generate()`` methods.
    """
    # A Flink job, a dbt build Databricks runs as a job, or any build whose
    # trigger is continuous, runs on its own platform: there is nothing to
    # schedule for it, and a nightly task that "runs" it would at best log its
    # SQL and at worst start a second copy. A build that declares a ``manual``,
    # ``event`` or ``timetable`` trigger is started by a person, another system
    # or a timetable, so a nightly task would run it at a time nobody asked for.
    builds: List[Dict[str, Any]] = [
        b
        for b in contract.get("builds", []) or []
        if not (isinstance(b, dict) and (is_unscheduled_build(b) or unscheduled_trigger_type(b)))
    ]
    if not builds:
        return {}

    provider = provider or contract.get("provider", "")

    tasks: List[Dict[str, Any]] = []
    prev_task_id: Optional[str] = None
    for i, build in enumerate(builds):
        task = _build_to_task(build, i, provider, prev_task_id)
        tasks.append(task)
        prev_task_id = task["taskId"]

    return {
        "engine": scheduler_name,
        "schedule": "0 2 * * *",
        "timezone": "UTC",
        "tasks": tasks,
    }


def unscheduled_provider_actions(contract: Dict[str, Any], scheduler_name: str) -> List[str]:
    """One message for each ``providerActions`` entry when the contract schedules nothing else.

    forge writes no schedule from ``providerActions``: ``orchestration.tasks`` and the builds are
    what it schedules. A contract that has either gets no message, since it has a schedule. Each
    message starts with the path it is about, as ``fluid validate`` shows it."""
    from fluid_build.schedulers.airflow import fluid_apply

    actions = contract.get("providerActions")
    if (
        not actions
        or fluid_apply.has_explicit_tasks(contract)
        or fluid_apply.uses_fluid_apply_dags(contract, engine=scheduler_name)
        or (
            not contract.get("orchestration")
            and synthesize_orchestration_from_builds(contract, scheduler_name)
            # A stream fluid apply keeps running gets no DAG but a keepalive, which is Airflow's.
            and not fluid_apply.runs_only_outside_schedulers(
                contract, keepalive=(scheduler_name or "airflow") == "airflow"
            )
        )
    ):
        return []
    messages: List[str] = []
    for index, entry in enumerate(actions if isinstance(actions, list) else [actions]):
        fields = entry if isinstance(entry, dict) else {}
        action_id, action = fields.get("actionId") or f"#{index + 1}", fields.get("action")
        messages.append(
            f"providerActions[{index}]: Provider action {str(action_id)!r} has "
            f"{named_action(action)}, and "
            "forge does not schedule provider actions. Write the work as orchestration.tasks. "
            "Until then `fluid generate schedule` refuses this contract."
        )
    return messages
