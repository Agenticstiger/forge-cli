# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Integration: emitted .tf.json is accepted by the real ``tofu`` binary.

Skipped unless ``tofu`` is on PATH. ``tofu validate`` checks config
syntax and provider-schema correctness — it needs no cloud credentials
(only registry network access during ``tofu init`` to fetch providers).
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from fluid_build.iac import IAC_PLUGINS, build_module
from fluid_build.iac.module import write_dependency_lock

pytestmark = [pytest.mark.integration, pytest.mark.provider]

_TOFU = shutil.which("tofu")


# Registry/network failure signatures during ``tofu init`` — these mean a
# transient infra outage (e.g. registry.opentofu.org 504s while fetching
# providers), NOT a contract/tfjson error. These tests exist to validate the
# EMITTED tfjson against the real ``tofu`` schema (only ``tofu validate``
# exercises that); a provider *download* failure during init is orthogonal, so
# skip rather than red the build on an upstream registry outage.
_REGISTRY_FAILURE_MARKERS = (
    "could not query provider",
    "failed to retrieve",
    "failed to query available provider",
    "authentication checksums for provider",
    "cryptographic signature for provider",
    "request failed after",
    "504",
    "context deadline exceeded",
    "no such host",
    "connection reset",
    "i/o timeout",
    "tls handshake timeout",
)


def _tofu_init_or_skip(cwd) -> None:
    """Run ``tofu init`` (no backend), tolerating transient registry outages.

    Retries once, then ``pytest.skip``s if init keeps failing for a
    network/registry reason; a non-network init failure is a real error and is
    asserted as before.
    """
    import time

    last = None
    for attempt in range(2):
        last = subprocess.run(
            [_TOFU, "init", "-backend=false", "-input=false", "-no-color"],
            cwd=cwd,
            capture_output=True,
            text=True,
        )
        if last.returncode == 0:
            return
        if attempt == 0:
            time.sleep(2)
    output = ((last.stderr or "") + (last.stdout or "")).lower()
    if any(marker in output for marker in _REGISTRY_FAILURE_MARKERS):
        pytest.skip(
            "tofu init could not reach the provider registry (transient "
            f"network/504, not a tfjson error): {(last.stderr or last.stdout)[:200]}"
        )
    assert last.returncode == 0, last.stderr or last.stdout


# One representative contract per cloud. New plugins add an entry here.
_SAMPLE_CONTRACTS = {
    "aws": {
        "id": "demo.aws",
        "exposes": [
            {
                "exposeId": "orders",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {
                        "database": "demo",
                        "table": "orders",
                        "bucket": "demo-fluid-lake",
                        "path": "orders/",
                        "stream": "demo-events",
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    },
    "gcp": {
        "id": "demo.gcp",
        "metadata": {
            "policies": {
                "readers": {
                    "principals": ["analyst@example.com"],
                    "permissions": ["read"],
                }
            }
        },
        "exposes": [
            {
                "exposeId": "events",
                "binding": {
                    "format": "bigquery_table",
                    "location": {"dataset": "demo", "table": "events"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            },
            {
                "exposeId": "stream",
                "binding": {
                    "platform": "gcp",
                    "format": "pubsub_topic",
                    "location": {"topic": "demo-topic", "subscription": "demo-sub"},
                },
            },
            {
                "exposeId": "lake",
                "binding": {
                    "platform": "gcp",
                    "format": "gcs_bucket",
                    "location": {"bucket": "demo-fluid-gcs"},
                },
            },
        ],
    },
    "snowflake": {
        "id": "demo.snowflake",
        "security": {
            "access_control": {
                "grants": [
                    {
                        "role": "ANALYST",
                        "privilege": "SELECT",
                        "object_type": "TABLE",
                        "object_name": "DEMO_DB.PUBLIC.EVENTS",
                    },
                    {
                        "role": "LOADER",
                        "privilege": "USAGE",
                        "object_type": "DATABASE",
                        "object_name": "DEMO_DB",
                    },
                ]
            },
            "policies": {
                "masking": [
                    {
                        "name": "MASK_EMAIL",
                        "body": "CASE WHEN CURRENT_ROLE() = 'ADMIN' THEN val ELSE '***' END",
                        "signature": "(val VARCHAR) RETURNS VARCHAR",
                    }
                ],
                "row_access": [
                    {
                        "name": "TENANT_ISOLATION",
                        "condition": "tenant_id = CURRENT_ACCOUNT()",
                        "signature": "(tenant_id VARCHAR) RETURNS BOOLEAN",
                    }
                ],
            },
        },
        "exposes": [
            {
                "exposeId": "events",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "DEMO_DB", "schema": "PUBLIC", "table": "EVENTS"},
                },
                "contract": {
                    "schema": [
                        {"name": "ID", "type": "integer", "required": True},
                        {"name": "MSG", "type": "string"},
                    ]
                },
            }
        ],
    },
    "databricks": {
        "id": "demo.databricks.orders",
        "accessPolicy": {"grants": [{"principal": "group:analysts", "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "orders",
                "binding": {
                    "platform": "databricks",
                    "format": "delta_table",
                    "location": {
                        "database": "main",
                        "schema": "sales",
                        "table": "orders",
                        "partitionBy": ["region"],
                    },
                },
                "contract": {
                    "schema": [
                        {"name": "id", "type": "bigint", "required": True},
                        {"name": "amount", "type": "decimal(18,2)"},
                        {"name": "region", "type": "string"},
                        {"name": "tags", "type": "array"},
                        {"name": "payload", "type": "object"},
                    ]
                },
            }
        ],
    },
}


# Per-cloud native-planner actions — exercises the `emit(contract, actions)`
# path (schedule / orchestration resources the planner interprets).
_SAMPLE_ACTIONS = {
    "snowflake": [
        {
            "op": "sf.stream.ensure",
            "database": "DEMO_DB",
            "schema": "PUBLIC",
            "name": "EVENTS_STREAM",
            "source_table": "EVENTS",
            "append_only": True,
        },
        {
            "op": "sf.task.ensure",
            "database": "DEMO_DB",
            "schema": "PUBLIC",
            "name": "DAILY_ROLLUP",
            "sql": "INSERT INTO DEMO_DB.PUBLIC.AGG SELECT COUNT(*) FROM DEMO_DB.PUBLIC.EVENTS",
            "schedule": "USING CRON 0 2 * * * UTC",
            "warehouse": "COMPUTE_WH",
            "after": [],
        },
        {"op": "sf.task.resume", "name": "DAILY_ROLLUP"},
        {
            "op": "sf.view.materialized.ensure",
            "database": "DEMO_DB",
            "schema": "PUBLIC",
            "name": "EVENTS_RECENT",
            "query": "SELECT * FROM DEMO_DB.PUBLIC.EVENTS",
            "secure": True,
        },
        {
            "op": "sf.procedure.ensure",
            "database": "DEMO_DB",
            "schema": "PUBLIC",
            "name": "REFRESH_AGG",
            "language": "SQL",
            "parameters": [],
            "body": "BEGIN INSERT INTO DEMO_DB.PUBLIC.AGG SELECT 1; RETURN 'ok'; END;",
        },
        {
            "op": "sf.udf.ensure",
            "database": "DEMO_DB",
            "schema": "PUBLIC",
            "name": "MASK_EMAIL_FN",
            "language": "SQL",
            "return_type": "VARCHAR",
            "parameters": [{"name": "email", "type": "VARCHAR"}],
            "body": "REGEXP_REPLACE(email, '.+@', '***@')",
        },
    ],
    "gcp": [
        {
            "op": "run.ensure_service",
            "project": "demo",
            "region": "us-central1",
            "service_name": "fluid-demo",
            "image": "gcr.io/fluid-forge/runner:latest",
            "cpu": "1",
            "memory": "512Mi",
            "concurrency": 1,
            "timeout": 300,
            "env_vars": {"FLUID_CONTRACT_ID": "demo.gcp"},
            "labels": {"managed-by": "fluid-forge"},
            "max_instances": 10,
            "min_instances": 0,
        },
        {
            "op": "scheduler.ensure_job",
            "project": "demo",
            "location": "us-central1",
            "job_name": "fluid-demo-job",
            "description": "Scheduled execution",
            "schedule": "0 2 * * *",
            "timezone": "UTC",
            "target": {
                "http_target": {
                    "uri": "https://fluid-demo-abc-us-central1.a.run.app/execute",
                    "http_method": "POST",
                    "headers": {"Content-Type": "application/json"},
                    "oidc_token": {
                        "service_account_email": "sched@demo.iam.gserviceaccount.com",
                        "audience": "https://fluid-demo-abc-us-central1.a.run.app",
                    },
                }
            },
            "retry_config": {"retry_count": 3, "max_doublings": 3},
            "attempt_deadline": "300s",
        },
        {
            "op": "ps.ensure_topic",
            "project": "demo",
            "topic": "fluid-demo-events",
            "labels": {"managed-by": "fluid-forge"},
            "message_retention_duration": "604800s",
        },
        {
            "op": "ps.ensure_subscription",
            "project": "demo",
            "topic": "fluid-demo-events",
            "subscription": "fluid-demo-sub",
            "ack_deadline_seconds": 60,
            "push_config": {
                "push_endpoint": "https://fluid-demo-abc-us-central1.a.run.app/pubsub",
                "attributes": {"x-goog-version": "v1"},
            },
        },
        {
            "op": "iam.bind_bq_table",
            "project": "demo",
            "dataset": "demo",
            "table": "events",
            "policies": {
                "readers": {"principals": ["analyst@example.com"], "permissions": ["read"]}
            },
        },
        {
            "op": "composer.deploy_dag",
            "project": "demo",
            "location": "us-central1",
            "environment": "fluid-composer",
            "dag_id": "fluid_demo",
            "dag_bucket": "us-central1-fluid-composer-abc123-bucket",
            "dag_content": (
                "from airflow import DAG\n"
                "import datetime\n"
                "with DAG('fluid_demo', start_date=datetime.datetime(2024, 1, 1),\n"
                "         schedule_interval='@daily', catchup=False) as dag:\n"
                "    pass\n"
            ),
        },
    ],
    "aws": [
        {
            "op": "glue.ensure_job",
            "name": "demo-etl",
            "role": "arn:aws:iam::123456789012:role/GlueETLRole",
            "script_location": "s3://demo-fluid-staging/scripts/etl.py",
            "command_name": "glueetl",
            "glue_version": "4.0",
            "worker_type": "G.1X",
            "number_of_workers": 10,
            "timeout": 2880,
            "default_arguments": {"--enable-metrics": "true"},
            "tags": {"managed_by": "fluid"},
        },
        {
            "op": "stepfunctions.ensure_state_machine",
            "state_machine_name": "fluid-workflow-demo",
            "definition": '{"StartAt":"Done","States":{"Done":{"Type":"Pass","End":true}}}',
            "role_arn": "arn:aws:iam::123456789012:role/StepFunctionsExecutionRole",
            "type": "STANDARD",
            "tags": {"managed_by": "fluid"},
        },
        {
            "op": "lambda.ensure_function",
            "function_name": "fluid-workflow-demo-fn",
            "runtime": "python3.11",
            "handler": "index.handler",
            "role": "arn:aws:iam::123456789012:role/fluid-workflow-execution",
            "code": {"ZipFile": "def handler(event, context):\n    return {'ok': True}\n"},
            "timeout": 300,
            "memory_size": 256,
            "environment": {"CONTRACT_ID": "demo.aws"},
            "tags": {"managed_by": "fluid"},
        },
        {
            "op": "eventbridge.ensure_schedule",
            "schedule_name": "fluid-demo-schedule",
            "schedule_expression": "rate(1 hour)",
            "timezone": "UTC",
            "state": "ENABLED",
            "flexible_time_window": {"mode": "OFF"},
            "target": {
                "arn": "arn:aws:lambda:us-east-1:123456789012:function:fluid-workflow-demo-fn",
                "role_arn": "arn:aws:iam::123456789012:role/EventBridgeSchedulerRole",
                "input": '{"execution_type": "scheduled"}',
            },
        },
        {
            "op": "lambda.add_permission",
            "function_name": "fluid-workflow-demo-fn",
            "statement_id": "AllowSchedulerInvoke",
            "action": "lambda:InvokeFunction",
            "principal": "scheduler.amazonaws.com",
            "source_arn": "arn:aws:scheduler:us-east-1:123456789012:schedule/default/fluid-demo-schedule",
        },
    ],
}


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize("cloud", sorted(_SAMPLE_CONTRACTS))
def test_emitted_tfjson_passes_tofu_validate(cloud, tmp_path, monkeypatch):
    plugin = IAC_PLUGINS.get(cloud)
    if plugin is None:
        pytest.skip(f"no IaC plugin registered for {cloud}")
    # The Databricks emitter reads the SQL warehouse from the environment only.
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-validate-only")

    (tmp_path / "main.tf.json").write_text(
        build_module(plugin, _SAMPLE_CONTRACTS[cloud], actions=_SAMPLE_ACTIONS.get(cloud, ()))
    )
    # A plugin's committed lock, as `fluid apply` writes it: `tofu init` must
    # install the locked provider and accept its recorded checksums.
    write_dependency_lock(plugin, tmp_path)

    _tofu_init_or_skip(tmp_path)

    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout


#: A dbt build that runs on Databricks, both sources: a serverless job with every
#: setting the emitter maps, its local project uploaded as workspace files (or
#: cloned from a Git tag), and the table it writes left to dbt (ignore_changes).
_DATABRICKS_JOB_BUILDS = {
    "git": {
        "repository": "https://github.com/example-org/orders-dbt?tag=v1.2.0&path=transform",
        "properties": {"model": "orders", "vars": {"run_date": "today"}},
        "execution": {
            "trigger": {"type": "schedule", "cron": "0 2 * * 1-5", "timezone": "Europe/Zurich"},
            "runtime": {
                "platform": "databricks",
                "timeout": "2h",
                "serviceAccount": "6f5c4e3d-2b1a-4c9d-8e7f-0a1b2c3d4e5f",
            },
            "retries": {"maxAttempts": 3, "initialDelay": "5m"},
            "notifications": [{"type": "email", "target": "data@example.com"}],
        },
    },
    "workspace": {
        "repository": "./dbt",
        "properties": {"model": "orders"},
        "execution": {"trigger": {"type": "continuous"}, "runtime": {"platform": "databricks"}},
    },
}


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize("source", sorted(_DATABRICKS_JOB_BUILDS))
def test_a_databricks_dbt_job_passes_tofu_validate(source, tmp_path, monkeypatch):
    from fluid_build.iac.source import contract_source

    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-validate-only")
    # The GIT job runs as a service principal, which the operator must list.
    monkeypatch.setenv("FLUID_DATABRICKS_RUN_AS_ALLOWLIST", "6f5c4e3d-2b1a-4c9d-8e7f-0a1b2c3d4e5f")
    project = tmp_path / "dbt"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text("name: orders\nversion: '1.0'\n")
    (project / "models" / "orders.sql").write_text("select 1 as id\n")
    contract = json.loads(json.dumps(_SAMPLE_CONTRACTS["databricks"]))
    contract["builds"] = [
        {
            "id": "dbt_daily",
            "engine": "dbt",
            "outputs": ["orders"],
            **_DATABRICKS_JOB_BUILDS[source],
        }
    ]
    plugin = IAC_PLUGINS["databricks"]
    with contract_source(tmp_path / "contract.fluid.yaml"):
        text = build_module(plugin, contract)
    resources = json.loads(text)["resource"]
    assert list(resources["databricks_job"]) == ["demo_databricks_orders_dbt_daily"]
    assert bool(resources.get("databricks_workspace_file")) is (source == "workspace")

    (tmp_path / "main.tf.json").write_text(text)
    write_dependency_lock(plugin, tmp_path)
    _tofu_init_or_skip(tmp_path)
    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_a_databricks_data_quality_monitor_passes_tofu_validate(tmp_path, monkeypatch):
    """An SLO puts a ``databricks_data_quality_monitor`` on the schema, excluding the
    product's other table there: the attributes are the pinned provider's own."""
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-validate-only")
    contract = json.loads(json.dumps(_SAMPLE_CONTRACTS["databricks"]))
    orders = contract["exposes"][0]
    orders["qos"] = {"freshnessSLO": "PT15M", "completenessTarget": 0.98}
    notes = json.loads(json.dumps(orders))
    notes.pop("qos")
    notes["exposeId"] = "notes"
    notes["binding"]["location"]["table"] = "notes"
    contract["exposes"].append(notes)
    plugin = IAC_PLUGINS["databricks"]
    text = build_module(plugin, contract)
    monitors = json.loads(text)["resource"]["databricks_data_quality_monitor"]
    assert [m["anomaly_detection_config"] for m in monitors.values()] == [
        {"excluded_table_full_names": ["main.sales.notes"]}
    ]

    (tmp_path / "main.tf.json").write_text(text)
    write_dependency_lock(plugin, tmp_path)
    _tofu_init_or_skip(tmp_path)
    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_a_databricks_lakeflow_pipeline_passes_tofu_validate(tmp_path, monkeypatch):
    """A lakeflow build: the pipeline, its generated source file and folder, and the readers'
    SELECT on the schema, with no table resource (the pipeline creates the table)."""
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-validate-only")
    contract = json.loads(json.dumps(_SAMPLE_CONTRACTS["databricks"]))
    contract["fluidVersion"] = "0.7.7"
    expose = contract["exposes"][0]
    expose.pop("policy", None)
    expose["binding"]["location"].pop("partitionBy", None)
    columns = expose["contract"]["schema"]
    first = columns[0]["name"]
    expose["contract"]["dq"] = {
        "rules": [
            {
                "id": "orders_key_unique",
                "type": "uniqueness",
                "selector": first,
                "severity": "critical",
            },
            {
                "id": "orders_complete",
                "type": "completeness",
                "selector": first,
                "severity": "error",
            },
        ]
    }
    contract["builds"] = [
        {
            "id": "orders_pipeline",
            "engine": "lakeflow",
            "pattern": "embedded-logic",
            "outputs": [expose["exposeId"]],
            "properties": {"sql": f"SELECT * FROM main.raw.{expose['exposeId']}"},
            "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "databricks"}},
        }
    ]
    plugin = IAC_PLUGINS["databricks"]
    text = build_module(plugin, contract)
    resources = json.loads(text)["resource"]
    assert "databricks_sql_table" not in resources
    # The completeness rule asks for data quality monitoring, which names a schema's tables.
    assert "databricks_data_quality_monitor" not in resources
    assert len(resources["databricks_pipeline"]) == 1
    assert len(resources["databricks_workspace_file"]) == 1

    (tmp_path / "main.tf.json").write_text(text)
    write_dependency_lock(plugin, tmp_path)
    _tofu_init_or_skip(tmp_path)
    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout


# Per-cloud cross-account / cross-project shapes. Stage 1 unit tests
# pin the dict; this pins the *.tf.json against the real ``tofu``
# binary — catches any provider-schema mismatch in the new
# aws_s3_bucket_policy + google_bigquery_dataset_iam_member emits.
_CROSS_ACCOUNT_CONTRACTS = {
    "aws": {
        "id": "demo.aws.xacc",
        "exposes": [
            {
                "exposeId": "orders",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {
                        "database": "demo",
                        "table": "orders",
                        "bucket": "demo-fluid-xacc",
                        "path": "orders/",
                    },
                    "governance": {
                        "lakeFormation": {
                            "grants": [
                                {
                                    "principal": "arn:aws:iam::222222222222:role/consumer",
                                    "permissions": ["SELECT", "DESCRIBE"],
                                }
                            ]
                        }
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    },
    "gcp": {
        "id": "demo.gcp.xproj",
        "metadata": {
            # Cross-project access via the existing metadata.policies
            # surface — _bq_access_entries maps the SA to a user_by_email
            # row on the dataset's access[] block. BQ accepts cross-project
            # SA emails verbatim via user_by_email. Zero new schema
            # fields needed for cross-project sharing.
            "policies": {
                "consumers": {
                    "principals": ["consumer@other-project.iam.gserviceaccount.com"],
                    "permissions": ["read"],
                }
            },
        },
        "exposes": [
            {
                "exposeId": "events",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {"dataset": "demo_xproj", "table": "events"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    },
}


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize("cloud", sorted(_CROSS_ACCOUNT_CONTRACTS))
def test_cross_account_emit_passes_tofu_validate(cloud, tmp_path):
    """The cross-account/cross-project emit must produce ``.tf.json``
    that real ``tofu`` accepts. Catches provider-schema drift on
    ``aws_s3_bucket_policy`` and ``google_bigquery_dataset_iam_member``
    that the dict-level Stage 1 tests can't surface."""
    plugin = IAC_PLUGINS.get(cloud)
    if plugin is None:
        pytest.skip(f"no IaC plugin registered for {cloud}")

    _assert_tofu_validates(tmp_path, build_module(plugin, _CROSS_ACCOUNT_CONTRACTS[cloud]))


def _assert_tofu_validates(workdir, module: str) -> None:
    """``tofu init`` + ``tofu validate`` one rendered module in ``workdir``."""
    (workdir / "main.tf.json").write_text(module)

    _tofu_init_or_skip(workdir)

    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"],
        cwd=workdir,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout


def _bigquery_nested_contract(*, restricted: bool) -> dict:
    """A 0.7.7 BigQuery table with an array of strings, a struct, an array of structs
    and a map; ``restricted`` adds a policy tag, which makes the schema a raw
    expression."""
    schema = [
        {"name": "id", "type": "string", "required": True},
        {
            "name": "tags",
            "type": "array",
            "required": True,
            "element": {"type": "string", "required": True},
        },
        {
            "name": "address",
            "type": "struct",
            "description": "postal ${address}",
            "fields": [
                {"name": "street", "type": "string", "description": "line %{ one }"},
                {"name": "zip", "type": "string"},
            ],
        },
        {
            "name": "items",
            "type": "array",
            "required": True,
            "element": {
                "type": "struct",
                "required": True,
                "fields": [{"name": "sku", "type": "string"}, {"name": "qty", "type": "integer"}],
            },
        },
        {
            "name": "attrs",
            "type": "map",
            "required": True,
            "key": {"type": "string", "required": True},
            "value": {"type": "string"},
        },
    ]
    exposure = {
        "exposeId": "orders",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "project": "demo-project",
                "dataset": "sales",
                "table": "orders",
                "region": "europe-west1",
            },
            "principals": {
                "group:platform@demo.example": "group:platform@demo.com",
                "group:analysts@demo.example": "group:analysts@demo.com",
            },
        },
        "contract": {"schema": schema},
    }
    contract = {"fluidVersion": "0.7.7", "id": "demo.gcp.nested", "exposes": [exposure]}
    if restricted:
        contract["accessPolicy"] = {
            "grants": [
                {"principal": "group:platform@demo.example", "permissions": ["read"]},
                {"principal": "group:analysts@demo.example", "permissions": ["read"]},
            ]
        }
        exposure["policy"] = {
            "authz": {
                "columnRestrictions": [
                    {
                        "principal": "group:analysts@demo.example",
                        "columns": ["tags"],
                        "access": "deny",
                    }
                ]
            }
        }
    return contract


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize("restricted", [False, True], ids=["plain-schema", "policy-tagged-schema"])
def test_bigquery_nested_columns_pass_tofu_validate(restricted, tmp_path):
    """REPEATED and RECORD fields are accepted by the real provider schema, as a plain
    JSON string and as the raw expression a policy tag needs."""
    module = build_module(IAC_PLUGINS["gcp"], _bigquery_nested_contract(restricted=restricted))
    document = json.loads(module)
    [table] = document["resource"]["google_bigquery_table"].values()
    assert ("google_data_catalog_policy_tag" in document["resource"]) == restricted
    for mode in ('"REPEATED"', '"RECORD"'):
        assert mode in table["schema"]
    _assert_tofu_validates(tmp_path, module)


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_bigquery_partitioning_and_clustering_pass_tofu_validate(tmp_path):
    """``time_partitioning.field`` without an expiry and ``clustering`` are accepted by
    the real provider schema."""
    contract = _bigquery_nested_contract(restricted=False)
    schema = contract["exposes"][0]["contract"]["schema"]
    schema += [
        {"name": "event_date", "type": "date", "required": True},
        {"name": "region", "type": "string"},
        {"name": "customer_id", "type": "bigint"},
    ]
    binding = contract["exposes"][0]["binding"]
    binding["location"]["partitionBy"] = ["event_date"]
    binding["properties"] = {"cluster_by": ["region", "customer_id"]}
    module = build_module(IAC_PLUGINS["gcp"], contract)
    document = json.loads(module)
    [table] = document["resource"]["google_bigquery_table"].values()
    assert table["time_partitioning"] == {"type": "DAY", "field": "event_date"}
    assert table["clustering"] == ["region", "customer_id"]
    assert "terraform_data" in document["resource"]
    _assert_tofu_validates(tmp_path, module)


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_glue_partition_keys_and_projection_pass_tofu_validate(tmp_path):
    """``partition_keys``, the projection parameters, the ``terraform_data`` trigger and
    the ``replace_triggered_by`` of the table and of its Lake Formation grants are
    accepted by the real provider schema."""
    contract = _lf_bucket_policy_contract(None, None)
    exposure = contract["exposes"][0]
    exposure["contract"]["schema"] += [
        {"name": "order_date", "type": "date", "required": True},
        {"name": "region", "type": "enum('eu', 'us')", "required": True},
    ]
    exposure["binding"]["location"]["partitionBy"] = ["order_date", "region"]
    module = build_module(IAC_PLUGINS["aws"], contract)
    document = json.loads(module)
    [table] = document["resource"]["aws_glue_catalog_table"].values()
    assert [key["name"] for key in table["partition_keys"]] == ["order_date", "region"]
    assert table["parameters"]["projection.enabled"] == "true"
    [trigger] = document["resource"]["terraform_data"]
    assert table["lifecycle"]["replace_triggered_by"] == [f"terraform_data.{trigger}"]
    grants = document["resource"]["aws_lakeformation_permissions"].values()
    assert any(
        grant.get("lifecycle", {}).get("replace_triggered_by") == [f"terraform_data.{trigger}"]
        for grant in grants
    )
    _assert_tofu_validates(tmp_path, module)


def _lf_bucket_policy_contract(bucket_policy, packaging):
    """A same-account and a cross-account LF grantee on one bucket."""
    lake_formation = {
        "registerLocation": True,
        "grants": [
            {"principal": "arn:aws:iam::111111111111:role/same", "permissions": ["SELECT"]},
            {"principal": "arn:aws:iam::222222222222:role/other", "permissions": ["SELECT"]},
        ],
    }
    if bucket_policy is not None:
        lake_formation["bucketPolicy"] = bucket_policy
    contract = {
        "id": "demo.aws.lfbp",
        "exposes": [
            {
                "exposeId": "orders",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {
                        "database": "demo",
                        "table": "orders",
                        "bucket": "demo-fluid-lfbp",
                        "path": "orders/",
                    },
                    "governance": {"lakeFormation": lake_formation},
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    }
    if packaging is not None:
        contract["packaging"] = packaging
    return contract


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize(
    "packaging", [None, {"mode": "shared", "pool": "demo-pool"}], ids=["owned", "pool"]
)
@pytest.mark.parametrize(
    "bucket_policy", [None, "none", "all-grantees"], ids=["cross-account", "none", "all"]
)
def test_lakeformation_bucket_policy_modes_pass_tofu_validate(bucket_policy, packaging, tmp_path):
    """Every ``bucketPolicy`` mode renders a module real ``tofu`` accepts —
    in particular the default's ``aws_arn`` / ``aws_iam_policy_document``
    data sources, its ``dynamic "statement"`` blocks and the ``count`` on
    ``aws_s3_bucket_policy``, which the dict-level tests cannot type-check."""
    module = build_module(IAC_PLUGINS["aws"], _lf_bucket_policy_contract(bucket_policy, packaging))
    _assert_tofu_validates(tmp_path, module)


def _retention_kms_contract(kms, bucket_policy):
    """Retention plus encryption at rest, with and without Lake Formation readers."""
    binding = {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "database": "demo",
            "table": "orders",
            "bucket": "demo-fluid-retention",
            "path": "orders/",
        },
        "encryption": {"kms": kms},
    }
    if bucket_policy is not None:
        binding["governance"] = {
            "lakeFormation": {
                "registerLocation": True,
                "bucketPolicy": bucket_policy,
                "grants": [
                    {"principal": "arn:aws:iam::222222222222:role/other", "permissions": ["SELECT"]}
                ],
            }
        }
    return {
        "id": "demo.aws.retention",
        "exposes": [
            {
                "exposeId": "orders",
                "lifecycle": {"retention": "P30D", "expire": True},
                "binding": binding,
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ],
    }


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize(
    "kms, bucket_policy",
    [
        ("product", None),
        ("product", "cross-account"),
        ("product", "all-grantees"),
        ("alias/platform/lake", None),
        ("alias/platform/lake", "cross-account"),
    ],
    ids=[
        "product",
        "product-lf-cross-account",
        "product-lf-all-grantees",
        "existing-key",
        "existing-key-lf",
    ],
)
def test_retention_and_kms_pass_tofu_validate(kms, bucket_policy, tmp_path):
    """The lifecycle configuration, the KMS key + alias, the bucket's default
    SSE-KMS and the key policy's ``aws_iam_policy_document`` (static
    statements beside a ``dynamic`` one) are accepted by real ``tofu``; for an
    existing key, the ``data.aws_kms_key`` lookup and the preconditions on its
    attributes too."""
    module = build_module(IAC_PLUGINS["aws"], _retention_kms_contract(kms, bucket_policy))
    # A module without the resources would validate too, and prove nothing.
    document = json.loads(module)
    resources = document["resource"]
    assert "aws_s3_bucket_lifecycle_configuration" in resources
    assert "aws_s3_bucket_server_side_encryption_configuration" in resources
    assert ("aws_kms_key" in resources) == (kms == "product")
    [sse] = resources["aws_s3_bucket_server_side_encryption_configuration"].values()
    preconditions = (sse.get("lifecycle") or {}).get("precondition") or []
    assert len(preconditions) == (0 if kms == "product" else 3 if bucket_policy else 2)
    assert ("aws_kms_key" in document.get("data", {})) == (kms != "product")
    _assert_tofu_validates(tmp_path, module)


# Snowflake Horizon declarative tag governance was scoped OUT in the
# "minimum schema changes" pass — defining tags / binding masking
# policies to tags requires either new schema surface (which we don't
# want) or out-of-band Snowsight setup (which contracts shouldn't own).
# Catalog-style enrichment (table COMMENT + per-column comments) is
# covered without any schema change at
# ``tests/iac/test_iac_snowflake.py::TestSnowflakeCatalogEnrichment``.


def _confluent_subject_contract(
    contract_id, topic, serialization, columns, *, registry=None, **expose
):
    """A 0.7.7 product whose only expose is a Kafka topic on a Confluent registry.

    No Tableflow and no Cloud ids: the module holds ``confluent_subject_config`` and
    ``confluent_schema`` only, and the provider reads its registry from ``SCHEMA_REGISTRY_*``.
    """
    contract_block = {"schema": columns, **expose.pop("contract", {})}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": contract_id,
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "stream",
                "binding": {
                    "platform": "confluent",
                    "format": "kafka_topic",
                    "location": {"topic": topic},
                    "serialization": {"value": serialization},
                    "properties": {
                        "registry": {
                            "kind": "confluent",
                            "url": "https://schema-registry.example.com",
                            **(registry or {}),
                        }
                    },
                },
                "contract": contract_block,
                **expose,
            }
        ],
    }


_CONFLUENT_SUBJECT_CONTRACTS = {
    # Avro with `rules: true`: each error-severity row check is a CEL domain rule.
    "avro-rules": _confluent_subject_contract(
        "demo.sr.rules",
        "demo.orders",
        "avro",
        [
            {"name": "id", "type": "string", "required": True},
            {"name": "amount", "type": "long"},
            {"name": "status", "type": "string", "required": True},
        ],
        registry={"rules": True},
        contract={
            "invariants": [
                {"id": "amount_positive", "check": "amount > 0"},
                {"id": "paid_has_amount", "when": "status = 'PAID'", "check": "amount IS NOT NULL"},
            ]
        },
    ),
    # Protobuf: a field number per column, and a decimal that imports confluent.type.Decimal.
    "protobuf-decimal": _confluent_subject_contract(
        "demo.sr.proto",
        "demo.orders-proto",
        "protobuf",
        [
            {"name": "order_id", "type": "string", "required": True, "protobuf": {"field": 1}},
            {
                "name": "amount",
                "type": "decimal(18,2)",
                "required": True,
                "protobuf": {"field": 2},
            },
        ],
    ),
    # Avro with a classification and a personal-data column: confluent_schema.metadata.
    "avro-classified": _confluent_subject_contract(
        "demo.sr.class",
        "demo.orders-pii",
        "avro",
        [
            {"name": "id", "type": "string", "required": True},
            {"name": "email", "type": "string", "sensitivity": "pii"},
        ],
        policy={"classification": "Confidential"},
    ),
}


def _confluent_resources(case):
    """The module `fluid generate iac --provider confluent` writes for one sample, parsed."""
    text = build_module(IAC_PLUGINS["confluent"], _CONFLUENT_SUBJECT_CONTRACTS[case])
    resources = json.loads(text)["resource"]
    # Subjects only: no Tableflow, no catalog integration.
    assert sorted(resources) == ["confluent_schema", "confluent_subject_config"]
    (schema,) = resources["confluent_schema"].values()
    return text, schema


def _assert_confluent_case(case, schema):
    if case == "avro-rules":
        rules = schema["ruleset"]["domain_rules"]
        assert [r["name"] for r in rules] == ["amount_positive", "paid_has_amount"]
        assert all(r["type"] == "CEL" and r["on_failure"] == "ERROR" for r in rules)
        assert rules[0]["expr"] == "((type(message.amount) != null_type) && (message.amount > 0))"
        assert 'message.status == "PAID"' in rules[1]["expr"]
    elif case == "protobuf-decimal":
        assert schema["format"] == "PROTOBUF"
        assert 'import "confluent/type/decimal.proto";' in schema["schema"]
        assert ".confluent.type.Decimal amount = 2;" in schema["schema"]
    else:
        assert schema["format"] == "AVRO"
        assert schema["metadata"]["properties"] == {"fluid_classification": "Confidential"}
        assert [(t["key"].rsplit(".", 1)[-1], t["value"]) for t in schema["metadata"]["tags"]] == [
            ("email", ["PII"])
        ]


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
@pytest.mark.parametrize("case", sorted(_CONFLUENT_SUBJECT_CONTRACTS))
def test_a_confluent_schema_registry_subject_passes_tofu_validate(case, tmp_path):
    """The Confluent subject modules are accepted by the provider's own schema.

    The module requires ``~> 2.0`` and writes no lock for confluent, so this is the newest
    2.x release, as for a user running ``fluid generate iac``.

    Rules and tags only reach a registry that runs the data-contract rule executor
    (Confluent Cloud, Confluent Platform Enterprise), so the live job registers the
    rule-free subjects and this proves the rest against the provider's attributes.
    """
    plugin = IAC_PLUGINS["confluent"]
    text, schema = _confluent_resources(case)
    _assert_confluent_case(case, schema)
    (tmp_path / "main.tf.json").write_text(text)
    write_dependency_lock(plugin, tmp_path)
    _tofu_init_or_skip(tmp_path)
    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout


@pytest.mark.skipif(_TOFU is None, reason="tofu binary not installed")
def test_a_kafka_topic_module_passes_tofu_validate(tmp_path, monkeypatch):
    """A topic, its settings and its Avro subject are accepted by the Mongey/kafka and confluent
    providers' own schemas, with the operator's brokers in the provider block."""
    monkeypatch.setenv(
        "KAFKA_BOOTSTRAP_SERVERS", "kafka-1.example.net:9093,kafka-2.example.net:9093"
    )
    contract = _confluent_subject_contract(
        "demo.alarms",
        "demo.alarms.v1",
        "avro",
        [
            {"name": "alarm_id", "type": "string", "required": True},
            {"name": "raised_at", "type": "long"},
        ],
    )
    expose = contract["exposes"][0]
    expose["kind"] = "topic"
    expose["binding"]["platform"] = "kafka"
    expose["binding"]["properties"]["topic"] = {
        "partitions": 3,
        "replicationFactor": 3,
        "cleanupPolicy": "compact,delete",
        "config": {"min.insync.replicas": "2"},
    }
    expose["lifecycle"] = {"retention": "P7D", "expire": True}
    plugin = IAC_PLUGINS["kafka"]
    text = build_module(plugin, contract)
    document = json.loads(text)
    assert sorted(document["resource"]) == [
        "confluent_schema",
        "confluent_subject_config",
        "kafka_topic",
    ]
    assert document["provider"]["kafka"]["bootstrap_servers"] == [
        "kafka-1.example.net:9093",
        "kafka-2.example.net:9093",
    ]
    (tmp_path / "main.tf.json").write_text(text)
    write_dependency_lock(plugin, tmp_path)
    _tofu_init_or_skip(tmp_path)
    validate = subprocess.run(
        [_TOFU, "validate", "-no-color"], cwd=tmp_path, capture_output=True, text=True
    )
    assert validate.returncode == 0, validate.stderr or validate.stdout
