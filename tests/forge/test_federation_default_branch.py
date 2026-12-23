# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A refreshed clone of a git upstream reads the branch that is the upstream's default now.

The upstream is a real repository on disk, reached as ``file://`` so that ``--depth`` counts, and
git runs. Each test clones or refreshes through ``_git_clone_or_pull_via_shellout``, as
``fluid apply`` does when the digest cache does not answer.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fluid_build.forge import federation

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed"),
]

CONTRACT = "library.loans.fluid.yaml"


@pytest.fixture(autouse=True)
def _hermetic_git(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("FLUID_FEDERATION_TIMEOUT_SECONDS", "30")


class Upstream:
    """A repository with one contract, whose default branch is ``main`` at first."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit("first")

    def git(self, *args: str) -> str:
        who = ["-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false"]
        done = subprocess.run(
            ["git", *who, *args], cwd=self.path, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def commit(self, text: str) -> None:
        (self.path / CONTRACT).write_text(text)
        self.git("add", CONTRACT)
        self.git("commit", "-q", "-m", text)

    def make_default(self, branch: str, text: str) -> None:
        """``branch`` is new, holds ``text`` and is what ``HEAD`` names."""
        self.git("checkout", "-q", "-b", branch)
        self.commit(text)


@pytest.fixture
def upstream(tmp_path: Path) -> Upstream:
    return Upstream(tmp_path / "upstream")


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache" / "library"


def _read(upstream: Upstream, cache: Path) -> Any:
    """The contract after a clone or a refresh; ``None`` when git could not make one."""
    cache.parent.mkdir(exist_ok=True)
    done = federation._git_clone_or_pull_via_shellout(
        remote_url=upstream.path.as_uri(), cache_dir=cache, workspace_id="library"
    )
    return (cache / CONTRACT).read_text() if done else None


def test_a_new_default_branch_is_read_while_the_old_one_stays(
    upstream: Upstream, cache: Path
) -> None:
    assert _read(upstream, cache) == "first"
    upstream.make_default("trunk", "second")
    assert "main" in upstream.git("branch", "--format=%(refname:short)").split()
    assert _read(upstream, cache) == "second"


def test_a_new_default_branch_is_read_when_the_old_one_is_gone(
    upstream: Upstream, cache: Path
) -> None:
    assert _read(upstream, cache) == "first"
    upstream.make_default("trunk", "second")
    upstream.git("branch", "-q", "-D", "main")
    assert _read(upstream, cache) == "second"


def test_a_new_commit_on_the_same_default_branch_is_read(upstream: Upstream, cache: Path) -> None:
    assert _read(upstream, cache) == "first"
    upstream.commit("second")
    assert _read(upstream, cache) == "second"
    assert _read(upstream, cache) == "second"


def test_the_branch_can_change_again_and_back(upstream: Upstream, cache: Path) -> None:
    assert _read(upstream, cache) == "first"
    upstream.make_default("trunk", "second")
    assert _read(upstream, cache) == "second"
    upstream.git("checkout", "-q", "main")
    assert _read(upstream, cache) == "first"


def test_a_clone_an_older_version_refreshed_is_used_as_it_is(
    upstream: Upstream, cache: Path
) -> None:
    """The commands of the releases before, on the cache they left."""
    cache.parent.mkdir()
    for argv in (
        ["clone", "--depth", "1", "--", upstream.path.as_uri(), str(cache)],
        ["-C", str(cache), "fetch", "--depth", "1", "origin"],
        ["-C", str(cache), "reset", "--hard", "origin/HEAD"],
    ):
        subprocess.run(["git", *argv], check=True, capture_output=True)
    marker = cache / ".git" / "kept"
    marker.write_text("")
    upstream.make_default("trunk", "second")
    assert _read(upstream, cache) == "second"
    assert marker.exists(), "refreshed, not cloned again"


def test_only_the_last_commit_is_fetched(upstream: Upstream, cache: Path) -> None:
    assert _read(upstream, cache) == "first"
    for text in ("second", "third", "fourth"):
        upstream.commit(text)
    assert _read(upstream, cache) == "fourth"
    count = subprocess.run(
        ["git", "-C", str(cache), "rev-list", "--count", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert count == "1"


def test_a_refresh_does_not_need_what_another_run_can_empty(
    upstream: Upstream, cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each ``git fetch`` empties ``FETCH_HEAD`` first, here between the two steps of a refresh."""
    assert _read(upstream, cache) == "first"
    upstream.commit("second")
    run = subprocess.run
    emptied = []

    def another_run_starts(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if "reset" in argv:
            (cache / ".git" / "FETCH_HEAD").write_text("")
            emptied.append(argv)
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", another_run_starts)
    assert _read(upstream, cache) == "second"
    assert emptied


def test_a_git_that_prunes_keeps_what_it_fetched(
    upstream: Upstream, cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "gitconfig"
    config.write_text("[fetch]\n\tprune = true\n\tpruneTags = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    assert _read(upstream, cache) == "first"
    upstream.make_default("trunk", "second")
    for _ in range(2):
        assert _read(upstream, cache) == "second"
