# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build that names no ``pattern`` is what the schema says it is, for every reader.

The engines read it as ``hybrid-reference``, and ``fluid verify`` as a build that forge-cli runs:
it failed on a table that the pipeline outside had not written yet.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners._path_safety import workspace_root_of
from fluid_build.cli import main
from fluid_build.engines import get_engine
from fluid_build.schema_manager import FluidSchemaManager
from fluid_build.util.contract import DEFAULT_BUILD_PATTERN, build_pattern

pytestmark = pytest.mark.unit

OUTSIDE = {"id": "nightly", "engine": "dbt"}
INLINE = {"id": "load", "engine": "sql"}


def _contract(build: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "t", "email": "t@example.com"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "loans.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
        "builds": [build],
    }


@pytest.fixture(autouse=True)
def _workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _written(build: Dict[str, Any]) -> str:
    path = Path("contract.fluid.yaml")
    path.write_text(yaml.safe_dump(_contract(build), sort_keys=False), encoding="utf-8")
    return str(path)


def test_the_default_is_the_one_of_every_bundled_schema() -> None:
    folder = FluidSchemaManager.latest_schema_path().parent
    seen = {}
    for path in folder.glob("fluid-schema-*.json"):
        build = json.loads(path.read_text(encoding="utf-8")).get("$defs", {}).get("build", {})
        pattern = build.get("properties", {}).get("pattern")
        if pattern:
            seen[path.name] = (pattern["default"], "pattern" in build.get("required", []))
    assert seen
    assert set(seen.values()) == {(DEFAULT_BUILD_PATTERN, False)}


@pytest.mark.parametrize(
    "build, pattern",
    [
        ({}, "hybrid-reference"),
        ({"engine": "dbt-snowflake"}, "hybrid-reference"),
        ({"engine": "dbt", "pattern": None}, "hybrid-reference"),
        ({"engine": "dbt", "pattern": "embedded-logic"}, "embedded-logic"),
        ({"engine": "sql"}, "embedded-logic"),
        ({"engine": "sql", "pattern": "multi-stage"}, "multi-stage"),
        ({"engine": 7}, "hybrid-reference"),
        ({"engine": "dbt", "pattern": ["x"]}, "['x']"),
    ],
)
def test_the_pattern_as_written_or_the_default(build: Dict[str, Any], pattern: str) -> None:
    assert build_pattern(build) == pattern


@pytest.mark.parametrize("engine", ["dbt", "spark", "glue", "dataform", "dataflow", "sql"])
def test_no_engine_warns_of_the_default(engine: str) -> None:
    build = {"id": "b", "engine": engine}
    issues = get_engine(engine).validate(_contract(build), build)
    assert not [issue for issue in issues if "attern" in issue.message]


@pytest.mark.parametrize("written", [{}, {"pattern": "hybrid-reference"}], ids=["none", "written"])
def test_verify_expects_no_table_of_a_reference_build_yet(
    capsys: pytest.CaptureFixture[str], written: Dict[str, Any]
) -> None:
    assert main(["verify", _written({**OUTSIDE, **written})]) == 0
    printed = capsys.readouterr()
    assert "Not built yet (reference-only): 1" in " ".join((printed.out + printed.err).split())


@pytest.mark.parametrize("written", [{}, {"pattern": "embedded-logic"}], ids=["none", "written"])
def test_verify_fails_for_a_table_forge_should_have_written(written: Dict[str, Any]) -> None:
    assert main(["verify", _written({**INLINE, **written})]) == 1


def test_the_artifacts_are_the_same_with_and_without_the_pattern() -> None:
    names = {}
    for case, written in (("none", {}), ("written", {"pattern": "hybrid-reference"})):
        contract = _written({**OUTSIDE, **written})
        assert main(["generate", "artifacts", contract, "--out", case]) == 0
        names[case] = sorted(str(p.relative_to(case)) for p in Path(case).rglob("*") if p.is_file())
    assert names["none"] == names["written"] != []


def test_the_check_before_an_apply_asks_for_dbt_unless_the_pattern_says_reference() -> None:
    """It answers for the pattern as written: a build that names none may well run here."""
    from fluid_build.cli._preflight import _runs_builds

    assert _runs_builds(_contract(OUTSIDE)) == [OUTSIDE]
    assert _runs_builds(_contract({**OUTSIDE, "pattern": "hybrid-reference"})) == []


def test_only_a_written_pattern_widens_what_a_build_may_read(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    folder = tmp_path / "products" / "loans"
    folder.mkdir(parents=True)
    written = {**OUTSIDE, "pattern": "hybrid-reference"}

    assert build_pattern(OUTSIDE) == build_pattern(written)
    assert workspace_root_of(folder, OUTSIDE) == folder
    assert workspace_root_of(folder, written) != folder
