# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The files a command writes at a path the operator names land there, not where a link leads.

The ``--report`` of ``validate``, ``validate-artifacts`` and ``schedule-sync``, the ``--output``
files of ``test``, ``policy-check`` and ``contract-validation``, the files ``generate schedule``
writes, a contract ``bundle`` writes as YAML or JSON, and the dependency lock written beside an
OpenTofu module: each is called through the function the CLI uses with a symbolic link at its
name, or at a folder on the way, and the file the link leads to must be left as it was
(``util/own_files``).

A local run's masked output is first written beside its target, then checked and renamed into
place. The run's sandbox refuses a link there that leads outside the folders the run may use,
and one that leads inside is removed before that file is written: pinned at the end.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Tuple

import pytest

import fluid_build
from fluid_build.cli.core import FluidCLIError
from fluid_build.util.own_files import OwnFileRefused
from tests.cli.test_forge_writes_in_place import _KEPT, _kept, _link, garden  # noqa: F401 - fixture

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows"),
]

_HELLO = Path(fluid_build.__file__).parent / "templates" / "hello-world" / "contract.fluid.yaml"


def _validation_report():
    from fluid_build.cli.contract_validation import ValidationReport

    return ValidationReport(
        contract_path="contract.fluid.yaml",
        contract_id="garden.beds_v1",
        contract_version="1.0.0",
        validation_time=datetime.now(timezone.utc),
        duration=0.1,
    )


# ── the --output reports of test, policy-check and contract-validation ─────


def _tested(writer: str) -> Callable[[str], None]:
    def write(path: str) -> None:
        from fluid_build.cli import test as test_cmd

        getattr(test_cmd, writer)(_validation_report(), path)

    return write


def _soda(writer: str) -> Callable[[str], None]:
    def write(path: str) -> None:
        from fluid_build.build_runners.soda.runner import SodaResult
        from fluid_build.cli import test as test_cmd

        result = SodaResult(return_code=0, raw_stdout="", raw_stderr="", checks_passed=1)
        getattr(test_cmd, writer)(result, "garden", path)

    return write


def _policy(path: str) -> None:
    from fluid_build.cli.policy_check import output_json
    from fluid_build.policy.schema_engine import PolicyEnforcementResult

    output_json(PolicyEnforcementResult(checks_passed=3), path)


def _validated(writer: str) -> Callable[[str], None]:
    def write(path: str) -> None:
        from fluid_build.cli import contract_validation

        getattr(contract_validation, writer)(_validation_report(), path)

    return write


#: Each report writer, and a text its report holds.
_REPORTS: Dict[str, Tuple[Callable[[str], None], str]] = {
    "test-rich": (_tested("_output_rich"), "garden.beds_v1"),
    "test-plain": (_tested("_output_plain"), "garden.beds_v1"),
    "test-json": (_tested("_output_json"), "garden.beds_v1"),
    "test-junit": (_tested("_output_junit"), "garden.beds_v1"),
    "soda-json": (_soda("_emit_soda_json"), '"datasource": "garden"'),
    "soda-junit": (_soda("_emit_soda_junit"), "fluid-test-soda:garden"),
    "policy-check": (_policy, '"checks_passed": 3'),
    "contract-validation-rich": (_validated("output_rich_report"), "garden.beds_v1"),
    "contract-validation-plain": (_validated("output_plain_report"), "garden.beds_v1"),
    "contract-validation-json": (_validated("output_json_report"), "garden.beds_v1"),
}


@pytest.mark.parametrize("writer", sorted(_REPORTS))
def test_a_report_replaces_a_link_at_its_name(garden, writer: str) -> None:
    root, shed = garden
    write, holds = _REPORTS[writer]
    report = _link(root, "report", shed / "notes.txt")

    write("report")

    _kept(shed)
    assert not report.is_symlink() and holds in report.read_text()


@pytest.mark.parametrize("writer", sorted(_REPORTS))
def test_a_report_is_not_written_in_a_folder_a_link_leads_to(garden, writer: str) -> None:
    root, shed = garden
    _link(root, "reports", shed)

    with pytest.raises(FluidCLIError) as refused:
        _REPORTS[writer][0]("reports/report")

    assert refused.value.event == "output_path_leads_outside"
    _kept(shed)


@pytest.mark.parametrize("writer", sorted(_REPORTS))
def test_a_report_is_written_in_place_over_an_existing_one(garden, writer: str) -> None:
    """An existing report keeps its file, as when it was opened by name: a folder a program
    may not write to, or a single file mounted into a container, still takes it."""
    root, _ = garden
    report = root / "report"
    report.write_text("an earlier run\n")
    before = report.stat().st_ino

    _REPORTS[writer][0]("report")

    assert report.stat().st_ino == before and _REPORTS[writer][1] in report.read_text()


def test_a_junit_report_reads_as_it_did_when_it_was_written_by_name(garden) -> None:
    """The XML declaration reads as ``ElementTree.write`` gave it when it opened the file itself,
    and a character UTF-8 cannot hold is spelled, so that a parser takes the file."""
    import xml.etree.ElementTree as ET

    from fluid_build.cli.test import _output_junit

    root, _ = garden
    report = _validation_report()
    report.contract_id = "garden.beds_v1\ud800"
    _output_junit(report, "results.xml")

    tree = ET.ElementTree(ET.Element("testsuite", name="fluid-test:garden.beds_v1\ud800"))
    tree.write("by-name.xml", encoding="unicode", xml_declaration=True)
    by_name = (root / "by-name.xml").read_bytes()
    written = (root / "results.xml").read_bytes()
    assert written.split(b"\n", 1)[0] == by_name.split(b"\n", 1)[0]
    assert b'name="fluid-test:garden.beds_v1U+D800"' in written
    assert ET.fromstring(written).tag == "testsuite"


# ── the --report of validate, validate-artifacts and schedule-sync ─────────


def _validate_argv(root: Path, command: str) -> List[str]:
    """The command line, run in ``root``, that checks what an earlier stage wrote there."""
    from fluid_build.cli import main

    shutil.copy(_HELLO, root / "contract.fluid.yaml")
    if command == "validate":
        assert main(["bundle", "contract.fluid.yaml", "--format", "tgz", "--out", "beds.tgz"]) == 0
        return ["validate", "beds.tgz"]
    assert main(["generate", "artifacts", "contract.fluid.yaml", "--out", "artifacts"]) == 0
    return ["validate-artifacts", "artifacts"]


@pytest.mark.parametrize("planted", ["report.json", "report.json.tmp"])
@pytest.mark.parametrize("command", ["validate", "validate-artifacts"])
def test_a_check_report_is_written_where_it_is_named(garden, command: str, planted: str) -> None:
    """A link at the report's name is replaced. The new file the report is first written to has
    a name no one can know in advance: a link at ``<report>.tmp`` is left as it was."""
    from fluid_build.cli import main

    root, shed = garden
    argv = _validate_argv(root, command)
    link = _link(root, planted, shed / "notes.txt")

    assert main([*argv, "--report", "report.json"]) == 0

    _kept(shed)
    report = root / "report.json"
    assert not report.is_symlink() and json.loads(report.read_text())["status"] == "pass"
    if planted.endswith(".tmp"):
        assert link.is_symlink() and os.readlink(link) == str(shed / "notes.txt")


def test_the_schedule_sync_report_replaces_a_link_at_its_name(garden) -> None:
    from unittest.mock import patch

    from fluid_build.cli import main, schedule_sync
    from tests.cli.test_schedule_sync_airflow import _which

    root, shed = garden
    (root / "schedule" / "beds").mkdir(parents=True)
    (root / "schedule" / "beds" / "beds_dag.py").write_text("from airflow.sdk import DAG\n")
    report = _link(root, "sync.json", shed / "notes.txt")
    argv = ["schedule-sync", "--scheduler", "airflow", "--dags-dir", "schedule"]
    with patch.object(schedule_sync, "_which_or_raise", side_effect=_which):
        rc = main([*argv, "--destination", "dest", "--dry-run", "--report", "sync.json"])

    assert rc == 0
    _kept(shed)
    assert not report.is_symlink() and "pools" not in json.loads(report.read_text())


# ── generate schedule ──────────────────────────────────────────────────────

_OWNER = ("garden.beds_v1", "dev")
_STALE_DAG = (
    '"""Scheduled fluid build, beds."""\n'
    'PRODUCT_ID = "garden.beds_v1"\n'
    'FLUID_ENV_NAME = "dev"\n'
)


def _schedule(owner: Any = None) -> int:
    from fluid_build.cli.generate_schedule import _write_files

    args = SimpleNamespace(output="dags", overwrite=True)
    return _write_files(args, {"beds_dag.py": "# beds\n"}, "airflow", owner=owner)


def test_a_scheduler_file_replaces_a_link_at_its_name(garden) -> None:
    root, shed = garden
    dag = _link(root, "dags/beds_dag.py", shed / "notes.txt")

    assert _schedule() == 0

    _kept(shed)
    assert not dag.is_symlink() and dag.read_text() == "# beds\n"


def test_scheduler_files_are_not_written_in_a_folder_a_link_leads_to(garden) -> None:
    root, shed = garden
    _link(root, "dags", shed)

    with pytest.raises(OwnFileRefused):
        _schedule()

    _kept(shed)


@pytest.mark.parametrize("linked", [True, False])
def test_overwrite_removes_an_earlier_dag_only_from_a_folder_it_writes(
    garden, linked: bool
) -> None:
    """``--overwrite`` removes a DAG an earlier run wrote that the contract no longer makes;
    in a folder a link leads to outside the project, the run is refused before that."""
    root, shed = garden
    folder = shed / "dags" if linked else root / "dags"
    folder.mkdir()
    (folder / "old_beds_dag.py").write_text(_STALE_DAG)
    if linked:
        _link(root, "dags", folder)
        with pytest.raises(OwnFileRefused):
            _schedule(_OWNER)
        assert sorted(os.listdir(folder)) == ["old_beds_dag.py"]
    else:
        assert _schedule(_OWNER) == 0
        assert sorted(os.listdir(folder)) == ["beds_dag.py"]


# ── bundle --format yaml|json ──────────────────────────────────────────────


@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_a_bundled_contract_replaces_a_link_at_its_name(garden, fmt: str) -> None:
    from fluid_build.cli import main

    root, shed = garden
    shutil.copy(_HELLO, root / "contract.fluid.yaml")
    out = _link(root, f"bundled.{fmt}", shed / "notes.txt")

    assert main(["bundle", "contract.fluid.yaml", "--format", fmt, "--out", f"bundled.{fmt}"]) == 0

    _kept(shed)
    assert not out.is_symlink() and "tutorial.hello_world_v1" in out.read_text()


# ── the dependency lock beside an OpenTofu module ──────────────────────────


@pytest.mark.parametrize("module_folder", ["named", "a link outside"])
def test_the_dependency_lock_replaces_a_link_at_its_name(garden, module_folder: str) -> None:
    """The lock goes in the folder its caller has just written the module to, reached as that
    write reached it (``fluid generate iac --out`` names a folder a link may lead to); a link at
    the lock's own name is replaced, never written through."""
    from fluid_build.iac.module import LOCK_FILE_NAME, write_dependency_lock
    from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

    root, shed = garden
    if module_folder == "a link outside":
        (shed / "iac").mkdir()
        _link(root, "runtime/iac", shed / "iac")
    (root / "runtime" / "iac").mkdir(exist_ok=True)
    (root / "runtime" / "iac" / "main.tf.json").write_text("{}")
    lock = _link(root, f"runtime/iac/{LOCK_FILE_NAME}", shed / "notes.txt")

    write_dependency_lock(SnowflakeIacPlugin(), "runtime/iac")

    assert (shed / "notes.txt").read_text() == _KEPT
    assert not lock.is_symlink() and "provider" in lock.read_text()


# ── a local run's masked output, written beside its target first ──────────


def _masked_apply(root: Path, case: str) -> Dict[str, Any]:
    """Apply one masked expose with the provider's own API; ``case`` names the action."""
    from fluid_build.providers.local.local import LocalProvider
    from tests.providers.test_local_masking_refusal import HASHED_SQL, _contract, _sql_build

    hashed = hashlib.sha256(b"ann@garden.example").hexdigest()
    (root / "hashed.csv").write_text(f"member_id,email\n1,{hashed}\n")
    contract = _contract(_sql_build(HASHED_SQL), strategy="hash")
    if case == "sql":
        where = "runtime/out/members.csv"
        action: Dict[str, Any] = {
            "op": "sql",
            "sql": f"SELECT 1 AS member_id, '{hashed}' AS email",
            "inputs": [],
            "outputs": [{"path": where, "format": "csv"}],
            "preview": False,
        }
    else:
        where = "out/members.csv"
        action = {"op": "copy", "src": "hashed.csv", "dst": where, "format": "csv"}
    contract["exposes"][0]["binding"]["location"]["path"] = where
    provider = LocalProvider(project="t", region="local", anchor_dir=root)
    return provider.apply(actions=[action], plan={"contract": contract})


@pytest.mark.parametrize(
    "case, planted",
    [
        ("copy", "out/tmp_members.csv"),
        ("sql", "runtime/out/tmp_members.csv"),
        ("copy", "out"),
        ("sql", "runtime/out"),
    ],
)
def test_a_masked_output_is_not_written_where_a_link_beside_it_leads_outside(
    garden, case: str, planted: str
) -> None:
    root, shed = garden
    if planted.endswith(".csv"):
        _link(root, planted, shed / "notes.txt")
    else:
        if (root / planted).is_dir():  # the fixture makes runtime/out
            (root / planted).rmdir()
        (shed / "elsewhere").mkdir()
        _link(root, planted, shed / "elsewhere")

    result = _masked_apply(root, case)

    assert result["failed"] == 1
    assert (shed / "notes.txt").read_text() == _KEPT
    assert not (shed / "elsewhere").exists() or os.listdir(shed / "elsewhere") == []


def test_a_link_inside_the_project_beside_a_masked_output_is_removed_first(garden) -> None:
    root, _ = garden
    (root / "keep.csv").write_text("member_id,email\n7,kept\n")
    _link(root, "out/tmp_members.csv", root / "keep.csv")

    result = _masked_apply(root, "copy")

    assert result["failed"] == 0
    assert (root / "keep.csv").read_text() == "member_id,email\n7,kept\n"
    assert (root / "out" / "members.csv").is_file()
    assert not (root / "out" / "tmp_members.csv").exists()
