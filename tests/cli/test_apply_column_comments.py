# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The engine writes changed column descriptions, never fails a run for them, and never shows a
live comment."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_column_comments as step
from fluid_build.iac import drift, runner

_LOG = logging.getLogger(__name__)
_OLD = "OLD_GARDEN_TEXT_4j2"
_ADDRESS = "snowflake_table.shelf_CORE_BOOKS"


def _eng(tmp_path: Path, provider: str = "snowflake") -> Any:
    column = {"name": "TITLE", "type": "VARCHAR", "comment": "The title."}
    module = {"resource": {"snowflake_table": {"shelf_CORE_BOOKS": {"column": [column]}}}}
    return SimpleNamespace(
        provider=provider, module=json.dumps(module), workdir=str(tmp_path), env={}
    )


def _state(comment: str) -> List[Dict[str, Any]]:
    values = {
        "database": "SHELF",
        "schema": "CORE",
        "name": "BOOKS",
        "column": [{"name": "TITLE", "comment": comment}],
    }
    return [{"type": "snowflake_table", "name": "shelf_CORE_BOOKS", "values": values}]


@pytest.fixture
def tofu(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    seen: Dict[str, Any] = {"ran": [], "live": _OLD, "writes": True, "folders": []}

    def ran(name: str):
        def command(folder: str, **kwargs: Any) -> Any:
            seen["ran"].append((name, kwargs.get("targets")))
            seen.setdefault("data", {})[name] = kwargs["env"].get("TF_DATA_DIR")
            if name == "init":
                seen["folders"].append(Path(folder))
                seen["document"] = (Path(folder) / "main.tf.json").read_text(encoding="utf-8")
                seen["mode"] = Path(folder).stat().st_mode & 0o777
            return SimpleNamespace(ok=True, stdout=_OLD, stderr=_OLD)

        return command

    for name in ("init", "plan", "apply", "refresh"):
        monkeypatch.setattr(runner, f"tofu_{name}", ran(name))
    monkeypatch.setattr(runner, "tofu_state_resources", lambda *a, **k: _state(seen["live"]))
    monkeypatch.setattr(runner, "tofu_prior_state_resources", lambda *a, **k: _state(seen["live"]))

    def state_list(folder: str, **kwargs: Any) -> List[str]:
        seen.setdefault("data", {})["state list"] = kwargs["env"].get("TF_DATA_DIR")
        return ["snowflake_execute.comments_0"] if seen["writes"] else []

    monkeypatch.setattr(runner, "tofu_state_list", state_list)
    return seen


def test_nothing_runs_when_nothing_differs(tofu, tmp_path):
    tofu["live"] = "The title."
    step.sync(_eng(tmp_path), _LOG)
    assert tofu["ran"] == []


def test_another_provider_reads_nothing(tofu, tmp_path):
    step.sync(_eng(tmp_path, "aws"), _LOG)
    assert tofu["ran"] == []


def test_a_difference_is_written_then_read_again(tofu, tmp_path, capsys):
    step.sync(_eng(tmp_path), _LOG)
    assert tofu["ran"] == [("init", None), ("plan", None), ("apply", None), ("refresh", [_ADDRESS])]
    assert tofu["mode"] == 0o700 and not tofu["folders"][0].exists()
    out = " ".join(capsys.readouterr().out.split())
    assert "column descriptions updated, 1 column of SHELF.CORE.BOOKS: TITLE" in out
    assert _OLD not in out and _OLD not in tofu["document"]
    # The throwaway folder keeps its OpenTofu data inside itself, whatever the run has set;
    # the refresh runs where the apply's own data is.
    inside = str(tofu["folders"][0] / ".terraform")
    assert [tofu["data"][n] for n in ("init", "plan", "apply", "state list")] == [inside] * 4
    assert tofu["data"]["refresh"] != inside
    assert not tofu["folders"][0].is_relative_to(tmp_path)


def test_a_refused_statement_warns_and_the_run_goes_on(tofu, tmp_path, capsys, caplog):
    tofu["writes"] = False
    caplog.set_level(logging.DEBUG)
    step.sync(_eng(tmp_path), _LOG)
    out = " ".join(capsys.readouterr().out.split())
    assert "NOT updated" in out and "OWNERSHIP" in out
    assert 'ALTER TABLE "SHELF"."CORE"."BOOKS"' in out
    assert [name for name, _ in tofu["ran"]] == ["init", "plan", "apply"]
    assert _OLD not in out and _OLD not in caplog.text


@pytest.mark.parametrize("error", [RuntimeError(_OLD), KeyboardInterrupt()])
def test_the_folder_is_removed_when_a_command_breaks(error, tofu, tmp_path, monkeypatch, capsys):
    def broken(*_a: Any, **_k: Any) -> Any:
        raise error

    monkeypatch.setattr(runner, "tofu_apply", broken)
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            step.sync(_eng(tmp_path), _LOG)
    else:
        step.sync(_eng(tmp_path), _LOG)
    assert tofu["folders"] and not tofu["folders"][0].exists()
    assert _OLD not in capsys.readouterr().out


def test_a_preview_names_the_columns_and_writes_nothing(tofu, tmp_path, capsys):
    step.preview(_eng(tmp_path), _LOG)
    out = " ".join(capsys.readouterr().out.split())
    assert "column descriptions to update, 1 column of SHELF.CORE.BOOKS: TITLE" in out
    assert tofu["ran"] == [] and _OLD not in out


def test_the_refresh_is_targeted(monkeypatch):
    seen: Dict[str, Any] = {}
    monkeypatch.setattr(runner, "_run", lambda args, **kwargs: seen.update(args=args))
    runner.tofu_refresh("w", targets=[_ADDRESS], env={})
    assert "-refresh-only" in seen["args"] and f"-target={_ADDRESS}" in seen["args"]


@pytest.mark.parametrize("live, pending", [(_OLD, True), ("The title.", False)])
def test_diff_shows_a_table_whose_comments_differ(live, pending, tmp_path):
    resource = drift.ResourceState(address=_ADDRESS, type="snowflake_table", status="match")
    found = drift.StateDriftReport(status=drift.CHECKED, resources=[resource])
    shown = {"prior_state": {"values": {"root_module": {"resources": _state(live)}}}}
    step.report(found, _eng(tmp_path).module, shown)
    assert (resource.status == drift.PENDING) is pending
    assert ("column comment of TITLE" in resource.human()) is pending
    assert _OLD not in resource.human()


def _shown_with(*columns: Dict[str, Any]) -> Dict[str, Any]:
    state = _state("")
    state[0]["values"]["column"] = list(columns)
    return {"prior_state": {"values": {"root_module": {"resources": state}}}}


@pytest.mark.parametrize("status", [drift.MATCH, drift.PENDING, drift.DRIFT])
def test_diff_lists_a_comment_it_will_write_once(status, tmp_path):
    """A hand edit on a described column is the apply's to write; one on a column with no
    description stays among what the apply leaves."""
    shown = _shown_with({"name": "MARK", "comment": "by hand"}, {"name": "TITLE", "comment": _OLD})
    resource = drift.ResourceState(
        address=_ADDRESS,
        type="snowflake_table",
        status=status,
        actions=["update"] if status == drift.PENDING else [],
        drifted=["comment"] if status == drift.DRIFT else [],
        outside_contract=["column[0].comment", "column[1].comment", "change_tracking"],
    )
    step.report(
        drift.StateDriftReport(status=drift.CHECKED, resources=[resource]),
        _eng(tmp_path).module,
        shown,
    )
    assert resource.outside_contract == ["column[0].comment", "change_tracking"]
    assert "column comment of TITLE" in resource.human()
    assert _OLD not in resource.human()
