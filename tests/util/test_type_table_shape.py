# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``type_shape`` reads the family and the arguments a column type states, for a type a
contract declares and for the type an engine reports."""

from __future__ import annotations

import pytest

from fluid_build.util.type_table import TypeShape, type_shape

pytestmark = pytest.mark.unit

BARE_DECIMAL = TypeShape("decimal")
BARE_STRING = TypeShape("string")


@pytest.mark.parametrize(
    "text, shape",
    [
        ("decimal", BARE_DECIMAL),
        ("DECIMAL", BARE_DECIMAL),
        ("numeric", BARE_DECIMAL),
        ("number", BARE_DECIMAL),
        ("dec", BARE_DECIMAL),
        ("bignumeric", BARE_DECIMAL),
        ("decimal()", BARE_DECIMAL),
        ("decimal(12,2)", TypeShape("decimal", 12, 2)),
        ("DECIMAL(12,2)", TypeShape("decimal", 12, 2)),
        ("Decimal ( 12 , 2 )", TypeShape("decimal", 12, 2)),
        ("numeric(18,4)", TypeShape("decimal", 18, 4)),
        ("NUMBER(38,0)", TypeShape("decimal", 38, 0)),
        ("bignumeric(40,10)", TypeShape("decimal", 40, 10)),
    ],
)
def test_a_decimal_is_read_with_the_precision_and_scale_it_states(text: str, shape: TypeShape):
    assert type_shape(text) == shape


@pytest.mark.parametrize("text", ["decimal(12)", "NUMERIC(12)", "number(12)"])
def test_a_decimal_that_states_only_a_precision_has_a_scale_of_zero(text: str):
    assert type_shape(text) == TypeShape("decimal", 12, 0)


@pytest.mark.parametrize(
    "text",
    [
        "money",
        "uuid",
        "binary",
        "varbinary(10)",
        "enum('a','b')",
        "double",
        "float64",
        "integer",
        "bigint",
        "timestamp",
        "decimal(a,b)",
        "decimal(12,2,1)",
        "decimal(12,",
        "decimal(-1)",
        "decimal(1.5)",
        "array<decimal(12,2)>",
        "",
        None,
        5,
    ],
)
def test_anything_that_is_not_a_well_formed_decimal_has_no_decimal_shape(text):
    assert type_shape(text) is None


@pytest.mark.parametrize(
    "text, shape",
    [
        ("string", BARE_STRING),
        ("STRING", BARE_STRING),
        ("str", BARE_STRING),
        ("text", BARE_STRING),
        ("varchar", BARE_STRING),
        ("varchar2", BARE_STRING),
        ("nvarchar", BARE_STRING),
        ("char", BARE_STRING),
        ("nchar", BARE_STRING),
        ("character", BARE_STRING),
        ("character varying", BARE_STRING),
        ("clob", BARE_STRING),
        ("varchar()", BARE_STRING),
        ("varchar(max)", BARE_STRING),
        ("VARCHAR(MAX)", BARE_STRING),
        ("varchar(255)", TypeShape("string", 255)),
        ("CHAR(10)", TypeShape("string", 10)),
        ("STRING(10)", TypeShape("string", 10)),
        ("character varying(80)", TypeShape("string", 80)),
        ("Varchar ( 40 )", TypeShape("string", 40)),
    ],
)
def test_a_string_is_read_with_the_length_it_states(text: str, shape: TypeShape):
    assert type_shape(text) == shape


@pytest.mark.parametrize(
    "text",
    [
        "varchar(a)",
        "varchar(10,2)",
        "varchar(-1)",
        "varchar(1.5)",
        "varchar(10",
        "varchar(10 char)",
    ],
)
def test_a_string_whose_length_is_not_digits_has_no_shape(text: str):
    assert type_shape(text) is None


@pytest.mark.parametrize(
    "text, length",
    [
        ("varchar(10000)", 10000),
        ("varchar(20000)", 20000),
        ("string(65535)", 65535),
        ("char(1000000)", 1000000),
    ],
)
def test_a_long_string_keeps_its_own_length(text: str, length: int):
    assert type_shape(text) == TypeShape("string", length)


@pytest.mark.parametrize("digits", [50, 5000, 100000])
def test_a_length_of_any_number_of_digits_is_read_without_a_crash(digits: int):
    shape = type_shape(f"varchar({'9' * digits})")
    assert shape is not None and shape.family == "string" and shape.size >= 10**9


@pytest.mark.parametrize(
    "text",
    [
        "decimal(12,\x1c2)",
        "varchar(\x0b5)",
        "decimal(12,2)\x85",
        "decimal(12,2)\n",
        "decimal(12,\t2)",
        "decimal(12,2)\u2028",
        "varchar(5)\x00",
        "\u00a0decimal(12,2)",
        "decimal(12,2)\x1b[31m",
        "numeric(\uff11\uff12,2)",
    ],
)
def test_text_that_is_not_plain_printable_ascii_has_no_shape(text: str):
    assert type_shape(text) is None
