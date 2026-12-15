# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate schedule`` writes no DAG for a build nothing schedules, and says so.

A build whose ``execution.trigger.type`` is ``manual`` (10 of the 13 shipped templates), ``event``
or ``timetable`` is started by a person, another system or a timetable, never by a cron of
forge's. The synthesized default used to give every such build a nightly task (``0 2 * * *``), so
the DAG ran every night and, for a provider with no operator, only logged the action.

A task type the Airflow renderer cannot make an operator of used to be dropped, which left a DAG
with the tasks that happened to be ``provider_action`` (or none) and exit 0.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import generate_schedule
from fluid_build.schedulers.synthesis import synthesize_orchestration_from_builds

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.generate_schedule_manual_builds")
CONTRACT = "contract.fluid.yaml"


def _build(build_id: str, trigger: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "id": build_id,
        "engine": "sql",
        "properties": {"sql": f"SELECT '{build_id}'"},
        "outputs": [build_id],
    }
    if trigger is not None:
        build["execution"] = {"trigger": trigger}
    return build


def _contract(builds: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bronze.orders",
        "name": "Orders",
        "provider": "local",
        "builds": builds,
        "exposes": [
            {"exposeId": b["id"], "kind": "table", "binding": {"platform": "local"}} for b in builds
        ],
        **extra,
    }


def _generate(
    root: Path, monkeypatch: pytest.MonkeyPatch, contract: Dict[str, Any], *argv: str
) -> int:
    (root / CONTRACT).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    parser = argparse.ArgumentParser()
    generate_schedule.register_subcommand(parser.add_subparsers())
    monkeypatch.chdir(root)
    return generate_schedule.run(parser.parse_args(["schedule", CONTRACT, "-o", "out", *argv]), LOG)


def _words(capsys: pytest.CaptureFixture) -> str:
    return " ".join(capsys.readouterr().out.split())


# ── Nothing starts the build: no DAG, exit 0, the reason ────────────────


@pytest.mark.parametrize(
    "argv, extra",
    [
        pytest.param(("--scheduler", "airflow"), {}, id="scheduler-flag"),
        pytest.param((), {}, id="no-scheduler-at-all"),
        pytest.param((), {"orchestration": {"engine": "airflow"}}, id="engine-only-orchestration"),
    ],
)
def test_a_contract_of_manual_builds_writes_no_dag_and_says_why(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    argv: tuple,
    extra: Dict[str, Any],
) -> None:
    contract = _contract([_build("load_orders", {"type": "manual"})], **extra)

    assert _generate(tmp_path, monkeypatch, contract, *argv) == 0

    out = _words(capsys)
    assert "No build needs a DAG" in out
    assert "load_orders" in out and "manual" in out
    assert "No files written" in out
    assert "No scheduler engine specified" not in out
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("trigger", ["event", "timetable"])
def test_event_and_timetable_builds_get_no_nightly_dag_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, trigger: str
) -> None:
    contract = _contract([_build("load_orders", {"type": trigger})])

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "airflow") == 0

    out = _words(capsys)
    assert "No build needs a DAG" in out and f"trigger.type: {trigger}" in out
    assert not (tmp_path / "out").exists()


def test_a_manual_build_beside_a_stream_is_named_with_the_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract(
        [_build("by_hand", {"type": "manual"}), _build("always_on", {"type": "continuous"})]
    )

    assert _generate(tmp_path, monkeypatch, contract) == 0

    out = _words(capsys)
    assert "by_hand" in out and "always_on" in out
    assert not (tmp_path / "out").exists()


def test_the_unknown_scheduler_is_still_reported_for_a_contract_of_manual_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract([_build("load_orders", {"type": "manual"})])

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "nope") == 1

    assert "No scheduler available for 'nope'" in _words(capsys)


# ── The synthesized default never reaches a build nothing schedules ─────


@pytest.mark.parametrize("kind", ["manual", "event", "timetable"])
def test_synthesis_leaves_out_a_build_started_elsewhere(kind: str) -> None:
    contract = _contract([_build("kept"), _build("held", {"type": kind}), _build("later")])

    tasks = synthesize_orchestration_from_builds(contract, "airflow")["tasks"]

    assert [t["taskId"] for t in tasks] == ["kept", "later"]
    assert tasks[1]["dependsOn"] == ["kept"], "the chain closes over the build that was left out"


def test_synthesis_of_manual_builds_alone_is_empty() -> None:
    contract = _contract([_build("a", {"type": "manual"}), _build("b", {"type": "manual"})])

    assert synthesize_orchestration_from_builds(contract, "airflow") == {}


def test_a_build_with_no_trigger_keeps_the_synthesized_default() -> None:
    """The default stays for a contract that states no trigger: only a declared one opts out."""
    contract = _contract([_build("a"), _build("b", {"type": "schedule", "schedule": "@hourly"})])

    tasks = synthesize_orchestration_from_builds(contract, "airflow")["tasks"]

    assert [t["taskId"] for t in tasks] == ["a", "b"]


def test_the_dag_names_the_manual_build_it_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setenv("FLUID_AIRFLOW_ALLOW_UNMAPPED", "1")
    contract = _contract([_build("nightly"), _build("by_hand", {"type": "manual"})])

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "airflow") == 0

    dag = next((tmp_path / "out").glob("*_dag.py")).read_text(encoding="utf-8")
    assert "nightly" in dag and "by_hand" not in dag
    out = _words(capsys)
    assert "by_hand" in out and "manual" in out and "not in the DAG" in out


def test_a_manual_build_that_names_another_engine_still_needs_no_dag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """``execution.orchestration.engine`` says who would run a build that has a schedule; a
    build nothing schedules has none to hand to any engine."""
    build = _build("load_orders", {"type": "manual"})
    build["execution"]["orchestration"] = {"engine": "none"}

    assert _generate(tmp_path, monkeypatch, _contract([build]), "--scheduler", "airflow") == 0

    assert "No build needs a DAG" in _words(capsys)
    assert not (tmp_path / "out").exists()


def test_a_manual_build_needs_no_dag_from_any_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract([_build("load_orders", {"type": "event"})])

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "dagster") == 0

    assert "No build needs a DAG" in _words(capsys)


@pytest.mark.parametrize("kind", ["cron", "Schedule", "nightly"])
def test_a_trigger_type_the_synthesis_does_not_know_is_not_swallowed(kind: str) -> None:
    """Only a ``manual``, ``event`` or ``timetable`` trigger says nothing schedules the build:
    any other word goes on as it did, to the renderer that reads it."""
    from fluid_build.schedulers.airflow import fluid_apply

    contract = _contract([_build("a", {"type": kind, "schedule": "0 1 * * *"})])

    assert fluid_apply.nothing_to_schedule(contract) == []
    tasks = synthesize_orchestration_from_builds(contract, "airflow")["tasks"]
    assert [t["taskId"] for t in tasks] == ["a"]


@pytest.mark.parametrize("spelling", ["manual", "Manual", " MANUAL "])
def test_the_trigger_type_is_read_the_same_everywhere(spelling: str) -> None:
    from fluid_build.schedulers.airflow import fluid_apply

    contract = _contract([_build("a", {"type": spelling})])

    assert fluid_apply.nothing_to_schedule(contract)
    assert synthesize_orchestration_from_builds(contract, "airflow") == {}


def test_the_flags_that_had_no_dag_to_apply_to_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract([_build("load_orders", {"type": "manual"})])

    assert (
        _generate(
            tmp_path,
            monkeypatch,
            contract,
            "--scheduler",
            "airflow",
            "--schedule",
            "0 5 * * *",
            "--dag-id",
            "orders",
        )
        == 0
    )

    assert "--schedule and --dag-id not used" in _words(capsys)


def test_the_left_out_note_is_not_printed_when_no_dag_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract([_build("nightly"), _build("by_hand", {"type": "manual"})])

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "composer") == 1

    out = _words(capsys)
    assert "No scheduler available for 'composer'" in out
    assert "not in the DAG" not in out


# ── Tasks the renderer cannot make an operator of are named, not dropped ─


def _tasks_contract(tasks: List[Dict[str, Any]]) -> Dict[str, Any]:
    return _contract(
        [_build("load_orders", {"type": "manual"})],
        orchestration={"engine": "airflow", "schedule": "0 3 * * *", "tasks": tasks},
    )


BASH_AND_PYTHON = [
    {"taskId": "say_hello", "type": "bash", "params": {"command": "echo hello"}},
    {
        "taskId": "score",
        "type": "python",
        "params": {"callable": "score_customers"},
        "dependencies": ["say_hello"],
    },
]


def test_bash_and_python_tasks_are_refused_naming_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        code = _generate(tmp_path, monkeypatch, _tasks_contract(BASH_AND_PYTHON))

    assert code != 0
    text = " ".join(caplog.text.split())
    assert "say_hello" in text and "'bash'" in text
    assert "score" in text and "'python'" in text
    assert not (tmp_path / "out").exists()


def test_an_unrenderable_task_beside_a_provider_action_is_not_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The DAG used to be written with the provider task alone and exit 0: the contract's other
    task never ran."""
    monkeypatch.setenv("FLUID_AIRFLOW_ALLOW_UNMAPPED", "1")
    tasks = [
        {"taskId": "load", "type": "provider_action", "action": "local.duckdb.query", "params": {}},
        {"taskId": "tell_team", "type": "email", "params": {"to": "team@example.org"}},
    ]
    with caplog.at_level(logging.ERROR):
        code = _generate(tmp_path, monkeypatch, _tasks_contract(tasks))

    assert code != 0
    assert "tell_team" in caplog.text and "'email'" in caplog.text
    assert not (tmp_path / "out").exists()


def test_a_task_with_no_type_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        code = _generate(tmp_path, monkeypatch, _tasks_contract([{"taskId": "mystery"}]))

    assert code != 0
    assert "mystery" in caplog.text


def test_provider_action_tasks_still_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FLUID_AIRFLOW_ALLOW_UNMAPPED", "1")
    tasks = [
        {"taskId": "first", "type": "provider_action", "action": "local.duckdb.query"},
        {
            "taskId": "second",
            "type": "provider_action",
            "action": "local.duckdb.query",
            "dependsOn": ["first"],
        },
    ]

    assert _generate(tmp_path, monkeypatch, _tasks_contract(tasks)) == 0

    dag = next((tmp_path / "out").glob("*_dag.py")).read_text(encoding="utf-8")
    assert "first >> second" in dag


# ── Stage 3 follows the same rule ───────────────────────────────────────


def test_stage_3_writes_no_schedule_for_manual_builds_that_name_an_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.forge.core import artifact_fanout

    contract = _contract(
        [_build("load_orders", {"type": "manual"})], orchestration={"engine": "airflow"}
    )
    (tmp_path / CONTRACT).write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    files = artifact_fanout._emit_schedule(
        tmp_path / CONTRACT, tmp_path / "artifacts" / "schedule", LOG, contract=contract
    )

    assert files == []
    assert not (tmp_path / "artifacts" / "schedule").exists()


def test_a_manual_build_left_out_of_the_apply_dags_is_named_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract(
        [
            _build("by_hand", {"type": "manual"}),
            _build("nightly", {"type": "schedule", "schedule": "0 3 * * *"}),
        ]
    )

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "airflow") == 0

    assert [p.name for p in (tmp_path / "out").iterdir()] == ["nightly_dag.py"]
    out = _words(capsys)
    assert "by_hand is not in the DAG" in out and "manual" in out


def test_scaffold_composer_follows_the_same_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import scaffold_composer

    held = _contract([_build("by_hand", {"type": "manual", "cron": "0 5 * * 1"})])
    (tmp_path / CONTRACT).write_text(yaml.safe_dump(held, sort_keys=False), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(contract=CONTRACT, out_dir=str(tmp_path / "composer"), env=None)

    assert scaffold_composer.run(args, LOG) == 0

    assert "No build needs a DAG" in _words(capsys)
    assert not (tmp_path / "composer").exists()
    assert (
        scaffold_composer._extract_cron(
            _contract(
                [
                    _build("a", {"type": "manual", "cron": "0 5 * * 1"}),
                    _build("b", {"type": "schedule", "cron": "0 3 * * *"}),
                ]
            )
        )
        == "0 3 * * *"
    )


def test_a_build_id_that_looks_like_markup_is_printed_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    contract = _contract([_build("[link=http://example.org]by_hand[/link]", {"type": "manual"})])

    assert _generate(tmp_path, monkeypatch, contract, "--scheduler", "airflow") == 0

    assert "[link=http://example.org]by_hand[/link]" in _words(capsys)
