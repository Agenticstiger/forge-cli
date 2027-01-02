# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``properties.language: python`` beside ``properties.sql`` is refused by name.

forge-cli runs the text of ``properties.sql`` as SQL. A build whose language is python, pyspark,
scala or r ran it on DuckDB all the same. Two project templates wrote such a build, with a comment
as its SQL, and its apply failed with an error about that SQL.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

pytest.importorskip("duckdb")

from fluid_build.cli import main  # noqa: E402
from fluid_build.util.contract import code_language_refusal  # noqa: E402

pytestmark = pytest.mark.unit

MODES = {"default": [], "amend-and-build": ["--mode", "amend-and-build"]}


def _contract(**properties: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "example.gym_v1",
        "name": "Gym",
        "metadata": {
            "layer": "Gold",
            "productType": "ADP",
            "owner": {"team": "gym", "email": "gym@example.com"},
        },
        "builds": [
            {
                "id": "visits",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS id", **properties},
                "outputs": ["visits"],
            }
        ],
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/visits.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def said(capsys, caplog):
    def read() -> str:
        got = capsys.readouterr()
        return " ".join((got.out + got.err + caplog.text).replace("│", " ").split())

    return read


def _apply(contract: Dict[str, Any], *more: str) -> int:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    return main(["apply", "contract.fluid.yaml", "--env", "dev", "--yes", *more])


@pytest.mark.parametrize("mode", sorted(MODES))
@pytest.mark.parametrize(
    "language, way",
    [
        ("python", "properties.model"),
        ("pyspark", "properties.parameters.spark"),
        ("scala", "no runner for Scala"),
        ("r", "no runner for R"),
    ],
)
def test_the_build_is_refused_and_nothing_is_written(folder, said, mode, language, way) -> None:
    assert _apply(_contract(language=language), *MODES[mode]) == 1
    text = said()
    assert f"properties.language '{language}'" in text
    assert way in text
    assert not (folder / "out").exists()


@pytest.mark.parametrize("mode", sorted(MODES))
def test_plan_refuses_it_as_apply_does(folder, said, mode) -> None:
    Path("contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(language="python")), encoding="utf-8"
    )
    argv = ["plan", "contract.fluid.yaml", "--env", "dev", "--out", "plan.json", *MODES[mode]]
    assert main(argv) == 1
    assert "properties.language 'python'" in said()
    assert not Path("plan.json").exists()


def test_build_id_runs_another_build_of_the_contract(folder) -> None:
    contract = _contract()
    code = _contract(language="python")
    code["builds"][0].update(id="scores", outputs=["scores"])
    code["exposes"][0]["exposeId"] = "scores"
    code["exposes"][0]["binding"]["location"]["path"] = "out/scores.csv"
    contract["builds"] += code["builds"]
    contract["exposes"] += code["exposes"]
    build_mode = ["--mode", "amend-and-build"]
    assert _apply(contract, *build_mode, "--build-id", "visits") == 0
    assert [p.name for p in (folder / "out").iterdir()] == ["visits.csv"]
    assert _apply(contract, *build_mode, "--build-id", "scores") == 1


def test_a_cloud_expose_is_left_to_the_modes_that_run_its_build() -> None:
    from fluid_build.providers.local.planner import local_code_language_error

    contract = _contract(language="python")
    assert local_code_language_error(contract) is not None
    contract["exposes"][0]["binding"]["platform"] = "gcp"
    assert local_code_language_error(contract) is None


@pytest.mark.parametrize("mode", sorted(MODES))
@pytest.mark.parametrize("language", [None, "sql"])
def test_sql_runs_as_before(folder, mode, language) -> None:
    properties = {} if language is None else {"language": language}
    assert _apply(_contract(**properties), *MODES[mode]) == 0
    assert (folder / "out" / "visits.csv").read_text(encoding="utf-8").split() == ["id", "1"]


@pytest.mark.parametrize(
    "build, refused",
    [
        ({"properties": {"sql": "x", "language": " PySpark "}}, True),
        ({"properties": {"sql": "x", "language": "snowflake_sql"}}, False),
        ({"properties": {"language": "python"}}, False),
        ({"properties": {"sql": "x", "language": 7}}, False),
        ({"properties": ["python"]}, False),
        ({"engine": "flink", "properties": {"sql": "x", "language": "python"}}, False),
        (
            {
                "engine": "spark",
                "properties": {"sql": "x", "language": "pyspark", "parameters": {"spark": {}}},
            },
            False,
        ),
    ],
)
def test_which_builds_are_refused(build: Dict[str, Any], refused: bool) -> None:
    assert (code_language_refusal(build) is not None) is refused


@pytest.mark.parametrize("template", ["etl_pipeline", "ml_pipeline"])
class TestThePythonTemplates:
    @pytest.fixture
    def project(self, folder: Path, template: str) -> Path:
        argv = ["forge", "--template", template, "--target-dir", ".", "--provider", "local"]
        assert main([*argv, "--non-interactive"]) == 0
        return folder / "contract.fluid.yaml"

    def test_the_contract_names_the_script_to_write(self, project: Path) -> None:
        (build,) = yaml.safe_load(project.read_text(encoding="utf-8"))["builds"]
        assert (build["pattern"], build["engine"]) == ("hybrid-reference", "python")
        assert (build["repository"], build["properties"]) == ("./src", {"model": "main"})
        assert "src/main.py" in build["description"]
        assert main(["validate", str(project), "--offline"]) == 0

    def test_without_the_script_the_build_fails_and_names_it(self, project: Path, said) -> None:
        argv = ["apply", project.name, "--env", "dev", "--yes", "--mode", "amend-and-build"]
        assert main(argv) == 1
        text = said()
        assert "Script not found" in text and "src/main.py" in text.replace(" ", "")

    @pytest.mark.parametrize("model", ["main", "fetch.py"])
    def test_and_the_two_paths_that_were_tried(self, project: Path, said, model: str) -> None:
        document = yaml.safe_load(project.read_text(encoding="utf-8"))
        document["builds"][0]["properties"]["model"] = model
        project.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
        argv = ["apply", project.name, "--env", "dev", "--yes", "--mode", "amend-and-build"]
        assert main(argv) == 1
        text = said().replace(" ", "").replace("\n", "")
        assert f"src/{model}.pyor" in text and f"src/{model}Hint" in text

    def test_the_default_mode_names_the_mode_that_runs_it(self, project: Path, said) -> None:
        assert main(["apply", project.name, "--env", "dev", "--yes"]) == 1
        assert "--mode amend-and-build" in said()

    def test_with_the_script_the_build_runs_it(self, project: Path) -> None:
        (project.parent / "src").mkdir(exist_ok=True)
        (project.parent / "src" / "main.py").write_text(
            "from pathlib import Path\nPath('ran.txt').write_text('yes')\n", encoding="utf-8"
        )
        argv = ["apply", project.name, "--env", "dev", "--yes", "--mode", "amend-and-build"]
        assert main(argv) == 0
        assert list(project.parent.rglob("ran.txt"))
