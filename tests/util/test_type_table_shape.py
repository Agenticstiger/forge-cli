# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``type_shape`` reads the family and the arguments a column type states, for a type a
contract declares and for the type an engine reports."""

from __future__ import annotations

import pytest

from fluid_build.util.type_table import TypeShape, type_shape

pytestmark = pytest.mark.unit

BARE_DECIMAL = TypeShape("decimal")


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
