# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The schema's dialect types on a Snowflake table, and the arguments a Snowflake type takes.

Snowflake's lookups followed one alias step, so dialect spellings the schema admits
(``mediumint``, ``datetime2``, ``bytea``, ``super`` ...) fell to the VARCHAR catch-all
though Snowflake has a type for each. They now map to that type, as on the other adapters.

A declared argument a Snowflake type cannot take is refused where it was dropped or
written into the DDL as declared: a length above the type's longest or below 1, more than
nine fractional-second digits, an argument that is not in ASCII digits. The limits were
measured on a Snowflake account: VARCHAR takes a length from 1 to 134217728, BINARY from 1
to 67108864, and TIME and the TIMESTAMP types from 0 to 9 fractional-second digits.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

import pytest

from fluid_build.iac import column_types, get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake
from fluid_build.iac.providers.snowflake import (
    _sf_outcome,
    _sf_type,
    validate_snowflake_column_types,
)
from fluid_build.util import type_table

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_SCHEMA = Path(__file__).resolve().parents[2] / "fluid_build/schemas/fluid-schema-0.7.7.json"
ENUM: List[str] = json.loads(_SCHEMA.read_text(encoding="utf-8"))["$defs"]["column"]["properties"][
    "type"
]["anyOf"][0]["enum"]

#: Spellings of text, which Snowflake holds as VARCHAR.
_TEXT = {
    "string",
    "text",
    "varchar",
    "varchar2",
    "nvarchar",
    "char",
    "nchar",
    "character",
    "clob",
    "uuid",
    "uniqueidentifier",
    "guid",
    "enum",
}
#: Spellings Snowflake has no column type for: a decimal wider than a NUMBER, an interval,
#: a bit (a boolean in some engines, a bit string in others) and a HyperLogLog sketch.
_UNMAPPED = {"bignumeric", "bit", "hll", "interval"}

_LOC = {"database": "GARDEN", "schema": "BEDS", "table": "PLANTINGS"}


def _contract(*types, fmt="snowflake_table"):
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plantings",
        "name": "Plantings",
        "description": "column types",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "plantings",
                "version": "1.0.0",
                "kind": "table",
                "binding": {"platform": "snowflake", "format": fmt, "location": dict(_LOC)},
                "contract": {"schema": [{"name": f"c{i}", "type": t} for i, t in enumerate(types)]},
            }
        ],
    }


def test_every_schema_type_is_text_or_has_a_snowflake_type():
    assert {t for t in ENUM if _sf_type(t) == "VARCHAR"} - _UNMAPPED == _TEXT
    assert {t for t in ENUM if not type_table.known_type(t, "snowflake")} == _UNMAPPED


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("mediumint", "NUMBER(38,0)"),
        ("longint", "NUMBER(38,0)"),
        ("bigserial", "NUMBER(38,0)"),
        ("year", "NUMBER(38,0)"),
        ("datetime2", "TIMESTAMP_NTZ"),
        ("smalldatetime", "TIMESTAMP_NTZ"),
        ("timestampntz", "TIMESTAMP_NTZ"),
        ("row", "OBJECT"),
        ("super", "VARIANT"),
        ("bytea", "BINARY"),
        ("raw", "BINARY"),
        ("blob", "BINARY"),
        ("geom", "GEOMETRY"),
        ("point", "GEOMETRY"),
        ("MEDIUMINT", "NUMBER(38,0)"),
        ("DateTime2", "TIMESTAMP_NTZ"),
        ("mediumint(9)", "NUMBER(38,0)"),
        ("datetime2(7)", "TIMESTAMP_NTZ(7)"),
        ("bytea(16)", "BINARY(16)"),
        ("raw(16)", "BINARY(16)"),
        ("blob(1024)", "BINARY(1024)"),
    ],
)
def test_a_dialect_type_is_written_as_the_snowflake_type_it_names(declared, expected):
    assert _sf_type(declared) == expected
    assert type_table.known_type(declared, "snowflake")
    assert _sf_outcome(declared) == column_types.exact(expected)


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("varchar2(30)", "VARCHAR(30)"),
        ("nchar(10)", "VARCHAR(10)"),
        ("clob", "VARCHAR"),
        ("uniqueidentifier", "VARCHAR"),
        ("enum('rose', 'tulip')", "VARCHAR"),
        ("int64", "NUMBER(38,0)"),
        ("float64", "FLOAT"),
        ("json", "VARIANT"),
        ("struct", "OBJECT"),
        ("money", "NUMBER(19,4)"),
        ("binary", "BINARY"),
        ("timestamptz", "TIMESTAMP_TZ"),
    ],
)
def test_a_type_that_mapped_before_is_written_as_before(declared, expected):
    assert _sf_type(declared) == expected


@pytest.mark.parametrize(
    ("declared", "why"),
    [
        ("varchar(134217729)", "whose length a Snowflake VARCHAR cannot hold"),
        ("string(99999999999999999999999)", "whose length a Snowflake VARCHAR cannot hold"),
        ("char(134217729)", "whose length a Snowflake VARCHAR cannot hold"),
        ("varchar(0)", "whose length a Snowflake VARCHAR cannot hold"),
        ("binary(67108865)", "whose length a Snowflake BINARY cannot hold"),
        ("blob(67108865)", "whose length a Snowflake BINARY cannot hold"),
        ("bytea(99999999999999999999)", "whose length a Snowflake BINARY cannot hold"),
        ("varbinary(67108865)", "whose length a Snowflake VARBINARY cannot hold"),
        ("binary(0)", "whose length a Snowflake BINARY cannot hold"),
        ("time(10)", "whose fractional-second digits a Snowflake TIME cannot hold"),
        ("timestamp(12)", "whose fractional-second digits a Snowflake TIMESTAMP_NTZ cannot hold"),
        ("datetime2(10)", "whose fractional-second digits a Snowflake TIMESTAMP_NTZ cannot hold"),
        ("timestamptz(10)", "whose fractional-second digits a Snowflake TIMESTAMP_TZ cannot hold"),
        (
            "timestamp_ltz(10)",
            "whose fractional-second digits a Snowflake TIMESTAMP_LTZ cannot hold",
        ),
        ("varchar(\uff12\uff15\uff15)", "whose argument is not one length in digits"),
        ("varchar(abc)", "whose argument is not one length in digits"),
        ("string(1,2)", "whose argument is not one length in digits"),
        ("time(\u0663)", "whose argument is not one count of fractional-second digits"),
        ("time(x)", "whose argument is not one count of fractional-second digits"),
    ],
)
def test_an_argument_snowflake_cannot_take_is_refused(declared, why):
    outcome = _sf_outcome(declared)
    assert outcome.status == column_types.REFUSED
    assert outcome.why == why
    assert type_table.argument_problem(declared, "snowflake") == (outcome.why, outcome.fix)


@pytest.mark.parametrize(
    ("declared", "fix"),
    [
        ("varchar(0)", "Declare a length from 1 to 134217728 in digits, for example varchar(255)."),
        (
            "blob(67108865)",
            "Declare a length from 1 to 67108864 in digits, for example binary(16).",
        ),
        ("time(10)", "Declare from 0 to 9 fractional-second digits, for example timestamp(6)."),
    ],
)
def test_the_refusal_names_what_snowflake_takes(declared, fix):
    assert _sf_outcome(declared).fix == fix


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("varchar(134217728)", "VARCHAR(134217728)"),
        ("binary(67108864)", "BINARY(67108864)"),
        ("varchar(1)", "VARCHAR(1)"),
        ("varchar(0255)", "VARCHAR(0255)"),
        ("varchar(max)", "VARCHAR"),
        ("VARCHAR(MAX)", "VARCHAR"),
        ("time(9)", "TIME(9)"),
        ("time(0)", "TIME(0)"),
        ("timestamp(09)", "TIMESTAMP_NTZ(09)"),
        ("decimal(18,4)", "NUMBER(18,4)"),
        ("bigint(20)", "NUMBER(38,0)"),
    ],
)
def test_an_argument_snowflake_takes_is_written_as_declared(declared, expected):
    assert _sf_outcome(declared) == column_types.exact(expected)
    assert type_table.argument_problem(declared, "snowflake") is None


def test_validate_and_emit_refuse_an_argument_with_one_message():
    contract = _contract("varchar(255)", "time(10)", "binary(67108865)")
    errors, warnings = validate_snowflake_column_types(contract)
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").emit(contract)
    refusal = caught.value
    assert refusal.kind == "column-type" and warnings == []
    assert errors == [f"{refusal} {' '.join(refusal.remediation)}"]
    assert "'c1' is declared 'time(10)', whose fractional-second digits" in errors[0]
    assert "'c2' is declared 'binary(67108865)', whose length a Snowflake BINARY" in errors[0]
    assert "'c0'" not in errors[0]


def test_an_iceberg_table_refuses_what_a_plain_table_refuses():
    contract = _contract("time(10)", fmt="iceberg")
    contract["exposes"][0]["binding"]["icebergConfig"] = {
        "properties": {"external_volume": "SNOWFLAKE_MANAGED"}
    }
    errors, _warnings = validate_snowflake_column_types(contract)
    assert [e for e in errors if "'c0' is declared 'time(10)', whose fractional-second" in e]


def test_other_adapters_keep_their_argument_rule():
    # Only Snowflake's limits are known here: elsewhere a length or a time keeps the rule
    # sql_type has always had, and a decimal the rule every adapter shares.
    assert type_table.argument_problem("varchar(134217729)", "duckdb") is None
    assert type_table.argument_problem("time(12)", "databricks") is None
    assert type_table.argument_problem("decimal(40,2)", "duckdb") == (
        type_table.decimal_argument_problem("decimal(40,2)", "duckdb")
    )
    assert type_table.sql_type("time(12)", "snowflake") == "time"


def test_validate_passes_a_plain_tables_lossy_columns_through(monkeypatch):
    # A plain table's lossy columns were dropped (only an Iceberg table's were kept), so a
    # Snowflake type outcome that warns would have gone unsaid.
    monkeypatch.setattr(
        snowflake,
        "_sf_outcome",
        lambda raw: column_types.lossy("VARCHAR", "which is held as text", "Declare string."),
    )
    errors, warnings = validate_snowflake_column_types(_contract("string"))
    assert errors == []
    assert [w for w in warnings if "'c0' is declared 'string', which is held as text" in w]


@pytest.mark.parametrize(
    ("declared", "fix"),
    [
        ("bit", "Declare boolean for a true or false value, or binary for a string of bits."),
        ("bit(8)", "Declare boolean for a true or false value, or binary for a string of bits."),
        ("interval", "Declare two columns that hold its start and end, or a number of seconds."),
        ("bignumeric", "Declare decimal(38,s) when every value fits in 38 digits, or string."),
        (
            "bignumeric(40,20)",
            "Declare decimal(38,s) when every value fits in 38 digits, or string.",
        ),
        ("hll", "Declare binary, which holds a sketch's bytes."),
        (
            "lavender",
            "Declare a FLUID type with the same meaning (string, integer, float, decimal(p,s), "
            "boolean, date, timestamp) instead.",
        ),
    ],
)
def test_a_type_snowflake_has_no_column_type_for_is_refused(declared, fix):
    # It was written as a VARCHAR, with no word.
    outcome = _sf_outcome(declared)
    assert outcome == column_types.refused("which Snowflake has no column type for", fix)


def test_validate_and_emit_refuse_an_unmapped_type_with_one_message():
    contract = _contract("string", "bit", "interval")
    errors, warnings = validate_snowflake_column_types(contract)
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").emit(contract)
    refusal = caught.value
    assert refusal.kind == "column-type" and warnings == []
    assert errors == [f"{refusal} {' '.join(refusal.remediation)}"]
    assert "'c1' is declared 'bit', which Snowflake has no column type for" in errors[0]
    assert "'c2' is declared 'interval', which Snowflake has no column type for" in errors[0]
    assert "Column 'c1': Declare boolean for a true or false value" in errors[0]
    assert "'c0'" not in errors[0]


def _iceberg(*types):
    contract = _contract(*types, fmt="iceberg")
    contract["exposes"][0]["binding"]["icebergConfig"] = {
        "properties": {"external_volume": "SNOWFLAKE_MANAGED"}
    }
    return contract


@pytest.mark.parametrize("declared", ["super", "row", "geom", "point"])
def test_an_iceberg_table_refuses_a_dialect_type_whose_snowflake_type_it_cannot_hold(declared):
    # They were VARCHAR columns; as VARIANT, OBJECT and GEOMETRY an Iceberg table refuses them,
    # as it refuses variant, object and geometry.
    errors, _warnings = validate_snowflake_column_types(_iceberg(declared))
    assert [e for e in errors if f"'c0' is declared '{declared}'" in e], errors


def test_an_iceberg_table_writes_a_dialect_timestamp_at_scale_6():
    res = get_iac_plugin("snowflake").emit(_iceberg("datetime2", "bytea"))
    (table,) = res["snowflake_iceberg_table"].values()
    # A plain column name is written in upper case, as a build that does not quote creates it.
    assert {c["name"]: c["type"] for c in table["column"]} == {
        "C0": "TIMESTAMP_NTZ(6)",
        "C1": "BINARY(67108864)",
    }


#: What Snowflake's INFORMATION_SCHEMA reports for a table forge made from these declarations.
_REPORTED = [
    ("int64", "NUMBER"),
    ("int8", "NUMBER"),
    ("long", "NUMBER"),
    ("money", "NUMBER"),
    ("float64", "FLOAT"),
    ("uuid", "TEXT"),
    ("struct", "OBJECT"),
    ("blob", "BINARY"),
    ("mediumint", "NUMBER"),
    ("datetime2", "TIMESTAMP_NTZ"),
    ("super", "VARIANT"),
    ("geom", "GEOMETRY"),
]


def test_verify_compares_a_declared_type_as_the_type_forge_writes():
    from fluid_build.cli.verify import _compare_snowflake_shapes, _expected_snowflake_fields
    from fluid_build.providers.snowflake.util.typefamily import normalize_snowflake_type

    schema = [{"name": f"c{i}", "type": declared} for i, (declared, _) in enumerate(_REPORTED)]
    actual = {
        f"C{i}": {"name": f"C{i}", "type": normalize_snowflake_type(reported), "mode": "nullable"}
        for i, (_, reported) in enumerate(_REPORTED)
    }
    shapes = _compare_snowflake_shapes(actual, _expected_snowflake_fields(schema))
    assert shapes["type_mismatches"] == []
    assert len(shapes["matching"]) == len(_REPORTED)


def _prior(contract, columns):
    from fluid_build.iac.naming import safe_ident

    cid = safe_ident(contract["id"])
    name = safe_ident(f"{cid}_{_LOC['database']}_{_LOC['schema']}_{_LOC['table']}")
    return [{"type": "snowflake_table", "name": name, "values": {"column": columns}}]


def test_the_drift_report_compares_a_declared_type_as_the_type_forge_writes():
    plugin = get_iac_plugin("snowflake")
    contract = _contract("int64", "uuid", "mediumint", "datetime2(7)")
    written = [
        {"name": f"C{i}", "type": t}
        for i, t in enumerate(
            ["NUMBER(38,0)", "VARCHAR(16777216)", "NUMBER(38,0)", "TIMESTAMP_NTZ(7)"]
        )
    ]
    assert plugin.suppressed_drift(contract, _prior(contract, written)) == []


def test_the_drift_report_names_a_column_first_written_as_varchar():
    plugin = get_iac_plugin("snowflake")
    contract = _contract("mediumint")
    drift = plugin.suppressed_drift(
        contract, _prior(contract, [{"name": "C0", "type": "VARCHAR(16777216)"}])
    )
    assert drift == [
        {
            "table": "GARDEN.BEDS.PLANTINGS",
            "type_mismatches": [{"column": "C0", "declared": "NUMBER", "live": "STRING"}],
            "missing": [],
            "extra": [],
        }
    ]


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("double  precision", "FLOAT"),
        ("timestamp  with time zone", "TIMESTAMP_TZ"),
        ("timestamp\twith time zone", "TIMESTAMP_TZ"),
        ("timestamp with  time zone(3)", "TIMESTAMP_TZ(3)"),
        ("timestamp\twith time zone(3)", "TIMESTAMP_TZ(3)"),
        ("Timestamp  Without  Time Zone", "TIMESTAMP_NTZ"),
    ],
)
def test_a_multi_word_type_with_any_whitespace_between_its_words_maps(declared, expected):
    # The schema's pattern admits any whitespace between the words of ``double precision``
    # and ``timestamp with time zone``; the table is keyed by the single-spaced name.
    assert _sf_outcome(declared) == column_types.exact(expected)
    for adapter in type_table.ADAPTERS:
        assert type_table.known_type(declared, adapter), adapter


def test_a_hint_is_named_on_snowflake_only():
    assert type_table.unmapped_hint("interval", "snowflake") == (
        "two columns that hold its start and end, or a number of seconds"
    )
    assert type_table.unmapped_hint("interval", "redshift") is None
    assert type_table.unmapped_hint("bignumeric", "duckdb") is None
    assert type_table.unmapped_hint("string", "snowflake") is None


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("timestampntz(6)", "TIMESTAMP_NTZ(6)"),
        ("smalldatetime(0)", "TIMESTAMP_NTZ(0)"),
        ("datetime2(6)", "TIMESTAMP_NTZ(6)"),
    ],
)
def test_every_timestamp_spelling_keeps_its_fractional_seconds(declared, expected):
    assert _sf_outcome(declared) == column_types.exact(expected)


@pytest.mark.parametrize("declared", ["timestampntz(10)", "smalldatetime(12)"])
def test_every_timestamp_spelling_is_held_to_nine_digits(declared):
    assert _sf_outcome(declared).why == (
        "whose fractional-second digits a Snowflake TIMESTAMP_NTZ cannot hold"
    )
