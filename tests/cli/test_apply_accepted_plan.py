# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply plan.json`` works on the plan it accepted, whatever is at its path afterwards.

Each run goes through ``run()`` with the real parser. Right after the plan is accepted the file is
changed; the OpenTofu engine is stopped where it opens its working folder, and what it holds by
then is compared with what the accepted plan says.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import pytest
import yaml

from fluid_build import _contract_loader as loader
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import apply as apply_cli
from fluid_build.cli import build_parser
from fluid_build.cli._common import CLIError
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests, sha256_bytes
from fluid_build.iac.source import current_contract_source, source_contract_file

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.apply_accepted_plan")
STOP = "stopped_by_the_test"


def _contract(product: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": product,
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library"}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS loan_id"},
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./out/loans.parquet"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "INTEGER"}]},
            }
        ],
    }


def _plan(folder: Path, name: str, env: str, *, mode: str = "amend") -> Path:
    """A digested plan in ``folder``, with a project beside it, an environment and a saved
    OpenTofu plan of its own."""
    project = folder.parent / f"project_{name}"
    project.mkdir()
    source = project / "contract.fluid.yaml"
    contract = _contract(f"library.{name}")
    source.write_text(yaml.safe_dump(contract), encoding="utf-8")
    (folder / f"{name}.tfplan").write_bytes(name.encode())
    plan = {
        "format_version": "0.7.5",
        "mode": mode,
        "actions": [],
        "contract": contract,
        "contract_metadata": {"source_path": str(source), "env": env},
        TOFU_PLAN_FIELD: {"planFile": f"{name}.tfplan", "sha256": sha256_bytes(name.encode())},
    }
    out = folder / f"{name}.json"
    out.write_text(json.dumps(inject_digests(plan, bundle_path=None)), encoding="utf-8")
    return out


def _replaced(plan: Path, other: Path) -> None:
    plan.write_bytes(other.read_bytes())


def _linked(plan: Path, other: Path) -> None:
    away = other.parent / "away"
    away.mkdir()
    target = away / "plan.json"
    target.write_bytes(other.read_bytes())
    plan.unlink()
    plan.symlink_to(target)


def _gone(plan: Path, other: Path) -> None:
    plan.unlink()


def _broken(plan: Path, other: Path) -> None:
    plan.write_text("{", encoding="utf-8")


CHANGES = [
    pytest.param(_replaced, id="another-plan"),
    pytest.param(
        _linked,
        id="a-link",
        marks=pytest.mark.skipif(os.name == "nt", reason="a link needs a right most lack"),
    ),
    pytest.param(_gone, id="gone"),
    pytest.param(_broken, id="no-json"),
]


class Seen:
    """What the engine holds when it opens its working folder."""

    def __init__(self) -> None:
        self.env: Optional[str] = None
        self.project: Optional[str] = None
        self.source: Optional[Path] = None
        self.record: Optional[Dict[str, Any]] = None
        self.hooks: List[Path] = []


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("FLUID_ENV", "FLUID_COMMAND_CENTER_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FLUID_COMMAND_CENTER_ENABLED", "off")
    return work


@pytest.fixture
def seen(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Seen:
    found = Seen()

    def stop(args: argparse.Namespace, *_a: Any, bound: Any = None, **_k: Any) -> None:
        found.env, found.project = args.planned_env, args.planned_project_dir
        found.source, found.record = current_contract_source(), bound
        raise CLIError(9, STOP, {})

    def hooks(contract: Any, anchor: Path, *_a: Any, **_k: Any) -> int:
        found.hooks.append(anchor)
        return 0

    monkeypatch.setattr(engine, "resolve_apply_engine", lambda *_a, **_k: "opentofu")
    monkeypatch.setattr(engine, "_open_engine", stop)
    monkeypatch.setattr(apply_cli, "_run_apply_hooks", hooks)
    return found


def _then(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """Run ``change`` right after the plan is accepted."""
    accept = apply_cli._load_verified_plan

    def accept_then_change(*args: Any, **kwargs: Any) -> Any:
        accepted = accept(*args, **kwargs)
        change()
        return accepted

    monkeypatch.setattr(apply_cli, "_load_verified_plan", accept_then_change)


def _apply(plan: Path, *flags: str) -> str:
    """The event ``fluid apply`` ends with."""
    argv = ["apply", str(plan), "--yes", *flags]
    with pytest.raises(CLIError) as stopped:
        apply_cli.run(build_parser().parse_args(argv), LOG)
    return str(stopped.value.event)


@pytest.mark.parametrize("flags", [(), ("--no-verify-plan-binding",)], ids=["", "unverified"])
@pytest.mark.parametrize("change", CHANGES)
def test_the_engine_uses_the_accepted_plan(
    folder: Path,
    seen: Seen,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path, Path], None],
    flags: Any,
) -> None:
    plan, other = _plan(folder, "first", "dev"), _plan(folder, "second", "prod")
    _then(monkeypatch, lambda: change(plan, other))
    assert _apply(plan, *flags) == STOP
    assert seen.env == "dev"
    assert Path(str(seen.project)).resolve() == (folder.parent / "project_first").resolve()
    assert seen.source == (folder.parent / "project_first/contract.fluid.yaml").resolve()
    assert seen.record is not None and seen.record["planFile"] == "first.tfplan"
    assert seen.hooks == [folder.resolve()]


@pytest.mark.parametrize("change", CHANGES)
def test_the_second_apply_after_a_build_uses_it_too(
    folder: Path,
    seen: Seen,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path, Path], None],
) -> None:
    plan = _plan(folder, "first", "dev", mode="amend-and-build")
    other = _plan(folder, "second", "prod", mode="amend-and-build")
    after: List[Any] = []
    monkeypatch.setattr(engine, "apply_via_opentofu", lambda *_a, **_k: 0)

    def build(args: argparse.Namespace, logger: Any, contract: Any, _kwargs: Any) -> int:
        change(plan, other)
        again = engine.replace_namespace(args, allow_data_loss=False)
        after.append(engine._verify_plan_binding_for_opentofu(again, logger))
        after.append(source_contract_file(again.contract))
        return 0

    monkeypatch.setattr(engine, "build_after_apply", build)
    args = build_parser().parse_args(["apply", str(plan), "--yes", "--mode", "amend-and-build"])
    assert apply_cli.run(args, LOG) == 0
    assert after[0]["contract"]["id"] == "library.first"
    assert after[1] == (folder.parent / "project_first/contract.fluid.yaml").resolve()


def test_nothing_opens_the_plan_again(
    folder: Path, seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _plan(folder, "first", "dev")
    accepted: List[bool] = []
    opened: List[str] = []
    real_open, real_read = open, Path.read_text

    def spy_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if accepted and str(file).endswith("first.json"):
            opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def spy_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if accepted and self.name == "first.json":
            opened.append(str(self))
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy_open)
    monkeypatch.setattr(Path, "read_text", spy_read)
    _then(monkeypatch, lambda: accepted.append(True))
    assert _apply(plan) == STOP
    assert opened == []


@pytest.mark.parametrize("change", CHANGES)
def test_a_whole_run_with_its_build_uses_the_accepted_plan(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path, Path], None],
) -> None:
    """The local engine and the real build runner, to the file the build lands."""
    pytest.importorskip("duckdb")
    pytest.importorskip("pyarrow")
    plan = _plan(folder, "first", "dev", mode="amend-and-build")
    other = _plan(folder, "second", "prod", mode="amend-and-build")
    _then(monkeypatch, lambda: change(plan, other))
    args = build_parser().parse_args(["apply", str(plan), "--yes", "--mode", "amend-and-build"])
    assert apply_cli.run(args, LOG) == 0
    assert (folder.parent / "project_first/out/loans.parquet").is_file()
    assert not (folder.parent / "project_second/out").exists()


@pytest.mark.parametrize("change", CHANGES)
def test_without_a_source_the_folder_the_plan_was_in_counts(
    folder: Path, change: Callable[[Path, Path], None]
) -> None:
    """The plan records a checkout that is gone: relative paths and Spark runs then belong to the
    folder of the plan, as it was when the plan was accepted."""
    plan, other = _plan(folder, "first", "dev"), _plan(folder, "second", "prod")
    held = json.loads(plan.read_text(encoding="utf-8"))
    (folder.parent / "project_first/contract.fluid.yaml").unlink()
    with loader.applied_bundle_scope():
        loader.note_applied_plan(plan, folder.resolve(), held)
        change(plan, other)
        assert loader.source_contract_dir(str(plan), LOG, plan_data=held) == folder.resolve()
        args = argparse.Namespace(contract=str(plan))
        assert apply_cli._spark_workspace(args, held) == folder.resolve()
        assert loader.applied_input_folder(plan) == folder.resolve()


@pytest.mark.parametrize("contract", [{"id": "library.first"}, None, "text"])
def test_the_report_of_a_run_that_ends_early_describes_the_accepted_plan(
    folder: Path, contract: Any
) -> None:
    from fluid_build.cli._apply_cc_report import ApplyRunReport, _base_contract_facts

    plan = _plan(folder, "second", "prod")
    report = ApplyRunReport(argparse.Namespace(contract=str(plan)), LOG)
    report.describe(contract)
    facts = _base_contract_facts(report.contract_path, report._accepted)
    assert facts.get("product_id") == ("library.first" if isinstance(contract, dict) else None)
    assert _base_contract_facts(str(plan))["product_id"] == "library.second"


def test_a_release_keeps_its_own_anchor(folder: Path) -> None:
    plan = _plan(folder, "first", "dev")
    held = json.loads(plan.read_text(encoding="utf-8"))
    anchor = folder / "contract.fluid.yaml"
    with loader.applied_bundle_scope():
        loader.note_applied_release(anchor, {}, lambda: b"")
        loader.note_applied_plan(plan, folder, held)
        plan.unlink()
        assert source_contract_file(plan) == anchor
        assert loader.applied_plan(plan) == held


def test_a_plan_that_is_not_accepted_is_refused_as_before(folder: Path, seen: Seen) -> None:
    plan = _plan(folder, "first", "dev")
    body = json.loads(plan.read_text(encoding="utf-8"))
    body["contract"]["name"] = "Other"
    plan.write_text(json.dumps(body), encoding="utf-8")
    assert _apply(plan) == "apply_plan_digest_plan_tamper"
    assert seen.record is None and loader.applied_plan(plan) is None


def test_the_accepted_plan_ends_with_the_run(folder: Path, seen: Seen) -> None:
    plan = _plan(folder, "first", "dev")
    assert _apply(plan) == STOP
    assert loader.applied_plan(plan) is None
    with loader.applied_bundle_scope():
        assert loader.applied_plan(plan) is None


def test_the_accepted_plan_answers_for_its_own_path_only(folder: Path) -> None:
    plan, other = _plan(folder, "first", "dev"), _plan(folder, "second", "prod")
    held = json.loads(plan.read_text(encoding="utf-8"))
    with loader.applied_bundle_scope():
        loader.note_applied_plan(plan, folder, held)
        assert loader.applied_plan("first.json") == held, "the same file, spelled another way"
        assert loader.applied_plan(other) is None
        assert loader.applied_plan(None) is None
        copy = loader.applied_plan(plan)
        assert copy is not None
        copy["contract"]["id"] = "library.other"
        held["contract"]["id"] = "library.other"
        again = loader.applied_plan(plan)
        assert again is not None and again["contract"]["id"] == "library.first"
        assert source_contract_file(other) == (folder.parent / "project_second/contract.fluid.yaml")


def test_the_engine_called_on_its_own_reads_the_file(folder: Path, seen: Seen) -> None:
    plan = _plan(folder, "second", "prod")
    args = build_parser().parse_args(["apply", str(plan), "--yes"])
    with pytest.raises(CLIError, match=STOP):
        engine.apply_via_opentofu(args, LOG, _contract("library.second"))
    assert seen.env == "prod" and seen.record is not None
