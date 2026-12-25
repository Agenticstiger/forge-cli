# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Each operation in ``PREFECT_OPERATIONS`` makes its call, and a failure fails the flow.

The cases are those of ``test_dagster_operations.py``, for the same table and the same code, plus
the one operation only Prefect has. The generated file runs on a stand-in ``prefect`` here. The
last tests run the same files in the real Prefect, where ``FLUID_PREFECT_PYTHON`` names one
(``.github/workflows/prefect-flow-load.yml``).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.providers.common.schedule_operations import DAGSTER_OPERATIONS, PREFECT_OPERATIONS
from fluid_build.schedulers.prefect import render_flow
from tests.schedulers.test_dagster_operations import (
    CASES,
    CONFIG,
    Client,
    ServiceError,
    _stand_in_modules,
    contract,
    task,
)

pytestmark = pytest.mark.unit

STATEMENT = {"Id": "st-1"}
REDSHIFT = (
    {"sql": "DELETE FROM beds", "cluster": "garden", "database": "plants"},
    {
        "execute_statement": STATEMENT,
        "describe_statement": [{"Status": "STARTED"}, {"Status": "FINISHED"}],
    },
    (
        "execute_statement",
        {"ClusterIdentifier": "garden", "Database": "plants", "Sql": "DELETE FROM beds"},
    ),
    [
        {"execute_statement": ServiceError()},
        {"execute_statement": STATEMENT, "describe_statement": {"Status": "FAILED"}},
        {"execute_statement": STATEMENT, "describe_statement": {"Status": "ABORTED"}},
    ],
)
PREFECT_CASES = {**CASES, ("aws", "redshift", "execute_sql"): REDSHIFT}
ROWS = pytest.mark.parametrize("row", list(PREFECT_OPERATIONS), ids=".".join)
CLOUDS = pytest.mark.parametrize("cloud", list(CONFIG))


class Future:
    """What ``submit`` gives: the task has run, unless one it waits for has failed."""

    def __init__(self, fn: Any, ran: List[str], wait_for: List["Future"]) -> None:
        self.error: Any = next((f.error for f in wait_for if f.error), None)
        if self.error is None:
            ran.append(fn.__name__)
            try:
                fn()
            except Exception as error:  # noqa: BLE001 - kept, as Prefect keeps it, for result()
                self.error = error

    def result(self) -> None:
        if self.error:
            raise self.error


def load(
    monkeypatch: pytest.MonkeyPatch, code: str, client: Client, failing: str = ""
) -> types.SimpleNamespace:
    """Run the file as a script, with ``client`` as every client it makes. The task called
    ``failing`` fails, whatever the client says."""
    seen = types.SimpleNamespace(ran=[], tasks={}, flow=None, served=None, clients=[])

    def fails() -> None:
        raise ServiceError

    fails.__name__ = failing or "fails"

    def define_task(**options: Any) -> Any:
        def wrap(fn: Any) -> Any:
            seen.tasks[options["name"]] = options
            if options["name"] == failing:
                fn = fails
            fn.submit = lambda wait_for=(): Future(fn, seen.ran, list(wait_for))
            return fn

        return wrap

    def define_flow(**options: Any) -> Any:
        def wrap(fn: Any) -> Any:
            fn.serve = lambda **served: setattr(seen, "served", served)
            seen.flow, seen.flow_options = fn, options
            return fn

        return wrap

    def make(*args: Any, **kwargs: Any) -> Client:
        seen.clients.append((args, kwargs))
        return client

    modules = _stand_in_modules()
    names = ["prefect", "prefect.futures", "prefect.schedules", "prefect.blocks"]
    names += ["prefect.blocks.system", "snowflake", "snowflake.connector"]
    modules.update({name: types.ModuleType(name) for name in names})
    members: Dict[str, Dict[str, Any]] = {
        "prefect": {
            "flow": define_flow,
            "task": define_task,
            "get_run_logger": lambda: types.SimpleNamespace(
                info=lambda *a: None, warning=lambda *a: None, exception=lambda *a: None
            ),
        },
        "prefect.futures": {"wait": lambda futures: None},
        "prefect.schedules": {"Cron": lambda cron, timezone: (cron, timezone)},
        "prefect.blocks.system": {
            "Secret": types.SimpleNamespace(
                load=lambda name: types.SimpleNamespace(
                    value=types.SimpleNamespace(get_secret_value=lambda: f"value of {name}")
                )
            )
        },
        "snowflake.connector": {"connect": make},
        "boto3": {"client": make},
        "google.cloud.bigquery": {
            "Client": make,
            "Dataset": lambda ref: types.SimpleNamespace(ref=ref),
        },
        "google.cloud.storage": {"Client": make},
        "google.cloud.pubsub_v1": {"PublisherClient": make},
    }
    for name, values in members.items():
        vars(modules[name]).update(values)
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    exec(compile(code, "generated.py", "exec"), {"__name__": "__main__"})
    return seen


def render(cloud: str, tasks: List[Dict[str, Any]], **config: Any) -> str:
    return render_flow(
        contract(cloud, tasks), provider=cloud, provider_config={**CONFIG[cloud], **config}
    )


def one(cloud: str, task_id: str, *after: str) -> Dict[str, Any]:
    """A task of the cloud's first operation, called ``task_id``."""
    row = next(r for r in PREFECT_OPERATIONS if r[0] == cloud)
    return {**task(row, PREFECT_CASES[row][0], dependencies=list(after)), "taskId": task_id}


# ── Every row: the call it makes, the failures it must not swallow ──────


def test_every_row_of_the_table_has_a_case() -> None:
    assert set(PREFECT_CASES) == set(PREFECT_OPERATIONS)
    assert set(PREFECT_OPERATIONS) - set(DAGSTER_OPERATIONS) == {("aws", "redshift", "execute_sql")}


@ROWS
def test_the_task_makes_its_call(monkeypatch: pytest.MonkeyPatch, row: Any) -> None:
    params, answers, (method, expected), _failures = PREFECT_CASES[row]
    client = Client(**answers)

    load(monkeypatch, render(row[0], [task(row, params)]), client).flow()

    (made,) = client.made(method)
    assert {key: made.get(key) for key in expected} == expected


@ROWS
def test_a_failure_fails_the_flow(monkeypatch: pytest.MonkeyPatch, row: Any) -> None:
    params, _answers, _call, failures = PREFECT_CASES[row]
    code = render(row[0], [task(row, params)])
    for answers in failures:
        with pytest.raises((ServiceError, RuntimeError)):
            load(monkeypatch, code, Client(**answers)).flow()


@ROWS
def test_an_operation_without_what_it_needs_is_refused(row: Any) -> None:
    needs = PREFECT_OPERATIONS[row]
    for left_out in range(len(needs)):
        params = {names[0]: "x" for i, names in enumerate(needs) if i != left_out}
        with pytest.raises(ValueError, match="cannot run"):
            render(row[0], [task(row, params)])


@ROWS
def test_only_what_may_run_twice_is_tried_again(monkeypatch: pytest.MonkeyPatch, row: Any) -> None:
    """Every task had two or three retries: a query that failed after it had written its rows
    wrote them again."""
    seen = load(monkeypatch, render(row[0], [task(row, PREFECT_CASES[row][0])]), Client())

    (options,) = seen.tasks.values()
    makes_a_thing = row[2].startswith(("create_", "ensure_"))
    assert options.get("retries", 0) == (3 if makes_a_thing else 0)


# ── The flow ────────────────────────────────────────────────────────────


@CLOUDS
def test_a_failed_task_stops_what_waits_for_it_and_fails_the_flow(
    monkeypatch: pytest.MonkeyPatch, cloud: str
) -> None:
    """No file did this: each lost the edges, the failure, or both."""
    row = next(r for r in PREFECT_OPERATIONS if r[0] == cloud)
    two = one(cloud, "eat", "paint", "sow")  # of the two it waits for, only the second fails
    code = render(cloud, [two, one(cloud, "sow", "dig"), one(cloud, "dig"), one(cloud, "paint")])

    seen = load(monkeypatch, code, Client(**PREFECT_CASES[row][1]), failing="dig")
    with pytest.raises(ServiceError):
        seen.flow()

    assert sorted(seen.ran) == ["dig", "paint"]


@CLOUDS
def test_tasks_run_after_those_they_wait_for_in_whatever_order_they_are_written(
    monkeypatch: pytest.MonkeyPatch, cloud: str
) -> None:
    tasks = [one(cloud, "eat", "cook", "lay"), one(cloud, "cook", "shop"), one(cloud, "lay")]
    row = next(r for r in PREFECT_OPERATIONS if r[0] == cloud)
    seen = load(
        monkeypatch,
        render(cloud, [*tasks, one(cloud, "shop")]),
        Client(**PREFECT_CASES[row][1]),
    )
    seen.flow()

    assert sorted(seen.ran) == ["cook", "eat", "lay", "shop"]
    assert seen.ran[-1] == "eat" and seen.ran.index("shop") < seen.ran.index("cook")


def test_ids_that_are_hard_to_name_all_run_once_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = ["a-b", "a.b", "class", "2024_run", "x", "x_result", "flow", "logger", "load"]
    tasks = [one("aws", name, *ids[max(n - 1, 0) : n]) for n, name in enumerate(ids)]
    seen = load(monkeypatch, render("aws", tasks), Client())
    seen.flow()

    assert list(seen.tasks) == ids
    assert len(set(seen.ran)) == len(seen.ran) == len(ids)


def test_the_flow_waits_for_every_task_before_it_raises() -> None:
    """Prefect cancels what has not started when the flow raises. The flow raised at the first
    failure, so a task that had nothing to do with it was cut off without a word."""
    code = render("aws", [one("aws", "dig"), one("aws", "paint")])
    (flow,) = [f for f in ast.parse(code).body if getattr(f, "name", "").endswith("_flow")]
    waits, raises = (ast.unparse(statement) for statement in flow.body[-2:])  # type: ignore[attr-defined]

    assert waits == "wait(futures)"
    assert raises == "for future in futures:\n    future.result()"


@CLOUDS
def test_the_file_serves_the_flow_on_the_schedule_of_the_contract(
    monkeypatch: pytest.MonkeyPatch, cloud: str
) -> None:
    seen = load(monkeypatch, render(cloud, [one(cloud, "dig")]), Client())

    assert seen.served == {
        "name": f"gold.garden-{cloud}",
        "schedule": ("0 5 * * 1", "Europe/Berlin"),
        "tags": ["fluid", "auto-generated", cloud, f"gold.garden-{cloud}"],
    }


def test_tasks_with_numbers_for_ids_that_wait_for_each_other_are_refused() -> None:
    first, second = {**one("aws", "1", "2"), "taskId": 1}, {**one("aws", "2", "1"), "taskId": 2}
    with pytest.raises(ValueError, match="wait for each other.*1, 2"):
        render("aws", [first, second])


@CLOUDS
def test_tasks_that_wait_for_each_other_are_refused(cloud: str) -> None:
    with pytest.raises(ValueError, match="wait for each other.*a, b"):
        render(cloud, [one(cloud, "a", "b"), one(cloud, "b", "a")])


def test_a_dependency_that_names_no_task_is_left_out_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        code = render("aws", [one("aws", "a-b"), one("aws", "c", "a.b")])

    assert "wait_for" not in code
    assert "'c' waits for 'a.b', which is no task" in caplog.text


@pytest.mark.parametrize("name", ["wait", "futures", "future", "time", "json", "Config", "len"])
def test_no_task_takes_a_name_the_file_reads(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    client = Client(**PREFECT_CASES[("aws", "s3", "create_bucket")][1])

    seen = load(monkeypatch, render("aws", [one("aws", name), one("aws", "z", name)]), client)
    seen.flow()

    assert seen.ran == [f"{name}_2", "z"]
    assert set(seen.tasks) == {name, "z"}, "the task keeps its id in Prefect"


# ── Settings and logins ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "cloud, key", [("gcp", "project"), ("aws", "region"), ("snowflake", "account")]
)
def test_a_setting_nobody_gave_is_asked_for_and_never_made_up(cloud: str, key: str) -> None:
    with pytest.raises(ValueError, match=f"The Prefect flow needs the {key}"):
        render(cloud, [one(cloud, "dig")], **{key: ""})


def test_a_snowflake_login_comes_from_secret_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Client(**PREFECT_CASES[("snowflake", "sql", "execute")][1])
    seen = load(monkeypatch, render("snowflake", [one("snowflake", "dig")]), client)
    seen.flow()

    assert seen.clients == [
        (
            (),
            {
                "account": "acct",
                "user": "value of snowflake-user",
                "password": "value of snowflake-password",  # pragma: allowlist secret
                "database": "GARDEN",
                "warehouse": "WH",
                "schema": "PUBLIC",
            },
        )
    ]
    assert [name for name, *_ in client.calls] == ["cursor", "close"]


def test_a_gcp_task_works_in_the_project_and_the_region_of_the_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = [
        task(("gcp", "bigquery", "create_dataset"), {"dataset_id": "garden"}),
        task(("gcp", "bigquery", "run_query"), {"query": "SELECT 1"}),
    ]
    client = Client()
    seen = load(monkeypatch, render("gcp", tasks), client)
    seen.flow()
    assert seen.clients == [((), {"project": "garden-dev"})] * 2
    ((dataset,),) = [args for name, args, _ in client.calls if name == "create_dataset"]
    assert (dataset.ref, dataset.location) == ("garden-dev.garden", "europe-west1")

    bucket = Client(exists=False)
    tasks = [task(("gcp", "gcs", "ensure_bucket"), {"bucket": "garden"})]
    seen = load(monkeypatch, render("gcp", tasks), Client(bucket=bucket))
    seen.flow()
    assert seen.clients == [((), {"project": "garden-dev"})]
    assert bucket.location == "europe-west1"


def test_a_redshift_statement_is_read_until_it_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Data API answers before the statement ran: the task said it was done at once."""
    states = [{"Status": s} for s in ("SUBMITTED", "PICKED", "STARTED", "FINISHED")]
    client = Client(execute_statement=STATEMENT, describe_statement=states)
    row = ("aws", "redshift", "execute_sql")
    seen = load(monkeypatch, render("aws", [task(row, REDSHIFT[0])]), client)
    seen.flow()

    assert client.made("describe_statement") == [{"Id": "st-1"}] * 4
    assert seen.clients == [(("redshift-data",), {"region_name": "eu-central-1"})]


def test_a_long_function_is_waited_for_and_never_called_twice() -> None:
    row = ("aws", "lambda", "invoke")
    code = render("aws", [task(row, PREFECT_CASES[row][0])])

    assert "Config(read_timeout=905, retries={'total_max_attempts': 1})" in code


def test_the_file_imports_only_the_libraries_its_tasks_use() -> None:
    code = render("gcp", [task(("gcp", "gcs", "create_bucket"), {"bucket": "garden"})])

    assert "from google.cloud import storage" in code
    assert "bigquery" not in code and "pubsub" not in code


# ── The real Prefect ────────────────────────────────────────────────────

#: The Python of an environment that holds Prefect. ``prefect-flow-load.yml`` sets it.
PREFECT_PYTHON = os.environ.get("FLUID_PREFECT_PYTHON", "")
REAL = pytest.mark.skipif(
    not PREFECT_PYTHON, reason="FLUID_PREFECT_PYTHON names no Python with Prefect"
)


def in_real_prefect(tmp_path: Path, code: str, *failing: str) -> Dict[str, Any]:
    path = tmp_path / "generated_flow.py"
    path.write_text(code, encoding="utf-8")
    loader = Path(__file__).with_name("_load_prefect_flow.py")
    done = subprocess.run(
        [PREFECT_PYTHON, "-I", str(loader), str(path), *failing],
        capture_output=True,
        text=True,
        timeout=300,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "PREFECT_HOME": str(tmp_path / "prefect"),
            "PREFECT_SERVER_ANALYTICS_ENABLED": "false",
            "PREFECT_LOGGING_LEVEL": "CRITICAL",
            "DO_NOT_TRACK": "1",
        },
    )
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


@REAL
@CLOUDS
def test_the_real_prefect_runs_the_flow(tmp_path: Path, cloud: str) -> None:
    """Every row of the cloud in one chain, written backwards."""
    tasks: List[Dict[str, Any]] = []
    for row in (r for r in PREFECT_OPERATIONS if r[0] == cloud):
        after = {"dependencies": [tasks[-1]["taskId"]]} if tasks else {}
        tasks.append(task(row, PREFECT_CASES[row][0], **after))

    ran = in_real_prefect(tmp_path, render(cloud, tasks[::-1]))

    assert ran["state"] == "COMPLETED"
    assert ran["ran"] == [t["taskId"] for t in tasks]
    assert ran["schedule"] == {"cron": "0 5 * * 1", "timezone": "Europe/Berlin"}
    assert ran["served"] == {
        "name": f"gold.garden-{cloud}",
        "tags": ["fluid", "auto-generated", cloud, f"gold.garden-{cloud}"],
    }
    if cloud == "snowflake":  # from the two blocks, which the loader saved in Prefect
        assert (ran["login"]["user"], ran["login"]["password"]) == ("gardener", "20261224")


@REAL
def test_the_real_prefect_takes_the_name_of_an_environment(tmp_path: Path) -> None:
    config = {**CONFIG["aws"], "env": "dev"}
    given = contract("aws", [one("aws", "dig")])

    ran = in_real_prefect(tmp_path, render_flow(given, provider="aws", provider_config=config))

    assert ran["served"]["name"] == "gold.garden-aws__dev"


@REAL
def test_the_real_prefect_serves_a_flow_that_nothing_starts(tmp_path: Path) -> None:
    given = contract("aws", [one("aws", "dig")])
    given["orchestration"]["schedule"] = "manual"

    ran = in_real_prefect(
        tmp_path, render_flow(given, provider="aws", provider_config=CONFIG["aws"])
    )

    assert ran["schedule"] is None and ran["ran"] == ["dig"]


@REAL
def test_the_real_prefect_fails_the_flow_and_loses_no_other_task(tmp_path: Path) -> None:
    """``fail`` fails at once. What waits for it never starts, also when it waits for another task
    first; the slow task and the one after it, which have nothing to do with it, run to their
    end."""
    row = ("aws", "lambda", "invoke")
    fail = {**task(row, PREFECT_CASES[row][0]), "taskId": "fail"}
    row = ("aws", "athena", "query")
    slow = {**task(row, PREFECT_CASES[row][0]), "taskId": "slow"}
    tasks = [one("aws", "after_fail", "fail"), one("aws", "after_both", "slow", "fail")]
    tasks += [one("aws", "after_slow", "slow"), fail, slow]

    ran = in_real_prefect(
        tmp_path, render("aws", tasks), "lambda.invoke", "slow:athena.start_query_execution"
    )

    assert ran["state"] == "FAILED"
    assert sorted(ran["ran"]) == ["after_slow", "fail", "slow"]
