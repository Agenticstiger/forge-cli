# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Prefect schedule engine, for Prefect 3.

``fluid generate schedule --scheduler prefect`` and ``fluid export --engine prefect`` both come
through :func:`render_flow`. Which actions have code is one table, ``PREFECT_OPERATIONS``, and the
code itself is in ``fluid_build/providers/common/operation_code.py``; a task outside the table is
refused by name.

Every contract value is written as data: text through :func:`py_str_literal` or
:func:`escape_for_docstring`, params through :func:`json_literal`, ids through
:func:`task_names`.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from datetime import timezone as dt_timezone
from graphlib import TopologicalSorter
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.engines.base import Severity, ValidationIssue
from fluid_build.providers.common.codegen_utils import (
    BUILTINS_READ,
    contract_identifier,
    escape_for_docstring,
    json_literal,
    py_str_literal,
    task_edges,
)
from fluid_build.providers.common.operation_code import (
    Names,
    aws_body,
    bigquery_dataset,
    bigquery_query,
    gcs_bucket,
    pubsub_topic,
    redshift_sql,
    snowflake_query,
)
from fluid_build.providers.common.schedule_operations import PREFECT_OPERATIONS
from fluid_build.schedulers._approval import refuse_unapproved
from fluid_build.schedulers._codegen import (
    checked_contract,
    dependencies,
    intended_section,
    need,
    own_name,
    params_of,
    task_id,
    task_names,
)
from fluid_build.schedulers._schedule_rule import When, read_schedule, schedule_refusals
from fluid_build.schedulers.base import (
    ProviderActionsOnly,
    ScheduleEngine,
    ScheduleGenerationResult,
    ScheduleIntent,
    missing_upstreams,
)
from fluid_build.schedulers.registry import register_scheduler

logger = logging.getLogger(__name__)

#: Names the generated file binds or reads besides its tasks. A task id must not take one of them,
#: or a later line of the file would call the task instead.
_MODULE_NAMES: Tuple[str, ...] = (
    "flow",
    "task",
    "get_run_logger",
    "Cron",
    "Secret",
    "Config",
    "boto3",
    "json",
    "time",
    "bigquery",
    "storage",
    "pubsub_v1",
    "gcp_exceptions",
    "connect",
    "snowflake_connection",
    "future",
    "futures",
    "wait",
    "AWS_REGION",
    "GCP_PROJECT",
    "GCP_REGION",
    *sorted(BUILTINS_READ),
)

#: This engine makes tasks of ``provider_action`` tasks only, and only of those it has code for.
_TASK_RULE = ProviderActionsOnly(
    engine="Prefect", units="tasks", artifact="flow", operations=PREFECT_OPERATIONS
)

#: Operations that may run again after a failure: what they make is there or it is not. A query, a
#: statement or a function may have done its work before it failed, so it runs once.
_REPEATABLE = frozenset(
    {"create_bucket", "ensure_bucket", "create_database", "ensure_database", "create_dataset"}
    | {"create_topic"}
)


def render_flow(
    contract: Dict[str, Any],
    *,
    provider: Optional[str] = None,
    provider_config: Optional[Dict[str, Any]] = None,
) -> str:
    """The Prefect source for ``contract``'s ``orchestration`` section.

    Takes and refuses what :func:`fluid_build.schedulers.dagster.render_job` does. The environment
    the flow is made for comes as ``provider_config["env"]``: it is in the deployment's name."""
    refuse_unapproved(contract)
    config = dict(provider_config or {})
    env = config.pop("env", None)
    allow = bool(config.pop("allow_unmapped", False))
    cloud, contract = checked_contract(_TASK_RULE, contract, provider, allow=allow)
    if cloud not in _SETUP:
        raise ValueError(
            f"The Prefect scheduler has no code for {cloud or 'a contract with no provider'}. It "
            f"renders tasks on {', '.join(sorted(_SETUP))}."
        )
    section = contract["orchestration"]
    edges = _edges(section["tasks"])
    by_id = {task_id(task): task for task in section["tasks"]}
    # Each task after those it waits for, whatever order the contract has.
    tasks = [by_id[name] for name in TopologicalSorter(edges).static_order()]
    contract_id = str(contract.get("id") or "unknown")
    title = str(contract.get("name") or contract_id)
    when = read_schedule(section, "Prefect")

    # Only ``<flow_name>_flow`` is bound as a name, so the flow's own name keeps its plain form.
    flow_name = own_name(contract_id, (), "_flow", "prefect")
    names = task_names(tasks, (*_MODULE_NAMES, f"{flow_name}_flow"), "prefect")
    imports, setup = _SETUP[cloud](config, {_operation(task)[0] for task in tasks})
    parts = [
        _header(contract_id, title, cloud, when),
        f"{_IMPORTS}\n{imports}",
        setup,
        *(_task(task, cloud, names[task_id(task)]) for task in tasks),
        _flow(flow_name, title, edges, names),
        _serve(flow_name, _deployment_name(contract_id, flow_name, env), contract_id, cloud, when),
    ]
    return "\n\n\n".join(parts) + "\n"


@register_scheduler
class PrefectScheduler(ScheduleEngine):
    """Prefect flow generator for AWS, GCP and Snowflake."""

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
        code = render_flow(
            {**contract, "orchestration": intended_section(contract, schedule_intent)},
            provider=provider,
            provider_config=provider_config,
        )
        return {f"{contract_identifier(contract.get('id') or 'unknown')}_flow.py": code}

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

        issues.extend(missing_upstreams(tasks))
        return issues

    def render_refusals(self, contract: Dict[str, Any]) -> List[str]:
        """A message for each ``orchestration.tasks`` entry this engine refuses to render, and for
        a schedule it cannot read."""
        return [*_TASK_RULE.refusals(contract), *schedule_refusals(contract, _TASK_RULE.engine)]


# ---------------------------------------------------------------------------
# The parts of the file
# ---------------------------------------------------------------------------

_IMPORTS = """from prefect import flow, get_run_logger, task
from prefect.futures import wait
from prefect.schedules import Cron  # Prefect 3.2 or later"""


def _operation(task: Dict[str, Any]) -> Tuple[str, str]:
    parts = str(task.get("action") or "").split(".")
    return (parts[1], parts[2]) if len(parts) == 3 else ("", "")


def _edges(tasks: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """The ids each task waits for. One that names no task here is left out, with a warning."""
    known = {task_id(task) for task in tasks}
    edges: Dict[str, List[str]] = {}
    for task in tasks:
        waits = dependencies(task)
        edges[task_id(task)] = [name for name in waits if name in known]
        for name in waits:
            if name not in known:
                logger.warning(
                    "prefect: task %r waits for %r, which is no task of this contract: left out",
                    task_id(task),
                    name,
                )
    return edges


def _header(contract_id: str, title: str, cloud: str, when: When) -> str:
    return f'''"""
FLUID Generated Prefect Flow: {escape_for_docstring(title)}

Contract ID: {escape_for_docstring(contract_id)}
Schedule: {escape_for_docstring(when.cron or "manual")}
Timezone: {escape_for_docstring(when.timezone)}
Provider: {cloud.upper()}

Auto-generated by FLUID Forge - DO NOT EDIT MANUALLY
Generated: {datetime.now(dt_timezone.utc).replace(tzinfo=None).isoformat()}Z
"""'''


def _aws(config: Dict[str, Any], services: set[str]) -> Tuple[str, str]:
    region = need(_TASK_RULE, config, "region", "location.region of the bindings, or AWS_REGION")
    imports = "from botocore.config import Config\nimport boto3\nimport json\nimport time"
    return imports, f"AWS_REGION = {py_str_literal(region)}"


def _gcp(config: Dict[str, Any], services: set[str]) -> Tuple[str, str]:
    project = need(
        _TASK_RULE, config, "project", "GOOGLE_CLOUD_PROJECT, or location.project of the bindings"
    )
    region = str(config.get("region") or "us-central1")
    imports = []  # each library is a package of its own: only those the flow uses
    if "bigquery" in services:
        imports.append("from google.cloud import bigquery")
    if services & {"gcs", "storage"}:
        imports.append("from google.cloud import storage")
    if "pubsub" in services:
        imports.append("from google.api_core import exceptions as gcp_exceptions")
        imports.append("from google.cloud import pubsub_v1")
    return (
        "\n".join(imports),
        f"GCP_PROJECT = {py_str_literal(project)}\nGCP_REGION = {py_str_literal(region)}",
    )


def _snowflake(config: Dict[str, Any], services: set[str]) -> Tuple[str, str]:
    account, database, warehouse = (
        need(_TASK_RULE, config, key, f"SNOWFLAKE_{key.upper()}")
        for key in ("account", "database", "warehouse")
    )
    imports = "from prefect.blocks.system import Secret\nfrom snowflake.connector import connect"
    return (
        imports,
        f'''def snowflake_connection():
    """The user and the password come from two Prefect ``Secret`` blocks. Make them once:

        from prefect.blocks.system import Secret
        Secret(value="...").save("snowflake-user")
        Secret(value="...").save("snowflake-password")
    """
    return connect(
        account={py_str_literal(account)},
        user=Secret.load("snowflake-user").value.get_secret_value(),
        password=Secret.load("snowflake-password").value.get_secret_value(),
        database={py_str_literal(database)},
        warehouse={py_str_literal(warehouse)},
        schema="PUBLIC",
    )''',
    )


#: What a file needs before its tasks, by cloud: its imports, and its settings.
_SETUP = {"aws": _aws, "gcp": _gcp, "snowflake": _snowflake}

#: A function may run for 15 minutes: the client waits that long, and never sends the call twice.
_LAMBDA = "Config(read_timeout=905, retries={'total_max_attempts': 1})"


def _body(task: Dict[str, Any], cloud: str) -> Optional[str]:
    """The code of the task's operation, ``None`` for one with none (a log-only task)."""
    if _TASK_RULE.without_code([task], cloud):
        return None
    params, (service, operation) = params_of(task, "prefect"), _operation(task)
    if cloud == "snowflake":
        close = "\n        conn.close()"
        return snowflake_query(
            str(params.get("sql") or params.get("query")),
            Names(client="snowflake_connection()", after=close),
        )
    if cloud == "gcp":
        return _gcp_body(params, service, operation)
    api = "redshift-data" if service == "redshift" else service
    extra = f", config={_LAMBDA}" if service == "lambda" else ""
    names = Names(client=f'boto3.client("{api}", region_name=AWS_REGION{extra})')
    code = (
        redshift_sql(names)
        if service == "redshift"
        else aws_body(task_id(task), str(task["action"]), params, (service, operation), names)
    )
    return f"params = json.loads({json_literal(params)})\n    {code}"


def _gcp_body(params: Dict[str, Any], service: str, operation: str) -> str:
    project, region = "GCP_PROJECT", "GCP_REGION"
    client = {
        "bigquery": "bigquery.Client(project=GCP_PROJECT)",
        "pubsub": "pubsub_v1.PublisherClient()",
    }.get(service, "storage.Client(project=GCP_PROJECT)")
    names = Names(client=client, project=project, region=region)
    if service == "bigquery":
        write = bigquery_dataset if operation == "create_dataset" else bigquery_query
    else:
        write = pubsub_topic if service == "pubsub" else gcs_bucket
    return write(params, names)


def _task(task: Dict[str, Any], cloud: str, name: str) -> str:
    action = str(task.get("action") or "")
    body = _body(task, cloud)
    if body is None:
        # One plain literal: with an ``f`` prefix a ``{`` in the action would be an expression.
        body = f"logger.warning({py_str_literal(f'No code for this action, nothing is run: {action}')})"
    again = ", retries=3, retry_delay_seconds=30" if _operation(task)[1] in _REPEATABLE else ""
    return f'''@task(name={py_str_literal(task_id(task))}{again})
def {name}():
    """{escape_for_docstring(action)}"""
    logger = get_run_logger()
    {body}'''


def _flow(flow_name: str, title: str, edges: Dict[str, List[str]], names: Dict[str, str]) -> str:
    order = list(TopologicalSorter(edges).static_order())
    lines = []
    for raw in order:
        waits = ", ".join(f"{names[before]}_result" for before in edges[raw])
        lines.append(
            f"    {names[raw]}_result = {names[raw]}.submit({f'wait_for=[{waits}]' if waits else ''})"
        )
    futures = ", ".join(f"{names[raw]}_result" for raw in order)
    submitted = "\n".join(lines)
    return f'''@flow(name={py_str_literal(flow_name)}, description={py_str_literal(title)})
def {flow_name}_flow():
    """{escape_for_docstring(title)}"""
{submitted}
    futures = [{futures}]
    # A failed task stops those that wait for it, and no other: the rest run to their end. Then
    # its failure is raised, so it fails the flow.
    wait(futures)
    for future in futures:
        future.result()'''


def _deployment_name(contract_id: str, flow_name: str, env: Optional[str]) -> str:
    """``<contract id>``, or ``<contract id>__<env>`` for an environment's flow.

    Prefect stores a deployment by its flow and its name, and a second one of both replaces the
    schedule of the first. So the id stands here as it is written: the flow's own name is an
    identifier, in which ``gold.garden`` and ``gold-garden`` are one. An id that no contract may
    have is cleaned as well, since Prefect refuses some characters in a name."""
    name = contract_id if re.fullmatch(r"[A-Za-z0-9_.-]+", contract_id) else flow_name
    if not env:
        return name
    from fluid_build.schedulers.airflow.fluid_apply import validate_env_name

    return f"{name}__{validate_env_name(env)}"


def _serve(flow_name: str, deployment: str, contract_id: str, cloud: str, when: When) -> str:
    tags = ["fluid", "auto-generated", cloud, contract_id]
    starts = "waits for a run started by hand"
    schedule = ""
    if when.cron is not None:
        starts = "starts the flow on its schedule"
        cron, timezone = py_str_literal(when.cron), py_str_literal(when.timezone)
        schedule = f"        schedule=Cron({cron}, timezone={timezone}),\n"
    return f"""if __name__ == "__main__":
    # Keeps running, and {starts}. With a work pool, call .deploy() here
    # instead: https://docs.prefect.io/v3/how-to-guides/deployments/create-deployments
    {flow_name}_flow.serve(
        name={py_str_literal(deployment)},
{schedule}        tags={tags!r},
    )"""
