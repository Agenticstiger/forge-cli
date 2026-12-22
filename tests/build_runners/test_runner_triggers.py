# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` runs a build whatever its ``execution.trigger.type``.

``fluid generate schedule`` renders a DAG whose task is ``fluid apply --build-id
<id>`` for ``schedule``, ``dataset`` and ``schedule_and_dataset`` builds, and an
event or another scheduler starts the other types the schema allows. The dbt and
python runners run a build of every such type once when apply asks
(``force_run``), and leave it to what starts it otherwise, preparing nothing.
``manual`` keeps its iterations; ``continuous`` stays refused; a type the schema
does not name, a non-string one included, is an error naming the ones it does.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.build_runners import base as build_base
from fluid_build.build_runners.dbt import runner as dbt_runner
from fluid_build.build_runners.python import runner as python_runner
from fluid_build.util.contract import SCHEDULER_TRIGGER_TYPES, trigger_type_of

pytestmark = [pytest.mark.unit]

SCHEMA = Path(__file__).resolve().parents[2] / "fluid_build" / "schemas" / "fluid-schema-0.7.7.json"


def _out(capsys: pytest.CaptureFixture) -> str:
    """Captured output with Rich's line wrapping undone."""
    return " ".join(capsys.readouterr().out.split())


def _build(trigger: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": "hourly-marts", "engine": "dbt-duckdb", "execution": {"trigger": trigger}}


@pytest.fixture
def dbt_runs(monkeypatch: pytest.MonkeyPatch) -> List[List[str]]:
    """Every dbt command the runner starts; nothing real runs."""
    runs: List[List[str]] = []

    def _run(cmd: List[str], **_kwargs: Any) -> Any:
        runs.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(dbt_runner, "_load_dbt_project_config", lambda *_a: {})
    monkeypatch.setattr(dbt_runner, "resolve_dbt_profiles_dir", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(dbt_runner, "build_dbt_command", lambda *_a, **_k: ["dbt", "build"])
    monkeypatch.setattr(dbt_runner, "_persist_dbt_run_record", lambda *_a, **_k: None)
    monkeypatch.setattr(dbt_runner.subprocess, "run", _run)
    return runs


@pytest.fixture
def script(tmp_path: Path) -> Path:
    path = tmp_path / "ingest.py"
    path.write_text("print('ran')\n", encoding="utf-8")
    return path


def test_the_set_is_every_schema_type_but_manual_and_continuous() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    types = set(schema["$defs"]["trigger"]["properties"]["type"]["enum"])
    assert SCHEDULER_TRIGGER_TYPES == types - {"manual", "continuous"}


@pytest.mark.parametrize(
    "trigger, expected",
    [
        ({}, "manual"),
        ({"type": " Dataset "}, "dataset"),
        ({"type": None}, "manual"),
        ({"type": 5}, "5"),
        ({"type": ["schedule"]}, "['schedule']"),
        ({"type": ""}, ""),
    ],
)
def test_the_type_is_read_lower_cased(trigger: Dict[str, Any], expected: str) -> None:
    assert trigger_type_of({"execution": {"trigger": trigger}}) == expected


class TestDbtRunner:
    @pytest.mark.parametrize("kind", sorted(SCHEDULER_TRIGGER_TYPES))
    def test_apply_runs_a_scheduled_build_once(
        self, kind: str, tmp_path: Path, dbt_runs: List[List[str]], capsys
    ) -> None:
        trigger = {"type": kind, "cron": "0 * * * *", "iterations": 5}
        rc = dbt_runner.execute_dbt_build(
            _build(trigger), tmp_path, tmp_path, delay=0, force_run=True
        )
        assert rc == 0
        assert dbt_runs == [["dbt", "build"]]
        out = _out(capsys)
        assert f"Trigger: {kind} (manual apply override)" in out
        assert "Unknown trigger type" not in out

    @pytest.mark.parametrize("kind", ["schedule_and_dataset", "dataset", "event"])
    def test_without_apply_its_scheduler_runs_it(
        self, kind: str, tmp_path: Path, dbt_runs: List[List[str]], capsys
    ) -> None:
        rc = dbt_runner.execute_dbt_build(_build({"type": kind}), tmp_path, tmp_path, delay=0)
        assert rc == 0
        assert dbt_runs == []
        assert f"a scheduler or an event starts a trigger.type {kind} build" in _out(capsys)

    def test_a_build_left_to_its_scheduler_is_not_prepared(
        self, tmp_path: Path, dbt_runs: List[List[str]], monkeypatch
    ) -> None:
        def _not_prepared(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("a build left to its scheduler needs no profile")

        monkeypatch.setattr(dbt_runner, "resolve_dbt_profiles_dir", _not_prepared)
        rc = dbt_runner.execute_dbt_build(_build({"type": "dataset"}), tmp_path, tmp_path)
        assert rc == 0
        assert dbt_runs == []

    @pytest.mark.parametrize("kind", [5, ["schedule"], ""])
    def test_a_type_that_is_no_name_is_refused(
        self, kind: Any, tmp_path: Path, dbt_runs: List[List[str]], capsys
    ) -> None:
        rc = dbt_runner.execute_dbt_build(
            _build({"type": kind}), tmp_path, tmp_path, force_run=True
        )
        assert rc == 1
        assert dbt_runs == []
        assert "Unknown trigger type" in _out(capsys)

    @pytest.mark.parametrize("trigger", [None, "manual"])
    def test_a_trigger_that_is_no_mapping_runs_as_manual(
        self, trigger: Any, tmp_path: Path, dbt_runs: List[List[str]]
    ) -> None:
        build = {"id": "b", "engine": "dbt-duckdb", "execution": {"trigger": trigger}}
        assert dbt_runner.execute_dbt_build(build, tmp_path, tmp_path, delay=0) == 0
        assert dbt_runs == [["dbt", "build"]]

    def test_manual_keeps_its_iterations(self, tmp_path: Path, dbt_runs: List[List[str]]) -> None:
        build = _build({"type": "manual", "iterations": 2, "delaySeconds": 0})
        assert dbt_runner.execute_dbt_build(build, tmp_path, tmp_path, force_run=True) == 0
        assert len(dbt_runs) == 2

    def test_a_type_the_schema_does_not_name_is_an_error(
        self, tmp_path: Path, dbt_runs: List[List[str]], capsys
    ) -> None:
        rc = dbt_runner.execute_dbt_build(
            _build({"type": "nightly"}), tmp_path, tmp_path, force_run=True
        )
        assert rc == 1
        assert dbt_runs == []
        out = _out(capsys)
        assert "Unknown trigger type: nightly" in out
        assert "schedule_and_dataset" in out


class TestPythonRunner:
    @pytest.mark.parametrize("kind", ["schedule_and_dataset", "dataset", "timetable"])
    def test_apply_runs_a_scheduled_build_once(
        self, kind: str, tmp_path: Path, script: Path, monkeypatch, capsys
    ) -> None:
        runs: List[List[str]] = []

        def _run(cmd: List[str], **_kwargs: Any) -> Any:
            runs.append(cmd)
            return SimpleNamespace(returncode=0, stdout="ran\n", stderr="")

        monkeypatch.setattr(python_runner.subprocess, "run", _run)
        build = {"id": "py", "execution": {"trigger": {"type": kind, "iterations": 3}}}
        rc = python_runner.execute_build(build, script, tmp_path, delay=0, force_run=True)
        assert rc == 0
        assert len(runs) == 1
        assert f"Trigger: {kind} (manual apply override)" in _out(capsys)

    def test_without_apply_its_scheduler_runs_it(
        self, tmp_path: Path, script: Path, monkeypatch, capsys
    ) -> None:
        def _not_run(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("a build its scheduler starts must not run here")

        monkeypatch.setattr(python_runner.subprocess, "run", _not_run)
        build = {"id": "py", "execution": {"trigger": {"type": "event"}}}
        assert python_runner.execute_build(build, script, tmp_path) == 0
        assert "a scheduler or an event starts a trigger.type event build" in _out(capsys)


#: Contract text a line quotes: bracketed words, a lone closing tag, a link escape sequence.
_CONTRACT_TEXT = ["[bold]x[/]", "[/]", "a\x1b]8;;https://example.org\x07link"]


def _as_shown(text: str) -> str:
    """``text`` as the build output shows it: control characters spelled, nothing parsed."""
    return text.encode("unicode_escape").decode()


def _shown(capsys: pytest.CaptureFixture) -> str:
    """The captured output with whitespace dropped (a long path folds at any column); it
    holds no control character."""
    out = capsys.readouterr().out
    assert "\x1b" not in out
    return "".join(out.split())


@pytest.mark.parametrize("text", _CONTRACT_TEXT)
def test_a_trigger_type_is_printed_as_written(
    text: str, tmp_path: Path, dbt_runs: List[List[str]], script: Path, capsys
) -> None:
    refused = [
        dbt_runner.execute_dbt_build(_build({"type": text}), tmp_path, tmp_path, force_run=True),
        python_runner.execute_build(
            {"id": "py", "execution": {"trigger": {"type": text}}}, script, tmp_path, force_run=True
        ),
    ]
    assert refused == [1, 1]
    shown = _shown(capsys)
    assert shown.count(f"Trigger:{_as_shown(text)}") == 2
    assert shown.count(f"Unknowntriggertype:{_as_shown(text)}") == 2


@pytest.mark.parametrize("text", _CONTRACT_TEXT)
def test_the_dbt_runner_prints_names_paths_and_commands_as_written(
    text: str, tmp_path: Path, dbt_runs: List[List[str]], monkeypatch, capsys
) -> None:
    project = tmp_path / text.replace("/", "_")
    project.mkdir()
    monkeypatch.setattr(dbt_runner, "build_dbt_command", lambda *_a, **_k: ["dbt", "--m", text])
    build = {"id": text, "engine": "dbt-duckdb", "execution": {"trigger": {"type": "manual"}}}
    assert dbt_runner.execute_dbt_build(build, project, tmp_path, delay=0) == 0
    shown = _shown(capsys)
    assert f"Build:{_as_shown(text)}" in shown
    assert f"dbtproject:{_as_shown(str(project))}" in shown
    assert f"--m{_as_shown(text)}" in shown
    assert f"ExecutionSummaryfor{_as_shown(text)}:" in shown


@pytest.mark.parametrize("text", _CONTRACT_TEXT)
def test_the_python_runner_prints_names_and_paths_as_written(
    text: str, tmp_path: Path, monkeypatch, capsys
) -> None:
    folder = tmp_path / text.replace("/", "_")
    folder.mkdir()
    path = folder / "ingest.py"
    path.write_text("print('ran')\n", encoding="utf-8")
    monkeypatch.setattr(
        python_runner.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    build = {"id": text, "execution": {"trigger": {"type": "manual"}}}
    assert python_runner.execute_build(build, path, tmp_path, delay=0) == 0
    shown = _shown(capsys)
    assert f"Build:{_as_shown(text)}" in shown
    assert f"Script:{_as_shown(str(path))}" in shown
    assert f"ExecutionSummaryfor{_as_shown(text)}:" in shown


@pytest.mark.parametrize("text", _CONTRACT_TEXT)
def test_a_cron_and_an_unknown_type_are_printed_as_written(text: str, capsys) -> None:
    assert build_base.leave_to_its_scheduler("b", "schedule", text) == 0
    assert build_base.unknown_trigger(text) == 1
    shown = _shown(capsys)
    assert f"Cron:{_as_shown(text)}" in shown
    assert f"Unknowntriggertype:{_as_shown(text)}" in shown


def test_a_credential_in_a_printed_trigger_type_stays_masked(capsys) -> None:
    build_base.unknown_trigger("password=hunter2hunter2")
    assert "hunter2hunter2" not in capsys.readouterr().out


def test_plain_text_prints_as_before(tmp_path: Path, dbt_runs: List[List[str]], capsys) -> None:
    assert dbt_runner.execute_dbt_build(_build({"type": "manual"}), tmp_path, tmp_path) == 0
    out = capsys.readouterr().out
    assert "📋 Build: hourly-marts\n" in out
    assert "   Trigger: manual\n" in out
    assert f"dbtproject:{tmp_path}" in "".join(out.split())


@pytest.mark.parametrize("model", ["[bold]x[/]", "[/]", "a\x1b[31mb\x07c"])
def test_a_script_that_is_not_found_is_named_as_written(
    model: str, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text("id: p\n", encoding="utf-8")
    build = {"id": "py", "properties": {"model": model}}
    args = argparse.Namespace(
        contract=str(contract),
        build_id=None,
        dry_run=False,
        fail_fast=False,
        delay=0,
        no_output=True,
        sample_rows=None,
        env=None,
        mode="amend-and-build",
        allow_skipped_builds=False,
    )
    build_base.run_builds_from_args(
        args, logging.getLogger("test"), force_run=True, contract={"id": "p", "builds": [build]}
    )
    assert f"Scriptnotfound:{_as_shown(str(tmp_path / (model + '.py')))}" in _shown(capsys)


def test_the_output_of_a_failed_child_is_printed_as_written(
    tmp_path: Path, dbt_runs: List[List[str]], script: Path, monkeypatch, capsys
) -> None:
    failed = SimpleNamespace(returncode=1, stdout="a[bold]b[/]", stderr="x[/]y")
    for runner in (dbt_runner, python_runner):
        monkeypatch.setattr(runner.subprocess, "run", lambda *_a, **_k: failed)
    dbt = dbt_runner.execute_dbt_build(
        _build({"type": "manual"}), tmp_path, tmp_path, delay=0, no_output=True
    )
    py = python_runner.execute_build(
        {"id": "py", "execution": {"trigger": {"type": "manual"}}},
        script,
        tmp_path,
        delay=0,
        no_output=True,
    )
    assert (dbt, py) == (1, 1)
    shown = _shown(capsys)
    assert "dbtoutput:a[bold]b[/]" in shown
    assert shown.count("x[/]y") == 2


@pytest.mark.parametrize("separator", ["\n", "\r", "\r\n"])
def test_a_line_break_in_a_field_does_not_start_a_line_of_its_own(
    separator: str, tmp_path: Path, dbt_runs: List[List[str]], script: Path, monkeypatch, capsys
) -> None:
    fake = f"{separator}   ✅ successful: 1"
    monkeypatch.setattr(dbt_runner, "build_dbt_command", lambda *_a, **_k: ["dbt", fake])
    dbt_build = {
        "id": f"b{fake}",
        "engine": "dbt-duckdb",
        "execution": {"trigger": {"type": "x" + fake}},
    }
    py_build = {"id": f"p{fake}", "execution": {"trigger": {"type": "manual"}}}
    assert dbt_runner.execute_dbt_build(dbt_build, tmp_path, tmp_path, force_run=True) == 1
    dbt_runner.execute_dbt_build({**dbt_build, "execution": {}}, tmp_path, tmp_path, delay=0)
    python_runner.execute_build(py_build, script, tmp_path, delay=0, force_run=True)
    lines = [line.strip() for line in capsys.readouterr().out.splitlines()]
    assert not [line for line in lines if line.startswith("✅ successful")]
    assert any("\\n" in line or "\\r" in line for line in lines)


@pytest.mark.parametrize("text", _CONTRACT_TEXT)
def test_a_dry_run_prints_its_iterations_as_written(
    text: str, tmp_path: Path, dbt_runs: List[List[str]], script: Path, capsys
) -> None:
    trigger = {"type": "manual", "iterations": text}
    assert dbt_runner.execute_dbt_build(_build(trigger), tmp_path, tmp_path, dry_run=True) == 0
    build = {"id": "py", "execution": {"trigger": trigger}}
    assert python_runner.execute_build(build, script, tmp_path, dry_run=True) == 0
    assert _shown(capsys).count(f"Iterations:{_as_shown(text)}") == 2


def test_a_databricks_run_line_is_printed_as_written(capsys: pytest.CaptureFixture) -> None:
    from fluid_build.build_runners import _databricks_job_run

    _databricks_job_run._say("job a[bold]x[/] \x1b]8;;https://example.org\x07y")
    assert "joba[bold]x[/]\\x1b]8;;https://example.org\\x07y" in _shown(capsys)


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("key", ["password", "token"])
def test_a_secret_split_by_a_line_break_stays_masked(
    key: str, separator: str, tmp_path: Path, dbt_runs: List[List[str]], script: Path, capsys
) -> None:
    text = f"{key}{separator}=secretvalue12"
    dbt_runner.execute_dbt_build(_build({"type": text}), tmp_path, tmp_path, force_run=True)
    python_runner.execute_build(
        {"id": text, "execution": {"trigger": {"type": text}}}, script, tmp_path, force_run=True
    )
    assert "secretvalue12" not in capsys.readouterr().out
