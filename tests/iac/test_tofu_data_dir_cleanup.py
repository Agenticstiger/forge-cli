# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which OpenTofu data directories are removed, and above all which are not.

``fluid_build/iac/data_dir_cleanup.py`` deletes in the user's cache, so each condition that must
hold has a test in which only that one fails and the directory stays. No ``tofu`` here; that
OpenTofu leaves the note alone is shown in ``test_iac_tofu_data_dir_real.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

import pytest

from fluid_build.iac import data_dir, runner
from fluid_build.iac import data_dir_cleanup as cleanup

pytestmark = pytest.mark.unit

DAY = 24 * 60 * 60


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("TF_DATA_DIR", raising=False)
    monkeypatch.delenv(cleanup.KEEP_DAYS_ENV, raising=False)
    monkeypatch.setattr(cleanup, "_temporary_folders", lambda: [os.path.realpath(tmp_path)])
    return tmp_path / "cache" / "fluid" / "tofu-data"


def _workdir(root: Path) -> Path:
    path = root / ".fluid" / "iac" / "aws" / "orders"
    path.mkdir(parents=True)
    return path


@pytest.fixture
def here(tmp_path: Path) -> Path:
    """The workdir of the run that cleans."""
    return _workdir(tmp_path / "here")


def _used(workdir: Path, days_ago: float = 8) -> Path:
    """The data directory of ``workdir``, last used ``days_ago``, with a provider in it."""
    directory = data_dir.ensure(workdir, os.environ)
    (directory / "providers").mkdir(exist_ok=True)
    (directory / "providers" / "program").write_bytes(b"x" * 1000)
    when = time.time() - days_ago * DAY
    os.utime(directory / cleanup.NOTE_NAME, (when, when))
    return directory


@pytest.fixture
def garden(tmp_path: Path) -> Path:
    """A project below a folder of its own, as a CI job has one."""
    root = tmp_path / "job" / "garden"
    root.mkdir(parents=True)
    return root


# ── removed ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("deleted", ["workdir", "project", "everything above it"])
def test_the_directory_of_a_deleted_workspace_is_removed(here, garden, cache, deleted):
    workdir = _workdir(garden)
    directory = _used(workdir)
    shutil.rmtree({"workdir": workdir, "project": garden}.get(deleted, garden.parent))
    assert cleanup.remove_unused(here, os.environ) == 1
    assert not directory.exists()
    assert not list(cache.glob(f"{cleanup._REMOVING}*"))


def test_a_link_to_a_shared_provider_is_removed_and_the_provider_is_not(here, garden, tmp_path):
    directory = _used(_workdir(garden))
    shared = tmp_path / "plugin-cache"
    shared.mkdir()
    (shared / "program").write_text("provider")
    try:
        (directory / "providers" / "aws").symlink_to(shared, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this machine does not let the test make links")
    shutil.rmtree(garden)
    assert cleanup.remove_unused(here, os.environ) == 1
    assert (shared / "program").read_text() == "provider"


def test_what_a_stopped_run_left_is_removed_a_day_later(here, cache):
    data_dir.ensure(here, os.environ)
    old, new = (cache / f"{cleanup._REMOVING}{name * 16}-1" for name in "ab")
    for left in (old, new):
        (left / "providers").mkdir(parents=True)
    os.utime(old, (time.time() - 2 * DAY,) * 2)
    cleanup.remove_unused(here, os.environ)
    assert not old.exists() and new.exists()


# ── kept: one condition fails each time ──────────────────────────────────────────────────────


def _kept(here: Path, directory: Path) -> None:
    assert cleanup.remove_unused(here, os.environ) == 0
    assert (directory / "providers" / "program").exists()


def test_a_workspace_that_is_there_keeps_its_directory_however_old(here, garden):
    _kept(here, _used(_workdir(garden), days_ago=4000))


def test_a_workspace_deleted_elsewhere_than_in_a_temporary_folder_keeps_its_directory(
    here, garden, tmp_path, monkeypatch
):
    monkeypatch.setattr(cleanup, "_temporary_folders", lambda: [str(tmp_path / "tmp")])
    directory = _used(_workdir(garden), days_ago=4000)
    shutil.rmtree(garden)
    # Another shell, whose temporary folder would hold it: what counts was noted at the use.
    monkeypatch.setattr(cleanup, "_temporary_folders", lambda: [os.path.realpath(tmp_path)])
    _kept(here, directory)


def test_another_shells_temporary_folder_does_not_keep_the_directory(here, garden, monkeypatch):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    monkeypatch.setattr(cleanup, "_temporary_folders", lambda: [])
    assert cleanup.remove_unused(here, os.environ) == 1
    assert not directory.exists()


def test_a_directory_used_within_the_time_is_kept(here, garden):
    directory = _used(_workdir(garden), days_ago=6)
    shutil.rmtree(garden)
    _kept(here, directory)


def test_a_directory_that_holds_the_choice_of_a_workspace_is_kept(here, garden):
    directory = _used(_workdir(garden))
    (directory / "environment").write_text("prod")
    shutil.rmtree(garden)
    _kept(here, directory)


@pytest.mark.skipif(os.name != "posix", reason="owners")
def test_another_users_directory_is_kept(here, garden, monkeypatch):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if Path(path) != directory:
            return info
        return os.stat_result([*info[:4], info.st_uid + 1, *info[5:]])

    monkeypatch.setattr(cleanup.os, "lstat", lstat)
    assert cleanup.remove_unused(here, os.environ) == 0
    monkeypatch.undo()
    assert directory.exists()


@pytest.mark.parametrize("text", ["[" * 100_000, '{"workdir": "/\\ud800"}', "{", ""])
def test_a_damaged_note_is_written_again_and_stops_no_run(garden, text):
    workdir = _workdir(garden)
    path = data_dir.ensure(workdir, os.environ) / cleanup.NOTE_NAME
    path.write_text(text)
    data_dir.ensure(workdir, os.environ)
    assert json.loads(path.read_text())["workdir"] == os.path.realpath(workdir)


def test_a_directory_with_no_note_is_kept(here, garden):
    directory = _used(_workdir(garden))
    (directory / cleanup.NOTE_NAME).unlink()
    shutil.rmtree(garden)
    _kept(here, directory)


@pytest.mark.parametrize(
    "change",
    [
        lambda note: {**note, "workdir": note["workdir"] + "x"},
        lambda note: {**note, "workdir": "relative"},
        lambda note: {"workdir": note["workdir"]},
        lambda note: {**note, "temporary": "yes"},
        lambda note: [note],
    ],
    ids=[
        "another-path",
        "relative",
        "no-flag",
        "a-word-for-a-flag",
        "a-list",
    ],
)
def test_a_note_that_does_not_fit_its_directory_removes_nothing(
    here, garden, change: Callable[[dict], object]
):
    directory = _used(_workdir(garden))
    path = directory / cleanup.NOTE_NAME
    when = path.stat().st_mtime
    path.write_text(json.dumps(change(json.loads(path.read_text()))))
    os.utime(path, (when, when))
    shutil.rmtree(garden)
    _kept(here, directory)


@pytest.mark.skipif(os.name != "posix", reason="folder modes")
def test_a_folder_that_may_not_be_read_is_not_an_empty_one(here, garden):
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    for mode in (0o000, 0o100):  # not entered, or entered and not listed
        garden.parent.chmod(mode)
        try:
            (directory.parent / cleanup._STAMP_NAME).unlink(missing_ok=True)
            _kept(here, directory)
        finally:
            garden.parent.chmod(0o700)


@pytest.mark.skipif(os.name != "posix", reason="folder modes")
@pytest.mark.parametrize("mode", [0o000, 0o100, 0o400])
@pytest.mark.parametrize("closed", ["the folder that holds it", "one far above"])
def test_a_workspace_below_a_folder_closed_to_forge_is_not_a_deleted_one(
    here, garden, closed, mode
):
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    workdir = _workdir(garden)
    directory = _used(workdir)
    folder = workdir.parent if closed == "the folder that holds it" else garden.parent
    folder.chmod(mode)
    try:
        _kept(here, directory)
    finally:
        folder.chmod(0o700)


def test_a_workspace_that_is_listed_in_another_spelling_is_there(here, tmp_path):
    root = tmp_path / "Garden"
    root.mkdir()
    if not (tmp_path / "gARDEN").exists():
        pytest.skip("this file system tells upper from lower case")
    _kept(here, _used(_workdir(tmp_path / "gARDEN")))


def test_a_share_that_answers_with_an_error_is_not_a_deleted_workspace(here, garden, monkeypatch):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    real = os.scandir

    def scandir(path="."):
        if os.fspath(path) == str(garden.parent):
            raise OSError(5, "Input/output error")
        return real(path)

    monkeypatch.setattr(cleanup.os, "scandir", scandir)
    assert cleanup.remove_unused(here, os.environ) == 0
    monkeypatch.undo()
    assert directory.exists()


def test_the_directory_in_use_is_never_removed(tmp_path):
    workdir = _workdir(tmp_path / "gone")
    directory = _used(workdir)
    shutil.rmtree(tmp_path / "gone")
    assert cleanup.remove_unused(workdir, os.environ) == 0
    assert directory.exists()


def test_a_link_in_the_place_of_a_directory_is_left_alone(here, garden, cache, tmp_path):
    directory = _used(_workdir(garden))
    elsewhere = tmp_path / "elsewhere"
    directory.rename(elsewhere)
    try:
        directory.symlink_to(elsewhere, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this machine does not let the test make links")
    shutil.rmtree(garden)
    _kept(here, elsewhere)
    assert directory.is_symlink()


@pytest.mark.parametrize("days", ["0", "never", "-1", "1.5"])
def test_the_operator_can_keep_everything(here, garden, monkeypatch, days):
    monkeypatch.setenv(cleanup.KEEP_DAYS_ENV, days)
    directory = _used(_workdir(garden), days_ago=4000)
    shutil.rmtree(garden)
    _kept(here, directory)


def test_the_operator_can_set_the_days(here, garden, monkeypatch):
    monkeypatch.setenv(cleanup.KEEP_DAYS_ENV, "3")
    directory = _used(_workdir(garden), days_ago=4)
    shutil.rmtree(garden)
    assert cleanup.remove_unused(here, os.environ) == 1
    assert not directory.exists()


def test_an_operators_own_directory_is_not_cleaned(here, garden):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    assert cleanup.remove_unused(here, {**os.environ, "TF_DATA_DIR": "/somewhere"}) == 0
    assert directory.exists()


def test_a_link_in_the_place_of_the_folder_of_all_directories_is_not_followed(
    here, garden, cache, tmp_path
):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    cache.rename(tmp_path / "elsewhere")
    try:
        cache.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this machine does not let the test make links")
    _kept(here, tmp_path / "elsewhere" / directory.name)


def test_a_link_in_the_place_of_the_note_is_not_read(here, garden, tmp_path):
    directory = _used(_workdir(garden))
    note, planted = directory / cleanup.NOTE_NAME, tmp_path / "planted.json"
    shutil.copy2(note, planted)
    note.unlink()
    try:
        note.symlink_to(planted)
    except (OSError, NotImplementedError):
        pytest.skip("this machine does not let the test make links")
    shutil.rmtree(garden)
    _kept(here, directory)


class TestTemporaryFolders:
    @pytest.fixture(autouse=True)
    def _the_real_function(self, cache, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.undo()
        for name in ("home/me", "shell", "work"):
            (tmp_path / name).mkdir(parents=True)
        for name in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(name, str(tmp_path / "home" / "me"))
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "shell"))
        monkeypatch.chdir(tmp_path / "work")

    def _found(self) -> set:
        """What it gives, without ``/tmp``, which holds this test's own folders on Linux."""
        return set(cleanup._temporary_folders()) - {os.path.realpath("/tmp")}

    def test_the_shells_is_one(self, tmp_path):
        assert self._found() == {os.path.realpath(tmp_path / "shell")}

    def test_the_working_directory_is_none(self, tmp_path, monkeypatch):
        # Python's fallback where no temporary folder can be used: somebody's project.
        monkeypatch.chdir(tmp_path / "shell")
        assert self._found() == set()

    @pytest.mark.parametrize("above", ["home/me", "home", "."])
    def test_a_folder_that_holds_the_home_folder_is_none(self, tmp_path, monkeypatch, above):
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / above))
        assert self._found() == set()

    @pytest.mark.skipif(os.name != "posix", reason="no /tmp")
    def test_slash_tmp_is_one_also_as_the_working_directory(self, monkeypatch):
        monkeypatch.setenv("HOME", "/home/me")
        monkeypatch.chdir("/tmp")
        assert os.path.realpath("/tmp") in cleanup._temporary_folders()


# ── when, and what it costs a run ────────────────────────────────────────────────────────────


def test_it_cleans_once_a_day(here, garden, cache):
    data_dir.ensure(here, os.environ)
    assert cleanup.remove_unused(here, os.environ) == 0
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    _kept(here, directory)
    os.utime(cache / cleanup._STAMP_NAME, (time.time() - 2 * DAY,) * 2)
    assert cleanup.remove_unused(here, os.environ) == 1


_CLEANS = """
import os, sys, time
from fluid_build.iac import data_dir_cleanup as cleanup
cleanup._due = lambda base, now: True
cleanup._LIMIT_S = 60.0
while not os.path.exists(sys.argv[2]):
    time.sleep(0.001)
print(cleanup.remove_unused(sys.argv[1], os.environ))
"""


def test_two_runs_that_clean_at_once_remove_each_directory_once(here, garden, cache, tmp_path):
    kept = _used(here)
    for number in range(60):
        _used(_workdir(garden / str(number)))
    shutil.rmtree(garden)
    go = tmp_path / "go"
    runs = [
        subprocess.Popen(
            [sys.executable, "-c", _CLEANS, str(here), str(go)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    time.sleep(1)
    go.touch()
    said = [run.communicate(timeout=90) for run in runs]
    assert [run.returncode for run in runs] == [0, 0], said
    assert [error for _, error in said] == ["", ""]
    assert sum(int(out) for out, _ in said) == 60
    assert [path.name for path in cache.iterdir()] == [kept.name]


def test_a_share_that_never_answers_does_not_hold_the_run(here, garden, monkeypatch):
    _used(_workdir(garden))
    monkeypatch.setattr(cleanup, "_LIMIT_S", 0.1)
    monkeypatch.setattr(cleanup, "_is_gone", lambda note: time.sleep(5))
    started = time.monotonic()
    assert cleanup.remove_unused(here, os.environ) == 0
    assert time.monotonic() - started < 3


def test_a_machine_with_no_thread_left_does_not_fail_the_run(here, garden, monkeypatch):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)

    def start(_self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(cleanup.threading.Thread, "start", start)
    assert cleanup.remove_unused(here, os.environ) == 0
    assert cleanup.usage(os.environ) is None
    monkeypatch.undo()
    assert directory.exists()


def test_the_time_is_up_between_two_directories(here, garden, monkeypatch):
    for number in range(3):
        _used(_workdir(garden / str(number)))
    shutil.rmtree(garden)
    monkeypatch.setattr(cleanup, "_LIMIT_S", 0.2)
    real = cleanup._remove
    monkeypatch.setattr(cleanup, "_remove", lambda path: (real(path), time.sleep(0.3)))
    assert cleanup.remove_unused(here, os.environ) == 1


def test_a_stamp_from_the_future_does_not_stop_the_cleaning(here, garden, cache):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)
    (cache / cleanup._STAMP_NAME).touch()
    os.utime(cache / cleanup._STAMP_NAME, (time.time() + 400 * DAY,) * 2)
    assert cleanup.remove_unused(here, os.environ) == 1
    assert not directory.exists()


def test_a_projects_dotenv_does_not_set_the_days():
    from fluid_build.credentials.protected_env import PROTECTED_ENV_KEYS

    assert cleanup.KEEP_DAYS_ENV in PROTECTED_ENV_KEYS


def test_every_use_dates_the_note(garden):
    workdir = _workdir(garden)
    directory = _used(workdir)
    data_dir.env_for(workdir, os.environ)
    assert time.time() - (directory / cleanup.NOTE_NAME).stat().st_mtime < 60
    note = json.loads((directory / cleanup.NOTE_NAME).read_text())
    assert note["workdir"] == os.path.realpath(workdir)
    assert not list(directory.glob(".note-*"))


@pytest.mark.parametrize("fails", ["mkstemp", "replace"])
def test_a_note_that_cannot_be_written_does_not_stop_the_run(garden, monkeypatch, fails):
    def refuse(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cleanup.tempfile if fails == "mkstemp" else cleanup.os, fails, refuse)
    directory = data_dir.ensure(_workdir(garden), os.environ)
    assert list(directory.iterdir()) == []


@pytest.mark.parametrize("returncode, removed", [(0, True), (1, False)])
def test_an_init_that_worked_cleans_and_one_that_failed_does_not(
    here, garden, monkeypatch, returncode, removed
):
    directory = _used(_workdir(garden))
    shutil.rmtree(garden)

    def run(args, *, workdir, env, command):
        return runner.TofuResult(
            command=command, returncode=returncode, stdout="", stderr="", events=[]
        )

    monkeypatch.setattr(runner, "_run", run)
    (here / "main.tf.json").write_text("{}")
    runner.tofu_init(str(here), backend=False, env=dict(os.environ))
    assert directory.exists() is not removed


# ── fluid doctor ─────────────────────────────────────────────────────────────────────────────


def test_doctor_counts_the_directories(here, garden, cache, monkeypatch, tmp_path):
    from fluid_build.cli.doctor import _check_tofu_data

    monkeypatch.chdir(tmp_path)
    assert _check_tofu_data() == []
    _used(here)
    _used(_workdir(garden), days_ago=0)
    old = _used(_workdir(tmp_path / "older"))
    (old / cleanup.NOTE_NAME).unlink()
    monkeypatch.setattr(cleanup, "_temporary_folders", lambda: [])
    _used(_workdir(tmp_path / "project"))
    shutil.rmtree(garden)
    shutil.rmtree(tmp_path / "project")
    used = cleanup.usage(os.environ)
    assert (used.directories, used.leaving, used.gone, used.unnoted) == (4, 1, 1, 1)
    assert used.complete and used.bytes >= 4000
    (row,) = _check_tofu_data()
    assert row["ok"] and "4 folders" in row["status"]
    assert "1 of workspaces deleted from a temporary folder: removed 7 days" in row["details"]
    assert "1 of other workspaces that are gone: kept" in row["details"]
    assert "1 that do not name their workspace" in row["details"] and str(cache) in row["details"]
    assert "rm " not in row["details"] and "delete" not in row["details"].replace("deleted", "")


@pytest.mark.parametrize(
    "flags, asked", [([], 0), (["--json"], 0), (["--verbose"], 1), (["--features-only"], 1)]
)
def test_doctor_walks_the_directories_only_for_a_table_it_prints(monkeypatch, flags, asked):
    from fluid_build.cli import doctor
    from tests.test_doctor_extras_notice import _run

    calls = []
    monkeypatch.setattr(doctor, "_check_tofu_data", lambda: calls.append(1) or [])
    _run(*flags)
    assert len(calls) == asked
