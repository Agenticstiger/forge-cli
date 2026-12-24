# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""OpenTofu's data directory outside the workdir, against the real ``tofu``.

With a shared plugin cache OpenTofu fills ``<workdir>/.terraform/providers`` with directory
links that lead out of the project. forge sets ``TF_DATA_DIR`` to a per-workdir directory in the
user cache (``fluid_build/iac/data_dir.py``), so the workdir holds no link. These tests run the
runner's own init, plan and apply of a saved plan with ``hashicorp/null``.

An offline run points ``TF_CLI_CONFIG_FILE`` at a ``filesystem_mirror`` holding the provider; the tests pass it through ``build_tofu_env`` like any
operator's setting. The pure choices are pinned in ``test_tofu_data_dir.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List

import pytest

from fluid_build.iac import data_dir, data_dir_cleanup, runner
from fluid_build.iac.credentials import build_tofu_env
from tests._infrastructure.tofu_report import skip_on_registry_outage

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.skipif(shutil.which("tofu") is None, reason="tofu binary not installed"),
]

_MODULE = {
    "terraform": {
        "required_providers": {"null": {"source": "hashicorp/null", "version": "~> 3.0"}}
    },
    "resource": {"null_resource": {"marker": {"triggers": {"release": "1"}}}},
}


def _links_under(root: Path) -> List[str]:
    """Every link anywhere under ``root`` (the walk does not follow any)."""
    found = []
    for base, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            if os.path.islink(os.path.join(base, name)):
                found.append(os.path.relpath(os.path.join(base, name), root))
    return found


def _skip_on_registry_outage(result: runner.TofuResult) -> None:
    if not result.ok:
        skip_on_registry_outage((result.stderr or "") + (result.stdout or ""))


@pytest.fixture
def shared_cache(tmp_path, monkeypatch) -> Path:
    """A plugin cache of this test's own, the setting that made links in the workdir."""
    cache = tmp_path / "plugin-cache"
    cache.mkdir()
    monkeypatch.setenv("TF_PLUGIN_CACHE_DIR", str(cache))
    monkeypatch.setenv("TF_PLUGIN_CACHE_MAY_BREAK_DEPENDENCY_LOCK_FILE", "true")
    monkeypatch.delenv("TF_DATA_DIR", raising=False)
    # Two tests list the folder of all data directories: other workers share the run's own.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "user-cache"))
    return cache


@pytest.fixture
def workdir(tmp_path) -> Path:
    path = tmp_path / "project" / ".fluid" / "iac" / "aws" / "orders"
    path.mkdir(parents=True)
    (path / "main.tf.json").write_text(json.dumps(_MODULE), encoding="utf-8")
    return path


def _init(workdir: Path, env: Dict[str, str]) -> runner.TofuResult:
    result = runner.tofu_init(str(workdir), backend=False, env=env)
    _skip_on_registry_outage(result)
    assert result.ok, result.stderr or result.stdout
    return result


def test_an_init_with_a_shared_plugin_cache_leaves_no_link_in_the_workdir(
    tmp_path, shared_cache, workdir
):
    # The control: tofu on its own, as every release before this one ran it.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "main.tf.json").write_text(json.dumps(_MODULE), encoding="utf-8")
    raw = subprocess.run(
        [shutil.which("tofu"), "init", "-backend=false", "-input=false", "-no-color"],
        cwd=plain,
        env=build_tofu_env(),
        capture_output=True,
        text=True,
    )
    _skip_on_registry_outage(runner.TofuResult("init", raw.returncode, raw.stdout, raw.stderr))
    assert raw.returncode == 0, raw.stderr
    assert _links_under(plain), "the control made no link, so the test proves nothing"

    env = build_tofu_env()
    _init(workdir, env)
    assert _links_under(workdir) == []
    assert not (workdir / ".terraform").exists()
    chosen = data_dir.data_dir_for(workdir, env)
    assert (chosen / "providers").is_dir()
    assert chosen not in workdir.parents and workdir not in chosen.parents


def test_the_same_workdir_uses_the_same_directory_on_the_next_run(shared_cache, workdir):
    env = build_tofu_env()
    _init(workdir, env)
    first = sorted(p.name for p in data_dir.data_dir_for(workdir, env).parent.iterdir())
    _init(workdir, env)
    assert sorted(p.name for p in data_dir.data_dir_for(workdir, env).parent.iterdir()) == first
    assert len(first) >= 1


def test_an_operator_s_directory_is_used_and_forge_makes_none(tmp_path, shared_cache, workdir):
    theirs = tmp_path / "operator-data"
    env = {**build_tofu_env(), "TF_DATA_DIR": str(theirs)}
    before = set(Path(data_dir.data_dir_for(workdir, build_tofu_env()).parent).glob("*"))
    _init(workdir, env)
    assert (theirs / "providers").is_dir()
    assert not (workdir / ".terraform").exists()
    after = set(Path(data_dir.data_dir_for(workdir, build_tofu_env()).parent).glob("*"))
    assert after == before


def test_plan_then_apply_of_the_saved_plan_with_the_directory_outside(shared_cache, workdir):
    env = build_tofu_env()
    _init(workdir, env)
    plan = runner.tofu_plan(str(workdir), env=env)
    assert plan.ok, plan.stderr or plan.stdout
    assert runner.change_summary(plan)["add"] == 1
    applied = runner.tofu_apply(str(workdir), env=env)
    assert applied.ok, applied.stderr or applied.stdout
    assert (workdir / "terraform.tfstate").is_file(), "local state stays beside the module"
    assert _links_under(workdir) == []
    again = runner.tofu_plan(str(workdir), env=env)
    assert again.ok and runner.change_summary(again) == {"add": 0, "change": 0, "remove": 0}


def test_a_saved_plan_applies_on_a_machine_that_only_ran_init_again(shared_cache, workdir):
    """A pipeline plans in one job and applies in another: the apply's job has an empty cache,
    runs ``init`` (every run does) and applies the plan the first job saved."""
    env = build_tofu_env()
    _init(workdir, env)
    assert runner.tofu_plan(str(workdir), env=env).ok
    shutil.rmtree(data_dir.data_dir_for(workdir, env))  # the second job starts empty
    _init(workdir, env)
    applied = runner.tofu_apply(str(workdir), env=env)
    assert applied.ok, applied.stderr or applied.stdout


def test_a_workdir_an_older_release_initialised_goes_on_without_a_reinit_surprise(
    shared_cache, workdir
):
    """An older release put ``.terraform`` (with its provider links) in the workdir and applied.
    The first run of this one initialises again, reads the same local state and plans no change."""
    old = {**build_tofu_env(), "TF_DATA_DIR": str(workdir / ".terraform")}
    _init(workdir, old)
    assert runner.tofu_plan(str(workdir), env=old).ok
    assert runner.tofu_apply(str(workdir), env=old).ok
    assert _links_under(workdir), "the old layout holds provider links"

    env = build_tofu_env()
    _init(workdir, env)
    # forge's own workdir loses the old folder and its links with the first init that works.
    assert not (workdir / ".terraform").exists()
    assert _links_under(workdir) == []
    plan = runner.tofu_plan(str(workdir), env=env)
    assert plan.ok, plan.stderr or plan.stdout
    assert runner.change_summary(plan) == {"add": 0, "change": 0, "remove": 0}


def test_tofu_leaves_the_note_of_the_workspace_alone_and_keeps_no_state_beside_it(
    shared_cache, workdir
):
    """What ``iac/data_dir_cleanup.py`` rests on: its note survives every command, and removing the
    directory loses no state."""
    env = build_tofu_env()
    _init(workdir, env)
    chosen = data_dir.data_dir_for(workdir, env)
    noted = (chosen / data_dir_cleanup.NOTE_NAME).read_text()
    assert json.loads(noted)["workdir"] == os.path.realpath(workdir)
    assert runner.tofu_plan(str(workdir), env=env).ok
    assert runner.tofu_apply(str(workdir), env=env).ok
    assert (chosen / data_dir_cleanup.NOTE_NAME).read_text() == noted

    shutil.rmtree(chosen)
    _init(workdir, env)
    again = runner.tofu_plan(str(workdir), env=env)
    assert again.ok, again.stderr or again.stdout
    assert runner.change_summary(again)["add"] == 0
