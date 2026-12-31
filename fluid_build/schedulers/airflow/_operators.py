# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Provider operator emitters for orchestration DAGs.

One emitter per provider turns a ``provider_action`` task (``action`` shaped
``<prefix>.<service>.<operation>``) into the source of one Airflow operator.
Each emitter returns ``(source, uses)``: ``uses`` names the operator classes
and helper functions that source needs, so the DAG imports exactly those and
no provider module it does not call. An import that cannot resolve stops the
whole DAG from loading, which is why the Dataflow operator (it needs
apache-airflow-providers-apache-beam) is imported only by a DAG that uses it.

Every contract-derived value is emitted through
:func:`~fluid_build.providers.common.codegen_utils.py_str_literal` (strings),
``json_literal`` (mappings rebuilt with ``json.loads``) or ``repr`` of a
plain dict, and every variable name through the caller's collision-free
identifier map, so contract content cannot inject code that Airflow would run
when it parses the DAG. Snowflake DDL identifiers and column types go through
``providers/_sql_safety.py`` as well: the Python layer's escaping does not
protect the SQL the operator runs at task time.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Set, Tuple

from fluid_build.providers._sql_safety import validate_ident, validate_sql_type_name
from fluid_build.providers.common.codegen_utils import (
    _stringify_keys,
    first_set,
    json_literal,
    py_str_literal,
)
from fluid_build.util.one_type import NotOneType, read_column_type

from ._config import snowflake_connection

Emitted = Tuple[str, Set[str]]

#: Import source for every name an emitter can ask for. A multi-line value is
#: emitted as is. Keys double as names the DAG module binds, so a task variable
#: may not take any of them (see :data:`RESERVED_NAMES`).
IMPORTS: Dict[str, str] = {
    # --- Google ---
    "BigQueryCreateEmptyDatasetOperator": (
        "from airflow.providers.google.cloud.operators.bigquery import "
        "BigQueryCreateEmptyDatasetOperator"
    ),
    "BigQueryInsertJobOperator": (
        "from airflow.providers.google.cloud.operators.bigquery import BigQueryInsertJobOperator"
    ),
    # google provider 13+ has BigQueryCreateTableOperator, 17.0 removed the
    # BigQueryCreateEmptyTableOperator it replaced, so import whichever exists.
    "BigQueryCreateTableOperator": (
        "try:  # apache-airflow-providers-google 13+ (17.0 removed BigQueryCreateEmptyTableOperator)\n"
        "    from airflow.providers.google.cloud.operators.bigquery import "
        "BigQueryCreateTableOperator\n"
        "except ImportError:  # older google providers (Airflow 2)\n"
        "    BigQueryCreateTableOperator = None\n"
        "    from airflow.providers.google.cloud.operators.bigquery import "
        "BigQueryCreateEmptyTableOperator"
    ),
    "GCSCreateBucketOperator": (
        "from airflow.providers.google.cloud.operators.gcs import GCSCreateBucketOperator"
    ),
    "PubSubCreateTopicOperator": (
        "from airflow.providers.google.cloud.operators.pubsub import PubSubCreateTopicOperator"
    ),
    "PubSubCreateSubscriptionOperator": (
        "from airflow.providers.google.cloud.operators.pubsub import "
        "PubSubCreateSubscriptionOperator"
    ),
    "DataflowTemplatedJobStartOperator": (
        "from airflow.providers.google.cloud.operators.dataflow import "
        "DataflowTemplatedJobStartOperator"
    ),
    # --- AWS ---
    "S3CreateBucketOperator": (
        "from airflow.providers.amazon.aws.operators.s3 import S3CreateBucketOperator"
    ),
    "GlueJobOperator": "from airflow.providers.amazon.aws.operators.glue import GlueJobOperator",
    "AthenaOperator": "from airflow.providers.amazon.aws.operators.athena import AthenaOperator",
    "RedshiftDataOperator": (
        "from airflow.providers.amazon.aws.operators.redshift_data import RedshiftDataOperator"
    ),
    "LambdaInvokeFunctionOperator": (
        "from airflow.providers.amazon.aws.operators.lambda_function import "
        "LambdaInvokeFunctionOperator"
    ),
    # --- Snowflake (through the common SQL operator: snowflake provider 6.0
    # removed SnowflakeOperator) ---
    "SQLExecuteQueryOperator": (
        "from airflow.providers.common.sql.operators.sql import SQLExecuteQueryOperator"
    ),
}

#: Helpers an emitted file defines itself (see :data:`HELPERS`).
HELPER_NAMES = ("_ensure_glue_database", "_ensure_glue_table")

#: Names the generated module binds besides the task variables: its own
#: top-level names, the ``DAG`` / ``PythonOperator`` imports, every operator
#: class, and the helper functions. A task variable must not shadow one of
#: them: ``taskId: dag`` would rebind the DAG every later task is attached to.
RESERVED_NAMES = frozenset(
    {
        "dag",
        "task",
        "default_args",
        "logger",
        "json",
        "logging",
        "datetime",
        "timedelta",
        "ZoneInfo",
        "DAG",
        "PythonOperator",
        "BigQueryCreateEmptyTableOperator",
        *IMPORTS,
        *HELPER_NAMES,
    }
)

#: Glue Data Catalog helpers for ``aws.glue.ensure_database`` / ``ensure_table``.
HELPERS: Dict[str, str] = {
    "_ensure_glue_database": '''def _ensure_glue_database(database: str, region: str):
    """Ensure Glue database exists."""
    import boto3
    client = boto3.client('glue', region_name=region)

    try:
        client.create_database(DatabaseInput={'Name': database})
        logger.info(f"Created Glue database: {database}")
    except client.exceptions.AlreadyExistsException:
        logger.info(f"Glue database already exists: {database}")
''',
    "_ensure_glue_table": '''def _ensure_glue_table(database: str, table: str, params: dict, region: str):
    """Create the Glue table, or change what ``params`` names on the table that is there."""
    import boto3
    client = boto3.client('glue', region_name=region)

    FORMATS = {  # format: (InputFormat, OutputFormat, SerDe)
        'parquet': (
            'org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat',
            'org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat',
            'org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe',
        ),
        'orc': (
            'org.apache.hadoop.hive.ql.io.orc.OrcInputFormat',
            'org.apache.hadoop.hive.ql.io.orc.OrcOutputFormat',
            'org.apache.hadoop.hive.ql.io.orc.OrcSerde',
        ),
        'json': (
            'org.apache.hadoop.mapred.TextInputFormat',
            'org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat',
            'org.openx.data.jsonserde.JsonSerDe',
        ),
        'csv': (
            'org.apache.hadoop.mapred.TextInputFormat',
            'org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat',
            'org.apache.hadoop.hive.serde2.OpenCSVSerde',
        ),
    }
    OTHER_SERDES = {  # another SerDe that reads the format: a table that has it keeps it
        'org.apache.hive.hcatalog.data.JsonSerDe': 'json',
        'org.apache.hadoop.hive.serde2.JsonSerDe': 'json',
        'org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe': 'csv',
    }
    # What get_table returns and update_table takes back. An update replaces the whole
    # definition, so a setting left out here would be lost.
    SETTINGS = (
        'Name', 'Description', 'Owner', 'LastAccessTime', 'LastAnalyzedTime', 'Retention',
        'StorageDescriptor', 'PartitionKeys', 'TableType', 'Parameters', 'ViewOriginalText',
        'ViewExpandedText', 'FederatedTable',
    )

    try:
        existing = client.get_table(DatabaseName=database, Name=table)['Table']
    except client.exceptions.EntityNotFoundException:
        existing = None
    if existing is not None:
        if str((existing.get('Parameters') or {}).get('table_type', '')).upper() == 'ICEBERG':
            # The engine that writes an Iceberg table owns its definition.
            logger.info(f"Glue table {database}.{table} is an Iceberg table: left as it is")
            return
        view = existing.get('ViewDefinition') or existing.get('TableType') == 'VIRTUAL_VIEW'
        if view or existing.get('TargetTable'):
            raise RuntimeError(f"{database}.{table} is a view or a link, not a table to define")

    before = {k: v for k, v in (existing or {'Name': table}).items() if k in SETTINGS}
    after = dict(before)
    after.setdefault('TableType', 'EXTERNAL_TABLE')
    if params.get('description'):
        after['Description'] = params['description']

    def described(columns, had):
        # A column keeps what the table says about it and the task does not (its comment).
        known = {c['Name'].lower(): c for c in had or []}
        return [{**known.get(c['Name'].lower(), {}), **c} for c in columns]

    keys = params.get('partition_keys')
    if keys is not None or existing is None:
        after['PartitionKeys'] = described(keys or [], before.get('PartitionKeys'))
    key_names = {c['Name'].lower() for c in after.get('PartitionKeys') or []}
    storage = dict(before.get('StorageDescriptor') or {})
    storage['Columns'] = described(
        [c for c in params['columns'] if c['Name'].lower() not in key_names],
        storage.get('Columns'),
    )
    if not storage['Columns']:
        raise RuntimeError(f"{database}.{table} partitions by every column the task declares")
    storage['Location'] = params['location']
    serde = (storage.get('SerdeInfo') or {}).get('SerializationLibrary')
    has = {**{f[2]: name for name, f in FORMATS.items()}, **OTHER_SERDES}.get(serde)
    wanted = params.get('format') or ('parquet' if existing is None else None)
    if wanted and wanted != has:
        storage['InputFormat'], storage['OutputFormat'], library = FORMATS[wanted]
        storage['SerdeInfo'] = {'SerializationLibrary': library}
    after['StorageDescriptor'] = storage

    if existing is None:
        client.create_table(DatabaseName=database, TableInput=after)
        logger.info(f"Created Glue table: {database}.{table}")
    elif after == before:
        logger.info(f"Glue table {database}.{table} is as declared")
    else:
        update = {'DatabaseName': database, 'TableInput': after}
        if existing.get('VersionId'):
            update['VersionId'] = existing['VersionId']
        client.update_table(**update)
        logger.info(f"Updated Glue table: {database}.{table}")
''',
}


@dataclass
class TaskContext:
    """What an emitter needs to know about one task."""

    task: Dict[str, Any]
    var: str
    config: Dict[str, Any] = field(default_factory=dict)

    @property
    def task_id(self) -> str:
        return self.task.get("taskId") or "unnamed_task"

    @property
    def action(self) -> str:
        return self.task.get("action") or ""

    @property
    def params(self) -> Dict[str, Any]:
        params = self.task.get("params")
        return params if isinstance(params, dict) else {}

    @property
    def service_and_operation(self) -> Tuple[str, str]:
        parts = self.action.split(".")
        return (parts[1], parts[2]) if len(parts) >= 3 else ("", "")


def _need(ctx: TaskContext, what: str, *values: Any) -> Any:
    """The first of ``values`` that is set, or a refusal (:func:`first_set`)."""
    where = "the task's params or the provider settings"
    return first_set(ctx.task_id, ctx.action, what, *values, where=where)


def _data(value: Any) -> str:
    """A contract mapping or list as a Python literal that parses and means the same.

    ``repr`` of a YAML date is ``datetime.date(2024, 1, 1)``, which the generated
    module cannot evaluate (it binds ``datetime`` to the class), and ``repr`` of a
    non-string key keeps its type. A JSON round trip leaves str, number, bool,
    None, list and dict: ``default=str`` turns a date into its text and
    ``_stringify_keys`` mirrors ``json.dumps`` for ``on:``/``1:`` keys.
    """
    return repr(json.loads(json.dumps(_stringify_keys(value), default=str)))


def _op(ctx: TaskContext, operator: str, kwargs: List[Tuple[str, str]], *uses: str) -> Emitted:
    """``<var> = <operator>(task_id=..., <kwargs>, dag=dag)`` and what it needs."""
    lines = [f"{ctx.var} = {operator}(", f"    task_id={py_str_literal(ctx.task_id)},"]
    lines += [f"    {key}={value}," for key, value in kwargs]
    lines += ["    dag=dag,", ")"]
    return "\n".join(lines), {operator, *uses}


#: Marker in an emitter's ``uses`` set: the task renders as a log line, not as
#: the action it names. ``render_dag`` refuses these unless the caller opts in.
UNMAPPED = "__unmapped__"


def generic_task(ctx: TaskContext) -> Emitted:
    """A ``PythonOperator`` that logs the action: nothing provider-specific to run.

    The task does nothing the action names, so it is marked ``UNMAPPED`` and the
    renderer fails closed on it unless told to allow it.

    The action and params are concatenated into the callable as ``repr``'d
    literals, never interpolated into a quoted string: ``repr({'k': 'v'})``
    contains quotes that would end an enclosing literal (a ``SyntaxError`` the
    scheduler reports as a DAG that never appears). ``default=str`` lets a
    param that YAML parses to a date serialise instead of raising.
    """
    stringified = _stringify_keys(ctx.params)
    params_json = repr(json.dumps(stringified, sort_keys=True, default=str))
    # The run log names the parameters and never prints their values; the values stay
    # in the file as the default of ``declared_params``.
    names = py_str_literal(", ".join(sorted(map(str, stringified))))
    return (
        f"{ctx.var} = PythonOperator(\n"
        f"    task_id={py_str_literal(ctx.task_id)},\n"
        f"    python_callable=lambda declared_params={params_json}: logger.warning(\n"
        f"        'Action: ' + {py_str_literal(ctx.action)} + ', Params: ' + {names}\n"
        f"    ),\n"
        f"    dag=dag,\n"
        f")",
        {UNMAPPED},
    )


# --------------------------------------------------------------------------
# GCP
# --------------------------------------------------------------------------


def gcp_task(ctx: TaskContext) -> Emitted:
    service, operation = ctx.service_and_operation
    params = ctx.params
    project = _need(ctx, "the GCP project", ctx.config.get("project"))
    region = ctx.config.get("region") or "us-central1"
    project_lit, region_lit = py_str_literal(project), py_str_literal(region)

    if service == "bigquery":
        if operation == "create_dataset":
            return _op(
                ctx,
                "BigQueryCreateEmptyDatasetOperator",
                [
                    (
                        "dataset_id",
                        py_str_literal(_need(ctx, "params.dataset_id", params.get("dataset_id"))),
                    ),
                    ("project_id", project_lit),
                    ("location", py_str_literal(params.get("location", region))),
                ],
            )
        if operation == "create_table":
            dataset_lit = py_str_literal(_need(ctx, "params.dataset_id", params.get("dataset_id")))
            table_lit = py_str_literal(_need(ctx, "params.table_id", params.get("table_id")))
            fields = params.get("schema", [])
            task_id_lit = py_str_literal(ctx.task_id)
            return (
                f"if BigQueryCreateTableOperator is not None:\n"
                f"    {ctx.var} = BigQueryCreateTableOperator(\n"
                f"        task_id={task_id_lit},\n"
                f"        dataset_id={dataset_lit},\n"
                f"        table_id={table_lit},\n"
                f"        project_id={project_lit},\n"
                f'        table_resource={{"schema": {{"fields": {_data(fields)}}}}},\n'
                f"        dag=dag,\n"
                f"    )\n"
                f"else:\n"
                f"    {ctx.var} = BigQueryCreateEmptyTableOperator(\n"
                f"        task_id={task_id_lit},\n"
                f"        dataset_id={dataset_lit},\n"
                f"        table_id={table_lit},\n"
                f"        project_id={project_lit},\n"
                f"        schema_fields={_data(fields)},\n"
                f"        dag=dag,\n"
                f"    )",
                {"BigQueryCreateTableOperator"},
            )
        if operation in ("query", "run_query"):
            query: Dict[str, Any] = {
                "query": _need(ctx, "params.query", params.get("query")),
                "useLegacySql": False,
            }
            dest_dataset = params.get("destination_dataset")
            dest_table = params.get("destination_table")
            if dest_dataset and dest_table:
                query["destinationTable"] = {
                    "projectId": project,
                    "datasetId": dest_dataset,
                    "tableId": dest_table,
                }
            return _op(
                ctx,
                "BigQueryInsertJobOperator",
                [
                    ("configuration", _data({"query": query})),
                    ("project_id", project_lit),
                    ("location", region_lit),
                ],
            )
    elif service in ("gcs", "storage") and operation in ("create_bucket", "ensure_bucket"):
        return _op(
            ctx,
            "GCSCreateBucketOperator",
            [
                ("bucket_name", py_str_literal(_need(ctx, "params.bucket", params.get("bucket")))),
                ("project_id", project_lit),
                ("storage_class", py_str_literal(params.get("storage_class", "STANDARD"))),
                ("location", py_str_literal(params.get("location", region))),
            ],
        )
    elif service == "pubsub":
        if operation == "create_topic":
            return _op(
                ctx,
                "PubSubCreateTopicOperator",
                [
                    ("topic", py_str_literal(_need(ctx, "params.topic", params.get("topic")))),
                    ("project_id", project_lit),
                ],
            )
        if operation == "create_subscription":
            return _op(
                ctx,
                "PubSubCreateSubscriptionOperator",
                [
                    ("topic", py_str_literal(_need(ctx, "params.topic", params.get("topic")))),
                    (
                        "subscription",
                        py_str_literal(
                            _need(ctx, "params.subscription", params.get("subscription"))
                        ),
                    ),
                    ("project_id", project_lit),
                ],
            )
    elif service == "dataflow" and operation == "run_template":
        return _op(
            ctx,
            "DataflowTemplatedJobStartOperator",
            [
                ("job_name", py_str_literal(params.get("job_name", ctx.task_id))),
                ("template", py_str_literal(params.get("template", ""))),
                ("parameters", _data(params.get("parameters", {}))),
                ("project_id", project_lit),
                ("location", region_lit),
            ],
        )
    return generic_task(ctx)


# --------------------------------------------------------------------------
# AWS
# --------------------------------------------------------------------------


#: The formats ``_ensure_glue_table`` can write.
_GLUE_FORMATS = ("parquet", "orc", "json", "csv")
_ACCOUNT_ID = re.compile(r"\{\{\s*account_id\s*\}\}")


def _refused(ctx: TaskContext, why: str) -> ValueError:
    return ValueError(f"task {ctx.task_id!r} ({ctx.action}): {why}")


def _glue_columns(ctx: TaskContext, what: str, columns: Any) -> List[Dict[str, Any]]:
    """``columns`` as Glue takes them. A contract writes ``name`` and ``type``, or Glue's own
    ``Name`` and ``Type``."""
    out: List[Dict[str, Any]] = []
    for column in columns if isinstance(columns, list) else [columns]:
        written = column if isinstance(column, dict) else {}
        name = written.get("name") or written.get("Name")
        kind = written.get("type") or written.get("Type")
        if not name or not kind:
            raise _refused(ctx, f"each entry of {what} needs a name and a type")
        comment = written.get("description") or written.get("comment") or written.get("Comment")
        out.append(
            {
                "Name": str(name),
                "Type": str(kind),
                # Glue takes one line of at most 255 characters.
                **({"Comment": " ".join(str(comment).split())[:255]} if comment else {}),
            }
        )
    return out


def _glue_table(ctx: TaskContext) -> Dict[str, Any]:
    """The table an ``ensure_table`` task describes, under the keys ``_ensure_glue_table`` reads.

    A table with no columns or no location is refused: the helper would write that over the
    table that is there. So is a format it cannot write."""
    params = ctx.params
    schema = params.get("schema")
    nested = schema if isinstance(schema, dict) else {"columns": schema}
    what = "params.schema.columns (or params.columns)"
    columns = _need(ctx, what, params.get("columns"), nested.get("columns"))
    what = "params.s3_location (or params.location)"
    location = str(_need(ctx, what, params.get("s3_location"), params.get("location")))
    if re.search(r"\{\{|\{%", _ACCOUNT_ID.sub("", location)):
        raise _refused(ctx, "Airflow fills in no template in the location of a Glue table")
    table = {"columns": _glue_columns(ctx, "the columns", columns), "location": location}
    for held in (params, nested):
        for key in ("partition_keys", "partitionKeys"):
            if held.get(key) and "partition_keys" not in table:
                table["partition_keys"] = _glue_columns(ctx, "the partition keys", held[key])
    fmt = params.get("format") or params.get("input_format")
    if fmt:
        table["format"] = str(fmt).lower()
        if table["format"] not in _GLUE_FORMATS:
            raise _refused(ctx, f"format {fmt!r} is not one of {', '.join(_GLUE_FORMATS)}")
    if params.get("description"):
        table["description"] = str(params["description"])[:2048]  # the most Glue takes
    return table


def _with_account_id(ctx: TaskContext) -> TaskContext:
    """``ctx`` with ``{{account_id}}`` in its params filled in from the provider settings, when
    they hold it. Airflow has no such variable; its own templates (``{{ ds }}``) stay."""
    account = str(ctx.config.get("account_id") or "")
    if not account:
        return ctx

    def fill(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        if isinstance(value, list):
            return [fill(item) for item in value]
        return _ACCOUNT_ID.sub(lambda _: account, value) if isinstance(value, str) else value

    return replace(ctx, task={**ctx.task, "params": fill(ctx.params)})


def aws_task(ctx: TaskContext) -> Emitted:
    ctx = _with_account_id(ctx)
    emitted = _aws_operator(ctx)
    # A log-only task calls nothing, so it may keep the name.
    if UNMAPPED not in emitted[1] and _ACCOUNT_ID.search(emitted[0]):
        raise _refused(
            ctx,
            "{{account_id}} stands for the AWS account id, which is not known here. Set "
            "AWS_ACCOUNT_ID, or write the id in the task's params",
        )
    return emitted


def _aws_operator(ctx: TaskContext) -> Emitted:
    service, operation = ctx.service_and_operation
    params = ctx.params
    region = ctx.config.get("region", "us-east-1")
    account_id = ctx.config.get("account_id") or ""
    region_lit = py_str_literal(region)

    if service == "glue":
        if operation == "ensure_database":
            call = (
                f"_ensure_glue_database(\n"
                f"        database={py_str_literal(params.get('database'))},\n"
                f"        region={region_lit}\n"
                f"    )"
            )
            return _glue_helper_task(ctx, call, "_ensure_glue_database")
        if operation == "ensure_table":
            call = (
                f"_ensure_glue_table(\n"
                f"        database={py_str_literal(params.get('database'))},\n"
                f"        table={py_str_literal(params.get('table'))},\n"
                f"        params=json.loads({json_literal(_glue_table(ctx))}),\n"
                f"        region={region_lit}\n"
                f"    )"
            )
            return _glue_helper_task(ctx, call, "_ensure_glue_table")
        if operation in ("run_job", "start_job_run"):
            return _op(
                ctx,
                "GlueJobOperator",
                [
                    (
                        "job_name",
                        py_str_literal(_need(ctx, "params.job_name", params.get("job_name"))),
                    ),
                    ("region_name", region_lit),
                    ("script_args", _data(params.get("script_args", {}))),
                ],
            )
        return generic_task(ctx)
    if service == "s3" and operation in ("create_bucket", "ensure_bucket"):
        return _op(
            ctx,
            "S3CreateBucketOperator",
            [
                ("bucket_name", py_str_literal(_need(ctx, "params.bucket", params.get("bucket")))),
                ("region_name", py_str_literal(params.get("region", region))),
                ("aws_conn_id", "'aws_default'"),
            ],
        )
    if service == "athena":
        # Neither forge nor a query creates the default bucket, and its name follows from
        # the account id, so the query fails unless that account owns it. A location the
        # contract sets may rightly be in another account's bucket.
        own = params.get("output_location") or params.get("outputLocation")
        output = _need(
            ctx,
            "params.output_location (or the account id, for the default results bucket)",
            own,
            f"s3://aws-athena-query-results-{account_id}-{region}/" if account_id else None,
        )
        owner = (
            []
            if own
            else [("result_configuration", _data({"ExpectedBucketOwner": str(account_id)}))]
        )
        return _op(
            ctx,
            "AthenaOperator",
            [
                ("query", py_str_literal(_need(ctx, "params.query", params.get("query")))),
                ("database", py_str_literal(params.get("database", "default"))),
                ("output_location", py_str_literal(output)),
                *owner,
                ("aws_conn_id", "'aws_default'"),
            ],
        )
    if service == "redshift" and operation == "execute_sql":
        return _op(
            ctx,
            "RedshiftDataOperator",
            [
                ("sql", py_str_literal(_need(ctx, "params.sql", params.get("sql")))),
                (
                    "cluster_identifier",
                    py_str_literal(_need(ctx, "params.cluster", params.get("cluster"))),
                ),
                ("database", py_str_literal(params.get("database", "dev"))),
                ("aws_conn_id", "'aws_default'"),
            ],
        )
    if service == "lambda" and operation == "invoke":
        return _op(
            ctx,
            "LambdaInvokeFunctionOperator",
            [
                (
                    "function_name",
                    py_str_literal(
                        _need(
                            ctx,
                            "params.function",
                            params.get("function"),
                            params.get("functionName"),
                        )
                    ),
                ),
                ("payload", json_literal(params.get("payload", {}))),
                ("aws_conn_id", "'aws_default'"),
            ],
        )
    return generic_task(ctx)


def _glue_helper_task(ctx: TaskContext, call: str, helper: str) -> Emitted:
    return (
        f"{ctx.var} = PythonOperator(\n"
        f"    task_id={py_str_literal(ctx.task_id)},\n"
        f"    python_callable=lambda: {call},\n"
        f"    dag=dag,\n"
        f")",
        {helper},
    )


# --------------------------------------------------------------------------
# Snowflake
# --------------------------------------------------------------------------


def _one_type(ctx: TaskContext, column: str, declared: Any) -> str:
    """``declared`` when it reads as one data type, else a refusal naming task and column."""
    try:
        return read_column_type(declared, column)
    except NotOneType as exc:
        raise ValueError(f"task {ctx.task_id!r}: {exc}") from None


def snowflake_task(ctx: TaskContext) -> Emitted:
    _, operation = ctx.service_and_operation
    params = ctx.params
    database = ctx.config.get("database")

    # Every identifier and column type reaches the SQL the operator runs at
    # task time, so each goes through validate_ident, and a type through
    # read_column_type and validate_sql_type_name (a value that is not one name or
    # one type raises ValueError and never reaches the emitted SQL). py_str_literal
    # below only protects the Python layer.
    if operation == "create_database":
        db = validate_ident(_need(ctx, "params.database", params.get("database")))
        sql = f"CREATE DATABASE IF NOT EXISTS {db}"
    elif operation == "create_schema":
        db = validate_ident(
            _need(
                ctx,
                "the database (params.database or the provider's)",
                params.get("database"),
                database,
            )
        )
        schema = validate_ident(_need(ctx, "params.schema", params.get("schema")))
        sql = f"CREATE SCHEMA IF NOT EXISTS {db}.{schema}"
    elif operation == "create_table":
        db = validate_ident(
            _need(
                ctx,
                "the database (params.database or the provider's)",
                params.get("database"),
                database,
            )
        )
        schema = validate_ident(params.get("schema", "PUBLIC"))
        table = validate_ident(_need(ctx, "params.table", params.get("table")))
        columns = _need(ctx, "params.columns", params.get("columns"))
        for column in columns:
            if not (isinstance(column, dict) and column.get("name") and column.get("type")):
                raise ValueError(
                    f"task {ctx.task_id!r}: every create_table column needs a name and a type"
                )
        cols = ", ".join(
            f"{validate_ident(c['name'])} "
            f"{validate_sql_type_name(_one_type(ctx, c['name'], c['type']))}"
            for c in columns
        )
        sql = f"CREATE TABLE IF NOT EXISTS {db}.{schema}.{table} ({cols})"
    elif operation in ("query", "run_query", "execute_sql"):
        sql = _need(ctx, "params.sql", params.get("sql"), params.get("query"))
    elif "sql" in params:
        sql = params["sql"]
    else:
        # An operation this renderer does not know and no SQL to run: log it
        # like every other provider's unmapped action, rather than send the
        # warehouse a made-up statement. (The common SQL operator, not
        # SnowflakeOperator: snowflake provider 6.0 removed it.)
        return generic_task(ctx)

    kwargs = [
        ("conn_id", py_str_literal(ctx.config.get("connection_id") or snowflake_connection())),
        ("sql", py_str_literal(sql)),
    ]
    hook = {key: ctx.config[key] for key in ("warehouse", "database") if ctx.config.get(key)}
    if hook:
        kwargs.append(("hook_params", repr(hook)))
    return _op(ctx, "SQLExecuteQueryOperator", kwargs)


#: Provider name (lower case) to its emitter.
EMITTERS: Dict[str, Callable[[TaskContext], Emitted]] = {
    "gcp": gcp_task,
    "aws": aws_task,
    "snowflake": snowflake_task,
}
