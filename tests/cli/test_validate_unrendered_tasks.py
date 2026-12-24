# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` warns about an orchestration task the scheduler will refuse to render.

The Airflow, Dagster and Prefect engines render ``provider_action`` tasks only. The schema lists 19 task
types (``bash``, ``python``, ``sensor``, ``fluid_apply``, ``http``, ...), and ``fluid generate
schedule`` refuses a contract that names one of the others, naming the task. ``fluid validate``
used to pass such a contract (exit 0), so the author learned it only when the DAG was generated.
It now says so, as a warning: the contract is valid, and what the scheduler does with it is the
author's to settle.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.cli.validate import _check_orchestration_tasks, _run_contract_rules
from fluid_build.schema_manager import ValidationResult

pytestmark = pytest.mark.unit

EVENT = "contract_unrendered_orchestration_task"

PROVIDER_TASK = {
    "taskId": "make_dataset",
    "type": "provider_action",
    "action": "gcp.bigquery.create_dataset",
    "params": {"dataset_id": "sales"},
}
BASH_TASK = {"taskId": "say_hello", "type": "bash", "params": {"command": "echo hello"}}
PYTHON_TASK = {
    "taskId": "score",
    "type": "python",
    "params": {"callable": "score_customers"},
    "dependencies": ["say_hello"],
}


def _contract(tasks: List[Any], engine: Any = "airflow") -> Dict[str, Any]:
    orchestration: Dict[str, Any] = {"schedule": "0 3 * * *", "tasks": tasks}
    if engine is not None:
        orchestration["engine"] = engine
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gold.orders",
        "name": "Orders",
        "metadata": {"layer": "Gold", "owner": {"team": "dp", "email": "dp@library.example"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {"platform": "local", "format": "csv", "location": {"path": "o.csv"}},
            }
        ],
        "orchestration": orchestration,
    }


def _check(contract: Dict[str, Any]) -> ValidationResult:
    result = ValidationResult(is_valid=True)
    _check_orchestration_tasks(result, contract)
    return result


def _warnings(result: ValidationResult) -> List[str]:
    return [w for w in result.warnings if result.issue_meta.get(w, ("",))[0] == EVENT]


def test_each_task_the_scheduler_refuses_is_a_warning_that_names_it_and_its_type() -> None:
    result = _check(_contract([PROVIDER_TASK, BASH_TASK, PYTHON_TASK]))

    first, second = _warnings(result)
    assert "say_hello" in first and "type 'bash'" in first
    assert "score" in second and "type 'python'" in second
    assert "fluid generate schedule" in first and "refuses" in first
    assert result.errors == [] and result.is_valid is True, "the contract itself is valid"


def test_the_warning_points_at_the_tasks_type() -> None:
    result = _check(_contract([PROVIDER_TASK, BASH_TASK]))

    (warning,) = _warnings(result)
    assert result.issue_meta[warning][0] == EVENT
    assert result.issue_meta[warning][1] == "/orchestration/tasks/1/type"


def test_a_contract_of_provider_actions_only_has_nothing_to_warn_about() -> None:
    assert _warnings(_check(_contract([PROVIDER_TASK]))) == []


def test_a_task_with_no_type_is_named_as_having_none() -> None:
    result = _check(_contract([{"taskId": "mystery"}]))

    (warning,) = _warnings(result)
    assert "mystery" in warning and "no type" in warning


@pytest.mark.parametrize("engine", ["dagster", "prefect"])
def test_every_engine_that_refuses_the_task_has_the_warning(engine: str) -> None:
    (warning,) = _warnings(_check(_contract([BASH_TASK], engine=engine)))
    assert "say_hello" in warning and engine.capitalize() in warning


def test_the_engine_none_renders_nothing_and_has_no_warning() -> None:
    assert _warnings(_check(_contract([BASH_TASK], engine="none"))) == []


def test_a_contract_that_names_no_engine_and_schedules_no_build_has_no_scheduler_to_ask() -> None:
    """``fluid generate schedule`` stops with "No scheduler engine specified" there, so it never
    reaches the renderer's refusal; the author names an engine or passes ``--scheduler``."""
    assert _warnings(_check(_contract([BASH_TASK], engine=None))) == []


def test_a_contract_with_no_engine_and_a_scheduled_build_is_read_as_airflow() -> None:
    """``generate schedule`` defaults the engine to Airflow when a build declares a cron trigger,
    and a contract with hand-declared tasks is then rendered by the renderer that refuses them."""
    contract = _contract([BASH_TASK], engine=None)
    contract["builds"] = [
        {
            "id": "load",
            "engine": "sql",
            "properties": {"sql": "SELECT 1"},
            "outputs": ["orders"],
            "execution": {"trigger": {"type": "schedule", "schedule": "0 3 * * *"}},
        }
    ]

    assert len(_warnings(_check(contract))) == 1


@pytest.mark.parametrize(
    "orchestration",
    [None, "airflow", [], {}, {"engine": "airflow"}, {"engine": "airflow", "tasks": []}],
)
def test_a_contract_with_no_tasks_has_nothing_to_warn_about(orchestration: Any) -> None:
    contract = _contract([])
    contract["orchestration"] = orchestration
    if orchestration is None:
        del contract["orchestration"]

    assert _warnings(_check(contract)) == []


def test_an_engine_that_is_not_a_scheduler_name_is_left_to_generate_schedule() -> None:
    assert _warnings(_check(_contract([BASH_TASK], engine="nonesuch"))) == []
    assert _warnings(_check(_contract([BASH_TASK], engine=7))) == []


def test_a_check_that_cannot_run_says_so_and_does_not_pass_the_contract_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.schedulers.airflow import AirflowScheduler

    def boom(self: Any, contract: Any) -> List[str]:
        raise KeyError("tasks")

    monkeypatch.setattr(AirflowScheduler, "render_refusals", boom)

    result = _check(_contract([BASH_TASK]))

    (error,) = result.errors
    assert "could not run" in error and "KeyError" in error and "NOT checked" in error
    assert result.is_valid is False


def test_the_full_validate_run_reports_it_and_stays_valid() -> None:
    result = ValidationResult(is_valid=True)
    args = SimpleNamespace(verbose=False, quiet=True, strict=False, offline=True)

    _run_contract_rules(
        _contract([PROVIDER_TASK, BASH_TASK]), None, result, args, logging.getLogger("t")
    )

    assert len(_warnings(result)) == 1
    assert not [e for e in result.errors if "say_hello" in e]
