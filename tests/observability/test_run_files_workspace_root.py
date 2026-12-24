# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a run keeps goes under the folder ``FLUID_WORKSPACE_ROOT`` names, not the working one.

``paths.workspace_root()`` documents the variable as where ``.fluid/`` lives. The run id, the
checkpoints and the files of an agent run ignored it, so two tenants with a folder each shared
both when they ran from one working directory.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest
import yaml

from fluid_build.cli import forge_ai, forge_data_model, main
from fluid_build.copilot import enrichment
from fluid_build.copilot.checkpoint import FileCheckpointStore, reset_default_saver
from fluid_build.observability.run_id import (
    RUN_ID_ENV_VAR,
    SCHEDULER_RUN_ID_ENV,
    clear_run_id,
    get_or_create_run_id,
)
from fluid_build.output_ports.mcp.server import _get_run_id

pytestmark = pytest.mark.unit


@pytest.fixture
def started_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "started-in"
    folder.mkdir()
    reset_default_saver()
    monkeypatch.chdir(folder)
    for name in (RUN_ID_ENV_VAR, SCHEDULER_RUN_ID_ENV, "AIRFLOW_CTX_DAG_RUN_ID"):
        monkeypatch.delenv(name, raising=False)
    return folder


@pytest.fixture
def workspace(started_in: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "reading-room"
    monkeypatch.setenv("FLUID_WORKSPACE_ROOT", str(folder))
    return folder


def _files(folder: Path) -> List[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


def test_the_run_id_is_kept_in_the_workspace(started_in: Path, workspace: Path) -> None:
    run_id = _get_run_id()

    assert (workspace / ".fluid" / "run-id.txt").read_text(encoding="utf-8").strip() == run_id
    assert get_or_create_run_id() == run_id
    assert _files(started_in) == []

    clear_run_id()

    assert _files(workspace) == []


def test_two_workspaces_have_two_run_ids(
    started_in: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = []
    for name in ("gym", "garden"):
        monkeypatch.setenv("FLUID_WORKSPACE_ROOT", str(tmp_path / name))
        ids.append(get_or_create_run_id())

    assert len(set(ids)) == 2


def test_without_the_variable_the_working_directory_is_the_workspace(
    started_in: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FLUID_WORKSPACE_ROOT", raising=False)

    run_id = get_or_create_run_id()

    assert _files(started_in) == [".fluid/run-id.txt"]
    assert (started_in / ".fluid" / "run-id.txt").read_text(encoding="utf-8").strip() == run_id


def test_a_folder_that_is_named_wins(started_in: Path, workspace: Path, tmp_path: Path) -> None:
    named = tmp_path / "named"

    get_or_create_run_id(named)

    assert _files(named) == [".fluid/run-id.txt"]
    assert not workspace.exists()


def test_an_agent_run_is_written_in_the_workspace(started_in: Path, workspace: Path) -> None:
    store = FileCheckpointStore()
    assert store._agents_root() == workspace.resolve() / ".fluid" / "agents"
    enrichment._persist_artifacts(
        {"dbt_tests": {"version": 2}}, run_id="shelfrun0001", workspace_root=None
    )

    assert (workspace / ".fluid" / "agents" / "shelfrun0001").is_dir()
    assert _files(started_in) == []


def test_the_receipt_and_the_draft_of_a_forge_run_go_to_the_workspace(
    started_in: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    request = forge_ai.AuthoringRequest(
        intent="loans",
        workspace=started_in,
        contract_path=started_in / "contract.fluid.yaml",
    )

    draft = forge_ai._save_draft(request, "kind: DataProduct\n")
    forge_ai._write_receipt(
        request, SimpleNamespace(provider="anthropic", model="m"), 0.0, tokens=None, kept=False
    )

    run = workspace / ".fluid" / "agents" / request.run_id
    assert draft == run / "contract.draft.yaml" and draft.is_file()
    assert (run / "cost.json").is_file()
    assert _files(started_in) == []

    assert main(["stats", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runs_count"] == 1

    for root, listed in (([], True), (["--root", str(started_in)], False)):
        reset_default_saver()  # one process runs one command
        assert main(["agents", "list", "--json", *root]) == 0
        assert (request.run_id in capsys.readouterr().out) is listed


def test_the_receipt_of_a_data_model_goes_to_the_workspace(
    started_in: Path, workspace: Path, tmp_path: Path
) -> None:
    forge_data_model._persist_run_cost_receipt(
        session=SimpleNamespace(run_id="shelfrun0002", workspace_root=tmp_path / "beside"),
        output_path=tmp_path / "beside" / "model.yaml",
        wall_clock_seconds=1.0,
        logger=logging.getLogger("test"),
    )

    assert (workspace / ".fluid" / "agents" / "shelfrun0002" / "cost.json").is_file()
    assert not (tmp_path / "beside").exists()


def test_an_apply_writes_nothing_where_it_was_started(
    started_in: Path, workspace: Path, tmp_path: Path
) -> None:
    contract = tmp_path / "library" / "contract.fluid.yaml"
    contract.parent.mkdir()
    contract.write_text(
        yaml.safe_dump(
            {
                "fluidVersion": "0.7.6",
                "kind": "DataProduct",
                "id": "library.loans",
                "name": "Library loans",
                "description": "Book loans of a public library.",
                "domain": "library",
                "metadata": {"layer": "Bronze", "owner": {"team": "circulation"}},
                "builds": [
                    {
                        "id": "load_loans",
                        "pattern": "embedded-logic",
                        "engine": "sql",
                        "properties": {"sql": "SELECT 'l1' AS loan_id"},
                        "outputs": ["loans"],
                        "execution": {
                            "trigger": {"type": "manual"},
                            "runtime": {"platform": "local"},
                        },
                    }
                ],
                "exposes": [
                    {
                        "exposeId": "loans",
                        "kind": "table",
                        "binding": {
                            "platform": "local",
                            "format": "csv",
                            "location": {"path": "loans.csv"},
                        },
                        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    assert main(["apply", str(contract), "--yes"]) == 0

    assert (workspace / ".fluid" / "run-id.txt").is_file()
    assert _files(started_in) == []
