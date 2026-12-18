# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The columns of a Snowflake Iceberg table take the types an Iceberg table holds.

Snowflake refuses a string or binary column of an Iceberg table at any length but the
longest, and a time or timestamp at any scale but 6. The provider writes a bare ``VARCHAR``,
``BINARY``, ``TIME`` or ``TIMESTAMP_NTZ`` at the length or scale of a plain table, so the
module names the Iceberg one. A type an Iceberg table cannot hold is refused by
``fluid validate``, before an apply fails on it, and a plain table keeps its types.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.naming import safe_ident
from fluid_build.iac.providers.snowflake import _sf_type, validate_snowflake_column_types

pytestmark = [pytest.mark.unit, pytest.mark.provider]

KEY = safe_ident("garden_plots_GARDEN_DB_BEDS_PLOTS")

#: (declared, written in an Iceberg table)
WRITTEN = [
    ("string", "VARCHAR(134217728)"),
    ("varchar(8)", "VARCHAR(134217728)"),
    ("char(3)", "VARCHAR(134217728)"),
    ("uuid", "VARCHAR(134217728)"),
    ("binary", "BINARY(67108864)"),
    ("binary(16)", "BINARY(67108864)"),
    ("varbinary", "BINARY(67108864)"),
    ("varbinary(16)", "BINARY(67108864)"),
    ("time", "TIME(6)"),
    ("time(3)", "TIME(6)"),
    ("timestamp", "TIMESTAMP_NTZ(6)"),
    ("timestamp(9)", "TIMESTAMP_NTZ(6)"),
    ("timestamp(0)", "TIMESTAMP_NTZ(6)"),
    ("timestamp_ltz", "TIMESTAMP_LTZ(6)"),
    ("timestamp_ltz(9)", "TIMESTAMP_LTZ(6)"),
    ("integer", "NUMBER(38,0)"),
    ("decimal(6,2)", "NUMBER(6,2)"),
    ("double", "FLOAT"),
    ("boolean", "BOOLEAN"),
    ("date", "DATE"),
]

#: Types an Iceberg table has no column for.
REFUSED = [
    "timestamp_tz",
    "timestamptz",
    "json",
    "variant",
    "object",
    "struct",
    "map",
    "array",
    "geography",
    "geometry",
]

#: Declared with a length, or a scale above 6, that an Iceberg table does not keep.
LOSSY = [
    "varchar(8)",
    "char(3)",
    "binary(16)",
    "varbinary(16)",
    "time(9)",
    "timestamp(9)",
    "timestamp_ltz(9)",
]

#: No warning: held as declared, or at scale 6, which holds every value of a scale of 6 or less.
NO_WARNING = [
    "string",
    "varchar(0134217728)",
    "binary",
    "time",
    "time(3)",
    "time(6)",
    "timestamp",
    "timestamp(0)",
    "timestamp(6)",
    "integer",
]


def _contract(columns: List[Tuple[str, str]], fmt: str = "iceberg") -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": fmt,
        "location": {"database": "GARDEN_DB", "schema": "BEDS", "table": "PLOTS"},
    }
    if fmt == "iceberg":
        binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    return {
        "id": "garden.plots",
        "name": "Plots",
        "exposes": [
            {
                "exposeId": "plots",
                "binding": binding,
                "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
            }
        ],
    }


def _types(contract: Dict[str, Any], kind: str) -> Dict[str, str]:
    res = get_iac_plugin("snowflake").emit(contract)
    return {column["name"]: column["type"] for column in res[kind][KEY]["column"]}


def _column_warnings(warnings: List[str], name: str) -> List[str]:
    return [w for w in warnings if f"column {name!r}" in w]


@pytest.mark.parametrize(("declared", "written"), WRITTEN, ids=[d for d, _ in WRITTEN])
def test_an_iceberg_column_takes_the_type_an_iceberg_table_holds(
    declared: str, written: str
) -> None:
    assert _types(_contract([("C", declared)]), "snowflake_iceberg_table") == {"C": written}


def test_a_plain_table_keeps_the_types_it_had() -> None:
    columns = [(f"C{i}", declared) for i, (declared, _) in enumerate(WRITTEN)]
    plain = _types(_contract(columns, fmt="snowflake_table"), "snowflake_table")
    assert plain == {name: _sf_type(declared) for name, declared in columns}
    assert plain["C0"] == "VARCHAR"


@pytest.mark.parametrize("declared", REFUSED)
def test_validate_refuses_a_type_an_iceberg_table_cannot_hold(declared: str) -> None:
    errors, _ = validate_snowflake_column_types(_contract([("C", declared)]))
    assert len(errors) == 1, errors
    assert f"'C' is declared {declared!r}" in errors[0], errors
    assert "Iceberg" in errors[0], errors


@pytest.mark.parametrize("declared", REFUSED)
def test_the_module_refuses_it_the_same_way(declared: str) -> None:
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").emit(_contract([("C", declared)]))
    assert caught.value.kind == "column-type"
    assert f"'C' is declared {declared!r}" in str(caught.value)


@pytest.mark.parametrize("declared", REFUSED)
def test_a_plain_table_still_takes_it(declared: str) -> None:
    errors, _ = validate_snowflake_column_types(_contract([("C", declared)], fmt="snowflake_table"))
    assert errors == []


def test_one_refusal_names_every_column_an_iceberg_table_cannot_hold() -> None:
    contract = _contract([("A", "json"), ("B", "string"), ("C", "timestamp_tz")])
    errors, _ = validate_snowflake_column_types(contract)
    assert len(errors) == 1, errors
    assert "'A' is declared 'json'" in errors[0]
    assert "'C' is declared 'timestamp_tz'" in errors[0]
    assert "'B'" not in errors[0]


@pytest.mark.parametrize("declared", LOSSY)
def test_validate_warns_when_an_iceberg_column_cannot_keep_its_length_or_scale(
    declared: str,
) -> None:
    errors, warnings = validate_snowflake_column_types(_contract([("C", declared)]))
    assert errors == []
    (warning,) = _column_warnings(warnings, "C")
    assert f"declared {declared!r}" in warning
    assert "Iceberg" in warning


def test_no_warning_when_an_iceberg_table_keeps_every_value_of_the_column() -> None:
    columns = [(f"C{i}", declared) for i, declared in enumerate(NO_WARNING)]
    errors, warnings = validate_snowflake_column_types(_contract(columns))
    assert errors == []
    assert not [w for w in warnings if "is declared" in w], warnings


def test_a_plain_table_draws_no_length_warning() -> None:
    columns = [(f"C{i}", declared) for i, declared in enumerate(LOSSY)]
    errors, warnings = validate_snowflake_column_types(_contract(columns, fmt="snowflake_table"))
    assert errors == []
    assert not [w for w in warnings if "is declared" in w], warnings


def test_the_length_warning_reads() -> None:
    _, warnings = validate_snowflake_column_types(_contract([("CODE", "varchar(8)")]))
    assert _column_warnings(warnings, "CODE") == [
        "expose 'plots': column 'CODE' is declared 'varchar(8)', a length an Iceberg table does "
        "not keep; it is written as 'VARCHAR(134217728)'. Declare it 'string' with no length."
    ]


def test_the_scale_warning_reads() -> None:
    _, warnings = validate_snowflake_column_types(_contract([("SEEN_AT", "timestamp(9)")]))
    assert _column_warnings(warnings, "SEEN_AT") == [
        "expose 'plots': column 'SEEN_AT' is declared 'timestamp(9)', a scale above 6, which an "
        "Iceberg table does not keep (it holds microseconds); it is written as "
        "'TIMESTAMP_NTZ(6)'. Declare it with no scale, or a scale of 6 or less."
    ]


def test_a_timestamp_with_a_zone_is_refused_with_both_ways_out() -> None:
    (error,) = validate_snowflake_column_types(_contract([("SEEN_AT", "timestamp_tz")]))[0]
    assert error == (
        "expose 'plots': a Snowflake Iceberg table cannot hold its columns as declared: "
        "'SEEN_AT' is declared 'timestamp_tz', a timestamp that keeps its time zone offset, "
        "which an Iceberg table cannot hold. Column 'SEEN_AT': Declare it 'timestamp_ltz', "
        "which keeps the instant and drops the offset, or bind the expose as a plain table "
        "(format: snowflake_table)."
    )


@pytest.mark.parametrize("declared", ["object", "struct", "map", "array"])
def test_a_nested_column_is_refused_until_the_module_writes_its_types(declared: str) -> None:
    (error,) = validate_snowflake_column_types(_contract([("PARTS", declared)]))[0]
    assert (
        f"'PARTS' is declared {declared!r}, a nested type the module writes without its field "
        "or element types, which an Iceberg table cannot hold."
    ) in error
    assert "Declare it 'string' to keep the JSON text" in error


@pytest.mark.parametrize("catalog", ["glue", "rest"])
def test_a_glue_or_rest_expose_keeps_the_plain_table_check(catalog: str) -> None:
    # The module writes no table for it: the build creates it through the catalog-linked
    # database, so no column of it is judged or written as an Iceberg column here.
    contract = _contract([("NOTES", "json"), ("CODE", "varchar(8)")])
    binding = contract["exposes"][0]["binding"]
    del binding["icebergConfig"]
    binding["location"].update(
        catalog=catalog,
        warehouse="s3://garden-archive/plots/",
        iam_role_arn="arn:aws:iam::123456789012:role/garden-reader",
    )
    errors, warnings = validate_snowflake_column_types(contract)
    assert not [e for e in errors if "cannot hold its columns" in e], errors
    assert not [w for w in warnings if "is declared" in w], warnings
    res = get_iac_plugin("snowflake").emit(contract)
    assert "snowflake_iceberg_table" not in res and "snowflake_table" not in res


def test_validate_judges_each_table_by_its_own_binding() -> None:
    # Two exposes that share an id: the plain table keeps the plain-table check.
    contract = _contract([("PLOT_ID", "integer")])
    plain = _contract([("NOTES", "json"), ("CODE", "varchar(8)")], fmt="snowflake_table")
    plain_expose = plain["exposes"][0]
    plain_expose["binding"]["location"]["table"] = "PLOT_NOTES"
    contract["exposes"].append(plain_expose)
    errors, warnings = validate_snowflake_column_types(contract)
    assert not [e for e in errors if "cannot hold its columns" in e], errors
    assert not [w for w in warnings if "is declared" in w], warnings
