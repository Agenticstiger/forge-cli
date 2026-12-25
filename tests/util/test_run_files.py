# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The records of a run, below a workspace's ``.fluid``, are not written through a link that
leads outside the project: by each writer, and by each command that starts one."""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import pytest

from fluid_build.cli._errors import FluidUserError
from fluid_build.cli.security import FluidCLIError
from fluid_build.util import run_files
from fluid_build.util.own_files import OwnFileRefused

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="needs symbolic links"),
]

LOG = logging.getLogger("test.run_files")
RUN = "20260101-120000-abcdef"
LINKED = pytest.mark.parametrize("linked", [".fluid", ".fluid/agents"])

INTENT = """
data_product:
  name: loans
  domain: library
grain:
  entity: loan
  time_dimension: loan_date
dimensions:
  entities: [reader]
  attributes: [name]
"""


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[Path, Path]:
    """``(desk, shed)``: the project, which is the working folder, and a folder outside it."""
    from fluid_build.copilot.checkpoint import reset_default_saver

    desk, shed = tmp_path / "desk", tmp_path / "shed"
    desk.mkdir()
    shed.mkdir()
    monkeypatch.chdir(desk)
    for name in ("FLUID_RUN_ID", "FLUID_COPILOT_CHECKPOINT", "FLUID_WORKSPACE_ROOT"):
        monkeypatch.delenv(name, raising=False)
    reset_default_saver()
    yield desk, shed
    reset_default_saver()


def _link(root: Path, name: str, to: Path) -> None:
    where = root / name
    where.parent.mkdir(parents=True, exist_ok=True)
    where.symlink_to(to)


# ── the writers ───────────────────────────────────────────────────────────


def _cost(workspace: Path) -> Path:
    from fluid_build.copilot.cost import RunCostTracker

    run_dir = workspace / ".fluid" / "agents" / RUN
    return RunCostTracker().persist_to_run_dir(run_dir, workspace=workspace)


def _checkpoint(workspace: Path) -> Path:
    from fluid_build.copilot.checkpoint import FileCheckpointStore

    FileCheckpointStore(workspace_root=workspace).put(RUN, "logical", {"name": "loans"})
    return workspace / ".fluid" / "agents" / RUN / "checkpoints" / "logical.json"


def _paused(workspace: Path) -> Path:
    from fluid_build.copilot.checkpoint import FileCheckpointStore

    FileCheckpointStore(workspace_root=workspace).mark_paused(RUN)
    return workspace / ".fluid" / "agents" / RUN / "checkpoints" / ".paused"


def _panel(workspace: Path) -> Path:
    from fluid_build.cli._preview_panel import PreviewPanel

    panel = PreviewPanel(run_id=RUN, target_dir=workspace)
    panel.persist_artifacts()
    return panel.run_dir / "transcript.json"


def _enrichment(workspace: Path) -> Path:
    from fluid_build.copilot.enrichment import _persist_artifacts

    _persist_artifacts({"provider": "local"}, run_id=RUN, workspace_root=workspace)
    return workspace / ".fluid" / "agents" / RUN / "enrichment" / "index.json"


WRITERS = pytest.mark.parametrize(
    "write", [_cost, _checkpoint, _paused, _panel, _enrichment], ids=lambda f: f.__name__.strip("_")
)


@WRITERS
@LINKED
def test_a_link_that_leads_outside_is_refused(
    places: Tuple[Path, Path], write: Callable[[Path], Path], linked: str
) -> None:
    desk, shed = places
    _link(desk, linked, shed)
    with pytest.raises(OwnFileRefused, match="leads outside"):
        write(desk)
    assert list(shed.iterdir()) == []


@WRITERS
def test_a_link_that_stays_in_the_project_is_followed(
    places: Tuple[Path, Path], write: Callable[[Path], Path]
) -> None:
    """The workspace is a folder of the project: the link may lead to another one."""
    desk, _shed = places
    (desk / "cache").mkdir()
    (desk / "out").mkdir()
    _link(desk / "out", ".fluid", desk / "cache")
    written = write(desk / "out")
    assert written.is_file() and (desk / "cache" / "agents" / RUN).is_dir()


@WRITERS
def test_a_link_at_the_file_s_name_is_replaced(
    places: Tuple[Path, Path], write: Callable[[Path], Path]
) -> None:
    desk, shed = places
    note = shed / "notes.txt"
    note.write_text("kept")
    written = write(desk)
    written.unlink()
    written.symlink_to(note)
    write(desk)
    assert note.read_text() == "kept" and not written.is_symlink()


@WRITERS
def test_a_workspace_outside_the_working_folder_is_its_own_project(
    places: Tuple[Path, Path], write: Callable[[Path], Path]
) -> None:
    _desk, shed = places
    (shed / "ws").mkdir()
    assert write(shed / "ws").is_file()
    other = shed / "ws2"
    other.mkdir()
    _link(other, ".fluid", shed / "ws")
    with pytest.raises(OwnFileRefused):
        write(other)


@WRITERS
@LINKED
def test_another_name_of_the_workspace_does_not_lift_the_rule(
    places: Tuple[Path, Path], write: Callable[[Path], Path], linked: str
) -> None:
    """The operator names a folder of the project by a link that stands outside it."""
    desk, shed = places
    (desk / "out").mkdir()
    (shed / "other").mkdir()
    (shed / "name").symlink_to(desk / "out")
    _link(desk / "out", linked, shed / "other")
    with pytest.raises(OwnFileRefused, match="leads outside"):
        write(shed / "name")
    assert list((shed / "other").iterdir()) == []


def test_a_record_that_is_not_below_its_workspace_is_refused(places: Tuple[Path, Path]) -> None:
    desk, shed = places
    for path in (desk / ".fluid" / "agents" / ".." / ".." / ".." / "x.json", shed / "x.json"):
        with pytest.raises(OwnFileRefused, match="is not below"):
            run_files.write(desk, path, "{}")
    assert list(shed.iterdir()) == [] and not (desk.parent / "x.json").exists()


@LINKED
def test_the_cost_receipt_finds_its_workspace_from_the_run_folder(
    places: Tuple[Path, Path], linked: str
) -> None:
    from fluid_build.copilot.cost import RunCostTracker

    _desk, shed = places
    (shed / "other").mkdir()
    (shed / "ws").mkdir()
    _link(shed / "ws", linked, shed / "other")
    with pytest.raises(OwnFileRefused):
        RunCostTracker().persist_to_run_dir(shed / "ws" / ".fluid" / "agents" / RUN)
    assert list((shed / "other").iterdir()) == []


def test_the_check_makes_nothing(places: Tuple[Path, Path]) -> None:
    desk, shed = places
    run_files.check(desk)
    assert list(desk.iterdir()) == []
    _link(desk, ".fluid", shed)
    with pytest.raises(OwnFileRefused):
        run_files.check(desk)


# ── the commands ──────────────────────────────────────────────────────────


def _from_intent(output: Path) -> int:
    from fluid_build.cli.forge_data_model import run_from_intent_command
    from fluid_build.copilot.cost import reset_run_tracker

    Path("intent.yaml").write_text(INTENT, encoding="utf-8")
    args: Dict[str, Any] = {
        "intent_file": "intent.yaml",
        "technique": "dimensional",
        "output": str(output),
        "engine": "dbt",
        "review": False,
        "dry_run": False,
        "no_cache": True,
        "deterministic": True,
        "tiered": False,
        "llm_provider": None,
        "llm_model": None,
        "llm_endpoint": None,
        "emit_model_doc": False,
    }
    reset_run_tracker()  # one record for the process: another test may have left a call in it
    return run_from_intent_command(argparse.Namespace(**args), LOG)


@LINKED
@pytest.mark.parametrize("at", ["out", "."], ids=["beside the output", "in the working folder"])
def test_a_data_model_run_is_refused_before_it_starts(
    places: Tuple[Path, Path], linked: str, at: str
) -> None:
    """The cost receipt goes beside the contract, the checkpoints to the working folder."""
    desk, shed = places
    (desk / "out").mkdir()
    _link(desk / at, linked, shed)
    with pytest.raises(FluidCLIError) as refused:
        _from_intent(Path("out") / "loans.fluid.yaml")
    assert refused.value.event == "output_path_leads_outside"
    assert "leads outside" in refused.value.message
    assert list(shed.iterdir()) == [] and not (desk / "out" / "loans.fluid.yaml").exists()


def test_a_data_model_run_writes_its_records(places: Tuple[Path, Path]) -> None:
    desk, _shed = places
    assert _from_intent(Path("out") / "loans.fluid.yaml") == 0
    (receipt,) = (desk / "out" / ".fluid" / "agents").glob("*/cost.json")
    assert json.loads(receipt.read_text(encoding="utf-8"))["mode"] == "deterministic"
    assert list((desk / ".fluid" / "agents").glob("*/checkpoints/*.json"))


@pytest.fixture(params=["outside the working folder", "inside it"])
def named(
    request: pytest.FixtureRequest, places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The folder ``FLUID_WORKSPACE_ROOT`` names, which nothing has made yet."""
    desk, shed = places
    folder = (desk if request.param == "inside it" else shed) / "state"
    monkeypatch.setenv("FLUID_WORKSPACE_ROOT", str(folder))
    return folder


def test_a_data_model_run_writes_its_records_to_the_named_folder(
    places: Tuple[Path, Path], named: Path
) -> None:
    """Also when the project's own ``.fluid`` is a link that leads outside: none go there."""
    desk, shed = places
    (shed / "other").mkdir()
    for at in (desk, desk / "out"):
        _link(at, ".fluid/agents", shed / "other")
    assert _from_intent(Path("out") / "loans.fluid.yaml") == 0
    runs = named / ".fluid" / "agents"
    assert list(runs.glob("*/cost.json")) and list(runs.glob("*/checkpoints/*.json"))
    assert list((shed / "other").iterdir()) == []


@LINKED
def test_a_link_in_the_named_folder_is_refused_before_the_run_starts(
    places: Tuple[Path, Path], named: Path, linked: str
) -> None:
    desk, shed = places
    (shed / "other").mkdir()
    _link(named, linked, shed / "other")
    with pytest.raises(FluidCLIError) as refused:
        _from_intent(Path("out") / "loans.fluid.yaml")
    assert refused.value.event == "output_path_leads_outside"
    assert list((shed / "other").iterdir()) == [] and not (desk / "out").exists()


@WRITERS
def test_a_writer_makes_the_named_folder(named: Path, write: Callable[[Path], Path]) -> None:
    assert write(named).is_file()


def test_prune_reads_the_named_folder(places: Tuple[Path, Path], named: Path) -> None:
    from fluid_build.cli import agents_cmd

    _desk, shed = places
    kept = shed / "other" / RUN / "cost.json"
    kept.parent.mkdir(parents=True)
    kept.write_text("{}", encoding="utf-8")
    _link(named, ".fluid/agents", shed / "other")
    args = argparse.Namespace(
        root=None, older_than="1d", dry_run=False, yes=True, delete=True, run_id=None
    )
    with pytest.raises(FluidCLIError):
        agents_cmd._run_prune(args, LOG)
    assert kept.is_file()


@LINKED
@pytest.mark.parametrize("delete", [False, True], ids=["archive", "delete"])
def test_prune_moves_and_deletes_nothing_behind_a_link(
    places: Tuple[Path, Path], linked: str, delete: bool
) -> None:
    from fluid_build.cli import agents_cmd

    desk, shed = places
    runs = shed if linked == ".fluid/agents" else shed / "agents"
    kept = runs / RUN / "cost.json"
    kept.parent.mkdir(parents=True)
    kept.write_text("{}", encoding="utf-8")
    _link(desk, linked, shed)
    args = argparse.Namespace(
        root=str(desk), older_than="1d", dry_run=False, yes=True, delete=delete, run_id=None
    )
    with pytest.raises(FluidCLIError) as refused:
        agents_cmd._run_prune(args, LOG)
    assert refused.value.event == "output_path_leads_outside"
    assert kept.is_file() and not (runs / ".archived").exists()


@pytest.mark.parametrize("delete", [False, True], ids=["archive", "delete"])
def test_prune_asks_about_a_linked_archive_before_it_asks_the_user(
    places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, delete: bool
) -> None:
    from fluid_build.cli import agents_cmd

    desk, shed = places
    kept = desk / ".fluid" / "agents" / RUN / "cost.json"
    kept.parent.mkdir(parents=True)
    kept.write_text("{}", encoding="utf-8")
    _link(desk, ".fluid/agents/.archived", shed)
    asked = []
    monkeypatch.setattr(
        agents_cmd, "_confirm_prune_prompt", lambda n, *, archive: asked.append(archive) or True
    )
    args = argparse.Namespace(
        root=str(desk), older_than="1d", dry_run=False, yes=False, delete=delete, run_id=None
    )
    if delete:  # needs no archive
        assert agents_cmd._run_prune(args, LOG) == 0
        assert not kept.exists() and asked == [False]
    else:
        with pytest.raises(FluidCLIError) as refused:
            agents_cmd._run_prune(args, LOG)
        assert refused.value.event == "output_path_leads_outside"
        assert kept.is_file() and asked == []
    assert list(shed.iterdir()) == []


# ── fluid forge: the run goes on, and says what it did not write ──────────


def _request(desk: Path) -> Any:
    from fluid_build.cli import forge_ai

    return forge_ai.AuthoringRequest(
        intent="loans", workspace=desk, contract_path=desk / "contract.fluid.yaml"
    )


def _said(capsys: pytest.CaptureFixture[str]) -> str:
    """stderr without the line breaks of the terminal's width."""
    return "".join(capsys.readouterr().err.split())


@LINKED
def test_a_paid_run_says_that_its_cost_was_not_written(
    places: Tuple[Path, Path], capsys: pytest.CaptureFixture[str], linked: str
) -> None:
    from types import SimpleNamespace

    from fluid_build.cli import forge_ai

    desk, shed = places
    _link(desk, linked, shed)
    config = SimpleNamespace(provider="anthropic", model="m")
    forge_ai._write_receipt(_request(desk), config, 0.0, tokens={"input_tokens": 7})
    said = _said(capsys)
    assert said.count("wasnotwritten") == 1 and "FLUID_WORKSPACE_ROOT" in said
    assert str(desk / linked) in said and list(shed.iterdir()) == []


def test_a_forge_says_that_its_receipt_was_not_written(
    places: Tuple[Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.cli import forge

    desk, shed = places
    before = forge.snapshot_workspace(desk)
    product = desk / "loans"
    product.mkdir()
    (product / "contract.fluid.yaml").write_text("name: loans\n", encoding="utf-8")
    _link(product, ".fluid", shed)
    forge._write_forge_receipt(
        flow="copilot",
        args=argparse.Namespace(blank=False, non_interactive=True, target_dir="loans"),
        before_snapshot=before,
        scan_root=desk,
        logger=LOG,
    )
    said = _said(capsys)
    assert said.count("wasnotwritten") == 1 and str(product / ".fluid") in said
    assert list(shed.iterdir()) == []


@LINKED
def test_a_failed_refine_keeps_the_draft_and_puts_the_original_back(
    places: Tuple[Path, Path], linked: str
) -> None:
    from fluid_build.cli import forge_ai

    desk, shed = places
    _link(desk, linked, shed)
    request = _request(desk)
    request.contract_path.write_text("the agent's", encoding="utf-8")
    draft = forge_ai._abandon(request, b"the original")
    assert request.contract_path.read_text(encoding="utf-8") == "the original"
    assert draft is not None and draft.parent == desk.resolve()
    assert draft.read_text(encoding="utf-8") == "the agent's" and list(shed.iterdir()) == []


# ── from-source with a database ───────────────────────────────────────────


def _from_database(monkeypatch: pytest.MonkeyPatch, output: str) -> Tuple[Callable[[], int], list]:
    from fluid_build.cli.discover import _jdbc_introspect as introspect
    from fluid_build.cli.forge_data_model import run_from_source_command

    asked: list = []

    def found(**_kwargs: Any) -> Any:
        asked.append(True)
        column = introspect.IntrospectedColumn(name="loan_id", type_name="INTEGER")
        table = introspect.IntrospectedTable(schema="main", name="loans", columns=[column])
        return introspect.IntrospectedDatabase("sqlite", "library", [table])

    monkeypatch.setattr(introspect, "introspect_jdbc", found)
    args = argparse.Namespace(
        source="sqlite", uri="sqlite:///library.db", name="loans", output=output, schema_name=None
    )
    args.tables = None
    return (lambda: run_from_source_command(args, LOG)), asked


def test_a_linked_output_folder_is_refused_before_the_database_is_asked(
    places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, shed = places
    _link(desk, "out", shed)
    run, asked = _from_database(monkeypatch, "out/loans.fluid.yaml")
    with pytest.raises(FluidCLIError) as refused:
        run()
    assert refused.value.event == "output_path_leads_outside"
    assert asked == [] and list(shed.iterdir()) == []


def test_a_link_at_the_contract_s_name_is_refused(
    places: Tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    desk, shed = places
    note = shed / "notes.txt"
    note.write_text("kept", encoding="utf-8")
    _link(desk, "out/loans.fluid.yaml", note)
    run, asked = _from_database(monkeypatch, "out/loans.fluid.yaml")
    with pytest.raises(FluidUserError) as refused:
        run()
    assert asked == [True] and "is a link: name the file it leads to" in refused.value.fix
    assert (desk / "out" / "loans.fluid.yaml").is_symlink()
    assert note.read_text(encoding="utf-8") == "kept"
