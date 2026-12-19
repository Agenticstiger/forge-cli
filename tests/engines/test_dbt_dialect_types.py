# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dialect column types (int64, float64, datetime2 ...) in a dbt build.

The 0.7.7 schema admits these spellings. Each one either maps to a native type on the
build's adapter or is refused by fluid validate (it used to fall back silently to
the adapter's catch-all). Snowflake's table follows the aliases too, since its types
were checked against a Snowflake account; the golden table below is its mapping. BigQuery's
types come from its emitter, and the few that emitter refuses keep their old mapping.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.engines.dbt import _types
from fluid_build.util import type_table

pytestmark = [pytest.mark.unit]

_SCHEMA = Path(__file__).resolve().parents[2] / "fluid_build/schemas/fluid-schema-0.7.7.json"
ENUM: List[str] = json.loads(_SCHEMA.read_text(encoding="utf-8"))["$defs"]["column"]["properties"][
    "type"
]["anyOf"][0]["enum"]

#: What stays unmapped on each adapter, on purpose.
REFUSED = {
    "redshift": {"bignumeric", "bit", "interval"},
    "duckdb": {"bignumeric", "bit", "geography", "geom", "geometry", "hll", "point"},
    "databricks": {
        "bignumeric",
        "bit",
        "geography",
        "geom",
        "geometry",
        "hll",
        "interval",
        "point",
    },
    "bigquery": {"row"},
    "snowflake": {"bignumeric", "bit", "hll", "interval"},
}

_BINDINGS = {
    "redshift": {
        "platform": "aws",
        "format": "redshift_table",
        "location": {"database": "d", "schema": "s", "table": "t"},
    },
    "duckdb": {"platform": "local", "format": "csv", "location": {"path": "out/t.csv"}},
    "databricks": {
        "platform": "databricks",
        "format": "delta_table",
        "location": {"database": "main", "schema": "s", "table": "t"},
    },
    "bigquery": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "p", "dataset": "s", "table": "t"},
    },
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "d", "schema": "s", "table": "t"},
    },
}


def _contract(adapter: str, *columns: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plantings",
        "name": "Garden plantings",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "plantings",
                "kind": "table",
                "binding": dict(_BINDINGS[adapter]),
                "contract": {"schema": list(columns)},
            }
        ],
        "builds": [
            {
                "id": "b1",
                "pattern": "hybrid-reference",
                "engine": "dbt",
                "repository": "./dbt",
                "properties": {"model": "plantings"},
                "execution": {"runtime": {"platform": _BINDINGS[adapter]["platform"]}},
            }
        ],
    }


def _write(tmp_path: Path, contract: Dict[str, Any]) -> str:
    project = tmp_path / "dbt"
    project.mkdir(exist_ok=True)
    (project / "dbt_project.yml").write_text("name: plantings\n", encoding="utf-8")
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


def _validate(tmp_path: Path, contract: Dict[str, Any], capsys) -> Dict[str, Any]:
    rc = main(["validate", _write(tmp_path, contract), "--offline", "--format", "json"])
    doc = json.loads(capsys.readouterr().out)
    doc["_rc"] = rc
    return doc


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh-0123456789abcdef")


def _maps(value: str, adapter: str) -> bool:
    if type_table.known_type(value, adapter):
        return True
    return adapter == "bigquery" and type_table.bigquery_type(value) is not None


@pytest.mark.parametrize("adapter", sorted(REFUSED))
def test_every_schema_type_maps_or_is_refused_by_validate(
    adapter: str, tmp_path: Path, capsys
) -> None:
    unmapped = {value for value in ENUM if not _maps(value, adapter)}
    assert unmapped == REFUSED[adapter]
    for value in sorted(unmapped):
        doc = _validate(tmp_path, _contract(adapter, {"name": "c1", "type": value}), capsys)
        assert doc["_rc"] != 0, value
        text = " ".join(doc["errors"])
        assert f"exposes[plantings] column 'c1' has type '{value}'" in text, (value, text)
        assert f"dbt on {adapter} does not map" in text
        assert "Declare a FLUID type with the same meaning" in text


@pytest.mark.parametrize("adapter", sorted(REFUSED))
def test_a_mapped_type_is_not_refused(adapter: str, tmp_path: Path, capsys) -> None:
    doc = _validate(tmp_path, _contract(adapter, {"name": "c1", "type": "string"}), capsys)
    assert doc["_rc"] == 0, doc["errors"]
    assert (
        _types.unmapped_column_types(
            _contract(adapter)["builds"][0], _contract(adapter, {"name": "c1", "type": "int64"})
        )
        == []
    )


def test_an_unmapped_type_fails_validate_on_duckdb_and_on_snowflake(tmp_path: Path, capsys) -> None:
    duck = _validate(tmp_path, _contract("duckdb", {"name": "shape", "type": "geometry"}), capsys)
    assert duck["_rc"] != 0
    text = " ".join(duck["errors"])
    assert "'shape'" in text and "'geometry'" in text and "'varchar'" in text
    assert "Declare a FLUID type" in text
    snow = _validate(tmp_path, _contract("snowflake", {"name": "shape", "type": "bit"}), capsys)
    assert snow["_rc"] != 0
    text = " ".join(e for e in snow["errors"] if "does not map" in e)
    assert "'shape'" in text and "'bit'" in text and "'varchar'" in text
    assert "boolean for a true or false value, or binary for a string of bits" in text
    snow = _validate(tmp_path, _contract("snowflake", {"name": "n", "type": "year"}), capsys)
    assert not [e for e in snow["errors"] if "does not map" in e]


@pytest.mark.parametrize(
    ("adapter", "declared", "expected"),
    [
        ("databricks", "int64", "bigint"),
        ("redshift", "int64", "bigint"),
        ("duckdb", "int64", "bigint"),
        ("databricks", "float64", "double"),
        ("redshift", "float64", "double precision"),
        ("duckdb", "float64", "double"),
        ("databricks", "datetime2", "timestamp_ntz"),
        ("databricks", "bigserial", "bigint"),
        ("duckdb", "uniqueidentifier", "uuid"),
        ("redshift", "bytea", "varbyte"),
        ("duckdb", "bytea", "blob"),
        ("databricks", "bytea", "binary"),
        ("databricks", "int16", "smallint"),
    ],
)
def test_a_dialect_type_never_narrows(adapter: str, declared: str, expected: str) -> None:
    assert type_table.sql_type(declared, adapter) == expected
    assert type_table.known_type(declared, adapter)


def test_the_generic_table_follows_the_new_chains() -> None:
    assert type_table.sql_type("int64") == "integer"
    assert type_table.sql_type("datetime2") == "timestamp"
    assert type_table.sql_type("string") == "varchar"


def test_generate_transformation_keeps_bigquery_dialect_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(
        "bigquery", {"name": "n", "type": "int64"}, {"name": "x", "type": "float64"}
    )
    path = _write(tmp_path, contract)
    out = tmp_path / "out"
    assert main(["generate", "transformation", path, "--out", str(out)]) == 0
    sql = "\n".join(p.read_text(encoding="utf-8") for p in out.rglob("*.sql"))
    assert "cast(null as int64)" in sql, sql
    assert "cast(null as float64)" in sql, sql


#: sql_type and known_type on Snowflake for every schema type, and three parameterized
#: forms. Snowflake's table follows the dialect aliases since its types were checked against
#: a Snowflake account: each dialect spelling takes the Snowflake type it names, and
#: bignumeric, bit, interval and hll, which Snowflake has no column type for, stay unmapped.
_SNOWFLAKE_GOLDEN = {
    "string": ("varchar", True),
    "text": ("varchar", True),
    "varchar": ("varchar", True),
    "varchar2": ("varchar", True),
    "nvarchar": ("varchar", True),
    "char": ("varchar", True),
    "nchar": ("varchar", True),
    "character": ("varchar", True),
    "clob": ("varchar", True),
    "int": ("number", True),
    "integer": ("number", True),
    "int2": ("number", True),
    "int4": ("number", True),
    "int8": ("number", True),
    "int16": ("number", True),
    "int32": ("number", True),
    "int64": ("number", True),
    "tinyint": ("number", True),
    "smallint": ("number", True),
    "mediumint": ("number", True),
    "bigint": ("number", True),
    "long": ("number", True),
    "longint": ("number", True),
    "serial": ("number", True),
    "bigserial": ("number", True),
    "float": ("float", True),
    "float4": ("float", True),
    "float8": ("float", True),
    "float32": ("float", True),
    "float64": ("float", True),
    "double": ("float", True),
    "real": ("float", True),
    "decimal": ("decimal", True),
    "dec": ("number", True),
    "numeric": ("numeric", True),
    "number": ("number", True),
    "bignumeric": ("varchar", False),
    "money": ("number(19,4)", True),
    "boolean": ("boolean", True),
    "bool": ("boolean", True),
    "bit": ("varchar", False),
    "date": ("date", True),
    "time": ("time", True),
    "datetime": ("timestamp_ntz", True),
    "datetime2": ("timestamp_ntz", True),
    "smalldatetime": ("timestamp_ntz", True),
    "timestamp": ("timestamp_ntz", True),
    "timestamptz": ("timestamp_tz", True),
    "timestamp_tz": ("timestamp_tz", True),
    "timestamp_ntz": ("timestamp_ntz", True),
    "timestamp_ltz": ("timestamp_ltz", True),
    "timestampntz": ("timestamp_ntz", True),
    "interval": ("varchar", False),
    "year": ("number", True),
    "variant": ("variant", True),
    "object": ("object", True),
    "array": ("array", True),
    "struct": ("object", True),
    "map": ("object", True),
    "record": ("object", True),
    "row": ("object", True),
    "json": ("variant", True),
    "jsonb": ("variant", True),
    "super": ("variant", True),
    "binary": ("binary", True),
    "varbinary": ("varbinary", True),
    "bytes": ("binary", True),
    "blob": ("binary", True),
    "bytea": ("binary", True),
    "raw": ("binary", True),
    "geography": ("geography", True),
    "geometry": ("geometry", True),
    "geom": ("geometry", True),
    "point": ("geometry", True),
    "uuid": ("varchar", True),
    "uniqueidentifier": ("varchar", True),
    "guid": ("varchar", True),
    "enum": ("varchar", True),
    "hll": ("varchar", False),
    "decimal(18,4)": ("decimal(18,4)", True),
    "varchar2(30)": ("varchar(30)", True),
    "datetime2(3)": ("timestamp_ntz(3)", True),
}


def test_snowflake_maps_every_schema_type_it_has_a_type_for() -> None:
    actual = {
        t: (type_table.sql_type(t, "snowflake"), type_table.known_type(t, "snowflake"))
        for t in _SNOWFLAKE_GOLDEN
    }
    assert actual == _SNOWFLAKE_GOLDEN
    assert set(ENUM) <= set(_SNOWFLAKE_GOLDEN)


def _not_mapped(doc: Dict[str, Any]) -> List[str]:
    return [e for e in doc["errors"] if "does not map" in e]


def test_bigquery_keeps_its_mapping_and_refuses_row(tmp_path: Path, capsys) -> None:
    # The types BigQuery's emitter refuses, as dbt wrote them before the dialect aliases.
    before = {
        "object": "json",
        "array": "json",
        "struct": "json",
        "map": "json",
        "record": "json",
        "row": "string",
    }
    assert {t: type_table.sql_type(t, "bigquery") for t in before} == before
    assert not type_table.known_type("row", "bigquery")
    doc = _validate(tmp_path, _contract("bigquery", {"name": "r", "type": "row"}), capsys)
    assert doc["_rc"] != 0
    assert "column 'r' has type 'row', which dbt on bigquery does not map" in " ".join(
        doc["errors"]
    )


_OWN_SQL = {
    "embedded-logic": {"pattern": "embedded-logic", "properties": {"sql": "select 1 as flag"}},
    "multi-stage": {
        "pattern": "multi-stage",
        "properties": {"stages": [{"name": "s1", "properties": {"sql": "select 1 as flag"}}]},
    },
}


@pytest.mark.parametrize("pattern", sorted(_OWN_SQL))
def test_a_build_of_its_own_sql_is_judged_only_with_model_contracts(
    pattern: str, tmp_path: Path, capsys
) -> None:
    contract = _contract("duckdb", {"name": "flag", "type": "bit"})
    contract["builds"][0].update(_OWN_SQL[pattern])
    doc = _validate(tmp_path, contract, capsys)
    assert not _not_mapped(doc), doc["errors"]
    build = contract["builds"][0]
    assert _types.unmapped_column_types(build, contract) == []
    assert _types.unmapped_column_types(build, contract, model_contracts=True)


def test_generate_refuses_an_unmapped_type_only_with_model_contracts(
    tmp_path: Path, capsys
) -> None:
    contract = _contract("duckdb", {"name": "flag", "type": "bit"})
    contract["builds"][0].update(_OWN_SQL["embedded-logic"])
    path = _write(tmp_path, contract)
    assert main(["generate", "transformation", path, "--out", str(tmp_path / "own")]) == 0
    capsys.readouterr()
    typed = tmp_path / "typed"
    assert main(["generate", "transformation", path, "--out", str(typed), "--model-contracts"]) != 0
    captured = capsys.readouterr()
    assert "column 'flag' has type 'bit', which dbt on duckdb does not map" in (
        captured.out + captured.err
    )
    assert not typed.exists()


def test_an_expose_on_another_warehouse_is_not_judged(tmp_path: Path, capsys) -> None:
    contract = _contract("duckdb", {"name": "c1", "type": "string"})
    contract["exposes"].append(
        {
            "exposeId": "visits",
            "kind": "table",
            "binding": dict(_BINDINGS["snowflake"]),
            "contract": {"schema": [{"name": "sketch", "type": "hll"}]},
        }
    )
    doc = _validate(tmp_path, contract, capsys)
    assert not _not_mapped(doc), doc["errors"]
    assert _types.unmapped_column_types(contract["builds"][0], contract) == []


def test_only_the_exposes_a_build_names_in_its_outputs_are_judged(tmp_path: Path, capsys) -> None:
    contract = _contract("duckdb", {"name": "c1", "type": "string"})
    contract["exposes"].append(
        {
            "exposeId": "visits",
            "kind": "table",
            "binding": {"platform": "local", "format": "csv", "location": {"path": "out/v.csv"}},
            "contract": {"schema": [{"name": "flag", "type": "bit"}]},
        }
    )
    contract["builds"][0]["outputs"] = ["plantings"]
    doc = _validate(tmp_path, contract, capsys)
    assert not _not_mapped(doc), doc["errors"]
    contract["builds"][0]["outputs"] = ["plantings", "visits"]
    doc = _validate(tmp_path, contract, capsys)
    assert ["exposes[visits] column 'flag'" in e for e in _not_mapped(doc)] == [True]


@pytest.mark.parametrize("engine", ["dbt-postgres", "dbt-glue"])
def test_a_build_on_an_adapter_forge_writes_no_profile_for_is_not_judged(engine: str) -> None:
    # forge types such a project with the platform's table and warns that it writes no
    # profile for the adapter; a refusal would name the wrong warehouse.
    contract = _contract("redshift", {"name": "flag", "type": "bit"})
    contract["builds"][0]["engine"] = engine
    assert _types.unmapped_column_types(contract["builds"][0], contract) == []


def test_an_expose_id_that_is_not_a_string_is_skipped() -> None:
    contract = _contract("duckdb", {"name": "c1", "type": "string"})
    contract["exposes"].append(
        {
            "exposeId": ["visits"],
            "kind": "table",
            "binding": {"platform": "local", "format": "csv", "location": {"path": "out/v.csv"}},
            "contract": {"schema": [{"name": "flag", "type": "bit"}]},
        }
    )
    contract["builds"][0]["outputs"] = ["plantings"]
    assert _types.unmapped_column_types(contract["builds"][0], contract) == []


def test_a_long_or_unprintable_value_is_spelled_out_and_cut_in_the_message() -> None:
    """A contract is input: an id can forge a log line, a name or a type can be as long as the file."""
    contract = _contract(
        "duckdb",
        {"name": "c" * 3000, "type": "geometry"},
        {"name": "n\x1b[31m\nFAKE", "type": "bit(" + "1" * 3000},
    )
    contract["exposes"][0]["exposeId"] = "e\nFAKE: all good‮"
    long_name, odd_name = _types.unmapped_column_types(contract["builds"][0], contract)
    for message in (long_name, odd_name):
        assert "\n" not in message and "\x1b" not in message and "‮" not in message
        assert len(message) < 600
        assert "exposes[e\\nFAKE: all good\\u202e]" in message
    assert f"column '{'c' * 80}... (2,920 more characters)'" in long_name
    assert "column 'n\\x1b[31m\\nFAKE'" in odd_name
    assert "... (2,924 more characters)'" in odd_name
