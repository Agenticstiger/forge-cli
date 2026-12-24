# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Each operation in ``DAGSTER_OPERATIONS`` makes its call, and a failure fails the op.

``fluid generate schedule`` and ``fluid export`` render an operation only when it is in that table,
and it is there only when its result is checked. ``CASES`` holds, per row, the call the op has to
make on a stand-in client and the failures it must not swallow. The generated file runs on a
stand-in ``dagster`` here, so this needs no Dagster and no cloud. The last test loads the same files
with the real Dagster, where ``FLUID_DAGSTER_PYTHON`` names one (``.github/workflows/dagster-job-load.yml``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import pytest

from fluid_build.providers.common.schedule_operations import DAGSTER_OPERATIONS
from fluid_build.schedulers.dagster import render_job

pytestmark = pytest.mark.unit

CONFIG = {
    "aws": {"account_id": "123456789012", "region": "eu-central-1"},
    "gcp": {"project": "garden-dev", "region": "europe-west1"},
    "snowflake": {"account": "acct", "database": "GARDEN", "warehouse": "WH"},
}


class ServiceError(Exception):
    """What a stand-in client raises when the service refuses the call."""


class Client:
    """Records each call; ``answers`` maps a method to a value, a list of values or an error."""

    def __init__(self, region: str = "eu-central-1", **answers: Any) -> None:
        self.calls: List[Tuple[str, Tuple[Any, ...], Dict[str, Any]]] = []
        self.answers = answers
        self.meta = types.SimpleNamespace(region_name=region)
        self.exceptions = types.SimpleNamespace(
            BucketAlreadyOwnedByYou=type("BucketAlreadyOwnedByYou", (Exception,), {}),
            AlreadyExistsException=type("AlreadyExistsException", (Exception,), {}),
        )

    def __getattr__(self, method: str) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((method, args, kwargs))
            answer = self.answers.get(method)
            if isinstance(answer, list):
                answer = answer.pop(0) if len(answer) > 1 else answer[0]
            if isinstance(answer, str) and hasattr(self.exceptions, answer):
                raise getattr(self.exceptions, answer)()
            if isinstance(answer, Exception):
                raise answer
            return answer if answer is not None else Client()

        return call

    def made(self, method: str) -> List[Dict[str, Any]]:
        return [kwargs or {"args": args} for name, args, kwargs in self.calls if name == method]


def contract(cloud: str, tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
    section = {"schedule": "0 5 * * 1", "timezone": "Europe/Berlin", "tasks": tasks}
    return {"id": f"gold.garden-{cloud}", "name": "Garden", "orchestration": section}


def task(row: Tuple[str, str, str], params: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    action = ".".join(row)
    return {"taskId": action, "type": "provider_action", "action": action, "params": params} | extra


def _stand_in_modules() -> Dict[str, types.ModuleType]:
    def bare(*args: Any, **kwargs: Any) -> Any:
        """``@op`` and ``@op(...)`` alike: the function as it was written."""
        return args[0] if args and callable(args[0]) else (lambda fn: fn)

    names = ["dagster", "boto3", "google", "google.cloud", "google.api_core"]
    names += ["google.cloud.bigquery", "google.cloud.storage", "google.cloud.pubsub_v1"]
    names += ["google.api_core.exceptions", "botocore", "botocore.config"]
    modules = {name: types.ModuleType(name) for name in names}
    modules["botocore.config"].Config = lambda **k: k  # type: ignore[attr-defined]
    dagster = modules["dagster"]
    dagster.op = dagster.resource = bare  # type: ignore[attr-defined]
    # Neither the graph nor the schedule is built here: the real Dagster does that below.
    dagster.job = dagster.repository = lambda *a, **k: (lambda fn: fn)  # type: ignore[attr-defined]
    dagster.__getattr__ = lambda name: lambda *a, **k: None  # type: ignore[attr-defined]
    for name in ("bigquery", "storage", "pubsub_v1"):
        setattr(modules["google.cloud"], name, modules[f"google.cloud.{name}"])
    modules["google.cloud.bigquery"].Dataset = types.SimpleNamespace  # type: ignore[attr-defined]
    modules["google.api_core"].exceptions = modules["google.api_core.exceptions"]  # type: ignore[attr-defined]
    modules["google.api_core.exceptions"].AlreadyExists = type("AlreadyExists", (Exception,), {})  # type: ignore[attr-defined]
    return modules


def run(monkeypatch: pytest.MonkeyPatch, row: Any, params: Dict[str, Any], client: Client) -> Any:
    """Run the one op of the file generated for ``row`` with ``client`` as every resource."""
    code = render_job(
        contract(row[0], [task(row, params)]), provider=row[0], provider_config=CONFIG[row[0]]
    )
    for name, module in _stand_in_modules().items():
        monkeypatch.setitem(sys.modules, name, module)
    # Dataset(...) takes one positional text; a namespace does not.
    sys.modules["google.cloud.bigquery"].Dataset = lambda ref: types.SimpleNamespace(ref=ref)  # type: ignore[attr-defined]
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    scope: Dict[str, Any] = {"__name__": "generated"}
    exec(compile(code, "generated.py", "exec"), scope)

    class Resources:
        gcp_project = "garden-dev"
        gcp_region = "europe-west1"

        def __getattr__(self, name: str) -> Client:
            return client

    log = types.SimpleNamespace(
        info=lambda *a: None, exception=lambda *a: None, error=lambda *a: None
    )
    return scope["_".join(row).replace(".", "_")](
        types.SimpleNamespace(resources=Resources(), log=log)
    )


# ── Every row: the call it makes, the failures it must not swallow ──────


def _athena(state: str) -> Dict[str, Any]:
    return {"QueryExecution": {"Status": {"State": state, "StateChangeReason": "no such table"}}}


STARTED = {"QueryExecutionId": "q-1"}
BUCKET = (
    {"bucket": "garden"},
    {},
    ("create_bucket", {"Bucket": "garden"}),
    [{"create_bucket": ServiceError()}, {"head_bucket": ServiceError()}],
)
ATHENA = (
    {"query": "SELECT 1 FROM beds", "output_location": "s3://garden/results/"},
    {
        "start_query_execution": STARTED,
        "get_query_execution": [_athena("RUNNING"), _athena("SUCCEEDED")],
    },
    ("start_query_execution", {"QueryString": "SELECT 1 FROM beds"}),
    [
        {"start_query_execution": ServiceError()},
        {"start_query_execution": STARTED, "get_query_execution": _athena("FAILED")},
        {"start_query_execution": STARTED, "get_query_execution": _athena("CANCELLED")},
    ],
)
GLUE = (
    {"database": "garden"},
    {},
    ("create_database", {"DatabaseInput": {"Name": "garden"}}),
    [{"create_database": ServiceError()}, {"get_database": ServiceError()}],
)
GCS = (
    {"bucket": "garden"},
    {"bucket": Client(exists=False)},
    ("bucket", {"args": ("garden",)}),
    [{"bucket": Client(exists=False, create=ServiceError())}],
)
BIGQUERY = (
    {"query": "SELECT 1 FROM beds"},
    {},
    ("query", {"args": ("SELECT 1 FROM beds",)}),
    [{"query": ServiceError()}, {"query": Client(result=ServiceError())}],
)
SNOWFLAKE = (
    {"sql": "SELECT 1 FROM beds"},
    {"cursor": Client(fetchall=[[(1,)]])},
    ("cursor", {"args": ()}),
    [
        {"cursor": Client(execute=ServiceError())},
        {"cursor": Client(fetchall=ServiceError())},
    ],
)

#: row -> (params, the client's answers, the call to see, the answers that must fail the op)
CASES: Dict[Tuple[str, str, str], Any] = {
    ("aws", "s3", "create_bucket"): BUCKET,
    ("aws", "s3", "ensure_bucket"): BUCKET,
    ("aws", "glue", "create_database"): GLUE,
    ("aws", "glue", "ensure_database"): GLUE,
    ("aws", "athena", "query"): ATHENA,
    ("aws", "athena", "run_query"): ATHENA,
    ("aws", "athena", "execute_query"): ATHENA,
    ("aws", "lambda", "invoke"): (
        {"function": "water", "payload": {"bed": 1}},
        {"invoke": {"StatusCode": 200}},
        ("invoke", {"FunctionName": "water", "Payload": b'{"bed": 1}'}),
        [{"invoke": ServiceError()}, {"invoke": {"StatusCode": 200, "FunctionError": "Unhandled"}}],
    ),
    ("gcp", "bigquery", "create_dataset"): (
        {"dataset_id": "garden"},
        {},
        ("create_dataset", {"exists_ok": True}),
        [{"create_dataset": ServiceError()}],
    ),
    ("gcp", "bigquery", "query"): BIGQUERY,
    ("gcp", "bigquery", "run_query"): BIGQUERY,
    ("gcp", "gcs", "create_bucket"): GCS,
    ("gcp", "gcs", "ensure_bucket"): GCS,
    ("gcp", "storage", "create_bucket"): GCS,
    ("gcp", "storage", "ensure_bucket"): GCS,
    ("gcp", "pubsub", "create_topic"): (
        {"topic": "watering"},
        {"topic_path": "projects/garden-dev/topics/watering"},
        ("create_topic", {"request": {"name": "projects/garden-dev/topics/watering"}}),
        [{"create_topic": ServiceError()}],
    ),
    **{row: SNOWFLAKE for row in DAGSTER_OPERATIONS if row[0] == "snowflake"},
}
ROWS = pytest.mark.parametrize("row", list(DAGSTER_OPERATIONS), ids=".".join)


def test_every_row_of_the_table_has_a_case() -> None:
    assert set(CASES) == set(DAGSTER_OPERATIONS)
    assert all(failures for _params, _answers, _call, failures in CASES.values())


@ROWS
def test_the_op_makes_its_call(monkeypatch: pytest.MonkeyPatch, row: Any) -> None:
    params, answers, (method, expected), _failures = CASES[row]
    client = Client(**answers)

    run(monkeypatch, row, params, client)

    (made,) = client.made(method)
    assert {key: made.get(key) for key in expected} == expected


@ROWS
def test_a_failure_fails_the_op(monkeypatch: pytest.MonkeyPatch, row: Any) -> None:
    params, _answers, _call, failures = CASES[row]
    for answers in failures:
        with pytest.raises((ServiceError, RuntimeError)):
            run(monkeypatch, row, params, Client(**answers))


@ROWS
def test_an_operation_without_what_it_needs_is_refused(row: Any) -> None:
    for left_out in range(len(DAGSTER_OPERATIONS[row])):
        params = {names[0]: "x" for i, names in enumerate(DAGSTER_OPERATIONS[row]) if i != left_out}
        with pytest.raises(ValueError, match="cannot run"):
            render_job(
                contract(row[0], [task(row, params)]),
                provider=row[0],
                provider_config=CONFIG[row[0]],
            )


def test_a_bucket_and_a_database_that_exist_are_no_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    bucket = Client(create_bucket="BucketAlreadyOwnedByYou")
    run(monkeypatch, ("aws", "s3", "ensure_bucket"), {"bucket": "garden"}, bucket)
    assert bucket.made("head_bucket") == [{"Bucket": "garden"}]

    database = Client(create_database="AlreadyExistsException")
    run(monkeypatch, ("aws", "glue", "ensure_database"), {"database": "garden"}, database)
    assert database.made("get_database") == [{"Name": "garden"}]


@pytest.mark.parametrize("region, constrained", [("us-east-1", False), ("eu-central-1", True)])
def test_a_bucket_is_made_in_the_region_of_the_client(
    monkeypatch: pytest.MonkeyPatch, region: str, constrained: bool
) -> None:
    client = Client(region=region)

    run(monkeypatch, ("aws", "s3", "create_bucket"), {"bucket": "garden"}, client)

    (made,) = client.made("create_bucket")
    assert ("CreateBucketConfiguration" in made) is constrained


@pytest.mark.parametrize(
    "action", ["aws.glue.run_job", "aws.glue.ensure_table", "aws.s3.delete_bucket", "aws.x.y"]
)
def test_an_operation_is_not_taken_for_another_one_of_its_service(action: str) -> None:
    """Every ``aws.glue`` action created a database, and every ``aws.s3`` one a bucket."""
    params = {"database": "garden", "bucket": "garden", "job_name": "sort"}
    tasks = [task(tuple(action.split(".")), params)]  # type: ignore[arg-type]

    with pytest.raises(ValueError, match=action):
        render_job(contract("aws", tasks), provider="aws", provider_config=CONFIG["aws"])


@pytest.mark.parametrize(
    "cloud, key", [("gcp", "project"), ("aws", "region"), ("snowflake", "warehouse")]
)
def test_a_setting_nobody_gave_is_asked_for_and_never_made_up(cloud: str, key: str) -> None:
    row = next(r for r in DAGSTER_OPERATIONS if r[0] == cloud)
    config = {k: v for k, v in CONFIG[cloud].items() if k != key}

    with pytest.raises(ValueError, match=f"needs the {key}"):
        render_job(
            contract(cloud, [task(row, CASES[row][0])]), provider=cloud, provider_config=config
        )


def test_a_dataset_and_a_bucket_are_made_in_the_region_of_the_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Client()
    run(monkeypatch, ("gcp", "bigquery", "create_dataset"), {"dataset_id": "garden"}, client)
    ((dataset,),) = [args for name, args, _ in client.calls if name == "create_dataset"]
    assert dataset.location == "europe-west1"

    bucket = Client(exists=False)
    run(monkeypatch, ("gcp", "gcs", "ensure_bucket"), {"bucket": "garden"}, Client(bucket=bucket))
    assert bucket.location == "europe-west1"
    named = {"bucket": "garden", "location": "EU"}
    run(monkeypatch, ("gcp", "gcs", "ensure_bucket"), named, Client(bucket=bucket))
    assert bucket.location == "EU"


@pytest.mark.parametrize("payload", [{}, [], 0, False, {"bed": 1}])
def test_the_payload_is_sent_as_it_is_written(
    monkeypatch: pytest.MonkeyPatch, payload: Any
) -> None:
    client = Client(invoke={"StatusCode": 200})

    row = ("aws", "lambda", "invoke")
    run(monkeypatch, row, {"function": "water", "payload": payload}, client)

    (made,) = client.made("invoke")
    assert json.loads(made["Payload"]) == payload


def test_a_long_function_is_waited_for_and_never_called_twice() -> None:
    """A client's own defaults stop waiting after a minute and send the call again."""
    row = ("aws", "lambda", "invoke")
    tasks = [task(row, CASES[row][0])]
    code = render_job(contract("aws", tasks), provider="aws", provider_config=CONFIG["aws"])

    assert 'Config(read_timeout=905, retries={"total_max_attempts": 1})' in code


@pytest.mark.parametrize("cloud", list(CONFIG))
def test_tasks_that_wait_for_each_other_are_refused(cloud: str) -> None:
    """The Snowflake emitter wrote them in the order declared, and the file did not load."""
    row = next(r for r in DAGSTER_OPERATIONS if r[0] == cloud)
    first = {**task(row, CASES[row][0], dependencies=["b"]), "taskId": "a"}
    second = {**task(row, CASES[row][0], dependencies=["a"]), "taskId": "b"}

    with pytest.raises(ValueError, match="wait for each other.*a, b"):
        render_job(contract(cloud, [first, second]), provider=cloud, provider_config=CONFIG[cloud])


# ── The real Dagster ────────────────────────────────────────────────────

#: The Python of an environment that holds Dagster. ``dagster-job-load.yml`` sets it.
DAGSTER_PYTHON = os.environ.get("FLUID_DAGSTER_PYTHON", "")


@pytest.mark.skipif(not DAGSTER_PYTHON, reason="FLUID_DAGSTER_PYTHON names no Python with Dagster")
@pytest.mark.parametrize("cloud", list(CONFIG))
@pytest.mark.parametrize("schedule", ["0 5 * * 1", "manual"])
def test_the_real_dagster_loads_the_job(tmp_path: Path, cloud: str, schedule: str) -> None:
    """Every row of the cloud in one chain, written backwards: the job must hold each op once, run
    them in the order of the edges, and be scheduled when and where the contract says."""
    tasks: List[Dict[str, Any]] = []
    for row in (r for r in DAGSTER_OPERATIONS if r[0] == cloud):
        after = {"dependencies": [tasks[-1]["taskId"]]} if tasks else {}
        tasks.append(task(row, CASES[row][0], **after))
    path = tmp_path / "generated_job.py"
    given = contract(cloud, tasks[::-1])
    given["orchestration"]["schedule"] = schedule
    path.write_text(
        render_job(given, provider=cloud, provider_config=CONFIG[cloud]), encoding="utf-8"
    )

    loader = Path(__file__).with_name("_load_dagster_job.py")
    done = subprocess.run(
        [DAGSTER_PYTHON, "-I", str(loader), str(path)],
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "DAGSTER_DISABLE_TELEMETRY": "yes", "DAGSTER_HOME": ""},
    )

    assert done.returncode == 0, done.stderr[-3000:]
    built = json.loads(done.stdout.strip().splitlines()[-1])
    ops = [t["taskId"].replace(".", "_") for t in tasks]
    before = [[], *([op] for op in ops)]
    assert built["edges"] == dict(zip(ops, before, strict=False))
    on = {"job": built["job"], "cron": "0 5 * * 1", "timezone": "Europe/Berlin"}
    assert built["schedules"] == ([] if schedule == "manual" else [on])
