# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The directory JAX keeps compiled programs in for a privacy selection.

JAX trusts what it reads from that directory and runs it, so the tests hold the module to the
rules that make a user-only directory safe: owned by the user, mode 0700, never a link, and off
when any of that fails. A fake ``jax`` stands in for the real one, which would keep the settings
in this process for every later test.
"""

from __future__ import annotations

import os
import sys
import time
import types

import pytest

from fluid_build.profiler.dp import compile_cache, selection

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name != "posix", reason="the private-directory checks are POSIX"),
]


class _Config:
    def __init__(self, directory=None):
        self.jax_compilation_cache_dir = directory
        self.updates = {}

    def update(self, name, value):
        self.updates[name] = value


@pytest.fixture
def fake_jax(monkeypatch):
    module = types.SimpleNamespace(config=_Config())
    monkeypatch.setitem(sys.modules, "jax", module)
    for name in (
        compile_cache.CACHE_DIR_ENV,
        compile_cache.CACHE_SWITCH_ENV,
        "JAX_COMPILATION_CACHE_DIR",
        "JAX_PERSISTENT_CACHE_MIN_COMPILE_TIME_SECS",
    ):
        monkeypatch.delenv(name, raising=False)
    return module


@pytest.fixture
def cache_home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    return tmp_path / "xdg" / "fluid" / "jax"


def _mode(path):
    return os.stat(path).st_mode & 0o777


def test_the_default_directory_is_under_the_cache_home(cache_home, tmp_path):
    assert compile_cache.default_directory() == str(cache_home)


def test_without_a_cache_home_the_default_is_under_the_home_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert compile_cache.default_directory() == str(tmp_path / ".cache" / "fluid" / "jax")


def test_a_relative_cache_home_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", "relative/path")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert compile_cache.default_directory() == str(tmp_path / ".cache" / "fluid" / "jax")


def test_it_creates_a_private_directory_and_points_jax_at_it(fake_jax, cache_home):
    assert compile_cache.configure() == str(cache_home)
    assert _mode(cache_home) == 0o700
    assert _mode(cache_home.parent) == 0o700
    assert fake_jax.config.updates == {
        "jax_compilation_cache_dir": str(cache_home),
        "jax_persistent_cache_min_compile_time_secs": 0.0,
    }


def test_each_new_level_is_private_whatever_the_umask(fake_jax, cache_home):
    old = os.umask(0o000)
    try:
        assert compile_cache.configure() == str(cache_home)
    finally:
        os.umask(old)
    assert _mode(cache_home) == _mode(cache_home.parent) == 0o700


def test_the_users_own_threshold_is_kept(fake_jax, cache_home, monkeypatch):
    monkeypatch.setenv("JAX_PERSISTENT_CACHE_MIN_COMPILE_TIME_SECS", "5")
    compile_cache.configure()
    assert "jax_persistent_cache_min_compile_time_secs" not in fake_jax.config.updates
    assert fake_jax.config.updates["jax_compilation_cache_dir"] == str(cache_home)


def test_a_directory_jax_already_has_is_kept_when_it_passes_the_checks(
    fake_jax, cache_home, tmp_path
):
    theirs = tmp_path / "theirs"
    theirs.mkdir(mode=0o700)
    fake_jax.config.jax_compilation_cache_dir = str(theirs)
    assert compile_cache.configure() is None
    assert fake_jax.config.updates == {}
    assert not cache_home.exists()


def test_a_directory_jax_already_has_is_replaced_when_it_fails_the_checks(
    fake_jax, cache_home, tmp_path, caplog
):
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    os.chmod(theirs, 0o777)
    fake_jax.config.jax_compilation_cache_dir = str(theirs)
    try:
        with caplog.at_level("WARNING"):
            assert compile_cache.configure() == str(cache_home)
    finally:
        os.chmod(theirs, 0o700)
    assert fake_jax.config.updates["jax_compilation_cache_dir"] == str(cache_home)
    assert "ignoring JAX's own cache directory" in caplog.text


def test_the_cache_goes_off_when_neither_directory_passes(fake_jax, cache_home, tmp_path):
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    os.chmod(theirs, 0o777)
    cache_home.parent.mkdir(parents=True)
    cache_home.mkdir()
    os.chmod(cache_home, 0o755)
    fake_jax.config.jax_compilation_cache_dir = str(theirs)
    try:
        assert compile_cache.configure() is None
    finally:
        os.chmod(theirs, 0o700)
        os.chmod(cache_home, 0o700)
    assert fake_jax.config.updates == {"jax_compilation_cache_dir": None}


def test_a_run_as_root_makes_no_directory(fake_jax, cache_home, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 0)
    assert compile_cache.configure() is None
    assert not cache_home.parent.exists()


@pytest.mark.parametrize("value", ["off", "OFF", "0", "false", "no"])
def test_it_can_be_turned_off_and_then_loads_nothing(monkeypatch, cache_home, value):
    monkeypatch.delitem(sys.modules, "jax", raising=False)
    monkeypatch.setenv(compile_cache.CACHE_SWITCH_ENV, value)
    assert compile_cache.configure() is None
    assert "jax" not in sys.modules
    assert not cache_home.exists()


def test_another_directory_can_be_named(fake_jax, tmp_path, monkeypatch):
    other = tmp_path / "mine"
    monkeypatch.setenv(compile_cache.CACHE_DIR_ENV, str(other))
    assert compile_cache.configure() == str(other)
    assert _mode(other) == 0o700


def test_a_relative_directory_is_refused(fake_jax, monkeypatch, caplog):
    monkeypatch.setenv(compile_cache.CACHE_DIR_ENV, "cache")
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "not an absolute path" in caplog.text
    assert fake_jax.config.updates == {}


@pytest.mark.parametrize("mode", [0o750, 0o755, 0o770, 0o707, 0o777, 0o500])
def test_a_directory_that_is_not_exactly_0700_is_refused(fake_jax, cache_home, caplog, mode):
    cache_home.mkdir(parents=True)
    os.chmod(cache_home, mode)
    try:
        with caplog.at_level("WARNING"):
            assert compile_cache.configure() is None
    finally:
        os.chmod(cache_home, 0o700)
    assert "not 0700" in caplog.text
    assert fake_jax.config.updates == {}


def test_a_symlink_is_refused_even_when_it_points_at_a_private_directory(
    fake_jax, cache_home, tmp_path, caplog
):
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    cache_home.parent.mkdir(parents=True)
    cache_home.symlink_to(target)
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "without following a link" in caplog.text
    assert fake_jax.config.updates == {}


def test_a_directory_of_another_user_is_refused(fake_jax, cache_home, monkeypatch, caplog):
    cache_home.mkdir(parents=True)
    os.chmod(cache_home, 0o700)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(cache_home).st_uid + 1)
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "another user" in caplog.text
    assert fake_jax.config.updates == {}


def test_a_file_in_place_of_the_directory_is_refused(fake_jax, cache_home):
    cache_home.parent.mkdir(parents=True)
    cache_home.write_text("not a directory")
    assert compile_cache.configure() is None
    assert fake_jax.config.updates == {}


def test_a_platform_that_cannot_check_is_refused(fake_jax, cache_home, monkeypatch, caplog):
    monkeypatch.setattr(compile_cache, "_can_check_privacy", lambda: False)
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "cannot check" in caplog.text
    assert not cache_home.exists()


def test_a_missing_home_turns_the_cache_off(fake_jax, monkeypatch, caplog):
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", "")
    monkeypatch.setattr(os.path, "expanduser", lambda p: p)
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "no home directory" in caplog.text


def test_a_jax_that_is_not_installed_leaves_the_selection_to_say_so(monkeypatch, cache_home):
    monkeypatch.setitem(sys.modules, "jax", None)  # an import of it raises ImportError
    assert compile_cache.configure() is None
    assert not cache_home.exists()


def test_a_jax_that_rejects_the_setting_does_not_stop_the_selection(fake_jax, cache_home, caplog):
    def refuse(name, value):
        raise ValueError("unknown option")

    fake_jax.config.update = refuse
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "unknown option" in caplog.text


def test_old_files_are_removed_and_the_rest_is_kept(fake_jax, cache_home):
    cache_home.mkdir(parents=True)
    os.chmod(cache_home, 0o700)
    old, fresh = cache_home / ("a-" + "0" * 64 + "-cache"), cache_home / (
        "b-" + "1" * 64 + "-cache"
    )
    old.write_bytes(b"x")
    fresh.write_bytes(b"y")
    stale = time.time() - (compile_cache.MAX_AGE_DAYS + 1) * 86400
    os.utime(old, (stale, stale))
    assert compile_cache.configure() == str(cache_home)
    assert not old.exists() and fresh.exists()


def test_the_prune_leaves_directories_and_links_alone(fake_jax, cache_home, tmp_path):
    cache_home.mkdir(parents=True)
    os.chmod(cache_home, 0o700)
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    stale = time.time() - (compile_cache.MAX_AGE_DAYS + 1) * 86400
    os.utime(outside, (stale, stale))
    (cache_home / "link").symlink_to(outside)
    folder = cache_home / "folder"
    folder.mkdir()
    os.utime(folder, (stale, stale))
    compile_cache.configure()
    assert outside.exists() and (cache_home / "link").is_symlink() and folder.is_dir()


def test_a_selection_sets_the_cache_up_after_its_checks_and_before_importing_packages(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(compile_cache, "configure", lambda: calls.append("configure"))

    def stop(*args, **kwargs):
        calls.append("import")
        raise selection.SelectionUnavailable("stop here")

    monkeypatch.setattr(selection, "_import_selection_packages", stop)
    columns = ("a", "b")
    levels = {"a": ("x", "y"), "b": ("x", "y")}
    rows = [("x", "x"), ("y", "y")]
    with pytest.raises(ValueError):
        selection.select_cliques(rows, columns, levels, {("a", "b"): 1}, 1, 1, method="nope")
    assert calls == []
    with pytest.raises(selection.SelectionUnavailable):
        from fractions import Fraction

        selection.select_cliques(rows, columns, levels, {("a", "b"): 1}, Fraction(1, 4), 1)
    assert calls == ["configure", "import"]


def test_a_parent_another_user_can_write_to_is_refused(fake_jax, cache_home, caplog):
    cache_home.parent.mkdir(parents=True)
    os.chmod(cache_home.parent, 0o770)
    try:
        with caplog.at_level("WARNING"):
            assert compile_cache.configure() is None
    finally:
        os.chmod(cache_home.parent, 0o700)
    assert "can be changed by another user" in caplog.text
    assert fake_jax.config.updates == {}


def test_a_parent_of_another_user_is_refused(fake_jax, cache_home, monkeypatch, caplog):
    cache_home.parent.mkdir(parents=True)
    real = os.stat(cache_home.parent).st_uid
    monkeypatch.setattr(os, "getuid", lambda: real + 1000)
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert fake_jax.config.updates == {}


def test_a_run_as_root_is_refused(fake_jax, cache_home, monkeypatch, caplog):
    monkeypatch.setattr(os, "getuid", lambda: 0)
    with caplog.at_level("WARNING"):
        assert compile_cache.configure() is None
    assert "run as root" in caplog.text


def test_a_directory_made_by_a_second_first_run_is_accepted(fake_jax, cache_home, monkeypatch):
    real = os.mkdir

    def racing(path, mode=0o777):
        real(path, mode)
        raise FileExistsError(path)

    monkeypatch.setattr(os, "mkdir", racing)
    assert compile_cache.configure() == str(cache_home)


def test_a_threshold_set_on_jax_config_is_kept(fake_jax, cache_home):
    fake_jax.config.jax_persistent_cache_min_compile_time_secs = 5.0
    assert compile_cache.configure() == str(cache_home)
    assert "jax_persistent_cache_min_compile_time_secs" not in fake_jax.config.updates


def test_the_prune_never_removes_a_file_jax_did_not_write(fake_jax, cache_home):
    cache_home.mkdir(parents=True)
    os.chmod(cache_home, 0o700)
    stale = time.time() - (compile_cache.MAX_AGE_DAYS + 1) * 86400
    foreign = cache_home / "id_ed25519"
    foreign.write_bytes(b"secret")
    lookalike = cache_home / "notes-cache"
    lookalike.write_bytes(b"mine")
    entry = cache_home / ("jit_f-" + "a" * 64 + "-cache")
    entry.write_bytes(b"x")
    for path in (foreign, lookalike, entry):
        os.utime(path, (stale, stale))
    compile_cache.configure()
    assert foreign.exists() and lookalike.exists() and not entry.exists()
