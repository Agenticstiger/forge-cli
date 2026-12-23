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
from fluid_build.schedulers import get_scheduler
from fluid_build.schedulers.base import ScheduleIntent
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
        "metadata": {"gcp_project": "library-dev"},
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
