# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where the local state of ``fluid apply`` is looked for, from any folder.

``fluid apply /abs/contract.fluid.yaml`` runs in the contract's folder when that is not the
folder the command was typed in, so the state it keeps sits beside the contract. ``fluid diff``
and ``fluid verify`` ask the same question of the contract path they are given. A state an older
run left in the folder the command was typed in is not planned past: the run stops and names the
move. A remote backend has no folder, and a given ``--workspace-dir`` is used as it is.
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _diff_state
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner
from fluid_build.iac.naming import safe_ident
from tests.cli.test_diff_state_drift import S3_ONLY, _contract, _plan_doc, _Tofu, _write

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.state_root_outside_cwd")
CID = "silver.orders"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("FLUID_PROVIDER", "FLUID_STATE_BACKEND", "AWS_PROFILE"):
        monkeypatch.delenv(var, raising=False)


def _args(contract: Path, **extra: Any) -> argparse.Namespace:
    values: Dict[str, Any] = {
        "contract": str(contract),
        "state_backend": None,
        "workspace_dir": None,
        "provider": "aws",
    }
    values.update(extra)
    return argparse.Namespace(**values)


def _state_in(folder: Path) -> Path:
    workdir = folder / ".fluid" / "iac" / "aws" / safe_ident(CID)
    workdir.mkdir(parents=True)
    (workdir / "main.tf.json").write_text('{"applied": true}', encoding="utf-8")
    (workdir / "terraform.tfstate").write_text('{"resources": [1]}', encoding="utf-8")
    return workdir


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A folder to type commands in, and a contract in another folder."""
    start = tmp_path / "start"
    project = tmp_path / "elsewhere" / "orders"
    start.mkdir()
    project.mkdir(parents=True)
    contract = _write(project, _contract(S3_ONLY))
    monkeypatch.chdir(start)
    return start.resolve(), project.resolve(), contract


def _workdir(args: argparse.Namespace) -> Path:
    return engine.resolve_state_target(args, {"id": CID}, "aws").workdir


class TestWhereTheStateIsLooked:
    def test_a_contract_elsewhere_keeps_its_state_beside_it(self, places) -> None:
        start, project, contract = places
        assert _workdir(_args(contract)).resolve() == (
            project / ".fluid" / "iac" / "aws" / safe_ident(CID)
        )

    def test_a_contract_below_the_working_directory_keeps_it_in_the_working_directory(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _start, project, _contract_file = places
        monkeypatch.chdir(project.parent)
        got = _workdir(_args(Path("orders") / "contract.fluid.yaml"))
        assert got == Path(".fluid") / "iac" / "aws" / safe_ident(CID)

    def test_a_given_workspace_dir_is_used_as_it_is(self, places, tmp_path: Path) -> None:
        _start, _project, contract = places
        given = tmp_path / "chosen"
        got = _workdir(_args(contract, workspace_dir=given))
        assert got == given / ".fluid" / "iac" / "aws" / safe_ident(CID)

    def test_the_environment_keeps_its_own_folder(self, places) -> None:
        _start, project, contract = places
        target = engine.resolve_state_target(_args(contract, env="dev"), {"id": CID}, "aws")
        assert target.workdir.resolve() == (
            project / ".fluid" / "iac" / "aws" / safe_ident(CID) / "dev"
        )


class TestAStateLeftInTheStartFolder:
    def test_it_is_refused_with_both_folders_and_the_move(self, places) -> None:
        start, project, contract = places
        old = _state_in(start)
        with pytest.raises(CLIError) as caught:
            _workdir(_args(contract))
        assert caught.value.event == "apply_state_in_start_folder"
        text = str(caught.value.context["message"])
        assert str(start) in text and str(project) in text
        assert caught.value.context["from"] == str(old.resolve())
        assert caught.value.context["to"] == str(
            project / ".fluid" / "iac" / "aws" / safe_ident(CID)
        )
        assert caught.value.context["command"] in text

    def test_after_the_move_nothing_is_refused_and_the_state_is_found(self, places) -> None:
        start, project, contract = places
        old = _state_in(start)
        new = project / ".fluid" / "iac" / "aws"
        new.mkdir(parents=True)
        old.rename(new / safe_ident(CID))
        assert _workdir(_args(contract)).resolve() == new / safe_ident(CID)

    def test_a_state_in_both_places_is_not_refused(self, places) -> None:
        start, project, contract = places
        _state_in(start)
        _state_in(project)
        assert (_workdir(_args(contract)) / "terraform.tfstate").is_file()

    def test_another_contracts_state_in_the_start_folder_is_not_in_the_way(self, places) -> None:
        start, _project, contract = places
        other = start / ".fluid" / "iac" / "aws" / "gold_sales"
        other.mkdir(parents=True)
        (other / "terraform.tfstate").write_text("{}", encoding="utf-8")
        _workdir(_args(contract))

    def test_a_remote_backend_has_no_folder_to_leave_state_in(self, places) -> None:
        start, _project, contract = places
        _state_in(start)
        target = engine.resolve_state_target(
            _args(contract, state_backend="s3://orders-state"), {"id": CID}, "aws"
        )
        assert target.backend is not None

    def test_a_given_workspace_dir_is_never_second_guessed(self, places, tmp_path: Path) -> None:
        start, _project, contract = places
        _state_in(start)
        _workdir(_args(contract, workspace_dir=tmp_path / "chosen"))

    def test_the_apply_names_the_folder_it_was_typed_in(self, places) -> None:
        """``fluid apply`` has already moved into the contract's folder: it says where it started."""
        start, project, contract = places
        _state_in(start)
        args = _args(Path(contract.name), _invocation_dir=str(start))
        import os

        previous = os.getcwd()
        os.chdir(project)
        try:
            with pytest.raises(CLIError) as caught:
                _workdir(args)
        finally:
            os.chdir(previous)
        assert caught.value.event == "apply_state_in_start_folder"


class TestDiffAgreesWithApply:
    def test_diff_refuses_the_same_state_and_plans_nothing(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        start, _project, contract = places
        _state_in(start)
        tofu = _Tofu(monkeypatch, doc=_plan_doc(tagged=False))
        report = _diff_state.check_state_drift(_contract(S3_ONLY), _args(contract), LOG)
        assert report.status == "error"
        assert "mkdir -p" in report.detail and "mv " in report.detail
        assert str(start) in report.detail and "state backend" not in report.detail
        assert tofu.calls == []

    def test_diff_reads_the_state_once_it_is_where_the_apply_keeps_it(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _start, project, contract = places
        _state_in(project)
        tofu = _Tofu(monkeypatch, doc=_plan_doc(tagged=False))
        report = _diff_state.check_state_drift(_contract(S3_ONLY), _args(contract), LOG)
        assert report.status == "checked"
        assert any(call.startswith("plan") for call in tofu.calls)

    def test_diff_says_there_is_no_state_when_neither_folder_has_one(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _Tofu(monkeypatch)
        _start, _project, contract = places
        report = _diff_state.check_state_drift(_contract(S3_ONLY), _args(contract), LOG)
        assert report.status == "not_checked"


class TestTheWholeFolderOfTheContractIsLookedAt:
    def test_state_kept_without_an_environment_is_found_for_an_environment_run(
        self, places
    ) -> None:
        start, _project, contract = places
        _state_in(start)
        with pytest.raises(CLIError) as caught:
            _workdir(_args(contract, env="dev"))
        assert caught.value.event == "apply_state_in_start_folder"

    def test_a_workspace_copy_of_the_state_counts(self, places) -> None:
        start, _project, contract = places
        copy = start / ".fluid" / "iac" / "aws" / safe_ident(CID) / "terraform.tfstate.d" / "blue"
        copy.mkdir(parents=True)
        (copy / "terraform.tfstate").write_text("{}", encoding="utf-8")
        with pytest.raises(CLIError):
            _workdir(_args(contract))

    @pytest.mark.parametrize("target_exists", [False, True])
    def test_the_printed_move_puts_the_state_where_the_next_run_finds_it(
        self, places, target_exists: bool
    ) -> None:
        import subprocess

        start, project, contract = places
        _state_in(start)
        if target_exists:  # a dry run or a failed apply left the folder, without state
            (project / ".fluid" / "iac" / "aws" / safe_ident(CID)).mkdir(parents=True)
        with pytest.raises(CLIError) as caught:
            _workdir(_args(contract))
        subprocess.run(["sh", "-c", caught.value.context["command"]], check=True)
        got = _workdir(_args(contract)).resolve()
        assert (got / "terraform.tfstate").is_file()

    def test_a_path_with_a_space_is_quoted_in_the_move(self, tmp_path: Path, monkeypatch) -> None:
        import subprocess

        start = tmp_path / "start here"
        project = tmp_path / "the project"
        start.mkdir()
        project.mkdir()
        contract = _write(project, _contract(S3_ONLY))
        _state_in(start)
        monkeypatch.chdir(start)
        with pytest.raises(CLIError) as caught:
            _workdir(_args(contract))
        subprocess.run(["sh", "-c", caught.value.context["command"]], check=True)
        assert (_workdir(_args(contract)) / "terraform.tfstate").is_file()


class TestASavedPlanFromAContractElsewhere:
    def test_a_local_state_is_the_same_whatever_way_it_was_written_down(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _start, project, _contract_file = places
        absolute = f"local: {project}/.fluid/iac/aws/x/terraform.tfstate"
        relative = "local: .fluid/iac/aws/x/terraform.tfstate"
        assert not engine._same_state(absolute, relative)  # from the start folder
        monkeypatch.chdir(project)
        assert engine._same_state(absolute, relative)
        assert not engine._same_state(absolute, "local: .fluid/iac/aws/y/terraform.tfstate")
        assert not engine._same_state(
            "remote: s3://a/b", "local: .fluid/iac/aws/x/terraform.tfstate"
        )


def test_a_working_directory_nothing_can_be_written_in_is_not_the_project(
    places, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from fluid_build.util.project_location import project_directory

    _start, project, contract = places
    monkeypatch.chdir(project.parent)
    below = str(Path("orders") / "contract.fluid.yaml")
    assert Path(project_directory(below)).resolve() == project.parent.resolve()
    real = os.access
    monkeypatch.setattr(os, "access", lambda p, m, *a, **k: False if m == os.W_OK else real(p, m))
    assert Path(project_directory(below)).resolve() == project.resolve()


class TestAnApplyOfASavedPlan:
    """``fluid apply plan.json`` keeps its state where the plan that made it did."""

    @staticmethod
    def _plan(source: Path) -> Dict[str, Any]:
        return {"contract_metadata": {"source_path": str(source)}}

    @staticmethod
    def _apply_args(plan_file: Path, plan: Dict[str, Any], **extra: Any) -> argparse.Namespace:
        args = _args(plan_file, **extra)
        engine._name_planned_project(args, plan)
        return args

    def test_it_keeps_its_state_beside_the_contract_the_plan_was_made_for(self, places) -> None:
        start, project, contract = places
        args = self._apply_args(start / "plan.json", self._plan(contract))
        assert _workdir(args) == project / ".fluid" / "iac" / "aws" / safe_ident(CID)

    def test_it_is_the_folder_a_plan_made_from_the_contract_used(self, places) -> None:
        start, project, contract = places
        planned = engine.resolve_state_target(_args(contract), {"id": CID}, "aws")
        applied = engine.resolve_state_target(
            self._apply_args(start / "plan.json", self._plan(contract)), {"id": CID}, "aws"
        )
        assert applied.workdir.resolve() == planned.workdir.resolve()
        engine._check_plan_target({"provider": "aws", "state": planned.location}, "aws", applied)

    def test_a_state_left_in_the_start_folder_is_refused(self, places) -> None:
        start, _project, contract = places
        _state_in(start)
        args = self._apply_args(start / "plan.json", self._plan(contract))
        with pytest.raises(CLIError) as caught:
            _workdir(args)
        assert caught.value.event == "apply_state_in_start_folder"

    def test_after_the_move_it_finds_the_state(self, places) -> None:
        start, project, contract = places
        moved = _state_in(project)
        args = self._apply_args(start / "plan.json", self._plan(contract))
        assert _workdir(args) == moved

    def test_a_contract_below_the_working_directory_keeps_the_working_directory(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _start, project, contract = places
        monkeypatch.chdir(project.parent)
        args = self._apply_args(project.parent / "plan.json", self._plan(contract))
        assert getattr(args, "planned_project_dir", None) is None
        assert _workdir(args) == Path(".") / ".fluid" / "iac" / "aws" / safe_ident(CID)

    def test_a_source_that_is_gone_keeps_the_working_directory(self, places) -> None:
        start, project, _contract = places
        args = self._apply_args(start / "plan.json", self._plan(project / "gone.fluid.yaml"))
        assert getattr(args, "planned_project_dir", None) is None
        assert _workdir(args) == Path(".") / ".fluid" / "iac" / "aws" / safe_ident(CID)

    def test_a_given_workspace_dir_wins(self, places, tmp_path: Path) -> None:
        start, _project, contract = places
        chosen = tmp_path / "chosen"
        args = self._apply_args(start / "plan.json", self._plan(contract), workspace_dir=chosen)
        assert _workdir(args) == chosen / ".fluid" / "iac" / "aws" / safe_ident(CID)

    def test_a_contract_input_names_no_planned_project(self, places) -> None:
        _start, _project, contract = places
        args = _args(contract)
        engine._name_planned_project(args, None)
        assert args.planned_project_dir is None

    def test_the_apply_names_the_planned_project_before_it_opens_the_engine(
        self, places, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        start, project, contract = places

        class _Stop(Exception):
            pass

        def _stop(*_a: Any, **_k: Any) -> None:
            raise _Stop

        plan = self._plan(contract)
        monkeypatch.setattr(engine, "_verify_plan_binding_for_opentofu", lambda *_a, **_k: plan)
        monkeypatch.setattr(engine, "_bound_tofu_plan", lambda *_a, **_k: None)
        monkeypatch.setattr(engine, "_open_engine", _stop)
        args = _args(start / "plan.json")
        with pytest.raises(_Stop):
            engine._apply_via_opentofu(args, LOG, None)
        assert Path(args.planned_project_dir).resolve() == project
