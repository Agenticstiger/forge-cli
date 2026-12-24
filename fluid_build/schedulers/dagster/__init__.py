# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dagster schedule engine.

Generates Dagster pipeline definitions from FLUID contracts.  Provider-aware:
generates GCP, AWS, or Snowflake resource/op definitions based on the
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
from fluid_build.schedulers._codegen import (
    dependencies,
    gcp_project,
    name_of,
    own_name,
    params_of,
    setting,
    task_id,
    task_names,
)
from fluid_build.schedulers.base import (
    BIGQUERY_OPERATIONS,
    ProviderActionsOnly,
    ScheduleEngine,
    ScheduleGenerationResult,
    ScheduleIntent,
)
from fluid_build.schedulers.registry import register_scheduler

#: Names the generated file reads after its tasks are defined, or while they run: Dagster's
#: decorators and types, the logging module, the cloud libraries and the resource functions the
#: job names. A task id must not take one of them, or a later line of the file would call the
#: task instead. A name the file only imports and never reads (``json``, ``storage``,
#: ``snowflake``, ``Out``, ``logger``) is not listed, so a task of that name keeps it.
_MODULE_NAMES: Tuple[str, ...] = (
    "op",
    "job",
    "resource",
    "In",
    "Nothing",
    "ScheduleDefinition",
    "logging",
    "bigquery",
    "boto3",
    "gcp_config",
    "bigquery_client",
    "aws_config",
    "boto_session",
    "snowflake_config",
    "pipeline_config",
)

#: This engine makes ops of ``provider_action`` tasks only, and only of those it has code for.
_TASK_RULE = ProviderActionsOnly(
    engine="Dagster", units="ops", artifact="job", operations=BIGQUERY_OPERATIONS
)


@register_scheduler
class DagsterScheduler(ScheduleEngine):
    """Dagster pipeline generator — works with any cloud provider."""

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

        job_name = own_name(contract_id, _MODULE_NAMES, "_schedule", "dagster")
        names = task_names(
            provider_tasks,
            (*_MODULE_NAMES, job_name, f"{job_name}_schedule"),
            "dagster",
            extra_ids=[dep for task in provider_tasks for dep in dependencies(task)],
        )

        parts = [
            _generate_header(contract_id, contract_name, schedule, timezone, provider),
            _generate_imports(provider),
            _generate_resources(provider, provider_config),
            _generate_ops(provider_tasks, provider, provider_config, names),
            _generate_job(job_name, contract_id, provider_tasks, provider, names),
            _generate_schedule(job_name, schedule, timezone),
        ]
        filename = f"{sanitize_identifier(contract_id)}_pipeline.py"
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
FLUID Generated Dagster Pipeline: {escape_for_docstring(contract_name)}

Contract ID: {escape_for_docstring(contract_id)}
Schedule: {escape_for_docstring(schedule)}
Timezone: {escape_for_docstring(timezone)}
Provider: {escape_for_docstring((provider or "generic").upper())}

Auto-generated by FLUID Forge - DO NOT EDIT MANUALLY
Generated: {datetime.now(dt_timezone.utc).replace(tzinfo=None).isoformat()}Z
"""'''


def _generate_imports(provider: Optional[str]) -> str:
    base = """from dagster import (
    op,
    job,
    resource,
    In,
    Out,
    Nothing,
    ScheduleDefinition,
)
import json
import logging

logger = logging.getLogger(__name__)"""

    provider_lower = (provider or "").lower()
    if provider_lower == "gcp":
        base += "\nfrom google.cloud import bigquery, storage"
    elif provider_lower == "aws":
        base += "\nimport boto3"
    elif provider_lower == "snowflake":
        base += "\nimport snowflake.connector"

    return base


def _generate_resources(provider: Optional[str], config: Dict[str, Any]) -> str:
    provider_lower = (provider or "").lower()

    if provider_lower == "gcp":
        project = py_str_literal(gcp_project(config))
        region = py_str_literal(setting(config, "region", "us-central1"))
        return f'''# GCP Resources
@resource
def gcp_config():
    """GCP configuration resource."""
    return {{"project": {project}, "region": {region}}}

@resource
def bigquery_client(context):
    """BigQuery client resource."""
    cfg = context.resources.gcp_config
    return bigquery.Client(project=cfg["project"])'''

    elif provider_lower == "aws":
        region = py_str_literal(setting(config, "region", "us-east-1"))
        return f'''# AWS Resources
@resource
def aws_config():
    """AWS configuration resource."""
    return {{"region": {region}}}

@resource
def boto_session(context):
    """Boto3 session resource."""
    cfg = context.resources.aws_config
    return boto3.Session(region_name=cfg["region"])'''

    elif provider_lower == "snowflake":
        conn_id = py_str_literal(setting(config, "connection_id", "snowflake_default"))
        return f'''# Snowflake Resources
@resource
def snowflake_config():
    """Snowflake configuration resource."""
    return {{"connection_id": {conn_id}}}'''

    return """# Generic Resources
@resource
def pipeline_config():
    \"\"\"Pipeline configuration resource.\"\"\"
    return {}"""


def _generate_ops(
    tasks: List[Dict[str, Any]],
    provider: Optional[str],
    config: Dict[str, Any],
    names: Optional[Dict[str, str]] = None,
) -> str:
    ops_code = "# Pipeline Ops\n"
    for task in tasks:
        ops_code += _generate_single_op(task, provider, config, names)
        ops_code += "\n\n"
    return ops_code.rstrip()


def _generate_single_op(
    task: Dict[str, Any],
    provider: Optional[str],
    config: Dict[str, Any],
    names: Optional[Dict[str, str]] = None,
) -> str:
    name = name_of(task_id(task), names)
    action = str(task.get("action") or "")
    params = params_of(task, "dagster")
    if (provider or "").lower() == "gcp":
        require_gcp_name(task_id(task), action, params)
    depends_on = dependencies(task)

    if depends_on:
        # ``dep_<name>`` holds only name characters, so it is safe inside quotes.
        dep_items = ", ".join(f'"dep_{name_of(d, names)}": In(Nothing)' for d in depends_on)
        ins_def = f"ins={{{dep_items}}}, "
    else:
        ins_def = ""

    provider_lower = (provider or "").lower()
    action_parts = action.split(".")
    doc_action = escape_for_docstring(action)

    if len(action_parts) >= 3 and provider_lower == "gcp":
        service = action_parts[1]
        if service == "bigquery":
            return _generate_bq_op(name, action_parts[2], params, ins_def)

    if len(action_parts) >= 3 and provider_lower == "snowflake":
        sql = str(params.get("sql", params.get("query", f"-- TODO: {action}")))
        log_line = py_str_literal("SQL: " + sql)
        return f'''@op({ins_def}required_resource_keys={{"snowflake_config"}})
def {name}(context):
    """Execute: {doc_action}"""
    # TODO: connect via snowflake.connector and execute
    context.log.info({log_line})
    return True'''

    action_line = py_str_literal("Action: " + action)
    # The run log names the parameters and never prints their values.
    params_line = py_str_literal("Params: " + ", ".join(sorted(map(str, params))))
    params_value = py_str_literal(repr(params))
    return f'''@op({ins_def})
def {name}(context):
    """Generic op: {doc_action}"""
    declared_params = {params_value}
    context.log.info({action_line})
    context.log.info({params_line})
    return True'''


def _generate_bq_op(name: str, operation: str, params: Dict[str, Any], ins_def: str) -> str:
    if operation == "create_dataset":
        dataset_id = str(params["dataset_id"])
        dataset_literal = py_str_literal(dataset_id)
        return f'''@op({ins_def}required_resource_keys={{"bigquery_client", "gcp_config"}})
def {name}(context):
    """Create BigQuery dataset: {escape_for_docstring(dataset_id)}"""
    client = context.resources.bigquery_client
    cfg = context.resources.gcp_config
    dataset = bigquery.Dataset(cfg["project"] + "." + {dataset_literal})
    dataset = client.create_dataset(dataset, exists_ok=True)
    context.log.info(f"Created dataset {{dataset.dataset_id}}")
    return dataset.dataset_id'''

    elif operation in ("query", "run_query"):
        query_literal = py_str_literal(str(params.get("query", "SELECT 1")))
        return f'''@op({ins_def}required_resource_keys={{"bigquery_client"}})
def {name}(context):
    """Run BigQuery query"""
    client = context.resources.bigquery_client
    results = client.query({query_literal}).result()
    context.log.info(f"Query completed: {{results.total_rows}} rows")
    return results.total_rows'''

    names = ", ".join(sorted(map(str, params)))
    operation_line = py_str_literal(f"Operation: {operation}, Params: {names}")
    params_value = py_str_literal(repr(params))
    return f'''@op({ins_def}required_resource_keys={{"bigquery_client"}})
def {name}(context):
    """BigQuery op: {escape_for_docstring(operation)}"""
    declared_params = {params_value}
    context.log.info({operation_line})
    return True'''


def _generate_job(
    job_name: str,
    contract_id: str,
    tasks: List[Dict[str, Any]],
    provider: Optional[str],
    names: Optional[Dict[str, str]] = None,
) -> str:
    op_calls = []
    for task in tasks:
        name = name_of(task_id(task), names)
        depends_on = dependencies(task)
        if depends_on:
            dep_args = ", ".join(
                f"dep_{name_of(d, names)}={name_of(d, names)}_result" for d in depends_on
            )
            op_calls.append(f"    {name}_result = {name}({dep_args})")
        else:
            op_calls.append(f"    {name}_result = {name}()")

    op_calls_str = "\n".join(op_calls)

    provider_lower = (provider or "").lower()
    if provider_lower == "gcp":
        resource_defs = '"gcp_config": gcp_config, "bigquery_client": bigquery_client'
    elif provider_lower == "aws":
        resource_defs = '"aws_config": aws_config, "boto_session": boto_session'
    elif provider_lower == "snowflake":
        resource_defs = '"snowflake_config": snowflake_config'
    else:
        resource_defs = '"pipeline_config": pipeline_config'

    contract_literal = py_str_literal(contract_id)
    provider_literal = py_str_literal(provider or "generic")
    return f'''# Job definition
@job(
    resource_defs={{{resource_defs}}},
    tags={{"fluid": "auto-generated", "contract_id": {contract_literal}, "provider": {provider_literal}}},
)
def {job_name}():
    """{escape_for_docstring(contract_id)} pipeline."""
{op_calls_str}'''


def _generate_schedule(job_name: str, schedule: str, timezone: str) -> str:
    cron_schedule = py_str_literal(convert_schedule_to_cron(schedule))
    return f"""# Schedule
{job_name}_schedule = ScheduleDefinition(
    job={job_name},
    cron_schedule={cron_schedule},
    execution_timezone={py_str_literal(timezone)},
)"""
