# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A path a command reads or writes is checked where it is opened.

Each command below takes a folder from the user and then reads or writes a file
under it whose name it picks itself, or takes a path from a contract or a plan.
A link inside the folder leads somewhere else, and ``open`` follows it. The
check that a path stays inside its folder therefore asks about what the path
resolves to (every link followed), and the command opens the path it checked.

The tests place a link inside the folder and read back both places: the command
refuses, and the file the link leads to is as it was. A control beside each one
shows the same command still works when nothing leads away.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli._common import CLIError

LOG = logging.getLogger("test.declared_paths")

pytestmark = [pytest.mark.unit]


def _link(link: Path, target: Path) -> None:
    """``link`` names ``target``; the test is skipped where the file system has no links."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("the file system has no symbolic links")


def _tree(root: Path) -> list:
    """Every path under ``root``, relative and sorted: what a run left behind."""
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


# --------------------------------------------------------------------------------------
# scaffold-composer: the DAG file
# --------------------------------------------------------------------------------------


def _composer_contract(folder: Path) -> str:
    path = folder / "contract.fluid.yaml"
    path.write_text(
        yaml.safe_dump(
            {"id": "gym_visits", "build": {"execution": {"trigger": {"cron": "0 2 * * *"}}}}
        )
    )
    return str(path)


def _compose(contract: str, out_dir: Path) -> int:
    from fluid_build.cli.scaffold_composer import run

    return run(SimpleNamespace(contract=contract, env=None, out_dir=str(out_dir)), LOG)


def test_a_dag_is_not_written_through_a_link_in_the_dags_folder(tmp_path: Path) -> None:
    dags = tmp_path / "dags"
    dags.mkdir()
    kept = tmp_path / "elsewhere" / "kept.py"
    kept.parent.mkdir()
    kept.write_text("# written by someone else\n")
    _link(dags / "gym_visits.py", kept)

    with pytest.raises(CLIError):
        _compose(_composer_contract(tmp_path), dags)

    assert kept.read_text() == "# written by someone else\n"


def test_a_dag_is_written_through_a_link_that_stays_in_the_dags_folder(tmp_path: Path) -> None:
    dags = tmp_path / "dags"
    (dags / "shared").mkdir(parents=True)
    _link(dags / "gym_visits.py", dags / "shared" / "gym_visits_dag.py")

    assert _compose(_composer_contract(tmp_path), dags) == 0

    assert "gym_visits" in (dags / "shared" / "gym_visits_dag.py").read_text()


def test_a_dag_goes_to_a_dags_folder_that_is_itself_a_link(tmp_path: Path) -> None:
    real = tmp_path / "real_dags"
    real.mkdir()
    _link(tmp_path / "dags", real)

    assert _compose(_composer_contract(tmp_path), tmp_path / "dags") == 0

    assert (real / "gym_visits.py").is_file()


# --------------------------------------------------------------------------------------
# scaffold-ide: every file of a target is inside the project
# --------------------------------------------------------------------------------------

#: target -> the project folder its files go in first
IDE_FOLDERS = [
    ("kiro", ".kiro"),
    ("cursor", ".cursor"),
    ("claude-code", ".claude"),
    ("cline", ".clinerules"),
    ("generic", ".agents"),
]


def _ide(project: Path, target: str, *, force: bool = False) -> int:
    from fluid_build.cli import scaffold_ide

    args = argparse.Namespace(target=target, out=str(project), force=force, python=sys.executable)
    return scaffold_ide.run(args, LOG)


@pytest.mark.parametrize(("target", "folder"), IDE_FOLDERS)
def test_scaffold_ide_writes_nothing_through_a_linked_config_folder(
    tmp_path: Path, target: str, folder: str
) -> None:
    pytest.importorskip("mcp")
    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _link(project / folder, elsewhere)

    with pytest.raises(CLIError):
        _ide(project, target)

    assert _tree(elsewhere) == []


def test_scaffold_ide_does_not_copy_a_linked_instructions_file_into_the_project(
    tmp_path: Path,
) -> None:
    pytest.importorskip("mcp")
    project = tmp_path / "project"
    project.mkdir()
    private = tmp_path / "elsewhere" / "notes.md"
    private.parent.mkdir()
    private.write_text("kept apart from the project\n")
    _link(project / "CLAUDE.md", private)

    with pytest.raises(CLIError):
        _ide(project, "claude-code")

    assert private.read_text() == "kept apart from the project\n"
    assert (project / "CLAUDE.md").is_symlink()
    assert not (project / ".claude").exists()


def test_scaffold_ide_removes_no_steering_file_through_a_linked_folder(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    steering = elsewhere / "steering"
    steering.mkdir()
    old = steering / "01-forge-cli.md"
    old.write_text("# forge-cli \u2014 agentic guide\n\nkept\n")
    _link(project / ".kiro", elsewhere)

    with pytest.raises(CLIError):
        _ide(project, "kiro", force=True)

    assert old.read_text().endswith("kept\n")


def test_scaffold_ide_writes_a_project_whose_folders_are_links_inside_it(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    project = tmp_path / "project"
    (project / "tools" / "claude").mkdir(parents=True)
    _link(project / ".claude", project / "tools" / "claude")

    assert _ide(project, "claude-code") == 0

    assert (project / "tools" / "claude" / "settings.local.json").is_file()


# --------------------------------------------------------------------------------------
# generate dbt-tests: the macro folder dbt_project.yml names
# --------------------------------------------------------------------------------------


def _dbt_project(root: Path, macro_paths: Any = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    doc: Dict[str, Any] = {"name": "gym", "version": "1.0.0", "profile": "gym"}
    if macro_paths is not None:
        doc["macro-paths"] = macro_paths
    (root / "dbt_project.yml").write_text(yaml.safe_dump(doc))
    return root


def test_the_macro_goes_to_a_folder_inside_the_dbt_project(tmp_path: Path) -> None:
    from fluid_build.cli.generate_dbt_tests import _macro_path
    from fluid_build.data_rules._dbt import MACRO_FILE

    project = _dbt_project(tmp_path / "project")

    got = _macro_path(project / "models" / "schema.yml", None)

    assert got == project / "macros" / MACRO_FILE


def test_the_macro_is_not_written_through_a_linked_macro_folder(tmp_path: Path) -> None:
    from fluid_build.cli.generate_dbt_tests import _macro_path

    project = _dbt_project(tmp_path / "project")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _link(project / "macros", elsewhere)

    with pytest.raises(CLIError) as refused:
        _macro_path(project / "models" / "schema.yml", None)

    assert refused.value.event == "dbt_tests_no_macro_dir"
    assert _tree(elsewhere) == []


def test_the_macro_goes_through_a_link_that_stays_in_the_dbt_project(tmp_path: Path) -> None:
    from fluid_build.cli.generate_dbt_tests import _macro_path

    project = _dbt_project(tmp_path / "project")
    (project / "shared").mkdir()
    _link(project / "macros", project / "shared")

    got = _macro_path(project / "models" / "schema.yml", None)

    assert got.parent.parent == project / "macros"


def test_a_macros_dir_the_user_passes_is_used_as_given(tmp_path: Path) -> None:
    from fluid_build.cli.generate_dbt_tests import _macro_path
    from fluid_build.data_rules._dbt import MACRO_FILE

    chosen = tmp_path / "chosen"

    assert _macro_path(tmp_path / "schema.yml", str(chosen)) == chosen / MACRO_FILE


# --------------------------------------------------------------------------------------
# contract tests: an output file of a local SQL action
# --------------------------------------------------------------------------------------


def _csv_action(path: str) -> Dict[str, Any]:
    return {
        "resource_type": "sql",
        "id": "visits",
        "sql": "SELECT 1 AS visits",
        "outputs": {"path": path, "format": "csv"},
    }


def test_a_csv_output_is_not_written_through_a_link_to_another_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")
    pytest.importorskip("pandas")
    from fluid_build.contract_tests import LocalProviderError, apply_action

    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _link(project / "out", elsewhere)
    monkeypatch.chdir(project)

    with pytest.raises(LocalProviderError):
        apply_action(_csv_action("out/visits.csv"), SimpleNamespace(dry_run=False))

    assert _tree(elsewhere) == []


def test_a_csv_output_is_not_written_where_a_dot_dot_after_a_link_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")
    pytest.importorskip("pandas")
    from fluid_build.contract_tests import LocalProviderError, apply_action

    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere" / "child"
    elsewhere.mkdir(parents=True)
    _link(project / "out", elsewhere)
    monkeypatch.chdir(project)

    with pytest.raises(LocalProviderError):
        apply_action(_csv_action("out/../visits.csv"), SimpleNamespace(dry_run=False))

    assert _tree(elsewhere.parent) == ["child"]


def test_a_csv_output_inside_the_working_folder_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("duckdb")
    pytest.importorskip("pandas")
    from fluid_build.contract_tests import apply_action

    monkeypatch.chdir(tmp_path)

    apply_action(_csv_action("out/visits.csv"), SimpleNamespace(dry_run=False))

    assert (tmp_path / "out" / "visits.csv").read_text().splitlines() == ["visits", "1"]


# --------------------------------------------------------------------------------------
# validate artifacts: the file names a MANIFEST lists
# --------------------------------------------------------------------------------------


def _manifest(folder: Path, files: Dict[str, str]) -> None:
    import json

    (folder / "MANIFEST.json").write_text(
        json.dumps({"version": "1.0", "files": files, "digest": "sha256:" + "0" * 64})
    )


@pytest.mark.parametrize("name", ["../away.txt", "nested/../../away.txt", "ABSOLUTE"])
def test_a_manifest_name_beyond_the_artifacts_folder_is_refused_and_not_read(
    tmp_path: Path, name: str
) -> None:
    from fluid_build.forge.core.artifact_validators import validate_manifest_dir

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    away = tmp_path / "away.txt"
    away.write_bytes(b"not part of the artifacts\n")
    named = str(away) if name == "ABSOLUTE" else name
    _manifest(artifacts, {named: "sha256:" + "1" * 64})

    issues = validate_manifest_dir(artifacts)

    refusals = [i for i in issues if i.code == "MANIFEST-PATH-NOT-INSIDE"]
    assert [i.severity for i in refusals] == ["error"]
    # Nothing was hashed: no issue reports a digest of that file.
    assert not any("MANIFEST-SHA-MISMATCH" == i.code for i in issues)
    assert not any("sha256:" in i.message and "got" in i.message for i in issues)


@pytest.mark.parametrize("name", ["dags", "x" * 300])
def test_a_manifest_name_that_is_a_folder_or_too_long_is_refused_not_a_crash(
    tmp_path: Path, name: str
) -> None:
    from fluid_build.forge.core.artifact_validators import validate_manifest_dir

    artifacts = tmp_path / "artifacts"
    (artifacts / "dags").mkdir(parents=True)
    _manifest(artifacts, {name: "sha256:" + "1" * 64})

    issues = validate_manifest_dir(artifacts)

    assert [i.code for i in issues if i.code == "MANIFEST-PATH-NOT-INSIDE"] == [
        "MANIFEST-PATH-NOT-INSIDE"
    ]


def test_a_manifest_name_that_is_a_link_to_another_folder_is_refused(tmp_path: Path) -> None:
    from fluid_build.forge.core.artifact_validators import validate_manifest_dir

    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    away = tmp_path / "away.txt"
    away.write_bytes(b"not part of the artifacts\n")
    _link(artifacts / "dag.py", away)
    _manifest(artifacts, {"dag.py": "sha256:" + "1" * 64})

    issues = validate_manifest_dir(artifacts)

    assert [i.code for i in issues if i.code == "MANIFEST-PATH-NOT-INSIDE"] == [
        "MANIFEST-PATH-NOT-INSIDE"
    ]
    assert not any(i.code == "MANIFEST-SHA-MISMATCH" for i in issues)


def test_a_manifest_that_names_only_files_inside_still_verifies(tmp_path: Path) -> None:
    import hashlib

    from fluid_build.forge.core.artifact_validators import validate_manifest_dir

    artifacts = tmp_path / "artifacts"
    (artifacts / "dags").mkdir(parents=True)
    body = b"print('hi')\n"
    (artifacts / "dags" / "visits.py").write_bytes(body)
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    merkle = "sha256:" + hashlib.sha256(f"dags/visits.py:{digest}\n".encode()).hexdigest()
    import json

    (artifacts / "MANIFEST.json").write_text(
        json.dumps({"version": "1.0", "files": {"dags/visits.py": digest}, "digest": merkle})
    )

    assert [i for i in validate_manifest_dir(artifacts) if i.severity == "error"] == []


# --------------------------------------------------------------------------------------
# the local provider's copy action
# --------------------------------------------------------------------------------------


def _provider(project: Path) -> Any:
    from fluid_build.providers.local.local import LocalProvider

    return LocalProvider(project="t", region="local", anchor_dir=project)


def test_a_copy_writes_only_inside_the_folders_the_run_may_use(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "visits.csv").write_text("visits\n7\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    result = _provider(project).apply(
        actions=[
            {
                "op": "copy",
                "src": str(project / "visits.csv"),
                "dst": str(elsewhere / "new" / "visits.csv"),
            }
        ]
    )

    assert (result["applied"], result["failed"]) == (0, 1)
    assert _tree(elsewhere) == []


def test_a_copy_reads_only_inside_the_folders_the_run_may_use(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "notes.txt").write_text("kept apart\n")

    result = _provider(project).apply(
        actions=[
            {
                "op": "copy",
                "src": str(elsewhere / "notes.txt"),
                "dst": str(project / "out" / "notes.txt"),
            }
        ]
    )

    assert (result["applied"], result["failed"]) == (0, 1)
    assert _tree(project) == []


def test_a_copy_does_not_write_through_a_link_in_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "visits.csv").write_text("visits\n7\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _link(project / "out", elsewhere)

    result = _provider(project).apply(
        actions=[
            {
                "op": "copy",
                "src": str(project / "visits.csv"),
                "dst": str(project / "out" / "visits.csv"),
            }
        ]
    )

    assert (result["applied"], result["failed"]) == (0, 1)
    assert _tree(elsewhere) == []


def test_a_copy_inside_the_project_is_made(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "visits.csv").write_text("visits\n7\n")

    result = _provider(project).apply(
        actions=[
            {
                "op": "copy",
                "src": str(project / "visits.csv"),
                "dst": str(project / "out" / "visits.csv"),
            }
        ]
    )

    assert (result["applied"], result["failed"]) == (1, 0)
    assert (project / "out" / "visits.csv").read_text() == "visits\n7\n"


# --------------------------------------------------------------------------------------
# fluid verify: the file a binding names
# --------------------------------------------------------------------------------------


def _binding(path: str) -> Dict[str, Any]:
    return {"binding": {"format": "csv", "location": {"path": path}}}


def test_verify_reads_an_output_beside_the_contract(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    from fluid_build.cli.verify import _verify_local_file

    project = tmp_path / "project"
    (project / "out").mkdir(parents=True)
    (project / "out" / "visits.csv").write_text("visits\n7\n8\n")

    result = _verify_local_file("visits", _binding("out/visits.csv"), "csv", anchor_dir=project)

    assert result["exists"] is True and result["row_count"] == 2


@pytest.mark.parametrize("how", ["absolute", "dot_dot", "link"])
def test_verify_reads_only_inside_the_folders_a_contract_may_use(tmp_path: Path, how: str) -> None:
    pytest.importorskip("duckdb")
    from fluid_build.cli.verify import _verify_local_file

    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "members.csv").write_text("name,card_number\nA,7\n")
    declared = {
        "absolute": str(elsewhere / "members.csv"),
        "dot_dot": "../elsewhere/members.csv",
        "link": "out/members.csv",
    }[how]
    if how == "link":
        _link(project / "out", elsewhere)

    result = _verify_local_file("members", _binding(declared), "csv", anchor_dir=project)

    assert result["status"] == "error"
    # Neither the rows nor the header of that file reach the report.
    assert "row_count" not in result and "actual_columns" not in result
    assert "card_number" not in repr(result)


def test_verify_says_the_same_of_a_file_beyond_the_roots_that_exists_and_one_that_does_not(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    from fluid_build.cli.verify import _verify_local_file

    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "present.csv").write_text("a\n7\n")

    present = _verify_local_file("m", _binding("../present.csv"), "csv", anchor_dir=project)
    absent = _verify_local_file("m", _binding("../absent.csv"), "csv", anchor_dir=project)

    assert present["status"] == absent["status"] == "error"
    assert present.get("exists") == absent.get("exists")
    assert present["error"].replace("present", "x") == absent["error"].replace("absent", "x")
