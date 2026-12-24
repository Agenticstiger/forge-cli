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
    sanitize_identifier,
    task_edges,
)
from fluid_build.providers.common.schedule_operations import DAGSTER_OPERATIONS
from fluid_build.schedulers._codegen import checked_contract, intended_section, need, task_id
from fluid_build.schedulers._schedule_rule import schedule_refusals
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


def _aws(contract: Dict[str, Any], config: Dict[str, Any]) -> str:
    from fluid_build.providers.aws.codegen.dagster import generate_dagster_pipeline

    region = need(_TASK_RULE, config, "region", "location.region of the bindings, or AWS_REGION")
    return generate_dagster_pipeline(contract, str(config.get("account_id") or ""), region)


def _gcp(contract: Dict[str, Any], config: Dict[str, Any]) -> str:
    from fluid_build.providers.gcp.codegen.dagster import generate_dagster_pipeline

    project = need(
        _TASK_RULE, config, "project", "GOOGLE_CLOUD_PROJECT, or location.project of the bindings"
    )
    return generate_dagster_pipeline(contract, project, str(config.get("region") or "us-central1"))


def _snowflake(contract: Dict[str, Any], config: Dict[str, Any]) -> str:
    from fluid_build.providers.snowflake.codegen.dagster import generate_dagster_pipeline

    account, database, warehouse = (
        need(_TASK_RULE, config, key, f"SNOWFLAKE_{key.upper()}")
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
    cloud, contract = checked_contract(_TASK_RULE, contract, provider, allow=allow)
    emit = _EMITTERS.get(cloud)
    if emit is None:
        raise ValueError(
            f"The Dagster scheduler has no code for {cloud or 'a contract with no provider'}. It "
            f"renders tasks on {', '.join(sorted(_EMITTERS))}."
        )
    return emit(contract, config)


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
        code = render_job(
            {**contract, "orchestration": intended_section(contract, schedule_intent)},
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
        """A message for each ``orchestration.tasks`` entry this engine refuses to render, and for
        a schedule it cannot read."""
        return [*_TASK_RULE.refusals(contract), *schedule_refusals(contract, _TASK_RULE.engine)]
