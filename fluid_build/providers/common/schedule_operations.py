# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The operations a generated schedule really runs, one table per engine.

``fluid generate schedule``, ``fluid export`` and ``fluid validate`` read the same table, so what
one of them renders the others do not refuse. An operation is in a table only when the code behind
it checks its result: the service's own error, or the state the call left, fails the task. Every
other action is refused by name (:class:`fluid_build.schedulers.base.ProviderActionsOnly`).

``tests/schedulers/test_dagster_operations.py`` runs each row against a stand-in client: the call
it makes, and the failure it must not swallow. A row without such a test fails that file.
"""

from __future__ import annotations

from typing import Mapping, Tuple

#: What a task's ``params`` must hold: every group, by any one of its names.
Needs = Tuple[Tuple[str, ...], ...]
#: ``(provider, service, operation)`` to what it needs.
Operations = Mapping[Tuple[str, str, str], Needs]

_QUERY: Needs = (("query", "sql"),)
_ATHENA: Needs = (("query",), ("output_location", "outputLocation"))

DAGSTER_OPERATIONS: Operations = {
    ("aws", "s3", "create_bucket"): (("bucket",),),
    ("aws", "s3", "ensure_bucket"): (("bucket",),),
    ("aws", "glue", "create_database"): (("database",),),
    ("aws", "glue", "ensure_database"): (("database",),),
    ("aws", "athena", "query"): _ATHENA,
    ("aws", "athena", "run_query"): _ATHENA,
    ("aws", "athena", "execute_query"): _ATHENA,
    ("aws", "lambda", "invoke"): (("function", "functionName"),),
    ("gcp", "bigquery", "create_dataset"): (("dataset_id",),),
    ("gcp", "bigquery", "query"): _QUERY,
    ("gcp", "bigquery", "run_query"): _QUERY,
    ("gcp", "gcs", "create_bucket"): (("bucket",),),
    ("gcp", "gcs", "ensure_bucket"): (("bucket",),),
    ("gcp", "storage", "create_bucket"): (("bucket",),),
    ("gcp", "storage", "ensure_bucket"): (("bucket",),),
    ("gcp", "pubsub", "create_topic"): (("topic",),),
    **{
        ("snowflake", service, operation): _QUERY
        for service in ("sql", "query", "snowflake")
        for operation in ("query", "run_query", "execute_sql", "execute", "run")
    },
}

#: What ``generate schedule --scheduler prefect`` has templates for: BigQuery alone.
#: ``fluid export --engine prefect`` writes its file through the providers' own Prefect emitters.
PREFECT_OPERATIONS: Operations = {
    ("gcp", "bigquery", "create_dataset"): (("dataset_id",),),
    ("gcp", "bigquery", "query"): (("query",),),
    ("gcp", "bigquery", "run_query"): (("query",),),
}
