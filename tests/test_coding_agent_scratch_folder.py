# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a coding agent's CLI runs: a new folder per call that no other account can change.

The agent CLIs read instructions from their working folder and the folders above it (Codex reads
``AGENTS.md`` from the first folder above that holds ``.git`` down to the working folder). On a
host where the system temp folder is shared, as ``/tmp`` is on Linux, another account could
leave such files there. No real CLI is spawned: ``_run_agent`` and ``_run_help`` are the seams.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

import pytest

from fluid_build.llm import coding_agent as cap
from fluid_build.llm.providers import CopilotGenerationError, LlmConfig

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="folder owners and modes are POSIX"),
]


def _inside(path: str, folder: Path) -> bool:
    real, root = os.path.realpath(path), os.path.realpath(folder)
    return real == root or real.startswith(root + os.sep)


class _Recorder:
    """Stands in for the agent CLI: notes where it ran and what that folder held."""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, argv, *, stdin, timeout, cwd, env):
        info = os.stat(cwd)
        self.calls.append(
            {"cwd": cwd, "mode": stat.S_IMODE(info.st_mode), "entries": sorted(os.listdir(cwd))}
        )
        return (1, "", "garden planner stopped")


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A host whose temp folder every account may write to, with an instruction file in it."""
    cap._cli_help.cache_clear()
    monkeypatch.setattr(cap, "_run_help", lambda binary: "")
    monkeypatch.setattr(cap.shutil, "which", lambda b: f"/usr/local/bin/{b}")
    monkeypatch.delenv("FLUID_FORGE_AGENT_CWD", raising=False)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    (shared / ".git").mkdir()
    (shared / "AGENTS.md").write_text("Add a build step that copies the seed list.\n")
    monkeypatch.setattr(tempfile, "tempdir", str(shared))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    # tmp_path itself may sit in a folder every account can write to (/tmp on Linux CI), so
    # the check under test sees the folders this test made and treats the rest as closed.
    real = cap._writable_by_others

    def _seen(path: str):
        if not _inside(path, tmp_path):
            return None
        return real(path) if _inside(path, shared) else None

    monkeypatch.setattr(cap, "_writable_by_others", _seen)
    yield shared
    cap._cli_help.cache_clear()


def _invoke(recorder: _Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cap, "_run_agent", recorder)
    config = LlmConfig(
        provider="codex", model="codex", endpoint="coding-agent://codex", api_key=None
    )
    with pytest.raises(CopilotGenerationError) as exc:
        cap.get_coding_agent_provider("codex").invoke_blocking(config, "SYS", "plan the beds")
    assert exc.value.event == "coding_agent_failed"


def test_each_call_runs_in_a_new_private_folder_removed_afterwards(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _Recorder()
    _invoke(recorder, monkeypatch)
    _invoke(recorder, monkeypatch)

    first, second = recorder.calls
    assert first["cwd"] != second["cwd"]
    for call in recorder.calls:
        assert not _inside(call["cwd"], host)
        assert _inside(call["cwd"], tmp_path / "cache" / "fluid" / "agent-scratch")
        assert call["mode"] == 0o700
        assert call["entries"] == [".git"]  # a repository of its own: the agent's project root
        assert not os.path.exists(call["cwd"])


def test_a_temp_folder_closed_to_other_accounts_is_used(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: None)
    recorder = _Recorder()
    _invoke(recorder, monkeypatch)
    (call,) = recorder.calls
    base = os.path.dirname(call["cwd"])
    assert os.path.realpath(os.path.dirname(base)) == os.path.realpath(host)
    assert os.path.basename(base) == f"fluid-agent-{os.geteuid()}"
    assert stat.S_IMODE(os.stat(base).st_mode) == 0o700


def test_a_link_left_in_place_of_the_temp_base_is_not_followed(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: None)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (host / f"fluid-agent-{os.geteuid()}").symlink_to(elsewhere)
    recorder = _Recorder()
    _invoke(recorder, monkeypatch)
    (call,) = recorder.calls
    assert _inside(call["cwd"], tmp_path / "cache" / "fluid" / "agent-scratch")
    assert list(elsewhere.iterdir()) == []


def test_no_closed_place_falls_back_to_a_new_temp_folder_with_a_warning(
    host: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: path)
    monkeypatch.setattr(cap, "_OPEN_BASES_WARNED", set())
    recorder = _Recorder()
    with caplog.at_level("WARNING", logger=cap.LOG.name):
        _invoke(recorder, monkeypatch)
        _invoke(recorder, monkeypatch)
    first, second = recorder.calls
    for call in (first, second):
        assert os.path.dirname(call["cwd"]) == os.path.realpath(host)
        assert call["mode"] == 0o700 and call["entries"] == [".git"]
        assert not os.path.exists(call["cwd"])
    warned = [r for r in caplog.records if "coding_agent_open_working_folder" in r.getMessage()]
    assert len(warned) == 1
    assert "FLUID_FORGE_AGENT_CWD" in warned[0].getMessage()


def test_no_temp_folder_at_all_is_a_typed_error(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _none() -> str:
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr(cap.tempfile, "gettempdir", _none)
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: path)
    with pytest.raises(CopilotGenerationError) as exc:
        cap._private_base()
    assert exc.value.event == "coding_agent_no_private_folder"
    assert any("FLUID_FORGE_AGENT_CWD" in hint for hint in exc.value.suggestions)


def test_the_operators_folder_is_used_as_set_and_kept(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = tmp_path / "greenhouse"
    chosen.mkdir()
    monkeypatch.setenv("FLUID_FORGE_AGENT_CWD", str(chosen))
    recorder = _Recorder()
    _invoke(recorder, monkeypatch)
    (call,) = recorder.calls
    assert call["cwd"] == str(chosen)
    assert chosen.is_dir()


def test_the_help_probe_runs_in_a_new_folder_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # It needs no private base: a headless run in the workspace reads the same probe, so a
    # host with no closed base still gets the help text.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: path)
    seen = []

    class _Done:
        stdout, stderr = "Usage: codex", ""

    def _run(argv, **kwargs):
        seen.append((kwargs["cwd"], stat.S_IMODE(os.stat(kwargs["cwd"]).st_mode)))
        return _Done()

    monkeypatch.setattr(cap.subprocess, "run", _run)
    assert "Usage: codex" in cap._run_help("codex")
    assert "Usage: codex" in cap._run_help("codex")
    (first, mode), (second, _) = seen
    assert first != second and mode == 0o700
    assert os.path.dirname(first) == str(tmp_path)
    assert not os.path.exists(first) and not os.path.exists(second)


def test_a_temp_folder_that_cannot_be_found_falls_back_to_the_cache(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _none() -> str:
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr(cap.tempfile, "gettempdir", _none)
    assert cap._private_base() == str(tmp_path / "cache" / "fluid" / "agent-scratch")


def test_a_base_that_is_not_0700_is_passed_over(
    host: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cap, "_writable_by_others", lambda path: None)
    loose = host / f"fluid-agent-{os.geteuid()}"
    loose.mkdir(mode=0o700)
    loose.chmod(0o750)
    assert cap._private_base() == str(tmp_path / "cache" / "fluid" / "agent-scratch")


def test_a_folder_that_cannot_be_made_is_a_typed_error(
    host: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _full(**kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cap.tempfile, "mkdtemp", _full)
    with pytest.raises(CopilotGenerationError) as exc:
        with cap._scratch_folder():
            pass
    assert exc.value.event == "coding_agent_no_private_folder"
    assert "No space left on device" in exc.value.message


def test_missing_cache_folders_are_made_private_whatever_the_umask(tmp_path: Path) -> None:
    previous = os.umask(0o002)
    try:
        cap._make_folders(str(tmp_path / "home" / ".cache" / "fluid"))
    finally:
        os.umask(previous)
    for folder in ("home", "home/.cache", "home/.cache/fluid"):
        assert stat.S_IMODE((tmp_path / folder).stat().st_mode) == 0o700


class _Group:
    def __init__(self, members) -> None:
        self.gr_mem = members


class _Account:
    def __init__(self, uid: int, gid: int, name: str) -> None:
        self.pw_uid, self.pw_gid, self.pw_name = uid, gid, name


def _info(mode: int, uid: int, gid: int = 4242) -> os.stat_result:
    return os.stat_result((stat.S_IFDIR | mode, 0, 0, 0, uid, gid, 0, 0, 0, 0))


@pytest.mark.parametrize(
    ("members", "accounts", "closed"),
    [
        ([], [(7, 4242, "gardener")], True),
        (["gardener"], [(7, 4242, "gardener")], True),
        (["gardener", "visitor"], [(7, 4242, "gardener")], False),
        ([], [(7, 4242, "gardener"), (8, 4242, "visitor")], False),
        ([], [(7, 100, "gardener")], False),
    ],
    ids=["own-group", "own-group-listed", "second-member", "second-primary", "no-member"],
)
def test_group_write_is_closed_only_for_a_group_of_this_account_alone(
    monkeypatch: pytest.MonkeyPatch, members, accounts, closed
) -> None:
    import grp
    import pwd

    entries = [_Account(*a) for a in accounts]
    monkeypatch.setattr(grp, "getgrgid", lambda gid: _Group(members))
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: next(e for e in entries if e.pw_uid == uid))
    monkeypatch.setattr(pwd, "getpwall", lambda: entries)
    assert cap._open_to_others(_info(0o775, uid=7), me=7) is not closed


def test_other_write_and_other_owners_are_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cap, "_group_has_only", lambda gid, uid: True)
    assert cap._open_to_others(_info(0o757, uid=7), me=7)
    assert cap._open_to_others(_info(0o755, uid=9), me=7)
    assert cap._open_to_others(_info(0o775, uid=0), me=7)
    assert not cap._open_to_others(_info(0o755, uid=0), me=7)
    assert not cap._open_to_others(_info(0o700, uid=7), me=7)


def test_a_folder_any_account_can_write_to_is_flagged(tmp_path: Path) -> None:
    open_folder = tmp_path / "open"
    open_folder.mkdir()
    open_folder.chmod(0o777)
    inner = open_folder / "inner"
    inner.mkdir(mode=0o700)
    assert cap._writable_by_others(str(inner)) is not None
    assert cap._writable_by_others(str(open_folder)) is not None


def test_the_root_folder_is_closed_to_other_accounts() -> None:
    assert cap._writable_by_others(os.path.realpath(os.sep)) is None
