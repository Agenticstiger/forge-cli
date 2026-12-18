# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""forge's reports, logs and generated files land where they are named, not where a link leads.

A project folder can hold a symbolic link at one of forge's default output paths, or at a folder
on the way to it. Each writer below is called through the function the CLI uses, with such a
link in place, and the file the link leads to must be left as it was.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"),
]

_LOG = logging.getLogger(__name__)
_KEPT = "seed list\n"


@pytest.fixture
def garden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A project folder to run in, and a file outside it that a link in the project leads to."""
    root = tmp_path / "garden"
    (root / "runtime" / "out").mkdir(parents=True)
    shed = tmp_path / "shed"
    shed.mkdir()
    (shed / "notes.txt").write_text(_KEPT)
    monkeypatch.chdir(root)
    return root, shed


def _link(root: Path, rel: str, target: Path) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)
    return path


def _kept(shed: Path) -> None:
    assert (shed / "notes.txt").read_text() == _KEPT
    assert sorted(os.listdir(shed)) == ["notes.txt"]


def test_the_apply_report_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli.apply import _write_apply_report

    root, shed = garden
    report = _link(root, "runtime/apply_report.html", shed / "notes.txt")
    _write_apply_report(
        args=SimpleNamespace(report="runtime/apply_report.html", report_format="html"),
        contract={"name": "beds"},
        result={"applied": 1, "failed": 0},
        success=True,
        execution_id="run-1",
        total_time=0.5,
        logger=_LOG,
    )
    _kept(shed)
    assert not report.is_symlink() and "beds" in report.read_text()


def test_the_local_apply_log_is_not_appended_through_a_link(
    garden, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build.providers.local.local import LocalProvider

    root, shed = garden
    _link(root, "runtime/out/local_apply_log.jsonl", shed / "notes.txt")
    provider = LocalProvider.__new__(LocalProvider)
    provider.logger = _LOG
    with caplog.at_level("WARNING"):
        provider._append_jsonl("runtime/out/local_apply_log.jsonl", [{"op": "sql"}])
    _kept(shed)
    assert any("local_apply_log_not_written" in r.getMessage() for r in caplog.records)


def test_the_local_apply_log_is_not_made_in_a_folder_a_link_leads_to(garden) -> None:
    from fluid_build.providers.local.local import LocalProvider

    root, shed = garden
    (root / "runtime" / "out").rmdir()
    _link(root, "runtime/out", shed)
    provider = LocalProvider.__new__(LocalProvider)
    provider.logger = _LOG
    provider._append_jsonl("runtime/out/local_apply_log.jsonl", [{"op": "sql"}])
    _kept(shed)


def test_a_json_output_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli._common import write_json

    root, shed = garden
    bindings = _link(root, "runtime/policy/bindings.json", shed / "notes.txt")
    write_json("runtime/policy/bindings.json", {"bindings": []})
    _kept(shed)
    assert json.loads(bindings.read_text()) == {"bindings": []}


def test_a_json_output_is_not_made_in_a_folder_a_link_leads_to(garden) -> None:
    from fluid_build.cli._common import write_json
    from fluid_build.util.own_files import OwnFileRefused

    root, shed = garden
    _link(root, "runtime/exports", shed)
    with pytest.raises(OwnFileRefused):
        write_json("runtime/exports/product.odps-v4.1.json", {})
    _kept(shed)


def test_the_plan_page_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli.viz_plan import render_plan_html

    root, shed = garden
    (root / "runtime" / "plan.json").write_text(json.dumps({"actions": []}))
    page = _link(root, "runtime/plan.html", shed / "notes.txt")
    render_plan_html("runtime/plan.json", "runtime/plan.html", _LOG)
    _kept(shed)
    assert not page.is_symlink()


def test_a_mesh_text_output_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli.viz_graph import _emit_mesh_text

    root, shed = garden
    mesh = _link(root, "runtime/graph/mesh.json", shed / "notes.txt")
    _emit_mesh_text('{"nodes": []}', "runtime/graph/mesh.json", _LOG)
    _kept(shed)
    assert mesh.read_text() == '{"nodes": []}'


def test_a_secure_write_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli.security import write_file_secure

    root, shed = garden
    graph = _link(root, "runtime/graph/contract.dot", shed / "notes.txt")
    write_file_secure("runtime/graph/contract.dot", "digraph G {}", "DOT graph file")
    _kept(shed)
    assert graph.read_text() == "digraph G {}"


def test_an_atomic_project_write_is_not_made_in_a_folder_a_link_leads_to(garden) -> None:
    from fluid_build.cli._io import atomic_write

    root, shed = garden
    _link(root, ".claude", shed)
    with pytest.raises(OSError):
        atomic_write(".claude/settings.local.json", "{}")
    _kept(shed)


def test_the_apply_state_replaces_a_link_at_its_name(garden) -> None:
    import asyncio

    from fluid_build.cli import orchestration

    root, shed = garden
    state = _link(root, "runtime/apply_state.json", shed / "notes.txt")
    context = orchestration.ExecutionContext(
        execution_id="run-1",
        contract={"id": "garden.beds"},
        plan=orchestration.ExecutionPlan(
            contract_path="contract.fluid.yaml", environment=None, phases=[]
        ),
        state_file=Path("runtime/apply_state.json"),
    )
    orchestrator = orchestration.FluidOrchestrationEngine.__new__(
        orchestration.FluidOrchestrationEngine
    )
    orchestrator.context = context
    asyncio.run(orchestrator._save_execution_state())
    _kept(shed)
    assert not state.is_symlink() and json.loads(state.read_text())


def test_a_report_named_on_the_command_line_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli.apply import _write_apply_report
    from fluid_build.cli.security import validate_cli_path

    root, shed = garden
    report = _link(root, "runtime/apply_report.html", shed / "notes.txt")
    # As `fluid apply --report` does before it runs: the path is validated, then written.
    named = str(validate_cli_path("runtime/apply_report.html", mode="write", must_exist=False))
    assert named == str(root / "runtime" / "apply_report.html")
    _write_apply_report(
        args=SimpleNamespace(report=named, report_format="html"),
        contract={"name": "beds"},
        result={"applied": 1, "failed": 0},
        success=True,
        execution_id="run-1",
        total_time=0.5,
        logger=_LOG,
    )
    _kept(shed)
    assert not report.is_symlink()


def _runtime_leads_to(root: Path, shed: Path) -> None:
    (root / "runtime" / "out").rmdir()
    (root / "runtime").rmdir()
    _link(root, "runtime", shed)


def test_a_checked_output_path_makes_no_folder_where_a_link_leads_outside(garden) -> None:
    """``--out`` and ``--report`` are checked before the command runs: the folder they go in
    is made as the write reaches it, so nothing is made where a folder link leads outside."""
    from fluid_build.cli.core import FluidCLIError
    from fluid_build.cli.security import validate_cli_path

    root, shed = garden
    _runtime_leads_to(root, shed)
    with pytest.raises(FluidCLIError) as refused:
        validate_cli_path("runtime/graph/plan.json", mode="write", must_exist=False)
    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)


def test_a_secure_write_makes_no_folder_where_a_link_leads_outside(garden) -> None:
    from fluid_build.cli.core import FluidCLIError
    from fluid_build.cli.security import write_file_secure

    root, shed = garden
    _runtime_leads_to(root, shed)
    with pytest.raises(FluidCLIError) as refused:
        write_file_secure("runtime/graph/contract.dot", "digraph G {}", "DOT graph file")
    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)


def test_the_plan_file_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.cli.plan import write_json_idempotent

    root, shed = garden
    plan = _link(root, "runtime/plan.json", shed / "notes.txt")
    write_json_idempotent("runtime/plan.json", {"actions": []})
    _kept(shed)
    assert json.loads(plan.read_text()) == {"actions": []}


def test_a_bundle_replaces_a_link_at_its_name(garden) -> None:
    from fluid_build.forge.core.bundle import write_tgz

    root, shed = garden
    bundle = _link(root, "runtime/bundle.tgz", shed / "notes.txt")
    write_tgz(Path("runtime/bundle.tgz"), {"contract.fluid.yaml": b"id: garden.beds\n"})
    _kept(shed)
    assert not bundle.is_symlink() and bundle.read_bytes()[:2] == b"\x1f\x8b"


def test_a_state_file_that_cannot_be_written_does_not_fail_the_apply(garden, caplog) -> None:
    import asyncio

    from fluid_build.cli import orchestration

    root, shed = garden
    _runtime_leads_to(root, shed)  # leads outside the project: the write is refused
    context = orchestration.ExecutionContext(
        execution_id="run-1",
        contract={"id": "garden.beds"},
        plan=orchestration.ExecutionPlan(
            contract_path="contract.fluid.yaml", environment=None, phases=[]
        ),
        state_file=Path("runtime/apply_state.json"),
        logger=_LOG,
    )
    engine = orchestration.FluidOrchestrationEngine.__new__(orchestration.FluidOrchestrationEngine)
    engine.context = context
    with caplog.at_level("WARNING"):
        asyncio.run(engine._save_execution_state())  # no exception: the run's outcome stands
    _kept(shed)
    assert any("apply_state_not_written" in r.getMessage() for r in caplog.records)
