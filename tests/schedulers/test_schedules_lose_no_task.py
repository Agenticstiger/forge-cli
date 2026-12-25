# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated schedule never loses a task without a word.

``fluid generate schedule`` writes a Dagster job or a Prefect flow from the tasks of a contract's
``orchestration`` section. A task the engine cannot run used to be left out, or written as a task
that does nothing, and the command exited 0. Each is refused now, by its id and by what it is,
and ``fluid validate`` warns about it.
"""

from __future__ import annotations

import argparse
import ast
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import generate_schedule
from fluid_build.cli.validate import _check_orchestration_tasks
from fluid_build.providers.aws.provider import AwsProvider
from fluid_build.providers.base import ProviderError
from fluid_build.schedulers import get_scheduler
from fluid_build.schedulers.base import ScheduleIntent
from fluid_build.schedulers.synthesis import synthesize_orchestration_from_builds
from fluid_build.schema_manager import ValidationResult

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test_schedules_lose_no_task")
CONTRACT = "contract.fluid.yaml"

DATASET_TASK = {
    "taskId": "make_dataset",
    "type": "provider_action",
    "action": "gcp.bigquery.create_dataset",
    "params": {"dataset_id": "loans"},
}
BASH_TASK = {"taskId": "say_hello", "type": "bash", "params": {"command": "echo hello"}}
SENSOR_TASK = {"taskId": "wait_for_file", "type": "sensor", "dependencies": ["say_hello"]}

ENGINES = pytest.mark.parametrize("engine", ["dagster", "prefect"])


def _contract(**fields: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gold.loans",
        "name": "Loans",
        "provider": "gcp",
        "metadata": {"gcp_project": "library-dev", "gcp_region": "europe-west1"},
        **fields,
    }


def _with_tasks(tasks: List[Any], engine: str = "airflow") -> Dict[str, Any]:
    return _contract(orchestration={"engine": engine, "schedule": "0 3 * * *", "tasks": tasks})


def _generate(
    root: Path, monkeypatch: pytest.MonkeyPatch, contract: Dict[str, Any], *argv: str
) -> int:
    """The exit code of ``fluid generate schedule`` on ``contract``, writing to ``root/out``."""
    (root / CONTRACT).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    parser = argparse.ArgumentParser()
    generate_schedule.register_subcommand(parser.add_subparsers())
    monkeypatch.chdir(root)
    return generate_schedule.run(parser.parse_args(["schedule", CONTRACT, "-o", "out", *argv]), LOG)


def _written(root: Path) -> str:
    """The one generated file, which must compile."""
    (path,) = (root / "out").glob("*.py")
    code = path.read_text(encoding="utf-8")
    compile(code, str(path), "exec")
    return code


def _functions(code: str) -> List[str]:
    return [node.name for node in ast.parse(code).body if isinstance(node, ast.FunctionDef)]


def _warnings(contract: Dict[str, Any]) -> List[str]:
    result = ValidationResult(is_valid=True)
    _check_orchestration_tasks(result, contract)
    assert result.errors == [] and result.is_valid is True, "the contract itself is valid"
    return list(result.warnings)


# ── A task of another type ──────────────────────────────────────────────


@ENGINES
@pytest.mark.parametrize(
    "tasks", [[BASH_TASK, SENSOR_TASK], [DATASET_TASK, BASH_TASK, SENSOR_TASK]]
)
def test_generate_schedule_names_each_task_it_cannot_render(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    engine: str,
    tasks: List[Any],
) -> None:
    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, _with_tasks(tasks, engine)) == 1

    assert "'say_hello' has type 'bash'" in caplog.text
    assert "'wait_for_file' has type 'sensor'" in caplog.text
    assert "make_dataset" not in caplog.text
    assert not (tmp_path / "out").exists()


@ENGINES
def test_an_engine_called_directly_refuses_them_too(engine: str) -> None:
    """``generate()`` does not call ``validate()``, so it holds the rule itself."""
    contract = _with_tasks([DATASET_TASK, BASH_TASK, {"taskId": "mystery"}, "load"])

    with pytest.raises(ValueError) as refused:
        get_scheduler(engine).generate(contract, provider="gcp")

    message = str(refused.value)
    assert engine.capitalize() in message
    for named in ("say_hello (type 'bash')", "mystery (no type)", "#4 (no task mapping (str))"):
        assert named in message


@ENGINES
def test_the_tasks_of_an_intent_are_held_to_the_same_rule(engine: str) -> None:
    with pytest.raises(ValueError, match="say_hello"):
        get_scheduler(engine).generate(
            _with_tasks([DATASET_TASK]), schedule_intent=ScheduleIntent(tasks=[BASH_TASK])
        )


@ENGINES
def test_validate_warns_about_each_and_points_at_its_type(engine: str) -> None:
    contract = _with_tasks([DATASET_TASK, BASH_TASK, SENSOR_TASK], engine)

    first, second = _warnings(contract)

    assert first.startswith("orchestration.tasks[1].type:") and "'say_hello'" in first
    assert second.startswith("orchestration.tasks[2].type:") and "'wait_for_file'" in second
    assert engine.capitalize() in first and "refuses this contract" in first


@ENGINES
def test_provider_actions_alone_are_rendered_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    contract = _with_tasks([DATASET_TASK], engine)

    assert _generate(tmp_path, monkeypatch, contract) == 0

    assert "make_dataset" in _functions(_written(tmp_path))
    assert _warnings(contract) == []


# ── An action the engine has no code for ────────────────────────────────


def _action(action: Any, params: Any = None, task_id: str = "sort_loans") -> Dict[str, Any]:
    return {"taskId": task_id, "type": "provider_action", "action": action, "params": params}


NO_CODE = pytest.mark.parametrize(
    "provider, task",
    [
        pytest.param("aws", _action("aws.glue.run_job", {"job_name": "sort"}), id="aws"),
        pytest.param("snowflake", _action("snowflake.task.execute", {"name": "X"}), id="sf"),
        pytest.param("gcp", _action("gcp.dataflow.run_template", {"template": "t"}), id="gcp"),
        pytest.param("local", _action("local.duckdb.query", {"query": "X"}), id="local"),
        pytest.param(None, _action("gcp.bigquery.run_query", {"query": "X"}), id="no-provider"),
        pytest.param("gcp", _action("gcp.bigquery.run_query", {"text": "X"}), id="no-query"),
        pytest.param("gcp", _action("gcp.bigquery.query", ["X"]), id="params-no-mapping"),
        pytest.param("gcp", _action("gcp.bigquery.create_dataset"), id="no-dataset"),
        pytest.param("gcp", _action("gcp.dbt.run", {"model": "loans"}), id="dbt"),
        pytest.param("gcp", _action("provisionDataset"), id="no-operation"),
        pytest.param("gcp", _action(None), id="no-action"),
    ],
)


@ENGINES
@NO_CODE
def test_an_action_with_no_code_is_refused_by_name_and_warned_about(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    engine: str,
    provider: Any,
    task: Dict[str, Any],
) -> None:
    """Each was written as a task that logs a line, or runs ``SELECT 1``, and returns True."""
    contract = {**_with_tasks([DATASET_TASK, task], engine), "provider": provider}

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == 1

    named = f"'sort_loans' has action {task['action']!r}" if task["action"] else "has no action"
    assert named in caplog.text
    assert "--scheduler airflow" in caplog.text and "fluid apply" in caplog.text
    assert not (tmp_path / "out").exists()
    warning = _warnings(contract)[-1]
    assert warning.startswith("orchestration.tasks[1].action:") and named in warning
    with pytest.raises(ValueError, match="sort_loans"):
        get_scheduler(engine).generate(contract, provider=provider)


@ENGINES
def test_an_action_that_is_no_text_is_refused_without_its_values(engine: str) -> None:
    contract = _with_tasks([_action({"gcp.bigquery.query": {"query": "SELECT 7"}})], engine)

    (warning,) = _warnings(contract)

    assert "'sort_loans' has an action that is not text" in warning
    assert "SELECT 7" not in warning


@ENGINES
def test_a_caller_may_ask_for_the_log_only_tasks(
    caplog: pytest.LogCaptureFixture, engine: str
) -> None:
    contract = _with_tasks([_action("aws.glue.run_job")], engine)
    config = {"region": "eu-central-1", "allow_unmapped": True}

    with caplog.at_level(logging.WARNING):
        (code,) = (
            get_scheduler(engine)
            .generate(contract, provider="aws", provider_config=config)
            .values()
        )

    assert "sort_loans" in _functions(code)
    assert "do not run their action: 'sort_loans'" in caplog.text


@ENGINES
def test_a_big_query_action_keeps_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    query = _action("gcp.bigquery.run_query", {"query": "SELECT 42 AS answer"})

    assert _generate(tmp_path, monkeypatch, _with_tasks([DATASET_TASK, query], engine)) == 0

    assert "SELECT 42 AS answer" in _written(tmp_path)


# ── A dbt build ─────────────────────────────────────────────────────────

ALL_ENGINES = pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
PROVIDERS = pytest.mark.parametrize("provider", ["gcp", "aws", "snowflake", "local", ""])


def _dbt_contract(provider: str, engine: str = "dbt") -> Dict[str, Any]:
    build = {"id": "transform", "engine": engine, "properties": {"model": "loans"}}
    return _contract(provider=provider, builds=[build])


@PROVIDERS
@pytest.mark.parametrize("dbt", ["dbt", "dbt-snowflake", "DBT"])
def test_a_dbt_build_is_a_dbt_action_and_never_an_sql_one(provider: str, dbt: str) -> None:
    contract = _dbt_contract(provider, dbt)

    (task,) = synthesize_orchestration_from_builds(contract, "airflow")["tasks"]

    assert task["action"] == f"{provider or 'generic'}.dbt.run"


@ALL_ENGINES
@pytest.mark.parametrize("provider", ["gcp", "aws", "snowflake", "local"])
def test_every_engine_refuses_a_dbt_build_by_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    engine: str,
    provider: str,
) -> None:
    """Dagster and Prefect wrote ``SELECT 1`` or a log line for it, which ran green every night."""
    monkeypatch.delenv("FLUID_AIRFLOW_ALLOW_UNMAPPED", raising=False)

    with caplog.at_level(logging.ERROR):
        code = _generate(tmp_path, monkeypatch, _dbt_contract(provider), "--scheduler", engine)

    assert code == 1
    assert "transform" in caplog.text and f"{provider}.dbt.run" in caplog.text
    assert "fluid apply" in caplog.text
    assert ("cron trigger" in caplog.text) is (engine == "airflow")
    assert not (tmp_path / "out").exists()


def test_the_next_step_the_refusal_names_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _dbt_contract("gcp")
    trigger = {"type": "schedule", "cron": "0 3 * * *"}
    contract["builds"][0]["execution"] = {"trigger": trigger}

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "airflow") == 0

    code = _written(tmp_path)
    assert "fluid apply" in code and "transform" in code


@ENGINES
def test_an_sql_build_keeps_its_sql(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    build = {"id": "count", "engine": "sql", "properties": {"sql": "SELECT 42 AS answer"}}

    code = _generate(tmp_path, monkeypatch, _contract(builds=[build]), "--scheduler", engine)

    assert code == 0
    assert "SELECT 42 AS answer" in _written(tmp_path)


# ── A contract whose work stands in its provider actions ────────────────

ACTIONS = [
    {"actionId": "make_dataset", "action": "provisionDataset", "params": {"dataset": "loans"}},
    {"actionId": "count_loans", "action": "gcp.bigquery.run_query", "params": {"query": "X"}},
]


def _build(build_id: str, trigger: Any = None) -> Dict[str, Any]:
    build = {"id": build_id, "engine": "sql", "properties": {"sql": "SELECT 42 AS answer"}}
    return {**build, "execution": {"trigger": trigger}} if trigger else build


UNSCHEDULED = pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"orchestration": {"schedule": "0 5 * * *"}}, id="section-without-tasks"),
        pytest.param({"orchestration": {"tasks": []}}, id="empty-tasks"),
        pytest.param({}, id="no-section"),
        pytest.param({"builds": [_build("by_hand", {"type": "manual"})]}, id="manual-build"),
        pytest.param(
            {"orchestration": {"schedule": "0 5 * * *"}, "builds": [_build("load")]},
            id="section-beside-a-build",
        ),
    ],
)


@ALL_ENGINES
@UNSCHEDULED
def test_provider_actions_nothing_schedules_are_refused_by_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    engine: str,
    fields: Dict[str, Any],
) -> None:
    contract = _contract(providerActions=ACTIONS, **fields)
    if "orchestration" in contract:
        contract["orchestration"] = {"engine": engine, **contract["orchestration"]}

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract, "--scheduler", engine) == 1

    assert "'make_dataset' has action 'provisionDataset'" in caplog.text
    assert "'count_loans' has action 'gcp.bigquery.run_query'" in caplog.text
    assert "does not schedule provider actions" in caplog.text
    assert "Write the work as orchestration.tasks" in caplog.text
    assert not (tmp_path / "out").exists()


def test_validate_warns_about_them_where_the_contract_asks_for_a_schedule() -> None:
    section = {"engine": "airflow", "schedule": "0 5 * * *"}

    first, second = _warnings(_contract(providerActions=ACTIONS, orchestration=section))

    assert first.startswith("providerActions[0]:") and "'make_dataset'" in first
    assert second.startswith("providerActions[1]:") and "'count_loans'" in second


@pytest.mark.parametrize("builds", [[], [_build("by_hand", {"type": "manual"})]])
def test_validate_is_silent_where_the_contract_asks_for_none(builds: List[Any]) -> None:
    """``fluid plan`` reads the provider actions, so the contract is right as it stands, and a
    warning would fail it under ``fluid validate --strict``."""
    assert _warnings(_contract(providerActions=ACTIONS, builds=builds)) == []


def test_generate_airflow_says_the_same(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import generate_airflow

    path = tmp_path / CONTRACT
    path.write_text(yaml.safe_dump(_contract(providerActions=ACTIONS)), encoding="utf-8")
    parser = argparse.ArgumentParser()
    generate_airflow.register(parser.add_subparsers())

    with caplog.at_level(logging.ERROR):
        assert generate_airflow.run(parser.parse_args(["generate-airflow", str(path)]), LOG) == 1

    assert "'make_dataset' has action 'provisionDataset'" in caplog.text
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("actions", [["load"], [{}], "load", {"actionId": "load"}, [None]])
def test_an_odd_entry_is_still_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, actions: Any
) -> None:
    contract = _contract(providerActions=actions, orchestration={"engine": "airflow"})

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == 1

    assert "providerActions[0]" in caplog.text and "has no action" in caplog.text
    assert len(_warnings(contract)) == 1


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"orchestration": {"engine": "airflow", "tasks": [DATASET_TASK]}}, id="tasks"),
        pytest.param(
            {"builds": [_build("nightly", {"type": "schedule", "cron": "0 3 * * *"})]}, id="cron"
        ),
        pytest.param({"builds": [_build("load")]}, id="build-with-no-trigger"),
    ],
)
def test_a_contract_that_schedules_other_work_keeps_its_schedule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    fields: Dict[str, Any],
) -> None:
    contract = _contract(providerActions=ACTIONS, **fields)

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "airflow") == 0

    assert "count_loans" not in _written(tmp_path)
    assert "providerActions are not in this schedule" in " ".join(capsys.readouterr().out.split())
    assert _warnings(contract) == []


def test_an_engine_of_none_asks_for_no_schedule_and_has_no_warning() -> None:
    assert _warnings(_contract(providerActions=ACTIONS, orchestration={"engine": "none"})) == []


# ── A section that names no tasks beside builds ─────────────────────────


@ENGINES
@pytest.mark.parametrize("tasks", [{}, {"tasks": []}, {"tasks": None}])
def test_builds_beside_a_section_without_tasks_are_refused_by_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    engine: str,
    tasks: Dict[str, Any],
) -> None:
    """The file was empty, and the command exited 0 with a warning that named no build."""
    builds = [
        _build("load"),
        _build("nightly", {"type": "schedule", "cron": "0 3 * * *"}),
        _build("by_hand", {"type": "manual"}),
    ]
    section = {"engine": engine, "schedule": "0 5 * * *", **tasks}
    contract = _contract(orchestration=section, builds=builds)

    with caplog.at_level(logging.ERROR):
        assert _generate(tmp_path, monkeypatch, contract) == 1

    assert "these builds would not run: load, nightly." in caplog.text
    assert "--scheduler airflow" in caplog.text and "--build-id" in caplog.text
    assert not (tmp_path / "out").exists()
    (warning,) = _warnings(contract)
    assert warning.startswith("orchestration.tasks:") and "load, nightly" in warning
    with pytest.raises(ValueError, match="load, nightly"):
        get_scheduler(engine).generate(contract)


@ENGINES
def test_a_build_that_nothing_schedules_is_not_left_out(engine: str) -> None:
    builds = [_build("by_hand", {"type": "manual"}), _build("always_on", {"type": "continuous"})]

    assert _warnings(_contract(orchestration={"engine": engine}, builds=builds)) == []


AWKWARD_IDS = ["a\u202eb", "a\nError: b", "a\x1b[31mb", "a\rb", "a\r\nb"]


@ALL_ENGINES
@pytest.mark.parametrize("name", AWKWARD_IDS)
def test_a_task_id_is_shown_on_one_line_with_nothing_hidden(engine: str, name: str) -> None:
    """An id is contract text: a line break or a direction mark in it changed what was read."""
    tasks = [
        {"taskId": name, "type": "provider_action", "action": "x", "dependsOn": [f"no {name}"]},
        {"taskId": f"{name}2", "type": "bash", "action": "x"},
    ]
    issues = get_scheduler(engine).validate({"orchestration": {"tasks": tasks}})

    assert any("depends on non-existent task" in issue.message for issue in issues)
    assert any(issue.field.endswith("].type") for issue in issues)
    for issue in issues:
        assert issue.message.isprintable() and issue.field.isprintable(), issue


@ENGINES
def test_a_refusal_shows_a_task_id_the_same_way(engine: str) -> None:
    twice = {
        "taskId": "a\nb",
        "type": "provider_action",
        "action": "aws.s3.ensure_bucket",
        "params": {"bucket": "beds"},
    }
    contract = {"id": "garden.beds", "orchestration": {"tasks": [twice, twice]}}
    with pytest.raises(ValueError, match="share an id") as refused:
        get_scheduler(engine).generate(
            contract, provider="aws", provider_config={"region": "eu-west-1"}
        )
    assert str(refused.value).isprintable()


@ALL_ENGINES
@pytest.mark.parametrize("name", AWKWARD_IDS)
def test_what_export_refuses_shows_it_the_same_way(tmp_path: Path, engine: str, name: str) -> None:
    def refused(*tasks: Dict[str, Any]) -> str:
        contract = {"id": "garden.beds", "name": "Beds", "orchestration": {"tasks": list(tasks)}}
        provider = AwsProvider(account_id="123456789012", region="eu-west-1")
        with pytest.raises(ProviderError) as error:
            provider.export(contract, engine=engine, output_dir=str(tmp_path))
        return str(error.value)

    one = {"type": "provider_action", "action": "aws.x.y", "params": {}}
    first, second = {**one, "taskId": name}, {**one, "taskId": f"{name}2"}
    for message in (
        refused(first),
        refused({**first, "dependsOn": ["none"]}),
        refused({**first, "dependsOn": [f"{name}2"]}, {**second, "dependsOn": [name]}),
    ):
        assert message.isprintable(), message
