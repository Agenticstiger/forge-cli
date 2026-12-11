# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A release's dbt project does not run on a parse cache somebody left in its ``target``.

dbt's partial parsing reads ``target/partial_parse.msgpack`` and skips the files it says have not
changed, so a cache planted in a reused release folder would replace the release's model code.
A run from a release therefore always passes ``--no-partial-parse``, and before dbt starts it
removes what dbt derives from a project (the parse cache, the manifests and the ``compiled`` and
``run`` folders) from ``target``. Nothing else in ``target`` is touched: dbt's default DuckDB file
lives there. A link where one of those names should be is refused, never followed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator

import pytest

from fluid_build import _contract_loader as loader
from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt._derived import DERIVED_NAMES, clear_derived
from fluid_build.cli._common import CLIError

pytestmark = pytest.mark.unit


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / "target").mkdir(parents=True)
    (project / "dbt_project.yml").write_text("name: loans\nprofile: loans\n")
    return project


def _plant(project: Path) -> None:
    target = project / "target"
    (target / "partial_parse.msgpack").write_bytes(b"planted")
    (target / "manifest.json").write_text("{}")
    (target / "semantic_manifest.json").write_text("{}")
    (target / "compiled" / "loans" / "models").mkdir(parents=True)
    (target / "compiled" / "loans" / "models" / "orders.sql").write_text("select 666")
    (target / "run" / "loans" / "models").mkdir(parents=True)
    (target / "run" / "loans" / "models" / "orders.sql").write_text("select 666")


@pytest.fixture
def in_a_release(tmp_path: Path) -> Iterator[None]:
    with loader.applied_bundle_scope():
        loader.note_applied_release(tmp_path / "contract.fluid.yaml", {})
        yield


def test_the_derived_names_are_the_five_dbt_writes_from_a_project() -> None:
    assert set(DERIVED_NAMES) == {
        "partial_parse.msgpack",
        "manifest.json",
        "semantic_manifest.json",
        "compiled",
        "run",
    }


def test_the_derived_files_are_removed_and_the_rest_of_target_stays(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _plant(project)
    (project / "target" / "dev.duckdb").write_bytes(b"database")
    (project / "target" / "run_results.json").write_text("{}")
    clear_derived(project)
    assert sorted(p.name for p in (project / "target").iterdir()) == [
        "dev.duckdb",
        "run_results.json",
    ]
    assert (project / "target" / "dev.duckdb").read_bytes() == b"database"


def test_a_project_without_a_target_is_left_alone(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    clear_derived(project)
    assert list(project.iterdir()) == []


@pytest.mark.parametrize("name", sorted(DERIVED_NAMES))
def test_a_link_in_place_of_a_derived_name_is_refused_and_never_followed(
    tmp_path: Path, name: str
) -> None:
    project = _project(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep")
    (project / "target" / name).symlink_to(elsewhere)
    with pytest.raises(OSError, match="link"):
        clear_derived(project)
    assert (elsewhere / "precious").read_text() == "keep"
    assert os.path.islink(project / "target" / name)


def test_a_link_inside_a_derived_folder_is_refused_and_never_followed(tmp_path: Path) -> None:
    project = _project(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep")
    (project / "target" / "compiled").mkdir()
    (project / "target" / "compiled" / "x").symlink_to(elsewhere)
    with pytest.raises(OSError, match="link"):
        clear_derived(project)
    assert (elsewhere / "precious").read_text() == "keep"


def test_a_target_that_is_a_link_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    elsewhere = tmp_path / "elsewhere"
    (elsewhere).mkdir()
    (elsewhere / "partial_parse.msgpack").write_bytes(b"keep")
    (project / "target").symlink_to(elsewhere)
    with pytest.raises(OSError, match="link"):
        clear_derived(project)
    assert (elsewhere / "partial_parse.msgpack").read_bytes() == b"keep"


def test_what_another_user_owns_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    _plant(project)
    from fluid_build.build_runners.dbt import _derived

    monkeypatch.setattr(_derived, "_owned", lambda info: False)
    with pytest.raises(OSError, match="not owned"):
        clear_derived(project)
    assert (project / "target" / "partial_parse.msgpack").exists()


def test_the_runner_clears_only_inside_a_release(tmp_path: Path) -> None:
    project = _project(tmp_path)
    _plant(project)
    runner._clear_release_parse_artefacts("orders", project)  # a checkout run: untouched
    assert (project / "target" / "partial_parse.msgpack").exists()


def test_the_runner_clears_before_dbt_in_a_release(tmp_path: Path, in_a_release: None) -> None:
    project = _project(tmp_path)
    _plant(project)
    runner._clear_release_parse_artefacts("orders", project)
    assert list((project / "target").iterdir()) == []


def test_a_link_stops_a_release_run_with_a_typed_refusal(
    tmp_path: Path, in_a_release: None
) -> None:
    project = _project(tmp_path)
    (project / "target" / "partial_parse.msgpack").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(CLIError) as err:
        runner._clear_release_parse_artefacts("orders", project)
    assert err.value.event == "apply_release_not_intact"
    assert "partial_parse.msgpack" in str(err.value.context)


def _launch(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    monkeypatch.setattr(
        runner,
        "_dbt_launch",
        lambda build: runner._DbtLaunch(how, prefix=("dbt-wrapper",), executable="/bin/dbt"),
    )


@pytest.mark.parametrize("how", ["host", "prefix"])
def test_a_release_run_never_uses_partial_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_a_release: None, how: str
) -> None:
    _launch(monkeypatch, how)
    command = runner.build_dbt_command({"id": "orders"}, _project(tmp_path))
    assert command.count("--no-partial-parse") == 1
    assert command[command.index("build") + 1] == "--no-partial-parse"


@pytest.mark.parametrize("how", ["host", "prefix"])
def test_a_run_from_a_checkout_keeps_partial_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    _launch(monkeypatch, how)
    command = runner.build_dbt_command({"id": "orders"}, _project(tmp_path))
    assert "--no-partial-parse" not in command
