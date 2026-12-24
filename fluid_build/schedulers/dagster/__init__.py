# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dagster schedule engine.

``fluid generate schedule --scheduler dagster`` and ``fluid export --engine dagster`` both come
through :func:`render_job`. The file is written by the provider's own emitter
(``fluid_build/providers/{aws,gcp,snowflake}/codegen/dagster.py``), which escapes every contract
value. Which actions have code is one table, ``DAGSTER_OPERATIONS``; a task outside it is refused
by name, here, for both commands.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from fluid_build.engines.base import Severity, ValidationIssue
from fluid_build.providers.common.codegen_utils import (
    detect_circular_dependencies,
    sanitize_identifier,
    task_edges,
)
from fluid_build.providers.common.schedule_operations import DAGSTER_OPERATIONS
from fluid_build.schedulers._codegen import task_id
from fluid_build.schedulers.base import (
    ProviderActionsOnly,
    ScheduleEngine,
    ScheduleGenerationResult,
    ScheduleIntent,
)
from fluid_build.schedulers.registry import register_scheduler

#: This engine makes ops of ``provider_action`` tasks only, and only of those it has code for.
_TASK_RULE = ProviderActionsOnly(
    engine="Dagster", units="ops", artifact="job", operations=DAGSTER_OPERATIONS
)


def _need(config: Dict[str, Any], key: str, where: str) -> str:
    """A provider setting, or a refusal that says where to set it: none is ever made up."""
    value = config.get(key)
    if not value:
        raise ValueError(f"The Dagster job needs the {key} its tasks run in: set {where}.")
    return str(value)


def _aws(contract: Dict[str, Any], config: Dict[str, Any]) -> str:
    from fluid_build.providers.aws.codegen.dagster import generate_dagster_pipeline

    region = _need(config, "region", "location.region of the bindings, or AWS_REGION")
    return generate_dagster_pipeline(contract, str(config.get("account_id") or ""), region)


def _gcp(contract: Dict[str, Any], config: Dict[str, Any]) -> str:
    from fluid_build.providers.gcp.codegen.dagster import generate_dagster_pipeline

    project = _need(config, "project", "GOOGLE_CLOUD_PROJECT, or location.project of the bindings")
    return generate_dagster_pipeline(contract, project, str(config.get("region") or "us-central1"))


def _snowflake(contract: Dict[str, Any], config: Dict[str, Any]) -> str:
    from fluid_build.providers.snowflake.codegen.dagster import generate_dagster_pipeline

    account, database, warehouse = (
        _need(config, key, f"SNOWFLAKE_{key.upper()}")
        for key in ("account", "database", "warehouse")
    )
    return generate_dagster_pipeline(contract, account, database, warehouse)


_EMITTERS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], str]] = {
    "aws": _aws,
    "gcp": _gcp,
    "snowflake": _snowflake,
}


def render_job(
    contract: Dict[str, Any],
    *,
    provider: Optional[str] = None,
    provider_config: Optional[Dict[str, Any]] = None,
) -> str:
    """The Dagster source for ``contract``'s ``orchestration`` section.

    ``provider`` defaults to ``contract["provider"]``. ``provider_config`` takes ``project`` and
    ``region`` (gcp), ``account_id`` and ``region`` (aws), and ``account``, ``database`` and
    ``warehouse`` (snowflake). Raises ``ValueError`` for a section with no tasks and for every task
    this engine has no code for, by name; ``allow_unmapped`` in ``provider_config`` renders those
    as tasks that only log, with a WARNING.
    """
    config = dict(provider_config or {})
    allow = bool(config.pop("allow_unmapped", False))
    cloud = str(provider or contract.get("provider") or "").lower()
    section = contract.get("orchestration") or {}
    if not section.get("schedule") and _written_schedule(section):
        section = {**section, "schedule": _written_schedule(section)}
        contract = {**contract, "orchestration": section}
    tasks = section.get("tasks") or []
    if not tasks:
        raise ValueError(
            _TASK_RULE.builds_left_out(contract)
            or "The orchestration section names no tasks, so the job would be empty."
        )
    _TASK_RULE.refuse(tasks)
    ids = [task_id(task) for task in tasks]  # as text: the names in the file are made from it
    twice = sorted({name for name in ids if ids.count(name) > 1})
    if twice:
        raise ValueError(
            f"Two tasks share an id: {', '.join(twice)}. One would replace the other in the job. "
            "Give each task its own."
        )
    _TASK_RULE.refuse_without_code(tasks, cloud, allow=allow)
    cycle = detect_circular_dependencies(tasks)
    if cycle:
        raise ValueError(
            "These tasks wait for each other, so none of them could start: "
            f"{', '.join(sorted({str(name) for name in cycle}))}."
        )
    emit = _EMITTERS.get(cloud)
    if emit is None:
        raise ValueError(
            f"The Dagster scheduler has no code for {cloud or 'a contract with no provider'}. It "
            f"renders tasks on {', '.join(sorted(_EMITTERS))}."
        )
    return emit(contract, config)


def _written_schedule(section: Dict[str, Any]) -> Any:
    """``orchestration.schedule``, or the one of its ``dagConfig``."""
    config = section.get("dagConfig")
    nested = config.get("schedule") if isinstance(config, dict) else None
    return section.get("schedule") or nested


@register_scheduler
class DagsterScheduler(ScheduleEngine):
    """Dagster job generator for AWS, GCP and Snowflake."""

    name = "dagster"
    supported_platforms = None

    def generate(
        self,
        contract: Dict[str, Any],
        *,
        provider: Optional[str] = None,
        provider_config: Optional[Dict[str, Any]] = None,
        schedule_intent: Optional[ScheduleIntent] = None,
    ) -> ScheduleGenerationResult:
        section = dict(contract.get("orchestration") or {})
        if schedule_intent:
            section["schedule"] = schedule_intent.schedule or section.get("schedule")
            section["timezone"] = schedule_intent.timezone or section.get("timezone")
            section["tasks"] = schedule_intent.tasks or section.get("tasks")
        # Null and empty are "not set" for a schedule, as the other engines read them.
        section["schedule"] = str(_written_schedule(section) or "0 2 * * *")
        code = render_job(
            {**contract, "orchestration": section},
            provider=provider,
            provider_config=provider_config,
        )
        return {f"{sanitize_identifier(str(contract.get('id') or 'unknown'))}_pipeline.py": code}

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

        issues.extend(_TASK_RULE.section_issues(contract))
        issues.extend(_TASK_RULE.issues(tasks or [], contract.get("provider")))
        tasks = [t for t in (tasks or []) if isinstance(t, dict)]

        # Ids are compared as text: the generated names are made from the text.
        task_ids = [task_id(t) for t in tasks]
        if len(task_ids) != len(set(task_ids)):
            issues.append(
                ValidationIssue(
                    message="Duplicate task IDs found in orchestration",
                    severity=Severity.ERROR,
                    field="orchestration.tasks",
                )
            )

        task_id_set = set(task_ids)
        for task in tasks:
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
        """A message for each ``orchestration.tasks`` entry this engine refuses to render."""
        return _TASK_RULE.refusals(contract)
