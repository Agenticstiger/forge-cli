# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt project holds models of what its build writes, and of nothing else.

A build with ``outputs: [loans]`` got a skeleton of every other expose as well. ``dbt build``
made a table of one NULL row of it, under the name of an expose that another build writes. A
model that another dbt build, or the author, put into the same folder stays in the project.
"""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli._verify_reconcile import reconcile_contract_dbt
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._exposes import left_over_files
from fluid_build.util.contract import build_models_expose

pytestmark = pytest.mark.unit


def _expose(name: str, **column: Any) -> Dict[str, Any]:
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "runtime/library.duckdb", "table": name},
        },
        "contract": {
            "schema": [
                {"name": "id", "type": "string", "required": True, "unique": True},
                {"name": "loan_id", "type": "string", **column},
            ]
        },
        "semantics": {
            "entities": [{"name": f"{name}_key", "type": "primary", "column": "id"}],
            "measures": [{"name": f"{name}_count", "agg": "count", "expr": "id"}],
        },
    }


def _build(name: str, outputs: Optional[List[str]], **fields: Any) -> Dict[str, Any]:
    build: Dict[str, Any] = {
        "id": name,
        "engine": "dbt",
        "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "local"}},
    }
    return {**build, **({} if outputs is None else {"outputs": outputs}), **fields}


def _contract(*builds: Dict[str, Any], **column: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.lending",
        "name": "Lending",
        "description": "Loans and returns of a public library.",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "circulation"}},
        "exposes": [_expose("loans"), _expose("returns", **column)],
        "builds": list(builds),
    }


def _files(contract: Dict[str, Any], index: int = 0) -> Dict[str, str]:
    return DbtEngine().generate(contract, contract["builds"][index])


def _marts(files: Dict[str, str]) -> List[str]:
    return sorted(Path(p).stem for p in files if p.startswith("models/marts/") and p[-3:] == "sql")


def _entries(files: Dict[str, str], path: str, key: str) -> List[str]:
    return [entry["name"] for entry in yaml.safe_load(files[path])[key]]


@pytest.mark.parametrize("index, mine", [(0, "loans"), (1, "returns")])
def test_two_builds_have_a_model_each(index: int, mine: str) -> None:
    contract = _contract(_build("a", ["loans"]), _build("b", ["returns"]))

    files = _files(contract, index)

    assert _marts(files) == [mine]
    assert _entries(files, "models/marts/schema.yml", "models") == [mine]
    assert _entries(files, "models/semantic_models.yml", "semantic_models") == [mine]


@pytest.mark.parametrize(
    "builds, mine",
    [
        ([_build("a", None)], ["loans", "returns"]),
        ([_build("a", [])], ["loans", "returns"]),
        ([_build("a", ["loans", "returns"])], ["loans", "returns"]),
        ([_build("a", None), _build("b", ["returns"])], ["loans"]),
        ([_build("a", ["mart.loans_v2"])], ["loans", "returns"]),
        ([_build("a", ["mart.loans_v2"]), _build("b", ["returns"])], ["loans"]),
        ([_build("a", ["loans", "mart.loans_v2"])], ["loans"]),
    ],
    ids=[
        "no outputs",
        "empty outputs",
        "both",
        "beside one that names its own",
        "a table name",
        "a table name beside one that names its own",
        "an expose and a table name",
    ],
)
def test_a_build_that_names_no_expose_writes_what_no_other_names(
    builds: List[Dict[str, Any]], mine: List[str]
) -> None:
    assert _marts(_files(_contract(*builds))) == mine


def test_a_copy_of_a_build_is_judged_as_the_build() -> None:
    contract = _contract(_build("a", ["loans"]), _build("b", ["returns"]))
    del contract["builds"][0]["id"]
    held = copy.deepcopy(contract["builds"][0])

    assert build_models_expose(contract, held, "loans")
    assert not build_models_expose(contract, held, "returns")
    alone = _build("not in the contract", ["loans"])
    assert build_models_expose(contract, alone, "loans")
    assert not build_models_expose(contract, alone, "returns")


def _write(project: Path, files: Dict[str, str]) -> None:
    for path, text in files.items():
        target = project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _into(contract: Dict[str, Any], index: int, project: Path) -> Dict[str, str]:
    files = DbtEngine().generate(contract, contract["builds"][index], output_dir=project)
    _write(project, files)
    return files


def test_builds_that_share_a_folder_keep_each_others_models(tmp_path: Path) -> None:
    stage = {"name": "returns", "properties": {"sql": "select 'x' as id, 'y' as loan_id"}}
    contract = _contract(
        _build("a", ["loans"]),
        _build("b", ["returns"], pattern="multi-stage", properties={"stages": [stage]}),
    )
    del contract["builds"][0]["engine"]  # a build without one is a dbt build

    _into(contract, 1, tmp_path)
    (written,) = tmp_path.glob("models/**/returns.sql")
    sql = written.read_text(encoding="utf-8")
    first = _into(contract, 0, tmp_path)
    second = _into(contract, 1, tmp_path)

    assert _marts(first) == ["loans"]
    assert written.read_text(encoding="utf-8") == sql and "'x' as id" in sql
    for files in (first, second):
        assert _entries(files, "models/marts/schema.yml", "models") == ["loans", "returns"]
        models = _entries(files, "models/semantic_models.yml", "semantic_models")
        assert models == ["loans", "returns"]


def test_a_model_of_the_author_keeps_its_entry(tmp_path: Path) -> None:
    contract = _contract(_build("a", ["loans"]))
    _write(tmp_path, {"models/own/returns.sql": "select 'x' as id, 'y' as loan_id\n"})

    files = _into(contract, 0, tmp_path)

    assert _marts(files) == ["loans"]
    assert _entries(files, "models/marts/schema.yml", "models") == ["loans", "returns"]


def test_a_stage_named_after_an_expose_keeps_its_entry() -> None:
    stages = [
        {"name": "returns", "properties": {"sql": "select 'x' as id, 'y' as loan_id"}},
        {
            "name": "loans",
            "dependsOn": ["returns"],
            "properties": {"sql": "select * from {{ ref('returns') }}"},
        },
    ]
    contract = _contract(
        _build("a", ["loans"], pattern="multi-stage", properties={"stages": stages})
    )

    files = _files(contract)

    written = {Path(path).stem for path in files if path.endswith(".sql")}
    assert {"loans", "returns"} <= written
    entries = _entries(files, "models/marts/schema.yml", "models")
    assert entries == ["loans", "returns"]


@pytest.mark.parametrize("capabilities", [None, "nested"])
def test_a_reference_to_another_builds_expose_is_not_tested(
    caplog: pytest.LogCaptureFixture, capabilities: Optional[str]
) -> None:
    from fluid_build.engines.dbt._capabilities import DbtCapabilities

    contract = _contract(
        _build("a", ["loans"]),
        _build("b", ["returns"]),
        references={"to": "loans", "field": "id"},
    )
    nested = DbtCapabilities(nest_test_arguments=True) if capabilities else None

    with caplog.at_level(logging.WARNING):
        apart = DbtEngine().generate(contract, contract["builds"][1], capabilities=nested)
    together = _files(_contract(_build("a", None), references={"to": "loans", "field": "id"}))

    assert "relationships" not in apart["models/marts/schema.yml"]
    assert "returns.loan_id refers to loans, which this build does not write" in caplog.text
    assert "relationships" in together["models/marts/schema.yml"]


def test_generated_files_of_an_earlier_run_are_left_over(tmp_path: Path) -> None:
    earlier = _files(_contract(_build("a", None)))
    contract = _contract(_build("a", ["loans"]), {**_build("c", ["returns"]), "engine": "dlt"})
    del contract["exposes"][0]["semantics"]
    build = contract["builds"][0]
    mart, semantic = "models/marts/returns.sql", "models/semantic_models.yml"
    _write(tmp_path, {path: earlier[path] for path in (mart, "models/marts/loans.sql", semantic)})
    now = DbtEngine().generate(contract, build, output_dir=tmp_path)

    assert _entries(now, "models/marts/schema.yml", "models") == ["loans"]
    assert left_over_files(contract, build, tmp_path, now) == [(mart, None), (semantic, None)]
    # What this run wrote is not left over, whatever it is named after.
    assert left_over_files(contract, build, tmp_path, {**now, mart: ""}) == []
    # Another dbt build may share the folder: its model is not called left over.
    contract["builds"][1]["engine"] = "dbt-duckdb"
    assert left_over_files(contract, build, tmp_path, now) == [(mart, "c")]
    again = DbtEngine().generate(contract, build, output_dir=tmp_path)
    assert _entries(again, "models/marts/schema.yml", "models") == ["loans", "returns"]
    # A folder of this build alone holds no model of another one.
    alone = DbtEngine().generate(contract, build, output_dir=tmp_path, own_folder=True)
    assert _entries(alone, "models/marts/schema.yml", "models") == ["loans"]
    left = left_over_files(contract, build, tmp_path, alone, own_folder=True)
    assert left == [(mart, None), (semantic, None)]
    _write(tmp_path, {mart: "select 1 as id\n"})
    assert left_over_files(contract, build, tmp_path, now) == []


def test_the_command_names_it_and_leaves_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "contract.fluid.yaml"
    one = _contract(_build("a", None))
    path.write_text(yaml.safe_dump(one, sort_keys=False), encoding="utf-8")
    argv = ["generate", "transformation", str(path), "-o", "out", "--overwrite"]
    assert main(argv) == 0
    capsys.readouterr()
    two = _contract(_build("a", ["loans"]))
    path.write_text(yaml.safe_dump(two, sort_keys=False), encoding="utf-8")

    assert main(argv) == 0

    printed = capsys.readouterr()
    said = "".join((printed.out + printed.err).split())
    assert "Warning:anearlierrungenerated" in said
    assert "models/marts/returns.sql,foranexposethisprojectdoesnotwrite" in said
    assert (tmp_path / "out" / "models" / "marts" / "returns.sql").is_file()


def test_all_builds_names_what_an_earlier_version_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract(_build("a", ["loans"]), _build("b", ["returns"]))
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    for name in ("a", "b"):
        _write(tmp_path / "out" / name, _files(_contract(_build("a", None))))

    argv = ["generate", "transformation", str(path), "--all-builds", "-o", "out", "--overwrite"]
    assert main(argv) == 0

    printed = capsys.readouterr()
    said = "".join((printed.out + printed.err).split())
    for name, own, other in (("a", "loans", "returns"), ("b", "returns", "loans")):
        assert f"Warning:anearlierrungeneratedout/{name}/models/marts/{other}.sql" in said
        schema = (tmp_path / "out" / name / "models" / "marts" / "schema.yml").read_text("utf-8")
        assert [entry["name"] for entry in yaml.safe_load(schema)["models"]] == [own]


def test_reconcile_asks_a_build_for_its_own_models(tmp_path: Path) -> None:
    contract = _contract(_build("a", None), _build("b", ["returns"]))
    for index, build in enumerate(contract["builds"]):
        build["repository"] = f"./{build['id']}"
        for name, text in _files(contract, index).items():
            target = tmp_path / build["id"] / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    report = reconcile_contract_dbt(contract, tmp_path / "contract.fluid.yaml")

    assert report.checked_builds == 2
    assert [d.reason for d in report.model_drifts] == []
