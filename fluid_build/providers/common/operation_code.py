# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The code of each operation in ``schedule_operations``, for every engine that writes it.

A body is the text inside a generated function, without the first line's indent. It ends in a check
of its result, so a call the service refused, or a run that failed after it was accepted, fails the
task. Engines differ in how a task gets its client and where it logs: they pass :class:`Names`,
which hold no contract text. A contract value enters a body as a literal
(:func:`~fluid_build.providers.common.codegen_utils.py_str_literal`), or is read from ``params``
when the task runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

from fluid_build.providers.common.codegen_utils import first_set, py_str_literal


@dataclass(frozen=True)
class Names:
    """How a generated task reaches what its engine gives it. Each is Python of the file."""

    client: str
    """The client of the operation's service, or the Snowflake connection."""

    log: str = "logger"
    """What has ``info`` and ``exception``."""

    project: str = ""
    region: str = ""

    after: str = ""
    """A last line for the ``finally`` of a Snowflake query, for an engine that opens the
    connection in the task."""


# --------------------------------------------------------------------------
# AWS. The values are read from ``params``; the place of a query's results is a literal.
# --------------------------------------------------------------------------

_ENSURE_BUCKET = """
    bucket = params["bucket"]
    region = client.meta.region_name
    # us-east-1 is the one region that takes no location constraint.
    where = (
        {}
        if region == "us-east-1"
        else {"CreateBucketConfiguration": {"LocationConstraint": region}}
    )
    try:
        client.create_bucket(Bucket=bucket, **where)
    except client.exceptions.BucketAlreadyOwnedByYou:
        logger.info("The bucket exists already")
    client.head_bucket(Bucket=bucket)  # raises unless the bucket is there and is readable"""

_ENSURE_DATABASE = """
    database = params["database"]
    try:
        client.create_database(DatabaseInput={"Name": database})
    except client.exceptions.AlreadyExistsException:
        logger.info("The database exists already")
    client.get_database(Name=database)  # raises unless the database is there"""

_RUN_QUERY = """
    query_id = client.start_query_execution(
        QueryString=params["query"],
        QueryExecutionContext={"Database": params.get("database") or "default"},
        ResultConfiguration={"OutputLocation": RESULTS},
    )["QueryExecutionId"]
    while True:
        status = client.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]["Status"]
        if status["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        time.sleep(2)
    if status["State"] != "SUCCEEDED":
        raise RuntimeError(
            "Athena query " + query_id + " ended as " + status["State"] + ": "
            + str(status.get("StateChangeReason") or "no reason given")
        )"""

_INVOKE = """
    response = client.invoke(
        FunctionName=params.get("function") or params["functionName"],
        InvocationType="RequestResponse",
        Payload=json.dumps(params.get("payload", {})).encode("utf-8"),
    )
    if response.get("FunctionError"):  # the call succeeds when the function itself fails
        raise RuntimeError("The Lambda function failed: " + str(response["FunctionError"]))"""

_AWS: Mapping[Tuple[str, str], str] = {
    ("s3", "create_bucket"): _ENSURE_BUCKET,
    ("s3", "ensure_bucket"): _ENSURE_BUCKET,
    ("glue", "create_database"): _ENSURE_DATABASE,
    ("glue", "ensure_database"): _ENSURE_DATABASE,
    ("athena", "query"): _RUN_QUERY,
    ("athena", "run_query"): _RUN_QUERY,
    ("athena", "execute_query"): _RUN_QUERY,
    ("lambda", "invoke"): _INVOKE,
}


def aws_body(
    task_id: Any, action: str, params: Dict[str, Any], operation: Tuple[str, str], names: Names
) -> Optional[str]:
    """The body for ``(service, operation)``, ``None`` for one with no code. The file has to
    import ``json`` and ``time``, and to bind ``params`` and ``logger``."""
    code = _AWS.get(operation)
    if code is None:
        return None
    if code is _RUN_QUERY:
        location = first_set(
            task_id,
            action,
            "params.output_location",
            params.get("output_location"),
            params.get("outputLocation"),
            where="the task's params",
        )
        code = code.replace("RESULTS", py_str_literal(location))
    return f"client = {names.client}{code}"


_RUN_STATEMENT = """
    statement_id = client.execute_statement(
        ClusterIdentifier=params["cluster"],
        Database=params["database"],
        Sql=params["sql"],
    )["Id"]
    while True:
        status = client.describe_statement(Id=statement_id)
        if status["Status"] in ("FINISHED", "FAILED", "ABORTED"):
            break
        time.sleep(2)
    if status["Status"] != "FINISHED":
        raise RuntimeError(
            "Redshift statement " + statement_id + " ended as " + status["Status"] + ": "
            + str(status.get("Error") or "no reason given")
        )"""


def redshift_sql(names: Names) -> str:
    """Runs ``params["sql"]`` through the Data API, which answers before the statement ran: its
    state is asked for until it ends. Needs what :func:`aws_body` needs."""
    return f"client = {names.client}{_RUN_STATEMENT}"


# --------------------------------------------------------------------------
# GCP
# --------------------------------------------------------------------------


def _location(params: Dict[str, Any], names: Names) -> str:
    """Where a dataset or a bucket is made: the task's own ``location``, else the region of the
    job. It was the ``US`` multi-region, wherever the contract keeps its data."""
    location = params.get("location")
    return py_str_literal(location) if location else names.region


def bigquery_dataset(params: Dict[str, Any], names: Names) -> str:
    # The reference is built by concatenation, not by a generated f-string: repr() escapes quotes
    # but not braces, so a ``{`` in the id would be a live expression when the task runs.
    return f"""client = {names.client}
    dataset = bigquery.Dataset({names.project} + "." + {py_str_literal(params["dataset_id"])})
    dataset.location = {_location(params, names)}

    try:
        dataset = client.create_dataset(dataset, exists_ok=True)
        {names.log}.info(f"Created dataset {{dataset.dataset_id}}")
        return dataset.dataset_id
    except Exception:
        {names.log}.exception("Failed to create dataset")
        raise"""


def bigquery_query(params: Dict[str, Any], names: Names) -> str:
    return f"""client = {names.client}
    query = {py_str_literal(params.get("query") or params.get("sql"))}

    try:
        query_job = client.query(query)
        results = query_job.result()
        row_count = results.total_rows
        {names.log}.info(f"Query completed: {{row_count}} rows")
        return row_count
    except Exception:
        {names.log}.exception("Query failed")
        raise"""


def gcs_bucket(params: Dict[str, Any], names: Names) -> str:
    return f"""client = {names.client}
    bucket = client.bucket({py_str_literal(params["bucket"])})
    bucket.location = {_location(params, names)}

    try:
        if not bucket.exists():
            bucket.create()
            {names.log}.info(f"Created bucket {{bucket.name}}")
        else:
            {names.log}.info(f"Bucket {{bucket.name}} already exists")
        return bucket.name
    except Exception:
        {names.log}.exception("Failed to create bucket")
        raise"""


def pubsub_topic(params: Dict[str, Any], names: Names) -> str:
    """The file has to import ``google.api_core.exceptions`` as ``gcp_exceptions``: the class is
    matched, not the text of the error, which is no part of the API."""
    return f"""client = {names.client}
    topic_path = client.topic_path({names.project}, {py_str_literal(params["topic"])})

    try:
        topic = client.create_topic(request={{"name": topic_path}})
        {names.log}.info(f"Created topic {{topic.name}}")
        return topic.name
    except gcp_exceptions.AlreadyExists:
        {names.log}.info(f"Topic {{topic_path}} already exists")
        return topic_path
    except Exception:
        {names.log}.exception("Failed to create topic")
        raise"""


# --------------------------------------------------------------------------
# Snowflake
# --------------------------------------------------------------------------


def snowflake_query(sql: str, names: Names) -> str:
    """The statement has a line of its own: a failed call is printed in the run log as it is
    written in the file."""
    return f"""query = {py_str_literal(sql)}
    conn = {names.client}
    cursor = conn.cursor()
    try:
        cursor.execute(query)
        results = cursor.fetchall()
        {names.log}.info("Query executed: %s rows", len(results))
        return len(results)
    finally:
        cursor.close(){names.after}"""
