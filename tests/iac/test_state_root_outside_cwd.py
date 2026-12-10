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
        assert "apply_state_in_start_folder" in report.detail or "mkdir -p" in report.detail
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


def test_the_runner_stays_unused_by_the_resolution(monkeypatch: pytest.MonkeyPatch, places) -> None:
    """Resolving a state target never starts OpenTofu."""
    _start, _project, contract = places

    def _boom(*_a: Optional[Any], **_k: Optional[Any]) -> None:
        raise AssertionError("tofu must not run while a state target is resolved")

    monkeypatch.setattr(runner, "tofu_init", _boom)
    _workdir(_args(contract))
