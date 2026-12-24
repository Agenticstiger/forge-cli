# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate dbt-tests`` tests a primary key of several columns as one key."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main as cli_main
from fluid_build.exporters.dbt_tests import render_project_tests

pytestmark = pytest.mark.unit

COMBINATION = {"fluid_unique_combination": {"key_columns": ["order_id", "line_no"]}}
RULE = {
    "id": "line_once",
    "type": "uniqueness",
    "selector": "order_id, line_no",
    "severity": "error",
}


def _contract(*rules: Dict[str, Any], keys: Any = ("order_id", "line_no")) -> Dict[str, Any]:
    names = ("order_id", "line_no", "receipt", "amount")
    schema: List[Dict[str, Any]] = [{"name": name, "type": "string"} for name in names]
    for column in schema:
        if column["name"] in keys:
            column["primaryKey"] = True
    schema[2]["unique"] = True
    inner: Dict[str, Any] = {"schema": schema}
    if rules:
        inner["dq"] = {"rules": list(rules)}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "shelf.order_lines",
        "name": "Order lines",
        "domain": "shelf",
        "metadata": {"layer": "Gold", "owner": {"team": "shelf"}},
        "exposes": [{"exposeId": "order_lines", "kind": "table", "contract": inner}],
    }


def _model(text: str) -> Dict[str, Any]:
    [model] = yaml.safe_load(text)["models"]
    return model


def _tests(node: Dict[str, Any]) -> List[Any]:
    return node.get("tests") or node.get("data_tests") or []


def _unique(model: Dict[str, Any]) -> List[str]:
    return [column["name"] for column in model["columns"] if "unique" in _tests(column)]


def test_no_part_of_the_key_is_tested_as_unique() -> None:
    rendered = render_project_tests(_contract())
    model = _model(rendered.yaml)
    assert _unique(model) == ["receipt"]
    assert model["tests"] == [COMBINATION]
    assert rendered.uses_unique_combination and rendered.untested_keys == []


def test_a_part_that_is_unique_by_itself_keeps_its_test() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"][0]["unique"] = True
    assert _unique(_model(render_project_tests(contract).yaml)) == ["order_id", "receipt"]


def test_a_key_of_one_column_is_tested_as_before() -> None:
    rendered = render_project_tests(_contract(keys=("order_id",)))
    model = _model(rendered.yaml)
    assert _unique(model) == ["order_id", "receipt"]
    assert "tests" not in model and not rendered.uses_unique_combination


def test_a_rule_over_the_same_columns_is_the_one_test_of_the_key() -> None:
    model = _model(render_project_tests(_contract(RULE)).yaml)
    named = [test for test in model["tests"] if "fluid_unique_combination" in str(test)]
    assert len(named) == 1


def _run(tmp_path: Path, contract: Dict[str, Any], *more: str) -> int:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    out = tmp_path / "project" / "models" / "schema.yml"
    out.parent.mkdir(parents=True, exist_ok=True)
    return cli_main(["generate", "dbt-tests", str(path), "--out", str(out), *more])


@pytest.mark.parametrize("where", ["project", "--macros-dir"])
def test_the_macro_is_written_where_dbt_loads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    monkeypatch.chdir(tmp_path)
    more, macros = [], tmp_path / "project" / "macros"
    if where == "project":
        (tmp_path / "project").mkdir()
        (tmp_path / "project" / "dbt_project.yml").write_text("name: shelf\n", encoding="utf-8")
    else:
        macros = tmp_path / "mine"
        more = ["--macros-dir", str(macros)]
    assert _run(tmp_path, _contract(), *more) == 0
    assert (macros / "fluid" / "fluid_unique_combination.sql").is_file()
    text = (tmp_path / "project" / "models" / "schema.yml").read_text(encoding="utf-8")
    assert "fluid_unique_combination" in text


def test_without_a_dbt_project_the_file_is_written_and_the_key_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(tmp_path, _contract()) == 0
    model = _model((tmp_path / "project" / "models" / "schema.yml").read_text(encoding="utf-8"))
    assert _unique(model) == ["receipt"] and _tests(model) == []
    said = " ".join("".join(capsys.readouterr()).split())
    assert "primary key of several columns of order_lines: order_id, line_no is not tested" in said
    assert "--macros-dir" in said


@pytest.mark.parametrize(
    "project, reason",
    [
        ("macro-paths: ['../elsewhere']\n", "is outside the project"),
        ("name: [\n", "dbt_project.yml"),
    ],
)
def test_a_macro_folder_that_cannot_be_used_is_named_with_the_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    project: str,
    reason: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "dbt_project.yml").write_text(project, encoding="utf-8")
    assert _run(tmp_path, _contract()) == 0
    said = " ".join("".join(capsys.readouterr()).split())
    assert "order_lines: order_id, line_no is not tested" in said
    assert reason in said.split("it was not written: ", 1)[1]
    assert not (tmp_path / "elsewhere").exists()


def test_a_warning_rule_and_two_exposes_keep_one_test_for_each_key() -> None:
    contract = _contract({**RULE, "severity": "warn"})
    second = _contract()["exposes"][0]
    second["exposeId"] = "returns"
    contract["exposes"].append(second)
    first, other = yaml.safe_load(render_project_tests(contract).yaml)["models"]
    assert len([t for t in _tests(first) if "fluid_unique_combination" in str(t)]) == 2
    assert _tests(other) == [COMBINATION]


def test_a_rule_that_needs_the_macro_still_stops_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(tmp_path, _contract(RULE)) == 1
    assert not (tmp_path / "project" / "models" / "schema.yml").exists()
