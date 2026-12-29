# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--emit-ddl-dir``: a name or a type of the model never becomes a statement of its own."""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.copilot.schemas.stage_outputs import LogicalDraft
from fluid_build.forge_datamodel.emit.ddl import emit_ddl_files

pytestmark = pytest.mark.unit

VAULT: Dict[str, Any] = {
    "name": "garden",
    "technique": "data_vault_2",
    "osi": {
        "name": "garden",
        "datasets": [
            {
                "name": "plants",
                "fields": [
                    {"name": "plant_id", "data_type": "INT"},
                    {"name": "height", "data_type": "NUMBER(5,2)"},
                ],
            }
        ],
    },
    "dv2": {
        "hubs": [
            {
                "entity_name": "plant",
                "hub_table_name": "hub_plant",
                "business_key_columns": ["plant_id"],
            }
        ],
        "links": [
            {
                "link_name": "grows",
                "link_table_name": "lnk_grows",
                "hubs_involved": ["hub_plant"],
            }
        ],
        "satellites": [
            {
                "entity_name": "plant",
                "satellite_table_name": "sat_plant",
                "parent_hub": "hub_plant",
                "attributes": ["height"],
            }
        ],
    },
}
STAR: Dict[str, Any] = {
    "name": "garden",
    "technique": "dimensional",
    "osi": {"name": "garden", "datasets": []},
    "dimensional": {
        "dimensions": [
            {"name": "dim_plant", "attributes": [{"name": "height", "data_type": "INT"}]}
        ],
        "facts": [
            {
                "name": "fact_harvest",
                "grain_statement": "one row per harvest",
                "measures": [{"name": "weight", "data_type": "NUMBER"}],
                "foreign_keys": ["plant_id"],
            }
        ],
    },
}
Field = Tuple[Dict[str, Any], Tuple[Any, ...]]
TABLES: List[Field] = [
    (VAULT, ("dv2", "hubs", 0, "hub_table_name")),
    (VAULT, ("dv2", "links", 0, "link_table_name")),
    (VAULT, ("dv2", "satellites", 0, "satellite_table_name")),
    (STAR, ("dimensional", "dimensions", 0, "name")),
    (STAR, ("dimensional", "facts", 0, "name")),
]
COLUMNS: List[Field] = [
    (VAULT, ("dv2", "hubs", 0, "business_key_columns", 0)),
    (VAULT, ("dv2", "links", 0, "hubs_involved", 0)),
    (VAULT, ("dv2", "satellites", 0, "attributes", 0)),
    (STAR, ("dimensional", "dimensions", 0, "attributes", 0, "name")),
    (STAR, ("dimensional", "facts", 0, "measures", 0, "name")),
    (STAR, ("dimensional", "facts", 0, "foreign_keys", 0)),
]
TYPES: List[Field] = [
    (VAULT, ("osi", "datasets", 0, "fields", 0, "data_type")),
    (VAULT, ("osi", "datasets", 0, "fields", 1, "data_type")),
    (STAR, ("dimensional", "dimensions", 0, "attributes", 0, "data_type")),
    (STAR, ("dimensional", "facts", 0, "measures", 0, "data_type")),
]


def _field_id(field: Any) -> str:
    return ".".join(str(part) for part in field[1][1:])


def _model(field: Field, value: str) -> LogicalDraft:
    model = copy.deepcopy(field[0])
    at: Any = model
    for part in field[1][:-1]:
        at = at[part]
    at[field[1][-1]] = value
    return LogicalDraft.model_validate(model)


def _statements(sql: str) -> int:
    sqlglot = pytest.importorskip("sqlglot")
    return len([one for one in sqlglot.parse(sql, read="duckdb") if one])


HOSTILE = [
    "x int); create table canary (y int); create table z (w",
    'x" int); create table canary (y int); create table z ("w',
    "x int, y int --",
    "x int /*",
]


@pytest.mark.parametrize("field", TABLES + COLUMNS, ids=_field_id)
@pytest.mark.parametrize("name", HOSTILE)
def test_a_name_is_one_name_or_refused(field: Field, name: str) -> None:
    try:
        files = emit_ddl_files(_model(field, name))
    except ValueError as refused:
        # A table may hold no quote, and the model takes no slash in its name.
        assert field in TABLES and ("the model's" in str(refused) or "path sep" in str(refused))
        return
    text = "\n".join(files.values())
    suffix = "_hk" if "hubs_involved" in field[1] else ""
    assert '"' + name.replace('"', '""') + suffix + '"' in text
    assert all(_statements(sql) == 1 for sql in files.values())


@pytest.mark.parametrize("field", TABLES + COLUMNS, ids=_field_id)
@pytest.mark.parametrize("name", ["a\nb", "a\\", '"a', "a${env:HOME}"])
def test_a_name_no_quotes_can_hold_is_refused_with_its_field(field: Field, name: str) -> None:
    if field in TABLES and "\\" in name:
        with pytest.raises(ValueError, match="path separators"):
            _model(field, name)
        return
    with pytest.raises(ValueError, match=f"the model's {field[1][1]}\\[\\]"):
        emit_ddl_files(_model(field, name))


@pytest.mark.parametrize("field", COLUMNS, ids=_field_id)
def test_a_name_with_a_space_can_be_run(field: Field) -> None:
    files = emit_ddl_files(_model(field, "plant name"))
    assert all(_statements(sql) == 1 for sql in files.values())
    assert '"plant name' in "\n".join(files.values())


@pytest.mark.parametrize("field", TYPES, ids=_field_id)
@pytest.mark.parametrize(
    "data_type",
    [
        "INT); create table canary (y int); create table z (w INT",
        "INT, y INT",
        "INT -- ",
        "INT /* x */",
        "INT)",
        "NUMBER(5",
        "STRUCT<a INT",
        "INT; drop table beds",
        "",
        "INT DEFAULT f(1)",
        "INT DEFAULT nextval('s')",
        "INT AS (f(1))",
        "INT GENERATED ALWAYS AS (f(1)) STORED",
        "INT CHECK (f(1))",
        "INT REFERENCES beds(id)",
        "INT PRIMARY KEY",
        "VARCHAR MASKING POLICY p",
        "TEXT DEFAULT $$",
        "ENUM('$$",
        "STRING(''', ')",
        "ENUM('a''')",
        "STRUCT<`x int); create table canary (y int); --`>",
        "INT -1",
        "STRING COLLATE 'x'",
        "INT COLLATE a DEFAULT 1",
        "TEXT COLLATE collate DEFAULT (f('x'))",
        "pg_catalog.",
        ".int4",
        "(5)",
        "ENUM('a)",
        "INT DEFAULT 'a'",
    ],
)
def test_what_is_not_one_type_is_refused(field: Field, data_type: str) -> None:
    if not data_type and field[0] is VAULT:
        return  # a field without a type gets the default
    with pytest.raises(ValueError, match="the model's type"):
        emit_ddl_files(_model(field, data_type))


@pytest.mark.parametrize(
    "data_type",
    [
        "INT",
        "NUMBER(15,2)",
        "NUMBER(15, 2)",
        "VARCHAR(MAX)",
        "VARCHAR2(20 CHAR)",
        "TIMESTAMP_TZ",
        "TIMESTAMP(6) WITH TIME ZONE",
        "double precision",
        "character varying(20)",
        "ARRAY<STRUCT<a INT64, b STRING(20)>>",
        "struct<a:int,`b c`:array<string>>",
        "MAP<STRING, DECIMAL(10,2)>",
        "INTEGER[]",
        "ENUM('a', 'b c')",
        "geometry(Point,4326)",
        "interval day to second",
        "pg_catalog.int4",
        "ENUM('it''s', 'b')",
        "ENUM('$$')",
        "numeric(5,-2)",
        '"char"',
        'OBJECT("Key" VARCHAR, "b c" INT)',
        "INT NOT NULL",
        "STRING COLLATE UTF8_BINARY",
        "int unsigned zerofill",
        "varchar(10) for bit data",
        "bigint unsigned",
        "TIMESTAMP WITH LOCAL TIME ZONE",
        "INTERVAL YEAR TO MONTH",
        "INTEGER[3]",
    ],
)
def test_a_type_of_a_warehouse_is_written_as_it_is(data_type: str) -> None:
    (field,) = (f for f in TYPES if f[1][1] == "dimensions")
    assert f"  height {data_type}\n" in emit_ddl_files(_model(field, data_type))["dim_plant.sql"]


def test_a_type_over_several_lines_is_one_type() -> None:
    (field,) = (f for f in TYPES if f[1][1] == "dimensions")
    written = emit_ddl_files(_model(field, "STRUCT<\n  a INT64,\n\tb STRING\n>\n"))
    assert "  height STRUCT< a INT64, b STRING >\n" in written["dim_plant.sql"]


@pytest.mark.parametrize(
    "name", ["plant_id", "PLANT_ID", "_id", "Stra\u00dfe", "SYS$ID", '"Plant Name"', "`plant-id`"]
)
def test_a_plain_column_is_written_as_it_was(name: str) -> None:
    (field,) = (f for f in COLUMNS if "attributes" in f[1] and f[0] is STAR)
    files = emit_ddl_files(_model(field, name))
    assert files["dim_plant.sql"] == f"create table dim_plant (\n  {name} INT\n);\n"


@pytest.mark.parametrize(
    "name",
    ["dim_plant", "raw.dim_plant", "db.raw.dim_plant", "my-proj.raw.dim_plant"]
    + [
        'raw."Dim Plant"',
        "`my-proj.raw.dim_plant`",
        'raw."Dim.Plant"',
        "`my-proj`.raw.`dim-plant`",
    ],
)
def test_a_table_with_its_schema_is_written_as_it_was(name: str) -> None:
    (field,) = (f for f in TABLES if f[1][1] == "dimensions")
    assert emit_ddl_files(_model(field, name))[f"{name}.sql"].startswith(f"create table {name} (")


def test_each_part_of_a_table_is_quoted_on_its_own() -> None:
    (field,) = (f for f in TABLES if f[1][1] == "dimensions")
    (sql,) = (s for n, s in emit_ddl_files(_model(field, "raw.dim plant")).items() if "dim" in n)
    assert sql.startswith('create table raw."dim plant" (')


def test_the_second_table_of_a_name_is_refused_and_not_lost() -> None:
    model = copy.deepcopy(STAR)
    model["dimensional"]["dimensions"].append(
        {"name": "dim_plant", "attributes": [{"name": "width", "data_type": "INT"}]}
    )
    refused: List[str] = []
    files = emit_ddl_files(LogicalDraft.model_validate(model), refused=refused)
    assert "height" in files["dim_plant.sql"] and len(files) == 2
    assert refused == ["dim_plant: the model has two tables of this name"]


def test_a_type_opens_no_string_that_a_later_name_closes() -> None:
    model = copy.deepcopy(STAR)
    model["dimensional"]["dimensions"][0]["attributes"] = [
        {"name": "a", "data_type": "TEXT DEFAULT $$"},
        {"name": "b $$); create table canary (y int --", "data_type": "INT"},
    ]
    with pytest.raises(ValueError, match="does not read as one data type"):
        emit_ddl_files(LogicalDraft.model_validate(model))


def test_a_name_in_backticks_opens_no_dollar_text() -> None:
    (field,) = (f for f in COLUMNS if "attributes" in f[1] and f[0] is STAR)
    assert '  "`a $$ b`" INT' in emit_ddl_files(_model(field, "`a $$ b`"))["dim_plant.sql"]


def test_the_command_writes_the_rest_and_says_what_it_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    from fluid_build.cli import main

    monkeypatch.chdir(tmp_path)
    model = _model(COLUMNS[0], "a\\b")
    bed = {"entity_name": "bed", "hub_table_name": "hub_bed", "business_key_columns": ["bed_id"]}
    model.dv2.hubs.append(model.dv2.hubs[0].model_copy(update=bed))
    model.dv2.links[0].hubs_involved.append("hub_bed")  # the command wants two hubs for a link
    Path("m.json").write_text(model.model_dump_json(by_alias=True), encoding="utf-8")
    argv = ["forge", "data-model", "from-source", "--modeling-technique", "custom"]
    argv += ["--logical-model", "m.json", "-o", "c.yaml", "--emit-ddl-dir", "ddl"]

    assert main([*argv, "--dry-run"]) == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "Would write no DDL for the table hub_plant: " in said
    assert not Path("c.yaml").exists() and not Path("ddl").exists()

    for run in ("the first", "over its own files"):
        assert main(argv) == 1, run
        said = " ".join(capsys.readouterr().out.split())
        names = sorted(p.name for p in Path("ddl").iterdir())
        assert names == ["hub_bed.sql", "lnk_grows.sql", "sat_plant.sql"]
        assert Path("c.yaml").is_file()
        assert "No DDL was written for the table hub_plant: " in said
        assert "business_key_columns" in said and "a backslash" in said

    Path("ddl/sat_plant.sql").write_text("mine", encoding="utf-8")
    assert main(argv) == 1
    assert Path("ddl/sat_plant.sql").read_text(encoding="utf-8") == "mine"
    assert "refusing to overwrite 1 existing file(s)" in " ".join(capsys.readouterr().out.split())
