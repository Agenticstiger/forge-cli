# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Prefect schedule engine.

Generates Prefect flow definitions from FLUID contracts.  Provider-aware:
generates GCP, AWS, or Snowflake task implementations based on the
``provider`` parameter.

Every value that comes from the contract is written into the file as data:
text through :func:`py_str_literal` (string literals) or
:func:`escape_for_docstring` (docstrings), ids through :func:`task_identifier`
and :func:`unique_task_identifiers` (names).  The provider emitters under
``fluid_build/providers/*/codegen`` use the same helpers.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.engines.base import Severity, ValidationIssue
from fluid_build.providers.common.codegen_utils import (
    convert_schedule_to_cron,
    escape_for_docstring,
    py_str_literal,
    require_gcp_name,
    sanitize_identifier,
    task_edges,
)
from fluid_build.providers.common.schedule_operations import PREFECT_OPERATIONS
from fluid_build.schedulers._codegen import (
    gcp_project,
    name_of,
    own_name,
    params_of,
    setting,
    task_id,
    task_names,
)
from fluid_build.schedulers.base import (
    ProviderActionsOnly,
    ScheduleEngine,
    ScheduleGenerationResult,
    ScheduleIntent,
)
from fluid_build.schedulers.registry import register_scheduler

#: Names the generated file reads after its tasks are defined, or while they run: Prefect's
#: decorators and classes, the logger, the BigQuery setting, the deployment and ``print``. A task
#: id must not take one of them, or a later line of the file would call the task instead. A name
#: the file only imports or sets and never reads (``storage``, ``timedelta``, ``GCP_REGION``)
#: is not listed, so a task of that name keeps it.
_MODULE_NAMES: Tuple[str, ...] = (
    "flow",
    "task",
    "Deployment",
    "CronSchedule",
    "logging",
    "logger",
    "bigquery",
    "GCP_PROJECT",
    "deployment",
    "print",
)

#: This engine makes tasks of ``provider_action`` tasks only, and only of those it has code for.
_TASK_RULE = ProviderActionsOnly(
    engine="Prefect", units="tasks", artifact="flow", operations=PREFECT_OPERATIONS
)


@register_scheduler
class PrefectScheduler(ScheduleEngine):
    """Prefect flow generator — works with any cloud provider."""

    name = "prefect"
    supported_platforms = None

    def generate(
        self,
        contract: Dict[str, Any],
        *,
        provider: Optional[str] = None,
        provider_config: Optional[Dict[str, Any]] = None,
        schedule_intent: Optional[ScheduleIntent] = None,
    ) -> ScheduleGenerationResult:
        orchestration = contract.get("orchestration") or {}
        tasks = orchestration.get("tasks") or []
        contract_id = str(contract.get("id") or "unknown")
        contract_name = str(contract.get("name") or contract_id)
        schedule = str(orchestration.get("schedule") or "0 2 * * *")
        timezone = str(orchestration.get("timezone") or "UTC")

        if schedule_intent:
            schedule = str(schedule_intent.schedule or schedule)
            timezone = str(schedule_intent.timezone or timezone)
            if schedule_intent.tasks:
                tasks = schedule_intent.tasks

        provider = str(provider or contract.get("provider") or "")
        provider_config = dict(provider_config or {})
        if not tasks and _TASK_RULE.builds_left_out(contract):
            raise ValueError(_TASK_RULE.builds_left_out(contract))
        _TASK_RULE.refuse(tasks)
        _TASK_RULE.refuse_without_code(
            tasks, provider, allow=bool(provider_config.pop("allow_unmapped", False))
        )
        provider_tasks = list(tasks)

        # Only ``<flow_name>_flow`` is bound as a name, so the flow's own name keeps its plain form.
        flow_name = own_name(contract_id, (), "_flow", "prefect")
        names = task_names(provider_tasks, (*_MODULE_NAMES, f"{flow_name}_flow"), "prefect")

        parts = [
            _generate_header(contract_id, contract_name, schedule, timezone, provider),
            _generate_imports(provider),
            _generate_config(provider, provider_config),
            _generate_tasks(provider_tasks, provider, provider_config, names),
            _generate_flow(flow_name, contract_name, provider_tasks, names),
            _generate_deployment(flow_name, contract_id, schedule, timezone),
        ]
        filename = f"{sanitize_identifier(contract_id)}_flow.py"
        return {filename: "\n\n".join(parts)}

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


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _generate_header(
    contract_id: str,
    contract_name: str,
    schedule: str,
    timezone: str,
    provider: Optional[str],
) -> str:
    return f'''"""
FLUID Generated Prefect Flow: {escape_for_docstring(contract_name)}

Contract ID: {escape_for_docstring(contract_id)}
Schedule: {escape_for_docstring(schedule)}
Timezone: {escape_for_docstring(timezone)}
Provider: {escape_for_docstring((provider or "generic").upper())}

Auto-generated by FLUID Forge - DO NOT EDIT MANUALLY
Generated: {datetime.now(dt_timezone.utc).replace(tzinfo=None).isoformat()}Z
"""'''


def _generate_imports(provider: Optional[str]) -> str:
    base = """from prefect import flow, task
from prefect.deployments import Deployment
from prefect.server.schemas.schedules import CronSchedule
import logging
from datetime import timedelta

logger = logging.getLogger(__name__)"""

    provider_lower = (provider or "").lower()
    if provider_lower == "gcp":
        base += "\nfrom google.cloud import bigquery, storage"
    elif provider_lower == "aws":
        base += "\nimport boto3"
    elif provider_lower == "snowflake":
        base += "\nimport snowflake.connector"

    return base


def _generate_config(provider: Optional[str], config: Dict[str, Any]) -> str:
    provider_lower = (provider or "").lower()

    if provider_lower == "gcp":
        project = py_str_literal(gcp_project(config))
        region = py_str_literal(setting(config, "region", "us-central1"))
        return f"""# GCP Configuration
GCP_PROJECT = {project}
GCP_REGION = {region}"""

    elif provider_lower == "aws":
        region = py_str_literal(setting(config, "region", "us-east-1"))
        return f"""# AWS Configuration
AWS_REGION = {region}"""

    elif provider_lower == "snowflake":
        return """# Snowflake Configuration
# Set via environment variables or Prefect blocks"""

    return "# Configuration\n# Set provider-specific config via environment variables"


def _generate_tasks(
    tasks: List[Dict[str, Any]],
    provider: Optional[str],
    config: Dict[str, Any],
    names: Optional[Dict[str, str]] = None,
) -> str:
    tasks_code = "# Prefect Tasks\n"
    for task_spec in tasks:
        tasks_code += _generate_single_task(task_spec, provider, config, names)
        tasks_code += "\n\n"
    return tasks_code.rstrip()


def _generate_single_task(
    task_spec: Dict[str, Any],
    provider: Optional[str],
    config: Dict[str, Any],
    names: Optional[Dict[str, str]] = None,
) -> str:
    name = name_of(task_id(task_spec), names)
    action = str(task_spec.get("action") or "")
    params = params_of(task_spec, "prefect")
    if (provider or "").lower() == "gcp":
        require_gcp_name(task_id(task_spec), action, params)
    provider_lower = (provider or "").lower()
    doc_action = escape_for_docstring(action)

    action_parts = action.split(".")
    if len(action_parts) >= 3:
        service = action_parts[1]
        operation = action_parts[2]

        if provider_lower == "gcp" and service == "bigquery":
            if operation == "create_dataset":
                dataset_id = str(params["dataset_id"])
                dataset_literal = py_str_literal(dataset_id)
                return f'''@task(retries=3, retry_delay_seconds=30, timeout_seconds=600)
def {name}():
    """Create BigQuery dataset: {escape_for_docstring(dataset_id)}"""
    client = bigquery.Client(project=GCP_PROJECT)
    dataset = bigquery.Dataset(GCP_PROJECT + "." + {dataset_literal})
    dataset = client.create_dataset(dataset, exists_ok=True)
    logger.info(f"Created dataset {{dataset.dataset_id}}")
    return dataset.dataset_id'''

            elif operation in ("query", "run_query"):
                query_literal = py_str_literal(str(params.get("query", "SELECT 1")))
                return f'''@task(retries=3, retry_delay_seconds=30, timeout_seconds=1800)
def {name}():
    """Run BigQuery query"""
    client = bigquery.Client(project=GCP_PROJECT)
    results = client.query({query_literal}).result()
    logger.info(f"Query completed: {{results.total_rows}} rows")
    return results.total_rows'''

        if provider_lower == "snowflake":
            sql = str(params.get("sql", params.get("query", f"-- TODO: {action}")))
            sql_line = py_str_literal("SQL: " + sql)
            return f'''@task(retries=3, retry_delay_seconds=30, timeout_seconds=600)
def {name}():
    """Execute Snowflake: {doc_action}"""
    # TODO: connect via snowflake.connector
    logger.info({sql_line})
    return True'''

    action_line = py_str_literal("Action: " + action)
    # The run log names the parameters and never prints their values.
    params_line = py_str_literal("Params: " + ", ".join(sorted(map(str, params))))
    params_value = py_str_literal(repr(params))
    return f'''@task(retries=2, retry_delay_seconds=30)
def {name}():
    """Generic task: {doc_action}"""
    declared_params = {params_value}
    logger.info({action_line})
    logger.info({params_line})
    return True'''


def _generate_flow(
    flow_name: str,
    contract_name: str,
    tasks: List[Dict[str, Any]],
    names: Optional[Dict[str, str]] = None,
) -> str:
    task_executions = []
    for task_spec in tasks:
        name = name_of(task_id(task_spec), names)
        task_executions.append(f"    {name}_result = {name}()")

    task_exec_str = "\n".join(task_executions)

    return f'''# Flow definition
@flow(
    name={py_str_literal(flow_name)},
    description={py_str_literal(contract_name)},
    retries=1,
    retry_delay_seconds=60,
)
def {flow_name}_flow():
    """{escape_for_docstring(contract_name)} flow."""
{task_exec_str}
    logger.info("Flow completed successfully")
    return True'''


def _generate_deployment(flow_name: str, contract_id: str, schedule: str, timezone: str) -> str:
    cron_schedule = py_str_literal(convert_schedule_to_cron(schedule))
    deployment_name = py_str_literal(f"{flow_name}-deployment")

    return f"""# Deployment configuration
if __name__ == "__main__":
    deployment = Deployment.build_from_flow(
        flow={flow_name}_flow,
        name={deployment_name},
        version="1.0",
        tags=["fluid", "auto-generated", {py_str_literal(contract_id)}],
        schedule=CronSchedule(
            cron={cron_schedule},
            timezone={py_str_literal(timezone)},
        ),
        work_queue_name="default",
    )
    deployment.apply()
    print(f"Deployment created: {{deployment.name}}")"""
