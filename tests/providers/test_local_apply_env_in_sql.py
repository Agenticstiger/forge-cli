# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``{{ env.NAME }}`` in the SQL of a local apply is filled in, and its value shown nowhere."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main

#: A made-up value that stands nowhere but in the environment.
WORD = "qzvrosewood"
PLAIN: List[str] = []
BUILD = ["--mode", "amend-and-build"]


def _contract(sql: str, *, stages: bool = False) -> Dict[str, Any]:
    if stages:
        build: Dict[str, Any] = {
            "pattern": "multi-stage",
            "properties": {
                "stages": [
                    {"name": "first", "properties": {"sql": sql}},
                    {
                        "name": "plants",
                        "dependsOn": ["first"],
                        "properties": {
                            "sql": "select plant || '-{{ env.GARDEN_WORD }}' as plant from first"
                        },
                    },
                ]
            },
        }
    else:
        build = {"pattern": "embedded-logic", "properties": {"sql": sql}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plants_v1",
        "name": "Garden plants",
        "metadata": {"layer": "Silver", "productType": "ADP", "owner": {"team": "garden"}},
        "builds": [{"id": "plants", "engine": "sql", "outputs": ["plants"], **build}],
        "exposes": [
            {
                "exposeId": "plants",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/plants.csv"},
                },
                "contract": {"schema": [{"name": "plant", "type": "string"}]},
            }
        ],
    }


SELECT = "select '{{ env.GARDEN_WORD }}' as plant"


@pytest.fixture(autouse=True)
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("FLUID_ENV", "FLUID_PROVIDER", "GARDEN_WORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(contract: Dict[str, Any]) -> None:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")


def _holding(word: str) -> List[str]:
    return [
        str(p)
        for p in Path(".").rglob("*")
        if p.is_file() and word in p.read_text("utf-8", "replace")
    ]


@pytest.mark.parametrize("stages", [False, True], ids=["inline", "stages"])
def test_both_ways_of_applying_write_the_same_rows(stages, monkeypatch) -> None:
    monkeypatch.setenv("GARDEN_WORD", WORD)
    _write(_contract(SELECT, stages=stages))
    rows = []
    for way in (PLAIN, BUILD):
        assert main(["apply", "contract.fluid.yaml", *way, "--yes"]) == 0
        rows.append(Path("out/plants.csv").read_text().split())
        Path("out/plants.csv").unlink()

    expected = f"{WORD}-{WORD}" if stages else WORD
    assert rows == [["plant", expected], ["plant", expected]]


def test_a_saved_plan_holds_no_value_and_takes_the_one_of_the_apply(monkeypatch) -> None:
    monkeypatch.setenv("GARDEN_WORD", WORD)
    _write(_contract(SELECT))

    assert main(["plan", "contract.fluid.yaml", "--out", "plan.json", "--html"]) == 0
    assert Path("plan.json").is_file()
    assert _holding(WORD) == []

    monkeypatch.setenv("GARDEN_WORD", "qzvlater")
    assert main(["apply", "plan.json", "--yes"]) == 0
    assert Path("out/plants.csv").read_text().split() == ["plant", "qzvlater"]


@pytest.mark.parametrize("way", [PLAIN, BUILD], ids=["plain", "amend-and-build"])
def test_a_credential_name_in_sql_is_refused(way, monkeypatch, capsys) -> None:
    monkeypatch.setenv("GARDEN_TOKEN", WORD)
    _write(_contract("select '{{ env.GARDEN_TOKEN }}' as plant"))

    assert main(["apply", "contract.fluid.yaml", *way, "--yes"]) == 1
    assert not Path("out").exists()
    said = capsys.readouterr()
    assert "GARDEN_TOKEN" in said.out + said.err
    assert WORD not in said.out + said.err


@pytest.mark.parametrize(
    "sql",
    [
        "select cast('{{ env.GARDEN_WORD }}' as integer) as plant",
        # long enough that DuckDB quotes the statement cut short
        "select " + "1 as padding, " * 20 + "nope_{{ env.GARDEN_WORD }} as plant",
        "select '{{ env.GARDEN_WORD }}' as plant from {{ env.GARDEN_WORD }}",
    ],
    ids=["value", "column", "table"],
)
@pytest.mark.parametrize("way", [PLAIN, BUILD], ids=["plain", "amend-and-build"])
def test_a_statement_duckdb_refuses_shows_no_value(way, sql, monkeypatch, capfd, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("GARDEN_WORD", WORD)
    _write(_contract(sql))

    assert main(["apply", "contract.fluid.yaml", *way, "--yes"]) == 1
    said = capfd.readouterr()
    shown = said.out + said.err + caplog.text
    assert "{{ env.GARDEN_WORD }}" in shown
    assert WORD not in shown.lower()
    assert _holding(WORD) == []


#: name -> (the variable, the SQL, what of the variable may stand nowhere)
HARD_TO_FIND = {
    "cut by DuckDB": (
        "customer zq7Kx9mTr2 of the northern garden shop, second floor on the left",
        "select cast('{{ env.GARDEN_WORD }}' as json) as plant",
        ["zq7Kx9mTr2", "northern garden", "second floor"],
    ),
    "a doubled quote": (
        "O''Brien-Rosewood",
        "select cast('{{ env.GARDEN_WORD }}' as integer) as plant",
        ["Brien-Rosewood", "Rosewood"],
    ),
}


@pytest.mark.parametrize("way", ["plain", "plan", "amend-and-build"])
@pytest.mark.parametrize("case", sorted(HARD_TO_FIND))
def test_nor_a_part_of_it(case, way, monkeypatch, capfd, caplog) -> None:
    value, sql, parts = HARD_TO_FIND[case]
    shown = _refused(sql, value, way, monkeypatch, capfd, caplog)
    for part in parts:
        assert part.lower() not in shown.lower()
        assert _holding(part) == []
    assert "its words are left out" in shown
    assert "The statement as written: select cast('{{ env.GARDEN_WORD }}' as " in shown


@pytest.mark.parametrize("way", ["plain", "plan", "amend-and-build"])
def test_nor_where_a_later_statement_reads_it(way, monkeypatch, capfd, caplog) -> None:
    contract = _contract(SELECT, stages=True)
    later = contract["builds"][0]["properties"]["stages"][1]
    later["properties"]["sql"] = "select cast(plant as integer) as plant from first"
    shown = _refused(contract, WORD, way, monkeypatch, capfd, caplog)
    assert WORD not in shown.lower()
    assert "{{ env.GARDEN_WORD }}" in shown
    assert _holding(WORD) == []


@pytest.mark.parametrize("way", ["plain", "plan", "amend-and-build"])
def test_nor_where_a_later_build_reads_it(way, monkeypatch, capfd, caplog) -> None:
    contract = _contract(SELECT)
    numbers = _contract("select cast(plant as integer) as plant from read_csv('out/plants.csv')")
    build, expose = numbers["builds"][0], numbers["exposes"][0]
    build.update(id="numbers", outputs=["numbers"], dependencies=[{"buildId": "plants"}])
    expose["exposeId"] = "numbers"
    expose["binding"]["location"]["path"] = "out/numbers.csv"
    contract["builds"].append(build)
    contract["exposes"].append(expose)

    shown = _refused(contract, WORD, way, monkeypatch, capfd, caplog)
    assert "{{ env.GARDEN_WORD }}" in shown
    assert WORD not in shown.lower()
    rows = {"out/plants.csv", "runtime/out/preview_0.csv"}  # of the build that ran
    assert set(_holding(WORD)) <= rows


@pytest.mark.parametrize("way", ["plain", "plan", "amend-and-build"])
def test_other_words_of_duckdb_stay(way, monkeypatch, capfd, caplog) -> None:
    sql = "select '{{ env.GARDEN_WORD }}' as plant from no_such_table"
    shown = _refused(sql, WORD, way, monkeypatch, capfd, caplog)
    assert "Table with name no_such_table does not exist" in shown
    assert WORD not in shown.lower()


def _refused(what: Any, value: str, way: str, monkeypatch, capfd, caplog) -> str:
    """All that a run which DuckDB refuses shows, with ``value`` in the variable."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("GARDEN_WORD", value)
    _write(_contract(what) if isinstance(what, str) else what)
    if way == "plan":
        assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) == 0
    apply = {
        "plain": ["contract.fluid.yaml"],
        "plan": ["plan.json"],
        "amend-and-build": ["contract.fluid.yaml", *BUILD],
    }
    assert main(["apply", *apply[way], "--yes"]) == 1
    said = capfd.readouterr()
    return said.out + said.err + caplog.text
