# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where OpenTofu keeps its data directory for a forge workdir.

OpenTofu writes ``.terraform`` (providers, the recorded backend) next to the module. With a
shared plugin cache (``TF_PLUGIN_CACHE_DIR``) its ``providers`` folder holds directory links
that lead out of the project, which the local DuckDB link walk refuses. So, when the operator has
not set ``TF_DATA_DIR``, forge keeps the data directory in the user cache, one folder per
workdir. Pinned here without ``tofu``: the choice of directory, what an operator's own setting
keeps, who reads the recorded backend from where, and the one-time import of a record an older
release left in the workdir. The real-``tofu`` rows are in ``test_iac_tofu_data_dir_real.py``.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.iac import data_dir, runner
from fluid_build.iac import state_migration as mig

pytestmark = pytest.mark.unit

S3 = {"bucket": "b", "key": "k", "region": "eu-west-1"}


@pytest.fixture
def cache_root(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "cache"
    root.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # an env with no XDG_CACHE_HOME
    monkeypatch.delenv("TF_DATA_DIR", raising=False)
    return root


@pytest.fixture
def workdir(tmp_path) -> Path:
    path = tmp_path / "project" / ".fluid" / "iac" / "aws" / "orders"
    path.mkdir(parents=True)
    return path


def _link(path: Path, target: Path) -> None:
    """``path`` as a link to ``target``; the test is skipped where links need a privilege."""
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("this machine does not let the test make links")


def _record(directory: Path, config: Dict[str, Any], kind: str = "s3") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "terraform.tfstate"
    path.write_text(json.dumps({"backend": {"type": kind, "config": config}}), encoding="utf-8")
    return path


class TestChoice:
    def test_the_directory_is_under_the_user_cache_and_outside_the_workdir(
        self, cache_root, workdir
    ):
        chosen = data_dir.data_dir_for(workdir, os.environ)
        assert chosen.parent == cache_root / "fluid" / "tofu-data"
        assert workdir not in chosen.parents and chosen not in workdir.parents

    def test_the_same_workdir_always_gets_the_same_directory(self, cache_root, workdir):
        first = data_dir.data_dir_for(workdir, os.environ)
        again = data_dir.data_dir_for(str(workdir) + "/", os.environ)
        assert first == again

    def test_a_link_to_the_workdir_gets_the_workdir_s_directory(self, cache_root, workdir):
        link = workdir.parent / "alias"
        _link(link, workdir)
        assert data_dir.data_dir_for(link, os.environ) == data_dir.data_dir_for(workdir, os.environ)

    def test_two_workdirs_get_two_directories(self, cache_root, workdir):
        other = workdir.parent / "other"
        other.mkdir()
        assert data_dir.data_dir_for(workdir, os.environ) != data_dir.data_dir_for(
            other, os.environ
        )

    def test_without_xdg_the_directory_is_under_the_home_cache(
        self, tmp_path, monkeypatch, workdir
    ):
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        chosen = data_dir.data_dir_for(workdir, {})
        assert chosen.parent == tmp_path / "home" / ".cache" / "fluid" / "tofu-data"

    def test_the_environment_given_names_the_cache_not_the_process(
        self, cache_root, tmp_path, workdir
    ):
        elsewhere = tmp_path / "elsewhere"
        chosen = data_dir.data_dir_for(workdir, {"XDG_CACHE_HOME": str(elsewhere)})
        assert chosen.parent == elsewhere / "fluid" / "tofu-data"

    def test_a_relative_cache_root_is_not_used(self, tmp_path, monkeypatch, workdir):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        chosen = data_dir.data_dir_for(workdir, {"XDG_CACHE_HOME": "relative/cache"})
        assert chosen.is_absolute()
        assert chosen.parent == tmp_path / "home" / ".cache" / "fluid" / "tofu-data"


class TestOperatorSetting:
    def test_an_operator_s_directory_is_used_as_it_is(self, cache_root, tmp_path, workdir):
        theirs = tmp_path / "theirs"
        assert data_dir.data_dir_for(workdir, {"TF_DATA_DIR": str(theirs)}) == theirs
        assert not data_dir.forge_chose({"TF_DATA_DIR": str(theirs)})

    def test_an_empty_setting_is_no_setting(self, cache_root, workdir):
        assert data_dir.forge_chose({"TF_DATA_DIR": ""})
        assert data_dir.data_dir_for(workdir, {"TF_DATA_DIR": ""}).parent.name == "tofu-data"

    def test_the_operator_s_directory_is_neither_made_nor_changed(
        self, cache_root, tmp_path, workdir
    ):
        theirs = tmp_path / "theirs"
        env = {"TF_DATA_DIR": str(theirs), "PATH": "/bin"}
        assert data_dir.env_for(workdir, env) == env
        assert not theirs.exists()

    def test_a_relative_directory_is_relative_to_the_workdir_not_to_forge_s_cwd(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        env = {"TF_DATA_DIR": "state-data"}
        assert data_dir.data_dir_for(workdir, env) == workdir / "state-data"
        _record(workdir / "state-data", S3)
        assert mig.recorded_backend(workdir, env) == {"s3": S3}
        assert mig.recorded_backend(elsewhere, env) is None

    def test_a_relative_directory_is_passed_to_tofu_unchanged(self, cache_root, workdir):
        # tofu runs with the workdir as its cwd and resolves it there.
        assert data_dir.env_for(workdir, {"TF_DATA_DIR": "state-data"}) == {
            "TF_DATA_DIR": "state-data"
        }


class TestOneCacheRoot:
    def test_it_is_the_root_the_other_forge_caches_use(self, cache_root, workdir):
        from fluid_build.paths import xdg_cache_home
        from fluid_build.profiler.dp import compile_cache

        assert xdg_cache_home(os.environ) == cache_root
        assert compile_cache.default_directory() == str(cache_root / "fluid" / "jax")
        assert data_dir.data_dir_for(workdir, os.environ).parent == (
            cache_root / "fluid" / "tofu-data"
        )

    def test_without_xdg_it_is_the_profile_folder_s_dot_cache(self, tmp_path, monkeypatch, workdir):
        """Windows reads ``~`` from ``USERPROFILE``: ``%USERPROFILE%\\.cache\\fluid\\tofu-data``."""
        home = tmp_path / "profile"
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        chosen = data_dir.data_dir_for(workdir, {})
        assert chosen.parent == home / ".cache" / "fluid" / "tofu-data"
        assert chosen.parts[-4:-1] == (".cache", "fluid", "tofu-data")


class TestTheDirectoryIsMade:
    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_it_is_private_to_the_user(self, cache_root, workdir):
        chosen = data_dir.ensure(workdir, os.environ)
        assert chosen.is_dir()
        assert stat.S_IMODE(chosen.stat().st_mode) == 0o700

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_a_link_in_its_place_is_refused(self, cache_root, tmp_path, workdir):
        chosen = data_dir.data_dir_for(workdir, os.environ)
        chosen.parent.mkdir(parents=True)
        target = tmp_path / "elsewhere"
        target.mkdir()
        _link(chosen, target)
        with pytest.raises(data_dir.DataDirError, match="link"):
            data_dir.ensure(workdir, os.environ)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_a_directory_others_can_write_to_is_refused(self, cache_root, workdir):
        chosen = data_dir.data_dir_for(workdir, os.environ)
        chosen.mkdir(parents=True)
        chosen.chmod(0o777)
        with pytest.raises(data_dir.DataDirError, match="writable"):
            data_dir.ensure(workdir, os.environ)

    def test_no_home_and_no_cache_root_falls_back_to_the_system_temp_folder(
        self, monkeypatch, tmp_path, workdir
    ):
        """A container run as an arbitrary user with ``HOME=/`` still keeps the data outside."""
        import tempfile

        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setattr(os.path, "expanduser", lambda p: p)
        chosen = data_dir.data_dir_for(workdir, {})
        assert chosen.parent.parent == Path(tempfile.gettempdir())
        assert chosen.parent.name.startswith("fluid-tofu-data-")
        assert workdir not in chosen.parents

    @pytest.mark.skipif(
        os.name != "posix" or (hasattr(os, "getuid") and os.getuid() == 0),
        reason="needs a user that a read-only folder stops",
    )
    def test_a_cache_that_cannot_be_written_falls_back_too(self, tmp_path, workdir):
        import tempfile

        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o500)
        try:
            chosen = data_dir.data_dir_for(workdir, {"XDG_CACHE_HOME": str(locked)})
            assert chosen.parent.parent == Path(tempfile.gettempdir())
        finally:
            locked.chmod(0o700)

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_the_folder_that_holds_it_is_checked_too(self, cache_root, workdir):
        chosen = data_dir.data_dir_for(workdir, os.environ)
        chosen.parent.mkdir(parents=True)
        chosen.parent.chmod(0o777)
        try:
            with pytest.raises(data_dir.DataDirError, match="writable"):
                data_dir.ensure(workdir, os.environ)
        finally:
            chosen.parent.chmod(0o700)


class TestEveryRunUsesIt:
    """``runner._run`` is the one ``Popen`` of ``tofu``."""

    def _spawn(self, monkeypatch, workdir, env) -> Dict[str, str]:
        seen: Dict[str, Any] = {}

        class FakeChild:
            returncode = 0
            args: List[str] = []

            def communicate(self, timeout=None):
                return "", ""

        def popen(argv, **kwargs):
            seen.update(kwargs)
            return FakeChild()

        monkeypatch.setattr(runner, "_require_tofu", lambda: "tofu")
        monkeypatch.setattr(subprocess, "Popen", popen)
        runner._run(["validate"], workdir=str(workdir), env=env, command="validate")
        return seen["env"]

    def test_tofu_gets_the_directory_outside_the_workdir(self, cache_root, workdir, monkeypatch):
        env = {"PATH": "/bin", "XDG_CACHE_HOME": str(cache_root)}
        given = self._spawn(monkeypatch, workdir, env)
        assert given["TF_DATA_DIR"] == str(data_dir.data_dir_for(workdir, env))
        assert Path(given["TF_DATA_DIR"]).is_dir()
        assert not (workdir / ".terraform").exists()

    def test_the_callers_environment_is_not_changed(self, cache_root, workdir, monkeypatch):
        env = {"PATH": "/bin"}
        self._spawn(monkeypatch, workdir, env)
        assert env == {"PATH": "/bin"}

    def test_an_operator_s_setting_reaches_tofu_untouched(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        theirs = str(tmp_path / "theirs")
        given = self._spawn(monkeypatch, workdir, {"TF_DATA_DIR": theirs})
        assert given["TF_DATA_DIR"] == theirs
        assert not Path(theirs).exists()

    def test_a_directory_that_cannot_be_used_stops_the_run(self, cache_root, workdir, monkeypatch):
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("tofu ran"))
        monkeypatch.setattr(runner, "_require_tofu", lambda: "tofu")
        chosen = data_dir.data_dir_for(workdir, {})
        chosen.parent.mkdir(parents=True)
        _link(chosen, workdir)
        with pytest.raises(data_dir.DataDirError):
            runner._run(["validate"], workdir=str(workdir), env={}, command="validate")


class TestScratch:
    def test_a_scratch_directory_keeps_its_own_data_inside_itself(self, cache_root, tmp_path):
        scratch = tmp_path / "scratch"
        env = data_dir.scratch_env({"TF_DATA_DIR": "/operator/dir", "A": "1"}, scratch)
        assert env == {"TF_DATA_DIR": str(scratch / ".terraform"), "A": "1"}
        # ``tofu`` run in it records the backend there, and the reader looks there.
        assert data_dir.data_dir_for(scratch, env) == scratch / ".terraform"

    def test_a_scratch_directory_adds_nothing_to_the_cache(self, cache_root, tmp_path):
        data_dir.scratch_env({}, tmp_path / "scratch")
        assert not any(cache_root.iterdir())


class TestRecordedBackend:
    def test_it_is_read_from_the_data_directory(self, cache_root, workdir):
        chosen = data_dir.data_dir_for(workdir, os.environ)
        _record(chosen, S3)
        assert mig.recorded_backend(workdir) == {"s3": S3}
        assert mig.records_backend(workdir, {"s3": {"bucket": "b", "key": "k"}})

    def test_an_operator_s_directory_is_where_it_is_read_from(self, cache_root, tmp_path, workdir):
        theirs = tmp_path / "theirs"
        _record(theirs, S3)
        env = {"TF_DATA_DIR": str(theirs)}
        assert mig.recorded_backend(workdir, env) == {"s3": S3}
        assert mig.recorded_backend(workdir, {}) is None

    def test_the_record_an_older_release_left_in_the_workdir_is_still_read(
        self, cache_root, workdir
    ):
        _record(workdir / ".terraform", S3)
        assert mig.recorded_backend(workdir) == {"s3": S3}

    def test_the_new_record_wins_over_the_old_one(self, cache_root, workdir):
        _record(workdir / ".terraform", {**S3, "key": "old"})
        _record(data_dir.data_dir_for(workdir, os.environ), S3)
        assert mig.recorded_backend(workdir)["s3"]["key"] == "k"

    def test_a_workdir_that_recorded_nothing_has_no_record(self, cache_root, workdir):
        assert mig.recorded_backend(workdir) is None


class TestUpgrade:
    """A workdir an older release initialised keeps its backend record: no surprise reconfigure."""

    def _init(self, monkeypatch, workdir):
        seen: Dict[str, Any] = {}
        monkeypatch.setattr(runner, "tofu_version", lambda: (1, 13, 1))

        def fake(args, **kwargs):
            seen["args"] = list(args)
            seen["record"] = (
                data_dir.data_dir_for(workdir, kwargs["env"]) / "terraform.tfstate"
            ).is_file()
            return runner.TofuResult("init", 0, "", "", [])

        monkeypatch.setattr(runner, "_run", fake)
        (workdir / "main.tf.json").write_text(
            json.dumps({"terraform": {"backend": {"s3": S3}}}), encoding="utf-8"
        )
        runner.tofu_init(str(workdir), env={})
        return seen

    def test_the_old_record_is_copied_into_the_data_directory_before_init(
        self, cache_root, workdir, monkeypatch
    ):
        old = _record(workdir / ".terraform", {**S3, "use_lockfile": True})
        old_text = old.read_text()
        seen = self._init(monkeypatch, workdir)
        new = data_dir.data_dir_for(workdir, {}) / "terraform.tfstate"
        assert seen["record"], "init ran before the record was in place"
        assert json.loads(new.read_text()) == json.loads(old_text)

    def test_the_first_run_after_upgrade_reconfigures_like_the_last_one_would_have(
        self, cache_root, workdir, monkeypatch
    ):
        # Recorded without the lock flag the module now passes: the same decision as before.
        _record(workdir / ".terraform", {**S3, "use_lockfile": None})
        seen = self._init(monkeypatch, workdir)
        assert "-reconfigure" in seen["args"]

    def test_an_up_to_date_old_record_causes_no_reconfigure(self, cache_root, workdir, monkeypatch):
        _record(workdir / ".terraform", {**S3, "use_lockfile": True})
        seen = self._init(monkeypatch, workdir)
        assert "-reconfigure" not in seen["args"]

    def test_the_copy_is_made_once(self, cache_root, workdir, monkeypatch):
        _record(workdir / ".terraform", {**S3, "use_lockfile": True})
        self._init(monkeypatch, workdir)
        new = data_dir.data_dir_for(workdir, {}) / "terraform.tfstate"
        newer = {"backend": {"type": "s3", "config": {**S3, "key": "newer"}}}
        new.write_text(json.dumps(newer), encoding="utf-8")
        self._init(monkeypatch, workdir)
        assert json.loads(new.read_text()) == newer

    def test_an_operator_s_directory_takes_no_old_record(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        _record(workdir / ".terraform", S3)
        theirs = tmp_path / "theirs"
        assert not data_dir.import_old_record(workdir, {"TF_DATA_DIR": str(theirs)})
        assert not theirs.exists()

    def test_a_record_that_is_a_link_is_not_followed(self, cache_root, tmp_path, workdir):
        secret = tmp_path / "secret.json"
        secret.write_text(json.dumps({"backend": {"type": "s3", "config": S3}}))
        (workdir / ".terraform").mkdir()
        _link(workdir / ".terraform" / "terraform.tfstate", secret)
        assert not data_dir.import_old_record(workdir, {})
        assert mig.recorded_backend(workdir) is None


class TestHandRunCommands:
    def test_a_directory_forge_chose_is_named_in_a_command_to_run_by_hand(
        self, cache_root, workdir
    ):
        text = data_dir.hand_run_prefix(workdir, os.environ)
        assert str(data_dir.data_dir_for(workdir, os.environ)) in text
        assert "TF_DATA_DIR" in text and text.endswith(" ")

    def test_an_operator_s_directory_needs_no_prefix(self, cache_root, tmp_path, workdir):
        assert data_dir.hand_run_prefix(workdir, {"TF_DATA_DIR": str(tmp_path)}) == ""


class TestTheOldFolderIsRemoved:
    """After a good ``init`` in the new directory, forge's own workdir loses its old
    ``.terraform``, so its provider links stop failing the DuckDB link walk."""

    def _old(self, workdir: Path) -> Path:
        old = workdir / ".terraform"
        (old / "providers" / "registry.opentofu.org" / "hashicorp" / "null").mkdir(parents=True)
        return old

    def _init(self, monkeypatch, workdir, *, ok=True, env=None):
        monkeypatch.setattr(runner, "tofu_version", lambda: (1, 13, 1))
        monkeypatch.setattr(
            runner, "_run", lambda args, **kw: runner.TofuResult("init", 0 if ok else 1, "", "", [])
        )
        return runner.tofu_init(str(workdir), backend=True, env=env or {})

    def test_it_is_removed_in_a_workdir_forge_made(self, cache_root, workdir, monkeypatch, caplog):
        old = self._old(workdir)
        with caplog.at_level("INFO", logger=runner.logger.name):
            self._init(monkeypatch, workdir)
        assert not old.exists()
        assert "tofu_old_data_dir_removed" in caplog.text

    def test_a_link_inside_it_is_removed_and_never_followed(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        outside = tmp_path / "plugin-cache" / "hashicorp"
        outside.mkdir(parents=True)
        (outside / "provider-binary").write_text("keep me")
        old = self._old(workdir)
        _link(old / "providers" / "cached", outside)
        self._init(monkeypatch, workdir)
        assert not old.exists()
        assert (outside / "provider-binary").read_text() == "keep me"

    def test_the_record_is_in_the_new_directory_before_the_old_one_goes(
        self, cache_root, workdir, monkeypatch
    ):
        self._old(workdir)
        _record(workdir / ".terraform", {**S3, "use_lockfile": True})
        self._init(monkeypatch, workdir)
        assert not (workdir / ".terraform").exists()
        assert mig.recorded_backend(workdir, {}) == {"s3": {**S3, "use_lockfile": True}}

    def test_a_workspace_choice_with_no_record_is_kept_too(self, cache_root, workdir, monkeypatch):
        """A local backend records no backend file; the workspace choice must survive the removal."""
        self._old(workdir)
        (workdir / ".terraform" / "environment").write_text("qa", encoding="utf-8")
        self._init(monkeypatch, workdir)
        assert not (workdir / ".terraform").exists()
        assert (data_dir.data_dir_for(workdir, {}) / "environment").read_text() == "qa"

    def test_the_import_leaves_no_temporary_file_and_never_overwrites(
        self, cache_root, workdir, monkeypatch
    ):
        self._old(workdir)
        _record(workdir / ".terraform", S3)
        chosen = data_dir.ensure(workdir, {})
        (chosen / "terraform.tfstate").write_text("newer", encoding="utf-8")
        assert not data_dir.import_old_record(workdir, {})
        assert (chosen / "terraform.tfstate").read_text() == "newer"
        assert {p.name for p in chosen.iterdir()} == {"terraform.tfstate", "fluid-workspace.json"}

    def test_the_workspace_choice_comes_with_the_record(self, cache_root, workdir, monkeypatch):
        self._old(workdir)
        _record(workdir / ".terraform", S3)
        (workdir / ".terraform" / "environment").write_text("qa", encoding="utf-8")
        self._init(monkeypatch, workdir)
        assert (data_dir.data_dir_for(workdir, {}) / "environment").read_text() == "qa"

    def test_a_folder_a_user_named_is_left_alone(self, cache_root, tmp_path, monkeypatch):
        mine = tmp_path / "my-tofu-stack"
        mine.mkdir()
        old = self._old(mine)
        self._init(monkeypatch, mine)
        assert old.is_dir()

    def test_an_old_record_and_an_unusable_directory_fail_the_init_without_a_traceback(
        self, cache_root, workdir, monkeypatch
    ):
        self._old(workdir)
        _record(workdir / ".terraform", S3)
        chosen = data_dir.data_dir_for(workdir, {})
        chosen.parent.mkdir(parents=True)
        chosen.parent.chmod(0o777)
        try:
            result = self._init(monkeypatch, workdir)
        finally:
            chosen.parent.chmod(0o700)
        assert not result.ok and "writable" in result.stderr
        assert (workdir / ".terraform").is_dir()

    def test_a_failed_init_removes_nothing(self, cache_root, workdir, monkeypatch):
        old = self._old(workdir)
        self._init(monkeypatch, workdir, ok=False)
        assert old.is_dir()

    def test_an_operator_s_directory_removes_nothing(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        old = self._old(workdir)
        self._init(monkeypatch, workdir, env={"TF_DATA_DIR": str(tmp_path / "theirs")})
        assert old.is_dir()

    def test_a_link_in_place_of_the_folder_is_left_alone(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        target = tmp_path / "somewhere"
        target.mkdir()
        (target / "file").write_text("keep me")
        _link(workdir / ".terraform", target)
        self._init(monkeypatch, workdir)
        assert (target / "file").read_text() == "keep me"
        assert (workdir / ".terraform").is_symlink()


class TestInitFailures:
    def _run_failing(self, monkeypatch, workdir, stderr, env=None):
        monkeypatch.setattr(runner, "tofu_version", lambda: (1, 13, 1))
        monkeypatch.setattr(
            runner, "_run", lambda args, **kw: runner.TofuResult("init", 1, "", stderr, [])
        )
        return runner.tofu_init(str(workdir), backend=False, env=env or {})

    def test_a_directory_that_cannot_be_used_fails_the_init_with_the_reason(
        self, cache_root, workdir, monkeypatch
    ):
        def refuse(*args, **kwargs):
            raise data_dir.DataDirError("the folder belongs to another user")

        monkeypatch.setattr(runner, "_run", refuse)
        result = runner.tofu_init(str(workdir), backend=False, env={})
        assert not result.ok and "belongs to another user" in result.stderr

    def test_a_changed_backend_names_the_folder_that_kept_the_old_record(
        self, cache_root, workdir, monkeypatch
    ):
        result = self._run_failing(monkeypatch, workdir, "Error: Backend configuration changed")
        assert str(data_dir.data_dir_for(workdir, {})) in result.stderr
        assert "delete that folder" in result.stderr

    def test_another_failure_gets_no_such_note(self, cache_root, workdir, monkeypatch):
        result = self._run_failing(monkeypatch, workdir, "Error: provider not found")
        assert "delete that folder" not in result.stderr

    def test_an_operator_s_directory_gets_no_such_note(
        self, cache_root, tmp_path, workdir, monkeypatch
    ):
        result = self._run_failing(
            monkeypatch,
            workdir,
            "Error: Backend configuration changed",
            env={"TF_DATA_DIR": str(tmp_path / "theirs")},
        )
        assert "delete that folder" not in result.stderr


class TestScratchRunsKeepTheirOwnData:
    def test_a_state_probe_runs_in_its_own_directory(self, cache_root, tmp_path, monkeypatch):
        seen = []

        def init(path, **kwargs):
            seen.append((path, kwargs["env"].get("TF_DATA_DIR")))
            return runner.TofuResult("init", 0, "", "", [])

        monkeypatch.setattr(runner, "tofu_init", init)
        monkeypatch.setattr(
            runner,
            "tofu_state_pull",
            lambda path, env: seen.append((path, env["TF_DATA_DIR"]))
            or runner.TofuResult("state-pull", 0, "", "", []),
        )
        mig._probe(tmp_path / "probe", {"s3": S3}, {"TF_DATA_DIR": "/operator/dir"})
        assert seen, "the probe ran nothing"
        for path, chosen in seen:
            assert chosen == str(Path(path) / ".terraform"), (path, chosen)


class TestHintsForCommandsRunByHand:
    def test_the_engine_hints_carry_the_setting(self, cache_root, workdir):
        from fluid_build.cli import _apply_opentofu_engine as engine

        text = engine._data_dir_note(str(workdir), os.environ)
        assert text.startswith(" (with TF_DATA_DIR=") and text.endswith(" set)")
        assert engine._data_dir_note(str(workdir), {"TF_DATA_DIR": "/theirs"}) == ""

    def test_the_apply_failure_hint_names_the_directory(self, cache_root, workdir):
        from fluid_build.cli import _apply_opentofu_engine as engine

        result = runner.TofuResult("apply", 1, "", "Error: Error acquiring the state lock", [])
        err = engine._apply_failure(result, str(workdir))
        joined = "\n".join(err.suggestions)
        assert "TF_DATA_DIR=" in joined
        assert str(data_dir.data_dir_for(workdir, os.environ)) in joined
