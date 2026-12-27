# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The relation a generated model builds, and a model that would build its own source."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Generator, Optional

import pytest

from fluid_build.cli import main
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.catalog.models import CatalogColumn, CatalogScope, CatalogTable
from fluid_build.copilot.checkpoint import reset_default_saver
from fluid_build.copilot.store.backends.null import NullBackend
from fluid_build.engines.dbt._relations import (
    Relation,
    models_of_their_own_source,
    relations_of,
    same_relation,
)
from fluid_build.forge_datamodel.from_catalog.pipeline import run_from_catalog

pytestmark = pytest.mark.unit

PROFILE = """
library:
  target: dev
  outputs:
    prod: {type: snowflake, database: ELSEWHERE, schema: ELSEWHERE}
    dev: {type: snowflake, database: "{{ env_var('DB') }}", schema: LENDING}
"""


@pytest.fixture(autouse=True)
def _in_a_folder_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[None, None, None]:
    """A forge writes its run into the process-wide store, which stays with its first folder: put
    back, so that no later test reads the runs of these."""
    monkeypatch.chdir(tmp_path)
    reset_default_saver()
    yield
    reset_default_saver()


def _files(**more: str) -> Dict[str, str]:
    return {"profiles.yml": PROFILE, "models/marts/books.sql": "select 1"} | more


@pytest.mark.parametrize(
    ("more", "expected"),
    [
        ({}, ("{{ env_var('DB') }}", "LENDING", "books")),
        (
            {"models/marts/schema.yml": "models: [{name: books, config: {alias: B, schema: S}}]"},
            ("{{ env_var('DB') }}", "S", "B"),
        ),
        (
            {
                "models/marts/schema.yml": "models: [{name: books, config: {alias: old}, "
                "versions: [{v: 1}, {v: '1.2'}]}]"
            },
            ("{{ env_var('DB') }}", "LENDING", "books_v1_2"),
        ),
        (
            {
                "models/marts/schema.yml": "models: [{name: books, versions: "
                "[{v: 1, config: {alias: BOOKS}}]}]"
            },
            ("{{ env_var('DB') }}", "LENDING", "BOOKS"),
        ),
        (
            {
                "dbt_project.yml": "name: library\nmodels:\n  library:\n    +database: D\n"
                "    marts:\n      +schema: M\n      books: {+alias: HERE, +schema: N}\n"
            },
            ("D", "N", "HERE"),
        ),
        (
            {"models/marts/books.sql": "{{ config(materialized='table', alias='mine') }} select 1"},
            ("{{ env_var('DB') }}", "LENDING", "mine"),
        ),
        ({"profiles.yml": "not: [valid", "models/x.yml": "- a list"}, (None, None, "books")),
    ],
    ids=["file", "schema.yml", "version", "version's alias", "dbt_project.yml", "own", "no yaml"],
)
def test_the_relation_as_dbt_reads_it(more: Dict[str, str], expected: Any) -> None:
    assert relations_of(_files(**more)) == {"books": Relation(*expected)}


@pytest.mark.parametrize(
    ("one", "other", "adapter", "same"),
    [
        (("D", "S", "T"), ("d", "s", "t"), "snowflake", True),
        (("D", "S", "T"), ("d", "s", "t"), "bigquery", False),
        ((None, "s", "t"), ("d", "s", "t"), "bigquery", True),
        (("{{ x }}", "s", "t"), ("d", "s", "t"), "snowflake", None),
        (("{{ x }}", "s", "t"), ("d", "other", "t"), "snowflake", False),
    ],
)
def test_same_relation(one: Any, other: Any, adapter: str, same: Optional[bool]) -> None:
    assert same_relation(Relation(*one), Relation(*other), adapter) is same
    assert same_relation(Relation(*other), Relation(*one), adapter) is same


def _summary(**tables: Any) -> Dict[str, Any]:
    return {"source_table_bindings": tables}


def _bound(database: Optional[str]) -> Dict[str, Any]:
    places = [{"database": name} for name in (database or "").split(",") if name]
    return {"exposes": [{"exposeId": "books", "binding": {"location": at}} for at in places]}


@pytest.mark.parametrize(
    ("source", "bound", "certain", "possible"),
    [
        ({"database": "TOWN", "schema": "LENDING", "table": "BOOKS"}, "TOWN", True, False),
        # dbt fills the database in, and nothing says with what.
        ({"database": "TOWN", "schema": "LENDING", "table": "BOOKS"}, None, False, True),
        ({"database": "TOWN", "schema": "LENDING", "table": "BOOKS"}, "OTHER", False, True),
        ({"database": "TOWN", "schema": "RAW", "table": "BOOKS"}, "TOWN", False, False),
        # Two databases in the contract: which one dbt fills in is not certain.
        ({"database": "TOWN", "schema": "LENDING", "table": "BOOKS"}, "TOWN,OTHER", False, True),
        # Glue has a database and no schema: that is dbt's schema.
        ({"database": "lending", "table": "books"}, None, True, False),
        ({"table": "books"}, None, False, False),
    ],
)
def test_a_model_and_the_tables_it_was_forged_from(
    source: Any, bound: Optional[str], certain: bool, possible: bool
) -> None:
    found = models_of_their_own_source(_files(), _summary(books=source), _bound(bound), "snowflake")
    assert [bool(part) for part in found] == [certain, possible]


def test_a_file_on_this_machine_is_no_warehouse_schema() -> None:
    profile = "library: {target: dev, outputs: {dev: {type: duckdb, path: town.duckdb}}}"
    source = {"database": "TOWN", "schema": "LENDING", "table": "BOOKS"}
    files = _files(**{"profiles.yml": profile})
    assert models_of_their_own_source(files, _summary(b=source), _bound("TOWN"), "duckdb") == (
        {},
        {},
    )


def test_sql_of_the_contract_may_fill_the_table_it_was_forged_from() -> None:
    source = {"database": "TOWN", "schema": "LENDING", "table": "BOOKS"}
    given = (_files(), _summary(books=source), _bound("TOWN"), "snowflake")
    assert models_of_their_own_source(*given)[0] and not any(
        models_of_their_own_source(*given, written={"books"})
    )


# ── From the forge to the command ──────────────────────────────────────────


def _forge(warehouse: str, technique: str, *names: str, home: Any = ("TOWN", "LENDING")) -> Path:
    database, schema = home
    tables = [
        CatalogTable(
            fqn=f"{database}.{schema}.{name}",
            database=database,
            schema=schema,
            name=name,
            columns=[CatalogColumn(name=column, data_type="STRING") for column in ("ID", "NOTE")],
            primary_key_columns=["ID"],
        )
        for name in names
    ]

    class Catalog:
        name, reads_foreign_keys = warehouse, True

        def list_tables(self, scope: CatalogScope) -> Any:
            return tables

        def get_table(self, fqn: str) -> Any:
            return next(table for table in tables if table.fqn == fqn)

    result = run_from_catalog(
        StageSession(store=NullBackend(), workspace_root=Path.cwd()),
        name="library",
        adapter=Catalog(),
        scope=CatalogScope(database=database, schema=schema),
        technique=technique,
    ).coordinator
    path = Path("library.fluid.json")
    path.write_text(json.dumps(result.contract, default=str), encoding="utf-8")
    sidecar = Path("library.fluid.json.model.json")
    sidecar.write_text(result.logical.model_dump_json(by_alias=True), encoding="utf-8")
    return path


def _generate(contract: Path, capsys: Any) -> Any:
    capsys.readouterr()
    code = main(["generate", "transformation", str(contract), "-o", "out"])
    printed = capsys.readouterr()
    return code, re.sub(r"\s+", " ", printed.out + printed.err)


@pytest.mark.parametrize("warehouse", ["snowflake", "bigquery", "unity"])
def test_a_flat_forge_gets_no_project_that_replaces_its_source(
    warehouse: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # BigQuery tells names apart by case, and a model is called after the lower-case exposeId.
    contract = _forge(warehouse, "flat", *(f"t{n}" for n in range(7)))
    if warehouse == "unity":
        document = json.loads(contract.read_text())
        document["builds"][0]["execution"] = {"runtime": {"platform": "databricks"}}
        contract.write_text(json.dumps(document))

    code, said = _generate(contract, capsys)

    assert code != 0 and "dbt_model_is_its_source" in said
    assert "7 dbt model(s)" in said and "TOWN.LENDING.t0" in said and "and 2 more" in said
    assert "binding.location" in said and not Path("out").exists()


def test_a_schema_of_its_own_is_the_way_on(capsys: pytest.CaptureFixture[str]) -> None:
    contract = _forge("snowflake", "flat", "BOOKS")
    document = json.loads(contract.read_text())
    document["exposes"][0]["binding"]["location"]["schema"] = "LIBRARY"
    contract.write_text(json.dumps(document))
    code, said = _generate(contract, capsys)
    assert code == 0, said
    assert Path("out/models/marts/books.sql").exists()


def test_sql_of_ones_own_is_the_way_on_too(capsys: pytest.CaptureFixture[str]) -> None:
    contract = _forge("snowflake", "flat", "BOOKS")
    document = json.loads(contract.read_text())
    stage = {"name": "fill", "outputs": ["books"], "properties": {"sql": "select 1 as ID"}}
    document["builds"][0] |= {"pattern": "multi-stage", "properties": {"stages": [stage]}}
    contract.write_text(json.dumps(document))
    code, said = _generate(contract, capsys)
    assert code == 0, said


def test_without_the_model_file_the_check_in_the_model_is_left(
    capsys: pytest.CaptureFixture[str],
) -> None:
    contract = _forge("snowflake", "flat", "BOOKS")
    Path("library.fluid.json.model.json").unlink()
    code, said = _generate(contract, capsys)
    assert code == 0, said
    assert "fluid_placeholder" in Path("out/models/marts/books.sql").read_text()
