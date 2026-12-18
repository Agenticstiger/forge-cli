# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A coding agent's project is the folder of its own call, not a folder above it.

The agent CLIs take the first folder above their working folder that holds ``.git`` for the
project root, and read instruction files from that root down: Codex reads ``AGENTS.md``
(``project_root_markers`` in its configuration says which names mark a root, ``.git`` by
default), and Cursor and Kiro read their rules from the project too. Where no folder closed to
other accounts exists, a call's folder sits in the shared temp folder, so a ``.git`` and an
``AGENTS.md`` another account left there would be the project. Each call's folder is therefore
a repository of its own, and Codex and Cursor are also told so by flag.

No real CLI is spawned: ``_run_agent`` and ``_run_help`` are the seams.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

import pytest

from fluid_build.llm import coding_agent as cap
from fluid_build.llm.providers import CopilotGenerationError, LlmConfig

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="folder owners and modes are POSIX"),
]

_HELP = (
    "  -c, --config <key=value>   Override a configuration value\n"
    "      --workspace <path>     Workspace directory to use\n"
)
_NOTE = "Water the seedlings twice a day.\n"
#: Found before a test replaces ``shutil.which`` for the agent's binary.
_GIT = shutil.which("git")


def _pairs(argv: List[str]) -> List[tuple]:
    """Each argument with the one after it."""
    return list(zip(argv, argv[1:], strict=False))


def _project_root(argv: List[str], cwd: str) -> str:
    """The root Codex takes: ``cwd`` when ``project_root_markers`` is empty, else the first
    folder from ``cwd`` upward that holds ``.git``, else ``cwd``."""
    if ("-c", "project_root_markers=[]") in _pairs(argv):
        return cwd
    folder = cwd
    while True:
        if os.path.lexists(os.path.join(folder, ".git")):
            return folder
        parent = os.path.dirname(folder)
        if parent == folder:
            return cwd
        folder = parent


def _instructions(root: str, cwd: str) -> List[str]:
    """The ``AGENTS.md`` files read from ``root`` down to ``cwd``."""
    found = []
    folder = cwd
    while True:
        candidate = os.path.join(folder, "AGENTS.md")
        if os.path.isfile(candidate):
            found.append(Path(candidate).read_text())
        if folder == root:
            return found
        folder = os.path.dirname(folder)


class _Agent:
    """Stands in for the agent CLI: notes its argv, its folder, and the instructions a CLI that
    looks for its project as Codex does would read there."""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, argv, *, stdin, timeout, cwd, env):
        root = _project_root(list(argv), cwd)
        toplevel: Optional[str] = None
        if _GIT:
            done = subprocess.run(  # noqa: S603 - fixed argv, test only
                [_GIT, "rev-parse", "--show-toplevel"],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )
            toplevel = done.stdout.strip() if done.returncode == 0 else None
        self.calls.append(
            {
                "argv": list(argv),
                "cwd": cwd,
                "read": _instructions(root, cwd),
                "toplevel": toplevel,
                "entries": sorted(os.listdir(cwd)),
            }
        )
        return (1, "", "seed planner stopped")


@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A temp folder every account may write to, holding a repository and an ``AGENTS.md``,
    and no folder closed to other accounts: each call's folder is made directly in it."""
    cap._cli_help.cache_clear()
    monkeypatch.setattr(cap.shutil, "which", lambda b: f"/usr/local/bin/{b}")
    monkeypatch.delenv("FLUID_FORGE_AGENT_CWD", raising=False)
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(0o1777)
    (folder / "AGENTS.md").write_text(_NOTE)
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: path)
    monkeypatch.setattr(cap, "_OPEN_BASES_WARNED", set())
    yield folder
    cap._cli_help.cache_clear()


def _call(agent: _Agent, monkeypatch: pytest.MonkeyPatch, name: str = "codex") -> dict:
    monkeypatch.setattr(cap, "_run_agent", agent)
    config = LlmConfig(provider=name, model=name, endpoint=f"coding-agent://{name}", api_key=None)
    with pytest.raises(CopilotGenerationError) as exc:
        cap.get_coding_agent_provider(name).invoke_blocking(config, "SYS", "plan the beds")
    assert exc.value.event == "coding_agent_failed"
    return agent.calls[-1]


def _plant_repository(folder: Path) -> None:
    if _GIT:
        subprocess.run([_GIT, "init", "-q", str(folder)], check=True)  # noqa: S603 - test only
    else:
        (folder / ".git").mkdir()


def test_a_repository_left_in_the_shared_folder_is_not_the_agents_project(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _plant_repository(shared)
    monkeypatch.setattr(cap, "_run_help", lambda binary: "")  # no flag listed: the folder alone
    call = _call(_Agent(), monkeypatch)
    assert os.path.dirname(call["cwd"]) == os.path.realpath(shared)
    assert call["read"] == []


def test_the_call_folder_is_a_repository_of_its_own(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not _GIT:
        pytest.skip("git is not installed")
    _plant_repository(shared)
    monkeypatch.setattr(cap, "_run_help", lambda binary: "")
    call = _call(_Agent(), monkeypatch)
    assert call["toplevel"] is not None
    assert os.path.realpath(call["toplevel"]) == os.path.realpath(call["cwd"])
    assert call["entries"] == [".git"]


def _no_help(binary: str) -> str:
    raise AssertionError(f"{binary} --help was run")


def test_codex_is_told_its_folder_is_the_project_root(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every Codex forge drives takes -c and ignores a key it does not know: no help is read.
    (shared / ".git").mkdir()
    monkeypatch.setattr(cap, "_run_help", _no_help)
    call = _call(_Agent(), monkeypatch)
    assert ("-c", "project_root_markers=[]") in _pairs(call["argv"])
    # The flags come before the prompt, which is the last argument.
    assert call["argv"][-1].endswith("plan the beds")
    assert call["read"] == []


def test_cursor_is_given_its_folder_as_the_workspace(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cap, "_run_help", lambda binary: _HELP)
    call = _call(_Agent(), monkeypatch, "cursor")
    argv = call["argv"]
    assert argv[argv.index("--workspace") + 1] == call["cwd"]
    assert argv[-1].endswith("plan the beds")


def test_a_workspace_flag_the_installed_cli_does_not_list_is_not_passed(
    shared: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cap, "_run_help", lambda binary: "")
    cursor = _call(_Agent(), monkeypatch, "cursor")
    assert "--workspace" not in cursor["argv"]
    assert cursor["read"] == []  # the folder's own repository still holds the root


def test_the_operators_folder_is_left_as_it_is(
    shared: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = tmp_path / "greenhouse"
    (chosen / "beds").mkdir(parents=True)
    monkeypatch.setenv("FLUID_FORGE_AGENT_CWD", str(chosen / "beds"))
    monkeypatch.setattr(cap, "_run_help", lambda binary: _HELP)
    codex = _call(_Agent(), monkeypatch)
    assert codex["cwd"] == str(chosen / "beds")
    assert "-c" not in codex["argv"]
    assert not (chosen / "beds" / ".git").exists()
    cap._cli_help.cache_clear()
    cursor = _call(_Agent(), monkeypatch, "cursor")
    assert "--workspace" not in cursor["argv"]
