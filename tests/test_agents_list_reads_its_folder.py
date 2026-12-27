# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""`fluid agents list` reads the runs of the folder it is asked for, whatever folder the process
has used before."""

from __future__ import annotations

from pathlib import Path

import pytest

from fluid_build.cli.agents_cmd import collect_runs
from fluid_build.copilot import checkpoint

pytestmark = pytest.mark.unit


def _record(store: checkpoint.CheckpointStore, run_id: str) -> None:
    store.put(run_id, checkpoint.STAGE_NAMES[0], {"name": "library"}, contract_hash="h")


@pytest.mark.parametrize("disabled", [False, True])
def test_two_folders_after_a_third(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, disabled: bool
) -> None:
    monkeypatch.delenv("FLUID_COPILOT_CHECKPOINT", raising=False)
    monkeypatch.setattr(checkpoint, "_DEFAULT_SAVER", None)  # put back after the test
    first, second, third = (tmp_path / name for name in ("first", "second", "third"))
    used = checkpoint.get_default_saver(workspace_root=third)
    for run_id in ("20260101-000000-aaaaaa", "20260102-000000-bbbbbb"):
        _record(used, run_id)
    _record(checkpoint.FileCheckpointStore(workspace_root=first), "20260103-000000-cccccc")
    _record(checkpoint.FileCheckpointStore(workspace_root=second), "20260104-000000-dddddd")

    if disabled:  # the folders are still read, without the store
        monkeypatch.setenv("FLUID_COPILOT_CHECKPOINT", "0")
    listed = [[run["run_id"] for run in collect_runs(root)] for root in (first, second)]
    assert listed == [["20260103-000000-cccccc"], ["20260104-000000-dddddd"]]
    assert checkpoint.get_default_saver() is used, "the default store stays with its first folder"
