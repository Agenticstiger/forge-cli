# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A link at a name OpenTofu opens itself in the workdir does not take its files outside the
project. The last tests run the real ``tofu`` on a module without a provider."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _diff_state
from fluid_build.cli.security import FluidCLIError
from fluid_build.iac.workdir_names import PLAN_NAMES, clear_lock_link

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="needs symbolic links"),
]

NOTE = "kept\n"
LOCK = ".terraform.tfstate.lock.info"
SCRATCH = (*PLAN_NAMES, LOCK, f"terraform.tfstate.d/dev/{LOCK}")
KEPT = [
    "terraform.tfstate",
    "terraform.tfstate.backup",
    "terraform.tfstate.1700000000.backup",
    "terraform.tfstate.d",
    "terraform.tfstate.d/dev",
    "terraform.tfstate.d/dev/terraform.tfstate",
    "errored.tfstate",
]


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[Path, Path]:
    """``(project, shed)``: the project, which is the working folder, and a folder outside it."""
    project, shed = tmp_path / "library", tmp_path / "shed"
    project.mkdir()
    shed.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.delenv("TF_DATA_DIR", raising=False)
    return project, shed


def _target(project: Path) -> engine.StateTarget:
    return engine.StateTarget(
        workdir=project / ".fluid" / "iac" / "aws" / "loans",
        backend=None,
        origin="default",
        project=project,
    )


def _workdir(project: Path) -> Path:
    workdir = _target(project).workdir
    workdir.mkdir(parents=True)
    return workdir


def _link(where: Path, to: Path) -> None:
    where.parent.mkdir(parents=True, exist_ok=True)
    where.symlink_to(to)


def test_the_names_of_the_plans_are_the_ones_forge_uses() -> None:
    assert {engine._WORKDIR_PLAN, _diff_state.PLAN_FILE} == set(PLAN_NAMES)


@pytest.mark.parametrize("there", [True, False], ids=["to a file", "to nothing"])
@pytest.mark.parametrize("name", SCRATCH)
def test_a_link_at_a_scratch_name_is_removed(
    places: Tuple[Path, Path], name: str, there: bool
) -> None:
    project, shed = places
    workdir = _workdir(project)
    if there:
        (shed / "notes.txt").write_text(NOTE)
    _link(workdir / name, shed / "notes.txt")

    engine.make_workdir(_target(project))

    assert not os.path.lexists(workdir / name)
    assert not there or (shed / "notes.txt").read_text() == NOTE


@pytest.mark.parametrize("there", [True, False], ids=["to something", "to nothing"])
@pytest.mark.parametrize("name", KEPT)
def test_a_link_to_a_place_outside_the_project_is_refused(
    places: Tuple[Path, Path], name: str, there: bool
) -> None:
    project, shed = places
    workdir = _workdir(project)
    _link(workdir / "tfplan", shed / "plan")
    away = shed / "away"
    if there:
        away.mkdir() if name.endswith((".d", "dev")) else away.write_text(NOTE)
    _link(workdir / name, away)

    with pytest.raises(FluidCLIError) as refused:
        engine.make_workdir(_target(project))

    assert refused.value.event == "output_path_leads_outside"
    assert name in refused.value.message and "leads outside" in refused.value.message
    assert any("--workspace-dir" in fix for fix in refused.value.suggestions)
    # A run that stops has changed nothing.
    assert (workdir / "tfplan").is_symlink() and (workdir / name).is_symlink()


def test_a_link_that_stays_in_the_project_is_left(places: Tuple[Path, Path]) -> None:
    project, _shed = places
    workdir = _workdir(project)
    state = project / "states" / "loans.tfstate"
    state.parent.mkdir()
    state.write_text("{}")
    _link(workdir / "terraform.tfstate", state)

    engine.make_workdir(_target(project))

    assert (workdir / "terraform.tfstate").is_symlink() and state.read_text() == "{}"


def test_files_of_their_own_are_left(places: Tuple[Path, Path]) -> None:
    project, _shed = places
    workdir = _workdir(project)
    for name in (*SCRATCH, "terraform.tfstate", "terraform.tfstate.d/dev/terraform.tfstate"):
        (workdir / name).parent.mkdir(parents=True, exist_ok=True)
        (workdir / name).write_text(NOTE)

    engine.make_workdir(_target(project))

    assert {p.read_text() for p in workdir.rglob("*") if p.is_file()} == {NOTE}


@pytest.mark.parametrize(
    "named, refused", [(".terraform", True), ("elsewhere", False), (None, False)]
)
def test_the_data_directory_the_operator_names(
    places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, named: str, refused: bool
) -> None:
    """Below the project a link is not followed outside; an absolute path is the operator's."""
    project, shed = places
    _link(_workdir(project) / ".terraform", shed)
    if named is not None:
        monkeypatch.setenv("TF_DATA_DIR", named if refused else str(shed / named))
    if refused:
        with pytest.raises(FluidCLIError) as stopped:
            engine.make_workdir(_target(project))
        assert stopped.value.event == "output_path_leads_outside"
        assert ".terraform is a symbolic link" in stopped.value.message
    else:
        engine.make_workdir(_target(project))


def test_a_data_directory_named_through_another_name_of_the_project(
    places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An absolute path in a shell that entered the project through a link."""
    project, shed = places
    alias = shed / "way-in"
    alias.symlink_to(project)
    _workdir(project)
    _link(project / "tofu-data", shed)
    monkeypatch.setenv("TF_DATA_DIR", str(alias / "tofu-data"))
    with pytest.raises(FluidCLIError) as stopped:
        engine.make_workdir(_target(project))
    assert stopped.value.event == "output_path_leads_outside"


@pytest.mark.parametrize(
    "name, stops", [("terraform.tfstate", True), ("providers", True), (LOCK, False)]
)
def test_what_is_in_that_data_directory(
    places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, name: str, stops: bool
) -> None:
    """The record of the backend and the providers are kept between runs, the lock is not."""
    project, shed = places
    (shed / "notes.txt").write_text(NOTE)
    where = _workdir(project) / ".terraform" / name
    _link(where, shed / "notes.txt")
    monkeypatch.setenv("TF_DATA_DIR", ".terraform")
    if stops:
        with pytest.raises(FluidCLIError) as stopped:
            engine.make_workdir(_target(project))
        assert any("TF_DATA_DIR" in fix for fix in stopped.value.suggestions)
    else:
        engine.make_workdir(_target(project))
    assert os.path.lexists(where) is stops and (shed / "notes.txt").read_text() == NOTE


def test_the_lock_of_a_state_that_is_copied(places: Tuple[Path, Path]) -> None:
    """An older state lies in a folder of its own, where its copy locks it."""
    project, shed = places
    (project / "terraform.tfstate").write_text("{}")
    _link(project / LOCK, shed / "lock")
    clear_lock_link(project / "terraform.tfstate")
    clear_lock_link(project / "terraform.tfstate")  # gone already: another run was faster
    assert not os.path.lexists(project / LOCK) and (project / "terraform.tfstate").exists()


# ── the real tofu ─────────────────────────────────────────────────────────

_MODULE = {"resource": {"terraform_data": {"loans": {"input": "one"}}}}


def _tofu(workdir: Path, *args: str) -> None:
    done = subprocess.run(
        ["tofu", *args],
        cwd=workdir,
        env={**os.environ, "CHECKPOINT_DISABLE": "1"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def _runs(workdir: Path) -> None:
    (workdir / "main.tf.json").write_text(json.dumps(_MODULE), encoding="utf-8")
    _tofu(workdir, "init", "-input=false")
    _tofu(workdir, "plan", "-input=false", "-out=tfplan")
    _tofu(workdir, "apply", "-input=false", "tfplan")


@pytest.mark.skipif(shutil.which("tofu") is None, reason="needs `tofu` on PATH")
@pytest.mark.parametrize("looked_at", [False, True], ids=["tofu alone", "after forge's look"])
def test_tofu_writes_its_plan_and_its_lock_through_a_link(
    places: Tuple[Path, Path], looked_at: bool
) -> None:
    """The first case is why forge looks: if it fails, OpenTofu no longer follows the link."""
    project, shed = places
    workdir = _workdir(project)
    _link(workdir / "tfplan", shed / "plan")
    _link(workdir / ".terraform.tfstate.lock.info", shed / "lock")
    if looked_at:
        engine.make_workdir(_target(project))

    _runs(workdir)

    written = sorted(p.name for p in shed.iterdir())
    assert written == ([] if looked_at else ["lock", "plan"])
    assert (workdir / "terraform.tfstate").is_file()
