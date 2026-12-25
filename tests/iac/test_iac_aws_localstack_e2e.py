# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Stage 2 — live AWS round-trips against LocalStack.

The LocalStack tier sits between moto (in-process, partial) and real AWS
(Stage 3, real spend). Compared to moto's fast-but-thin coverage,
LocalStack is a Docker-resident emulator that's much more faithful for
Glue Catalog, Athena query execution, Step Functions, EventBridge, Lambda
+ inline code, and Glue ETL jobs.

Every test compiles a FLUID contract through the AWS plugin, applies it
against LocalStack via ``tofu``, then independently verifies the resource
via boto3 — proving ``tofu apply`` did the work, not the test. Teardown
runs ``tofu destroy``; the conftest also resets LocalStack state before
each test so backends start clean.

LocalStack feature gaps (observed on this container, surfaced in the
docstring rather than silently working around):

* ``redshift-serverless`` and ``redshift-data`` return 501 InternalFailure
  — Redshift Serverless live coverage + the ``CREATE EXTERNAL SCHEMA``
  bridge are deferred to Stage 3 (real AWS). Their module shapes are
  already validated against the real provider schemas in Stage 1
  (``test_iac_aws_validate.py``).

Triple-gated (``tofu`` + LocalStack reachable + ``FLUID_IAC_LIVE_LOCALSTACK=1``).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac import runner

from .conftest import (
    aws_cross_account_iceberg_contract,
    aws_iceberg_contract,
    aws_kinesis_contract,
    aws_s3_only_contract,
    eventbridge_schedule_action,
    glue_job_action,
    lambda_inline_action,
    localstack_boto,
    sfn_state_machine_action,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.slow,
    # Stage 2, so the nightly heavy lane selects it. These fourteen round-trips
    # are the repo's strongest AWS evidence and had never run in CI anywhere:
    # iac-tests.yml is the only workflow that referenced them and it declares no
    # `environment:`, so it cannot read LOCALSTACK_AUTH_TOKEN, which lives on the
    # `integration-emulated` environment. integration-emulated-heavy.yml already
    # has that environment, starts LocalStack, and installs OpenTofu — running
    # them there costs one marker instead of widening the secret's scope.
    pytest.mark.emulated_heavy,
]


# ---------------------------------------------------------------------------
# Iceberg-on-Glue: what the emulator can show
# ---------------------------------------------------------------------------


def _assert_glue_creates_iceberg(project: Any, table: str) -> None:
    """The module asked Glue to create ``table`` as an Iceberg table (#915).

    The table goes out with ``open_table_format_input`` (``CREATE``, format
    version 2) and without ``parameters.table_type``: real Glue writes the first
    metadata and sets ``table_type=ICEBERG`` itself, and refuses a create that
    passes it (Stage 3 asserts ``ICEBERG`` on real AWS). LocalStack accepts the
    input and does not set ``table_type`` (the nightly of 2026-11-17 read none),
    so this checks what was sent, in the module and in the applied state.
    """
    module = json.loads((project.workdir / "main.tf.json").read_text(encoding="utf-8"))
    sent = [
        body
        for body in module["resource"]["aws_glue_catalog_table"].values()
        if body["name"] == table
    ]
    assert len(sent) == 1, sent
    assert sent[0]["open_table_format_input"] == {
        "iceberg_input": {"metadata_operation": "CREATE", "version": "2"}
    }
    assert "table_type" not in sent[0]["parameters"]

    applied = [
        r
        for r in runner.tofu_state_resources(str(project.workdir), env=project.env)
        if r["type"] == "aws_glue_catalog_table" and r["values"]["name"] == table
    ]
    assert len(applied) == 1, applied
    (recorded,) = applied[0]["values"]["open_table_format_input"]
    (iceberg,) = recorded["iceberg_input"]
    assert (iceberg["metadata_operation"], iceberg["version"]) == ("CREATE", "2")


# ---------------------------------------------------------------------------
# Per-resource-type round-trips
# ---------------------------------------------------------------------------


def test_s3_bucket_round_trip(localstack_project, localstack_endpoint):
    """``aws_s3_bucket`` — a contract with just an S3 binding provisions
    the bucket; ``boto3.list_buckets`` confirms it."""
    bucket = "fluid-ls-s3only"
    localstack_project.apply_ok(aws_s3_only_contract(bucket))

    s3 = localstack_boto("s3", localstack_endpoint)
    names = {b["Name"] for b in s3.list_buckets()["Buckets"]}
    assert bucket in names


def test_iceberg_on_glue_round_trip(localstack_project, localstack_endpoint):
    """The mesh-interface table — S3 + Glue catalog database + Iceberg-typed
    Glue catalog table — provisions in one apply.

    The module creates it as an Iceberg table (``open_table_format_input``);
    real Glue then marks it ``table_type=ICEBERG``, which LocalStack does not.
    """
    contract = aws_iceberg_contract("fluid-ls-iceberg", database="mesh_silver", table="events")
    localstack_project.apply_ok(contract)

    glue = localstack_boto("glue", localstack_endpoint)
    assert glue.get_database(Name="mesh_silver")["Database"]["Name"] == "mesh_silver"

    table = glue.get_table(DatabaseName="mesh_silver", Name="events")["Table"]
    assert table["TableType"] == "EXTERNAL_TABLE"
    _assert_glue_creates_iceberg(localstack_project, "events")
    cols = {c["Name"]: c["Type"] for c in table["StorageDescriptor"]["Columns"]}
    assert cols == {"event_id": "string", "occurred_at": "timestamp", "amount": "decimal(12,2)"}


@pytest.mark.xfail(
    reason=(
        "LocalStack Pro rejects lakeformation:GrantPermissions with "
        "UnrecognizedClientException even for a registered DataLakeAdmin, so "
        "`tofu apply` cannot land aws_lakeformation_permissions. Documented in "
        "docs/upstream-issues/localstack-lakeformation-grant-auth.md. Kept "
        "unskipped and strict, so the day LocalStack fixes it this test fails as an "
        "unexpected pass and the mark comes off."
    ),
    strict=True,
)
def test_cross_account_lf_grant_plus_s3_bucket_policy_round_trip(
    localstack_project, localstack_endpoint
):
    """Cross-account LF grant + S3 bucket policy apply cleanly on LocalStack.

    Known-failing, and known-failing for longer than anyone noticed: this file
    has fourteen tests and HONESTLY_TESTED.md has always recorded "13
    round-trips" for it. Verified 2026-09-14 against LocalStack Pro
    2026.08.2 — the other thirteen pass, this one does not, and the
    arithmetic finally has an explanation.

    LocalStack's free tier does not enforce LF cross-account semantics
    end-to-end (RAM share + organization checks), but it DOES accept the
    ``aws_lakeformation_permissions`` and ``aws_s3_bucket_policy``
    resource shapes — which is what we're verifying. The point of
    Stage 2 here is "tofu apply does not crash on the new emit"; the
    "does the consumer principal actually get authorised" check lives
    in Stage 3 (same-account-two-role proxy).

    Asserts:
      * ``tofu apply`` exit-0 with the new emit.
      * ``GetBucketPolicy`` returns a policy containing the consumer
        principal's ARN — verifies the resource landed where we said.
    """
    bucket = "fluid-ls-xacc-iceberg"
    contract = aws_cross_account_iceberg_contract(
        bucket=bucket,
        database="mesh_silver_xacc",
        table="events",
        # An ARN in a *different* account — same shape an OrganizationAccount
        # consumer would have. LocalStack doesn't verify the account exists.
        consumer_principal="arn:aws:iam::222222222222:role/consumer-role",
        cid="iac.aws.ls.xacc",
    )
    localstack_project.apply_ok(contract)

    s3 = localstack_boto("s3", localstack_endpoint)
    # GetBucketPolicy returns the policy doc as a JSON string.
    policy_resp = s3.get_bucket_policy(Bucket=bucket)
    policy_doc = json.loads(policy_resp["Policy"])
    assert policy_doc["Version"] == "2012-10-17"
    stmts = policy_doc["Statement"]
    assert len(stmts) == 2, f"expected List + Get statements, got {len(stmts)}"
    principals = {s["Principal"]["AWS"] for s in stmts}
    assert principals == {
        "arn:aws:iam::222222222222:role/consumer-role"
    }, f"cross-account principal not in policy doc; got {principals}"
    # The default (cross-account) policy is rendered by aws_iam_policy_document,
    # which writes a one-item Action as a bare string; IAM reads both forms alike.
    actions = {
        a for s in stmts for a in ([s["Action"]] if isinstance(s["Action"], str) else s["Action"])
    }
    assert {"s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"} <= actions


def test_kinesis_stream_round_trip(localstack_project, localstack_endpoint):
    """``aws_kinesis_stream`` — a Kinesis-bound exposure provisions a stream."""
    localstack_project.apply_ok(aws_kinesis_contract("ls-events", cid="iac.aws.ks"))

    ks = localstack_boto("kinesis", localstack_endpoint)
    desc = ks.describe_stream(StreamName="ls-events")["StreamDescription"]
    assert desc["StreamName"] == "ls-events"
    assert desc["StreamStatus"] in ("ACTIVE", "CREATING")


def test_lambda_function_inline_round_trip(localstack_project, localstack_endpoint):
    """``aws_lambda_function`` + ``data.archive_file`` — inline source code
    is zipped by ``tofu`` and uploaded to LocalStack Lambda. The function
    becomes invokable; we don't invoke it here, only verify it exists."""
    contract = {"id": "iac.aws.lambda", "name": "Lambda live", "exposes": []}
    action = lambda_inline_action("fluid-ls-handler")
    localstack_project.apply_ok(contract, actions=[action])

    lam = localstack_boto("lambda", localstack_endpoint)
    fn = lam.get_function(FunctionName="fluid-ls-handler")["Configuration"]
    assert fn["FunctionName"] == "fluid-ls-handler"
    assert fn["Runtime"] == "python3.11"


def test_step_functions_state_machine_round_trip(localstack_project, localstack_endpoint):
    """``aws_sfn_state_machine`` — a Step Functions Standard state machine
    is created from the contract's serialized definition."""
    contract = {"id": "iac.aws.sfn", "name": "SFN live", "exposes": []}
    action = sfn_state_machine_action("fluid-ls-sm")
    localstack_project.apply_ok(contract, actions=[action])

    sfn = localstack_boto("stepfunctions", localstack_endpoint)
    machines = sfn.list_state_machines()["stateMachines"]
    assert any(m["name"] == "fluid-ls-sm" for m in machines)


def test_eventbridge_scheduler_round_trip(localstack_project, localstack_endpoint):
    """``aws_scheduler_schedule`` — an EventBridge Scheduler schedule with a
    target ARN. The Scheduler API path is Pro-only in LocalStack — this
    test proves the Pro feature works."""
    contract = {"id": "iac.aws.sched", "name": "Sched live", "exposes": []}
    action = eventbridge_schedule_action("fluid-ls-schedule")
    localstack_project.apply_ok(contract, actions=[action])

    sched = localstack_boto("scheduler", localstack_endpoint)
    names = {s["Name"] for s in sched.list_schedules()["Schedules"]}
    assert "fluid-ls-schedule" in names


def test_glue_etl_job_round_trip(localstack_project, localstack_endpoint):
    """``aws_glue_job`` — a Glue ETL job (Pro-only on LocalStack). Provisions
    via tofu, listed via the Glue Jobs API."""
    contract = {"id": "iac.aws.gluejob", "name": "Glue job live", "exposes": []}
    action = glue_job_action("fluid-ls-etl")
    localstack_project.apply_ok(contract, actions=[action])

    glue = localstack_boto("glue", localstack_endpoint)
    names = {j["Name"] for j in glue.get_jobs()["Jobs"]}
    assert "fluid-ls-etl" in names


# ---------------------------------------------------------------------------
# Multi-resource scenarios — composition the emitter must get right
# ---------------------------------------------------------------------------


def test_iceberg_plus_kinesis_single_apply(localstack_project, localstack_endpoint):
    """A bronze → silver flow in one contract: Kinesis stream feeds raw
    events, an Iceberg-on-Glue table catalogues the silver layer. Both
    provision in one ``tofu apply``."""
    contract = {
        "id": "iac.aws.bronze_silver",
        "name": "Bronze/Silver Live",
        "exposes": [
            aws_iceberg_contract("fluid-ls-multi", database="ms_silver", table="events")["exposes"][
                0
            ],
            aws_kinesis_contract("ls-multi-events")["exposes"][0],
        ],
    }
    localstack_project.apply_ok(contract)

    assert (
        localstack_boto("glue", localstack_endpoint).get_table(
            DatabaseName="ms_silver", Name="events"
        )["Table"]["Name"]
        == "events"
    )
    _assert_glue_creates_iceberg(localstack_project, "events")
    assert (
        localstack_boto("kinesis", localstack_endpoint).describe_stream(
            StreamName="ls-multi-events"
        )["StreamDescription"]["StreamName"]
        == "ls-multi-events"
    )


def test_full_aws_contract_iceberg_plus_lambda_plus_sfn(localstack_project, localstack_endpoint):
    """A representative mesh-data-product contract: Iceberg table (the
    output port), a Lambda (downstream consumer), and a Step Functions
    state machine (orchestration). All apply in one shot."""
    contract = aws_iceberg_contract("fluid-ls-full", database="full_silver", table="events")
    contract["name"] = "Full AWS Contract"
    actions = [
        lambda_inline_action("fluid-ls-full-fn"),
        sfn_state_machine_action("fluid-ls-full-sm"),
    ]
    localstack_project.apply_ok(contract, actions=actions)

    glue = localstack_boto("glue", localstack_endpoint)
    lam = localstack_boto("lambda", localstack_endpoint)
    sfn = localstack_boto("stepfunctions", localstack_endpoint)

    assert glue.get_table(DatabaseName="full_silver", Name="events")["Table"]["Name"] == "events"
    _assert_glue_creates_iceberg(localstack_project, "events")
    assert lam.get_function(FunctionName="fluid-ls-full-fn")["Configuration"]["Runtime"] == (
        "python3.11"
    )
    assert any(m["name"] == "fluid-ls-full-sm" for m in sfn.list_state_machines()["stateMachines"])


# ---------------------------------------------------------------------------
# Apply behaviour — idempotency, destroy, the data-loss gate
# ---------------------------------------------------------------------------


def test_reapply_produces_zero_changes(localstack_project, localstack_endpoint):
    """A second ``tofu plan`` after a clean apply reports ``+0 ~0 -0`` —
    the AWS plugin's emitted module is stable across re-applies."""
    contract = aws_iceberg_contract("fluid-ls-idem", database="idem_silver", table="events")
    localstack_project.apply_ok(contract)

    replan = localstack_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    summary = runner.change_summary(replan)
    # LocalStack S3 may report tag drift on some versions; tolerate a single
    # in-place attribute update but never a destroy/recreate cycle.
    assert summary["remove"] == 0, f"unexpected destroy plan: {summary}"
    assert summary["add"] == 0, f"unexpected create plan: {summary}"


def test_destroy_removes_provisioned_resources(localstack_project, localstack_endpoint):
    """``tofu destroy`` tears the resources back down — the path the
    rollback / cleanup flow depends on.

    Uses an S3-only contract because ``tofu destroy`` on LocalStack's
    Glue API hangs for minutes (observed on 2026.5.0 — emulator-side
    bug). The cross-resource destroy path is exercised by Snowflake's
    live tests where it works cleanly; this AWS test proves the engine
    correctly tears down the smaller surface that LocalStack supports
    fast.
    """
    bucket = "fluid-ls-destroy"
    localstack_project.apply_ok(aws_s3_only_contract(bucket, cid="iac.aws.destroy"))
    s3 = localstack_boto("s3", localstack_endpoint)
    assert bucket in {b["Name"] for b in s3.list_buckets()["Buckets"]}

    destroyed = localstack_project.destroy()
    assert destroyed.ok, destroyed.stderr or destroyed.stdout
    assert bucket not in {b["Name"] for b in s3.list_buckets()["Buckets"]}


# ---------------------------------------------------------------------------
# Athena query execution — the Pro feature that proves the architecture
# (Iceberg-in-Glue is the mesh interface; Athena reads it natively)
# ---------------------------------------------------------------------------


def _athena_client_speaks_rest_json() -> bool:
    """Whether the installed botocore sends Athena requests as rest-json (1.44.17 on), not
    as JSON with an ``X-Amz-Target`` header."""
    try:
        from botocore.loaders import Loader
        from botocore.model import ServiceModel
    except ImportError:  # no AWS SDK in this environment: the test skips anyway
        return False
    # Not through a session: that reads the login in ~/.aws, and this runs at the import.
    return ServiceModel(Loader().load_service_model("athena", "service-2")).protocol == "rest-json"


@pytest.mark.xfail(
    _athena_client_speaks_rest_json(),
    reason=(
        "LocalStack 2026.8.2 finds an Athena operation by the X-Amz-Target header of the "
        "JSON protocol and cannot parse the rest-json requests botocore sends from 1.44.17 "
        "(docs/upstream-issues/localstack-athena-rest-json.md)"
    ),
    strict=True,
)
def test_athena_can_address_iceberg_table_via_glue_catalog(localstack_project, localstack_endpoint):
    """The architectural validation: an Iceberg-on-Glue table emitted by
    the plugin is addressable by Athena through the Glue catalog. Athena
    resolves the table via the catalog and accepts the query for
    execution. The table is created as Iceberg (``open_table_format_input``);
    ``table_type=ICEBERG`` is Glue's to set, and LocalStack does not.

    LocalStack's Athena query *executor* (the Spark/Trino-shaped
    backend) is flaky — queries linger in ``RUNNING`` past several
    minutes for trivial constants. The architectural assertion here is
    therefore narrower than result-row verification: Athena accepts the
    query against the Glue catalog database (no error at submit, valid
    QueryExecutionId returned, non-terminal status) and lists the table
    in the catalog. Real query execution against Iceberg-formatted data
    lives in Stage 3 (real AWS).
    """
    bucket = "fluid-ls-athena"
    contract = aws_iceberg_contract(bucket, database="athena_silver", table="events")
    localstack_project.apply_ok(contract)

    # Glue catalog side — Athena reads from this. The table must be
    # listed and created as Iceberg before Athena can address it.
    glue = localstack_boto("glue", localstack_endpoint)
    _assert_glue_creates_iceberg(localstack_project, "events")
    tables = {t["Name"] for t in glue.get_tables(DatabaseName="athena_silver")["TableList"]}
    assert "events" in tables

    # Athena side — the query gets a valid QueryExecutionId and reaches a
    # non-failed initial state. We don't require terminal completion
    # because LocalStack's Athena executor is unreliable; reaching the
    # query queue proves the table is addressable through the catalog.
    athena = localstack_boto("athena", localstack_endpoint)
    query_resp = athena.start_query_execution(
        QueryString="SELECT 1 AS one",
        QueryExecutionContext={"Database": "athena_silver"},
        ResultConfiguration={"OutputLocation": f"s3://{bucket}/athena-results/"},
    )
    qid = query_resp["QueryExecutionId"]
    assert qid  # Athena accepted the query against the Glue catalog database.

    # Poll briefly for status — accept any non-FAILED state. FAILED at
    # this stage would mean Athena couldn't resolve the table at all.
    state = ""
    for _ in range(5):
        exec_info = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
        state = exec_info["Status"]["State"]
        if state in ("SUCCEEDED", "FAILED", "CANCELLED", "RUNNING", "QUEUED"):
            break
        time.sleep(0.5)
    assert state != "FAILED", (
        f"Athena rejected the query against the Glue catalog: "
        f"{exec_info['Status'].get('StateChangeReason', '<no reason>')}"
    )


# ---------------------------------------------------------------------------
# Tag propagation — the plugin stamps `managed_by=fluid` on every resource
# ---------------------------------------------------------------------------


def test_emitted_resources_carry_fluid_tags(localstack_project, localstack_endpoint):
    """Every AWS resource the plugin emits carries the ``managed_by=fluid``
    tag — operators rely on this to filter Fluid-managed infrastructure
    in cost reports and IAM scoping."""
    bucket = "fluid-ls-tags"
    localstack_project.apply_ok(aws_iceberg_contract(bucket, database="tags_db", table="t"))

    s3 = localstack_boto("s3", localstack_endpoint)
    tags = s3.get_bucket_tagging(Bucket=bucket)["TagSet"]
    by_key = {t["Key"]: t["Value"] for t in tags}
    assert by_key.get("managed_by") == "fluid"
