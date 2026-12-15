# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An orchestration task's upstream tasks are read from ``dependsOn`` and ``dependencies``.

The schema declares the key as ``dependencies`` (``$defs.airflowTask.dependencies``); every
renderer read only ``dependsOn``. An edge written in the schema's own spelling was dropped: the
DAG said "No dependencies defined" and ran both tasks at once. One helper
(:func:`fluid_build.providers.common.codegen_utils.task_edges`) now reads both keys, and every
renderer and planner that read ``dependsOn`` reads it, so the two spellings mean the same thing
everywhere.

The tests render one contract per spelling and require the same output, so a renderer whose
output depends on a task's edges and still reads only one key fails here. The Prefect flow of the
GCP provider orders its tasks by their place in the contract, so its output holds no edge and no
test of its output can tell the keys apart.
"""

from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.providers.common.codegen_utils import (
    detect_circular_dependencies,
    generate_task_dependencies_code,
    task_edges,
    task_upstream_ids,
    validate_contract_for_export,
)

pytestmark = pytest.mark.unit

GCP = "gcp.bigquery.create_dataset"


def _task(task_id: str, action: str = GCP, **extra: Any) -> Dict[str, Any]:
    return {
        "taskId": task_id,
        "type": "provider_action",
        "action": action,
        "params": {
            "dataset_id": task_id,
            "bucket": task_id,
            "sql": "SELECT 1",
            "query": "SELECT 1",
        },
        **extra,
    }


# ── The helper ──────────────────────────────────────────────────────────


def test_both_keys_are_read_in_the_order_written_and_each_upstream_once() -> None:
    task = {"taskId": "c", "dependsOn": ["a", "b"], "dependencies": ["b", "d"]}

    assert task_upstream_ids(task) == ["a", "b", "d"]
    assert task_edges(task) == [("a", "dependsOn"), ("b", "dependsOn"), ("d", "dependencies")]


def test_the_schemas_own_key_alone_is_an_edge() -> None:
    assert task_upstream_ids({"taskId": "b", "dependencies": ["a"]}) == ["a"]


@pytest.mark.parametrize(
    "task, expected",
    [
        ({}, []),
        ({"dependsOn": None, "dependencies": None}, []),
        ({"dependsOn": []}, []),
        ({"dependsOn": "a"}, ["a"]),  # one id written without a list
        ({"dependencies": ("a", "b")}, ["a", "b"]),
        ({"dependsOn": 7}, []),  # not a list: ignored, as the Dagster emitter did
        ({"dependsOn": {"a": 1}}, []),
        ({"dependsOn": ["a", None, ""]}, ["a"]),
        ({"dependsOn": [1, 2]}, ["1", "2"]),
        ("not a task", []),
        (None, []),
    ],
)
def test_a_shape_that_is_not_a_list_of_ids_never_raises(task: Any, expected: List[str]) -> None:
    assert task_upstream_ids(task) == expected


# ── Every generator renders the two spellings alike ─────────────────────


def _contract(key: str) -> Dict[str, Any]:
    """a, then b after a, then c after both: the edges are written under ``key``."""
    return {
        "id": "orders",
        "name": "Orders",
        "provider": "gcp",
        "orchestration": {
            "engine": "airflow",
            "schedule": "0 2 * * *",
            "tasks": [
                _task("a"),
                _task("b", **{key: ["a"]}),
                _task("c", **{key: ["a", "b"]}),
            ],
        },
    }


def _airflow(contract: Dict[str, Any]) -> str:
    from fluid_build.schedulers.airflow import render_dag

    return render_dag(contract, provider="gcp", provider_config={"project": "p"})


def _dagster_scheduler(contract: Dict[str, Any]) -> str:
    from fluid_build.schedulers.dagster import DagsterScheduler

    (code,) = DagsterScheduler().generate(contract, provider="gcp").values()
    return code


def _dagster(provider: str) -> Callable[[Dict[str, Any]], str]:
    def render(contract: Dict[str, Any]) -> str:
        if provider == "aws":
            from fluid_build.providers.aws.codegen.dagster import generate_dagster_pipeline

            return generate_dagster_pipeline(_for(contract, provider), "123456789012", "us-east-1")
        if provider == "gcp":
            from fluid_build.providers.gcp.codegen.dagster import generate_dagster_pipeline

            return generate_dagster_pipeline(_for(contract, provider), "p", "us-central1")
        from fluid_build.providers.snowflake.codegen.dagster import generate_dagster_pipeline

        return generate_dagster_pipeline(_for(contract, provider), "acct", "DB", "WH")

    return render


def _prefect(provider: str) -> Callable[[Dict[str, Any]], str]:
    def render(contract: Dict[str, Any]) -> str:
        if provider == "aws":
            from fluid_build.providers.aws.codegen.prefect import generate_prefect_flow

            return generate_prefect_flow(_for(contract, provider), "123456789012", "us-east-1")
        from fluid_build.providers.gcp.codegen.prefect import generate_prefect_flow

        return generate_prefect_flow(_for(contract, provider), "p", "us-central1")

    return render


_ACTIONS = {
    "aws": "aws.s3.createBucket",
    "gcp": "gcp.gcs.create_bucket",
    "snowflake": "sf.snowflake.query",
}


def _for(contract: Dict[str, Any], provider: str) -> Dict[str, Any]:
    """The contract with each task's action spelled for ``provider``."""
    out = copy.deepcopy(contract)
    out["provider"] = provider
    for task in out["orchestration"]["tasks"]:
        task["action"] = _ACTIONS[provider]
    return out


GENERATORS = {
    "airflow": _airflow,
    "dagster-scheduler": _dagster_scheduler,
    "dagster-aws": _dagster("aws"),
    "dagster-gcp": _dagster("gcp"),
    "dagster-snowflake": _dagster("snowflake"),
    "prefect-aws": _prefect("aws"),
    "prefect-gcp": _prefect("gcp"),
}


def _without_timestamp(code: str) -> List[str]:
    """The generated file's lines, less the one that says when it was generated."""
    return [line for line in code.splitlines() if not line.startswith("Generated:")]


@pytest.mark.parametrize("name", sorted(GENERATORS))
def test_the_schemas_key_renders_the_same_code_as_dependson(name: str) -> None:
    render = GENERATORS[name]

    assert _without_timestamp(render(_contract("dependencies"))) == _without_timestamp(
        render(_contract("dependsOn"))
    )


@pytest.mark.parametrize(
    "name",
    [
        "airflow",
        "dagster-scheduler",
        "dagster-aws",
        "dagster-gcp",
        "dagster-snowflake",
        "prefect-aws",
    ],
)
def test_a_generator_that_ignored_the_key_would_differ_from_a_contract_with_no_edges(
    name: str,
) -> None:
    """Guards the test above: its two outputs are not equal because both ignore the edges."""
    render = GENERATORS[name]
    no_edges = _contract("dependsOn")
    for task in no_edges["orchestration"]["tasks"]:
        task.pop("dependsOn", None)

    assert _without_timestamp(render(_contract("dependencies"))) != _without_timestamp(
        render(no_edges)
    )


def test_the_airflow_dag_has_the_edge_the_schemas_key_declares() -> None:
    code = _airflow(_contract("dependencies"))

    assert "a >> b" in code
    assert "[a, b] >> c" in code
    assert "No dependencies defined" not in code


def test_both_spellings_of_one_edge_are_one_edge() -> None:
    contract = _contract("dependsOn")
    contract["orchestration"]["tasks"][1]["dependencies"] = ["a"]

    code = _airflow(contract)

    assert code.count("a >> b") == 1


# ── The checks read the same edges ──────────────────────────────────────


@pytest.mark.parametrize("scheduler", ["airflow", "dagster", "prefect"])
@pytest.mark.parametrize("key", ["dependsOn", "dependencies"])
def test_validate_names_a_missing_upstream_under_the_key_it_was_written_in(
    scheduler: str, key: str
) -> None:
    from fluid_build.schedulers import get_scheduler

    contract = _contract(key)
    contract["orchestration"]["tasks"][1][key] = ["ghost"]

    issues = get_scheduler(scheduler).validate(contract)

    (missing,) = [i for i in issues if "ghost" in i.message]
    assert missing.field == f"orchestration.tasks[b].{key}"
    assert "depends on non-existent task 'ghost'" in missing.message


def test_a_cycle_written_under_the_schemas_key_is_found() -> None:
    tasks = [
        {"taskId": "a", "dependencies": ["b"]},
        {"taskId": "b", "dependencies": ["a"]},
    ]

    assert sorted(detect_circular_dependencies(tasks)) != []


def test_an_export_refuses_a_missing_upstream_written_under_the_schemas_key() -> None:
    contract = {"orchestration": {"tasks": [_task("a"), _task("b", dependencies=["ghost"])]}}

    with pytest.raises(ValueError, match="'b' depends on non-existent task 'ghost'"):
        validate_contract_for_export(contract)


def test_the_generic_dependency_code_wires_the_schemas_key() -> None:
    tasks = [{"taskId": "a"}, {"taskId": "b", "dependencies": ["a"]}]

    assert generate_task_dependencies_code(tasks) == "# Task dependencies\na >> b"


# ── The AWS planner reads them too ──────────────────────────────────────


def _aws_tasks(key: str) -> List[Dict[str, Any]]:
    return [
        {"taskId": "a", "type": "provider_action", "action": "aws.s3.ensure_bucket"},
        {
            "taskId": "b",
            "type": "provider_action",
            "action": "aws.glue.ensure_database",
            key: ["a"],
        },
    ]


@pytest.mark.parametrize("key", ["dependsOn", "dependencies"])
def test_the_aws_planner_orders_and_validates_by_either_key(key: str) -> None:
    from fluid_build.providers.aws.plan.orchestration import (
        OrchestrationError,
        OrchestrationPlanner,
    )

    planner = OrchestrationPlanner("123456789012", "us-east-1")
    tasks = _aws_tasks(key)

    assert planner.get_execution_order(tasks) == ["a", "b"]
    tasks[1][key] = ["ghost"]
    with pytest.raises(OrchestrationError, match="non-existent task 'ghost'"):
        planner._validate_dependencies(tasks)
    tasks[0][key] = ["b"]
    tasks[1][key] = ["a"]
    with pytest.raises(OrchestrationError):
        planner._validate_dependencies(tasks)


def test_the_aws_planner_records_the_schemas_key_as_the_actions_dependencies() -> None:
    from fluid_build.providers.aws.plan.orchestration import OrchestrationPlanner

    planner = OrchestrationPlanner("123456789012", "us-east-1")
    contract = {"id": "orders", "orchestration": {"engine": "airflow"}}
    action = planner._task_to_action(_aws_tasks("dependencies")[1], contract)

    assert action["orchestration"]["depends_on"] == ["a"]


def test_the_aws_workflow_lambda_carries_the_schemas_key_as_its_edges() -> None:
    import ast
    import json
    import re

    from fluid_build.providers.aws.plan.schedule import SchedulePlanner

    planner = SchedulePlanner("123456789012", "us-east-1")
    orchestration = {"tasks": _aws_tasks("dependencies")}
    code = planner._generate_workflow_lambda_code({"id": "orders"}, orchestration)["ZipFile"]

    (literal,) = re.findall(r"TASKS = json.loads\((.*)\)\n", code)
    tasks = json.loads(ast.literal_eval(literal))  # the repr() literal the generator wrote
    assert [t["dependsOn"] for t in tasks] == [[], ["a"]]
