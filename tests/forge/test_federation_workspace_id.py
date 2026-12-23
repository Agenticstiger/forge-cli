# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A workspace id names one folder in the clone cache, and no other."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any, Dict
from unittest.mock import Mock

import pytest

from fluid_build.forge import federation
from fluid_build.forge.federation import (
    FederatedWorkspace,
    load_federation_manifest,
    validate_federated_consumes,
)
from tests.forge.test_federation import _write_manifest

_PW = "Tr0ub4dor"  # pragma: allowlist secret
_LOGGER = "fluid.forge.federation"


def _row(ws_id: Any) -> Dict[str, Any]:
    return {"id": ws_id, "kind": "git_registry", "endpoint": "https://garden.example/mesh"}


@pytest.fixture
def cache(tmp_path: Path, monkeypatch) -> Path:
    """The clone cache in a folder of its own, beside a file that must survive."""
    root = tmp_path / "home" / ".cache" / "fluid" / "federation-git"
    monkeypatch.setattr("os.path.expanduser", lambda path: str(root) if "~" in path else path)
    (root / "garden").mkdir(parents=True)
    (root / "garden" / "keep.txt").write_text("a neighbour")
    (root.parent / "keep.txt").write_text("another cache")
    return root


@pytest.fixture
def git(monkeypatch) -> Mock:
    """In place of every git command; none of them runs."""
    fake = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr("subprocess.run", fake)
    return fake


class TestTheIdOfAManifestRow:
    @pytest.mark.parametrize("ws_id", [".", "..", "...", "." * 64])
    def test_an_id_of_dots_is_refused_and_the_other_rows_load(self, tmp_path: Path, ws_id: str):
        _write_manifest(tmp_path, {"workspaces": [_row(ws_id), _row("garden")]})
        manifest = load_federation_manifest(tmp_path)
        assert [ws.id for ws in manifest.workspaces] == ["garden"]
        assert manifest.rejected == {}

    @pytest.mark.parametrize("ws_id", ["a..b", ".garden", "garden.", "v1.2", "_", "-", "..a"])
    def test_an_id_with_a_dot_loads(self, ws_id: str):
        assert FederatedWorkspace.from_dict(_row(ws_id)).id == ws_id

    @pytest.mark.parametrize(
        "ws_id",
        [
            f"https://reader:{_PW}@garden.example/mesh",
            f"https%3A%2F%2Freader%3A{_PW}%40garden.example",
            f"reader%253A{_PW}%2540garden.example",
            f"reader:{_PW}@garden.example",
        ],
    )
    def test_an_id_that_reads_like_an_address_is_not_shown(
        self, tmp_path: Path, caplog, ws_id: str
    ):
        with pytest.raises(ValueError, match="is invalid") as refused:
            FederatedWorkspace.from_dict(_row(ws_id))
        assert _PW not in str(refused.value)
        _write_manifest(tmp_path, {"workspaces": [_row(ws_id)]})
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            load_federation_manifest(tmp_path)
        (message,) = caplog.messages
        assert message.startswith("federation_workspace_rejected: id=(not shown")
        assert _PW not in message

    def test_the_log_line_of_a_refused_row_is_one_masked_line(self, tmp_path: Path, caplog):
        token = "ghp_" + "a1B2" * 9
        _write_manifest(tmp_path, {"workspaces": [_row(f"garden\n\x1b[2J{token}")]})
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            load_federation_manifest(tmp_path)
        (message,) = caplog.messages
        assert "id='garden\\n" in message
        assert "\n" not in message and "\x1b" not in message
        assert token not in message

    def test_a_plain_id_is_logged_as_written(self, tmp_path: Path, caplog):
        row = {**_row("garden"), "endpoint": "ftp://garden.example/mesh"}
        _write_manifest(tmp_path, {"workspaces": [row]})
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            load_federation_manifest(tmp_path)
        assert "federation_workspace_rejected: id=garden error=" in caplog.text


class TestTheFolderOfAClone:
    """The dataclass can be built without ``from_dict``, so the folder is checked as well."""

    @pytest.mark.parametrize(
        "ws_id", ["..", ".", "", "../other", "garden/nested", "garden/..", "x/../garden", "a b"]
    )
    def test_an_id_that_names_another_folder_touches_nothing(
        self, cache: Path, git: Mock, caplog, ws_id: str
    ):
        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            assert federation._git_refresh_clone(FederatedWorkspace(**_row(ws_id))) is None
        assert (cache / "garden" / "keep.txt").exists()
        assert (cache.parent / "keep.txt").exists()
        git.assert_not_called()
        assert "federation_git_cache_dir_refused" in caplog.text

    @pytest.mark.parametrize("target", ["elsewhere", "home/.cache/fluid/federation-git/garden"])
    def test_a_link_is_not_used_as_a_clone(
        self, tmp_path: Path, cache: Path, git: Mock, target: str
    ):
        (tmp_path / target / ".git").mkdir(parents=True)
        (cache / "library").symlink_to(tmp_path / target, target_is_directory=True)
        assert federation._git_refresh_clone(FederatedWorkspace(**_row("library"))) is None
        assert (tmp_path / target / ".git").is_dir()
        git.assert_not_called()

    def test_a_link_to_itself_is_not_used_as_a_clone(self, cache: Path, git: Mock):
        (cache / "library").symlink_to(cache / "library")
        assert federation._git_refresh_clone(FederatedWorkspace(**_row("library"))) is None
        git.assert_not_called()

    def test_a_cache_folder_behind_a_link_works(self, tmp_path: Path, git: Mock, monkeypatch):
        (tmp_path / "disk").mkdir()
        root = tmp_path / "federation-git"
        root.symlink_to(tmp_path / "disk", target_is_directory=True)
        monkeypatch.setattr("os.path.expanduser", lambda path: str(root))
        workspace = FederatedWorkspace(**_row("garden"))
        assert federation._git_refresh_clone(workspace) == root / "garden"
        assert [call.args[0][1] for call in git.call_args_list] == ["clone"]

    def test_a_clone_whose_git_folder_is_a_link_is_replaced(
        self, tmp_path: Path, cache: Path, git: Mock
    ):
        (tmp_path / "repo" / ".git").mkdir(parents=True)
        (cache / "garden" / ".git").symlink_to(tmp_path / "repo" / ".git", target_is_directory=True)
        workspace = FederatedWorkspace(**_row("garden"))
        assert federation._git_refresh_clone(workspace) == cache / "garden"
        assert (tmp_path / "repo" / ".git").is_dir()
        assert [call.args[0][1] for call in git.call_args_list] == ["clone"]

    def test_a_folder_that_is_no_clone_is_replaced(self, cache: Path, git: Mock):
        workspace = FederatedWorkspace(**_row("garden"))
        assert federation._git_refresh_clone(workspace) == cache / "garden"
        assert not (cache / "garden").exists()
        assert (cache.parent / "keep.txt").exists()
        assert [call.args[0][1] for call in git.call_args_list] == ["clone"]


class TestTheIdInAFinding:
    @staticmethod
    def _finding(root: Path, ws_id: Any, digest: str = "sha256:" + "a" * 64):
        _write_manifest(root, {"workspaces": [_row(ws_id)]})
        entry = {"productId": "garden.beds", "upstreamWorkspace": ws_id, "upstreamDigest": digest}
        (finding,) = validate_federated_consumes({"consumes": [entry]}, workspace_root=root)
        return finding

    @pytest.mark.parametrize("digest", ["sha256:" + "a" * 64, ""])
    def test_an_id_that_reads_like_an_address_is_not_shown(self, tmp_path: Path, digest: str):
        finding = self._finding(tmp_path, f"reader:{_PW}@garden.example", digest)
        assert finding.upstream_workspace_id == "(not shown: it may hold a password)"
        assert _PW not in finding.reason

    def test_an_id_with_a_line_break_stays_on_one_line(self, tmp_path: Path):
        finding = self._finding(tmp_path, "garden\nlibrary")
        assert finding.upstream_workspace_id == "'garden\\nlibrary'"
        assert "\n" not in finding.reason

    def test_an_id_with_a_space_is_listed_as_written(self, tmp_path: Path):
        finding = self._finding(tmp_path, "my garden")
        assert finding.upstream_workspace_id == "my garden"
        assert finding.reason.startswith("Federated workspace 'my garden' not declared in ")
