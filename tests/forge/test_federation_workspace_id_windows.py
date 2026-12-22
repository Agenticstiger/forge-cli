# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The folder of a federation clone on Windows: junctions, stored case and a dot at the end.

The first test runs on every platform. The others need Windows, and run on the Windows leg
of the DuckDB end-to-end job.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from fluid_build.forge import federation
from fluid_build.forge.federation import FederatedWorkspace

pytestmark = pytest.mark.integration

windows_only = pytest.mark.skipif(os.name != "nt", reason="a rule of Windows file names")


@pytest.fixture
def git(monkeypatch) -> Mock:
    fake = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr("subprocess.run", fake)
    return fake


@pytest.fixture
def cache(tmp_path: Path, monkeypatch) -> Path:
    """A clone cache that holds the clone ``Garden``."""
    root = tmp_path / "federation-git"
    (root / "Garden" / ".git").mkdir(parents=True)
    monkeypatch.setattr("os.path.expanduser", lambda path: str(root) if "~" in path else path)
    return root


def _refresh(ws_id: str):
    return federation._git_refresh_clone(
        FederatedWorkspace(id=ws_id, kind="git_registry", endpoint="https://garden.example/mesh")
    )


def _junction(target: Path, name: Path) -> None:
    import _winapi  # type: ignore[import-not-found]  # Windows only; no administrator needed

    _winapi.CreateJunction(str(target), str(name))


def test_the_clone_of_a_workspace_is_refreshed(cache: Path, git: Mock):
    assert _refresh("Garden") == cache / "Garden"
    assert "set-url" in git.call_args_list[0].args[0]


@windows_only
def test_a_clone_stored_in_another_case_is_refreshed(cache: Path, git: Mock):
    assert _refresh("garden") == cache / "garden"
    assert "set-url" in git.call_args_list[0].args[0]


@windows_only
@pytest.mark.parametrize("target", ["Garden", "../elsewhere"])
def test_a_junction_is_not_used_as_a_clone(cache: Path, git: Mock, target: str):
    (cache / target / ".git").mkdir(parents=True, exist_ok=True)
    _junction((cache / target).resolve(), cache / "library")
    assert _refresh("library") is None
    git.assert_not_called()


@windows_only
def test_an_id_that_ends_in_a_dot_does_not_reach_another_clone(cache: Path, git: Mock):
    assert _refresh("Garden.") is None
    assert (cache / "Garden" / ".git").is_dir()
    git.assert_not_called()


@windows_only
def test_a_clone_whose_git_folder_is_a_junction_is_replaced(cache: Path, git: Mock, tmp_path: Path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (cache / "library").mkdir()
    _junction(tmp_path / "repo" / ".git", cache / "library" / ".git")
    assert _refresh("library") == cache / "library"
    assert (tmp_path / "repo" / ".git").is_dir()
    assert [call.args[0][1] for call in git.call_args_list] == ["clone"]
