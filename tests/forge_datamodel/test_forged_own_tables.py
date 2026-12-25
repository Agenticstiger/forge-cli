# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A data vault or a dimensional model forged from a warehouse has tables of its own.

From the forge over ``fluid validate`` to the module ``fluid generate iac`` writes. The catalogs
are written down here; nothing is called.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import main
from fluid_build.copilot.agents.base import StageSession
from fluid_build.copilot.catalog.models import CatalogColumn, CatalogScope, CatalogTable
from fluid_build.copilot.store.backends.null import NullBackend
from fluid_build.forge_datamodel.from_catalog.pipeline import run_from_catalog

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _in_a_folder_of_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A forge writes its checkpoints to ``.fluid`` in the working folder, not in the checkout."""
    monkeypatch.chdir(tmp_path)


#: What holds a table, by catalog: the keys of the location, and the resources of the module.
WAREHOUSES = {
    "snowflake": (("database", "schema"), ("snowflake_database", "snowflake_schema")),
    "bigquery": (("project", "dataset"), ("google_bigquery_dataset",)),
    "glue": (("database",), ("aws_glue_catalog_database", "aws_s3_bucket")),
    "unity": (("database", "schema"), ("databricks_catalog",)),
}
TABLE_NAME = {
    "snowflake_table": "name",
    "google_bigquery_table": "table_id",
    "aws_glue_catalog_table": "name",
    "databricks_sql_table": "name",
}


def _table(name: str, *columns: str, schema: Any = "lending", database: Any = "town") -> Any:
    return CatalogTable(
        fqn=f"{database}.{schema}.{name}",
        database=database,
        schema=schema,
        name=name,
        columns=[CatalogColumn(name=column, data_type="STRING") for column in columns],
        primary_key_columns=[columns[0]],
    )


BOOKS = _table("books", "id", "title")
LOANS = _table("loans", "code", "books_id", "until_day")


class _Catalog:
    reads_foreign_keys = True

    def __init__(self, name: str, tables: List[CatalogTable]) -> None:
        self.name, self._tables = name, tables

    def list_tables(self, scope: CatalogScope) -> List[CatalogTable]:
        return self._tables

    def get_table(self, fqn: str) -> CatalogTable:
        return next(table for table in self._tables if table.fqn == fqn)


def _forge(folder: Path, *given: Any, name: str = "library") -> Dict[str, Any]:
    contract: Dict[str, Any] = _run(folder, *given, name=name).contract
    return contract


def _run(folder: Path, warehouse: str, technique: str, *tables: Any, name: str = "library") -> Any:
    return run_from_catalog(
        StageSession(store=NullBackend(), workspace_root=folder),
        name=name,
        adapter=_Catalog(warehouse, list(tables or (BOOKS, LOANS))),
        scope=CatalogScope(database="town", schema="lending", catalog="town"),
        technique=technique,
    ).coordinator


def _locations(contract: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    return {e["exposeId"]: e["binding"]["location"] for e in contract["exposes"]}


@pytest.mark.parametrize("technique", ["dimensional", "data_vault_2"])
@pytest.mark.parametrize("warehouse", WAREHOUSES)
def test_from_the_forge_to_the_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, warehouse: str, technique: str
) -> None:
    contract = _forge(tmp_path, warehouse, technique)
    if warehouse == "unity":
        # What nobody but the owner can say: where dbt runs, and on which SQL warehouse.
        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "0123456789abcdef")
        monkeypatch.setenv("DATABRICKS_HOST", "https://town.example")
        contract["builds"][0]["execution"] = {"runtime": {"platform": "local"}}
    path = tmp_path / "contract.fluid.json"
    path.write_text(json.dumps(contract, default=str), encoding="utf-8")

    assert main(["validate", str(path)]) == 0
    provider = ["--provider", "databricks"] if warehouse == "unity" else []
    assert main(["generate", "iac", str(path), "--out", str(tmp_path / "out"), *provider]) == 0

    module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
    keys, holders = WAREHOUSES[warehouse]
    made = [
        body[field].lower()
        for kind, field in TABLE_NAME.items()
        for body in module["resource"].get(kind, {}).values()
    ]
    expected = (
        ["library"]
        if technique == "dimensional"
        else ["hub_books", "hub_loans", "lnk_loans_books", "sat_books_details", "sat_loans_details"]
    )
    assert sorted(made) == expected
    # What holds the source's tables is somebody else's: looked up at most.
    assert not set(holders) & set(module["resource"])
    for location in _locations(contract).values():
        assert set(location) == {*keys, "table"}
        assert location[keys[0]] == "town"
    if warehouse == "unity":
        (schema,) = module["resource"]["databricks_schema"].values()
        assert schema["name"] == "library" and "packaging" not in contract
    else:
        assert set(contract["packaging"]["containers"].values()) == {"shared"}


@pytest.mark.parametrize("warehouse", WAREHOUSES)
def test_the_flat_shape_describes_the_source_tables_as_before(
    tmp_path: Path, warehouse: str
) -> None:
    contract = _forge(tmp_path, warehouse, "flat")
    assert "packaging" not in contract
    assert _locations(contract) == {
        name: {"database": "town", "schema": "lending", "table": name}
        for name in ("books", "loans")
    }


def test_snowflake_names_are_upper_case(tmp_path: Path) -> None:
    # The module quotes a name and dbt does not: only an upper-case one is one table for both.
    locations = _locations(_forge(tmp_path, "snowflake", "data_vault_2"))
    assert locations["hub_books"]["table"] == "HUB_BOOKS"


@pytest.mark.parametrize("source", ["hub_books", "HUB_BOOKS"])
def test_a_name_that_a_source_table_has(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, source: str
) -> None:
    taken = _table(source, "code", "title")
    with caplog.at_level(logging.WARNING):
        result = _run(tmp_path, "bigquery", "data_vault_2", BOOKS, LOANS, taken)

    locations = _locations(result.contract)
    assert locations["hub_books_model"]["table"] == "hub_books_model"
    assert "hub_books" not in {where["table"].lower() for where in locations.values()}
    # What refers to the hub follows, so nothing hangs in the air.
    vault = result.logical.dv2
    hubs = {hub.hub_table_name for hub in vault.hubs}
    assert "hub_books_model" in hubs
    assert {satellite.parent_hub for satellite in vault.satellites} <= hubs
    assert {hub for link in vault.links for hub in link.hubs_involved} <= hubs
    (line,) = [r.getMessage() for r in caplog.records if "had the name" in r.getMessage()]
    assert "hub_books is hub_books_model" in line


def test_the_dbt_project_leaves_the_source_table_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dbt builds in the source's schema: a model of the source table's name would replace it."""
    result = _run(tmp_path, "snowflake", "data_vault_2", BOOKS, _table("SAT_BOOKS_DETAILS", "code"))
    contract = tmp_path / "library.fluid.json"
    contract.write_text(json.dumps(result.contract, default=str), encoding="utf-8")
    sidecar = tmp_path / "library.fluid.json.model.json"
    sidecar.write_text(result.logical.model_dump_json(by_alias=True), encoding="utf-8")

    out = tmp_path / "dbt_project"
    assert main(["generate", "transformation", str(contract), "-o", str(out)]) == 0
    models = {path.stem.lower() for path in out.rglob("*.sql")}
    assert "sat_books_details_model" in models
    assert not models & {"books", "sat_books_details"}


def test_generating_over_an_old_project_leaves_its_models(tmp_path: Path) -> None:
    """What the upgrade note says: an old model of a source table's name goes with its folder only."""
    contract = tmp_path / "library.fluid.json"
    out = tmp_path / "dbt_project"
    generate = ["generate", "transformation", str(contract), "-o", str(out)]
    for prefix, more in (("hub_books", []), ("hub_books_model", ["--overwrite"])):
        forged = _forge(tmp_path, "snowflake", "flat", _table(prefix, "id"))
        contract.write_text(json.dumps(forged, default=str), encoding="utf-8")
        assert main([*generate, *more]) == 0
    assert (out / "models/marts/hub_books.sql").exists()
    assert (out / "models/marts/hub_books_model.sql").exists()
    assert main(generate) != 0


def test_a_star_leaves_the_source_names_too(tmp_path: Path) -> None:
    star = _run(
        tmp_path, "bigquery", "dimensional", BOOKS, LOANS, _table("dim_books", "id", "title")
    ).logical.dimensional
    names = [table.name for table in (*star.facts, *star.dimensions)]
    assert "dim_books_model" in names and "dim_books" not in names
    assert set(star.conformed_dimensions) <= set(names)


@pytest.mark.parametrize("order", [(0, 1, 2), (1, 0, 2), (2, 1, 0)])
@pytest.mark.parametrize(("technique", "prefix"), [("data_vault_2", "hub"), ("dimensional", "dim")])
def test_a_new_name_that_another_new_table_has(
    tmp_path: Path, technique: str, prefix: str, order: Any
) -> None:
    """``books_model`` is a source table too, and its hub has the first free name one thinks of."""
    known = [
        _table("books_model", "a_no"),
        _table("books", "b_no"),
        _table(f"{prefix}_books", "c_no"),
    ]
    logical = _run(tmp_path, "bigquery", technique, *[known[at] for at in order]).logical
    if technique == "data_vault_2":
        keys = {hub.hub_table_name: hub.business_key_columns for hub in logical.dv2.hubs}
        assert keys["hub_books_model"] == ["a_no"] and keys["hub_books_model_model"] == ["b_no"]
        assert len(keys) == 3
    else:
        star = logical.dimensional
        names = [table.name for table in (*star.facts, *star.dimensions)]
        assert len(set(names)) == len(names) == 3 and "dim_books" not in names


def test_a_model_called_like_a_source_table(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        contract = _forge(tmp_path, "bigquery", "dimensional", name="books")
    assert _locations(contract)["books"]["table"] == "books_model"
    (line,) = [r.getMessage() for r in caplog.records if "binds" in r.getMessage()]
    assert "books as books_model" in line


def test_a_name_that_two_source_tables_have(tmp_path: Path) -> None:
    twins = [_table("hub_books", "code", schema=schema) for schema in ("lending", "money")]
    locations = _locations(_forge(tmp_path, "bigquery", "data_vault_2", BOOKS, *twins))
    assert locations["hub_books_model"]["dataset"] == "lending" and "hub_books" not in locations


def test_a_table_goes_beside_the_one_it_is_made_of(tmp_path: Path) -> None:
    far = _table("fines", "fine_no", "amount", schema="money")
    locations = _locations(_forge(tmp_path, "bigquery", "data_vault_2", BOOKS, LOANS, far))
    assert locations["hub_fines"]["dataset"] == "money"
    assert locations["hub_books"]["dataset"] == locations["lnk_loans_books"]["dataset"] == "lending"


def test_databricks_gets_a_schema_that_is_not_the_source(tmp_path: Path) -> None:
    contract = _forge(tmp_path, "unity", "data_vault_2", name="lending")
    assert {where["schema"] for where in _locations(contract).values()} == {"lending_model"}


def test_a_catalog_that_does_not_say_where(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    books = _table("books", "id", "title", schema=None, database=None)
    with caplog.at_level(logging.WARNING):
        contract = _forge(tmp_path, "dataplex", "dimensional", books)

    assert _locations(contract) == {"library": {"table": "library"}}
    # Whoever fills the dataset in finds it marked: the module does not take it over.
    assert contract["packaging"] == {"pool": "library", "containers": {"dataset": "shared"}}
    (line,) = [r.getMessage() for r in caplog.records if "Fill in" in r.getMessage()]
    assert "(dataset, project)" in line


@pytest.mark.parametrize(
    ("warehouse", "technique", "said"),
    [("bigquery", "flat", 1), ("snowflake", "flat", 0), ("bigquery", "dimensional", 0)],
)
def test_a_flat_forge_from_bigquery_says_what_apply_would_do(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, warehouse: str, technique: str, said: int
) -> None:
    with caplog.at_level(logging.WARNING):
        _forge(tmp_path, warehouse, technique)
    lines = [r.getMessage() for r in caplog.records if "a dataset called default" in r.getMessage()]
    assert len(lines) == said


@pytest.mark.parametrize("technique", ["flat", "dimensional", "data_vault_2"])
def test_a_forge_from_databricks_says_what_is_left_to_choose(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, technique: str
) -> None:
    with caplog.at_level(logging.WARNING):
        _forge(tmp_path, "unity", technique)
    (line,) = [r.getMessage() for r in caplog.records if "where dbt runs" in r.getMessage()]
    assert "builds[0].execution.runtime.platform" in line and "local" in line


def test_a_shared_database_with_a_dollar_in_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    books = _table("BOOKS", "ID", "TITLE", schema="RAW-DATA", database="TOWN$1")
    contract = _forge(tmp_path, "snowflake", "dimensional", books)
    path = tmp_path / "contract.fluid.json"
    path.write_text(json.dumps(contract, default=str), encoding="utf-8")
    assert main(["generate", "iac", str(path), "--out", str(tmp_path / "out")]) == 0
    module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
    (table,) = module["resource"]["snowflake_table"].values()
    assert (table["database"], table["schema"]) == ("TOWN$1", "RAW-DATA")
