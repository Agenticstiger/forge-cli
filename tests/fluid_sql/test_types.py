# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``decimal(p,s)`` has a FLUID SQL/1 type only when 1 <= p and 0 <= s <= p, and a message
about one that has none says why (RFC-data-rules.md section 2.3). The conformance vectors
pin the boundaries; these cases cover spellings and the hint. A string column's levels are
the ones its ``enum(...)`` type lists and the ones its contract's rules add."""

from __future__ import annotations

import pytest

from fluid_build.fluid_sql._types import Column, column_type, decimal_hint
from tests._growth_support import assert_linear_growth  # noqa: E402

pytestmark = pytest.mark.unit

HINT = " (a decimal is decimal(p) or decimal(p, s), with 1 <= p <= 1000 and 0 <= s <= p)"


@pytest.mark.parametrize(
    "declared, scale",
    [
        ("decimal(1)", 0),
        ("DECIMAL( 1 , 1 )", 1),
        ("Numeric(1000,1000)", 1000),
        ("number(0012, 02)", 2),
        ("bignumeric(38, 38)", 38),
    ],
)
def test_a_decimal_within_the_bounds_has_its_scale(declared, scale):
    read = column_type(declared)
    assert read is not None and read.type.scale == scale
    assert decimal_hint(declared) == ""


@pytest.mark.parametrize(
    "declared",
    [
        "decimal(0)",
        "DEC(0, 0)",
        "numeric(0,2)",
        "decimal(5,6)",
        "decimal(1000,1001)",
        "decimal(1001)",
        "decimal(99999, 2)",
        "decimal(2, 99999)",
        "decimal(1, 2, 3)",
        "decimal(-1)",
    ],
)
def test_a_decimal_outside_the_bounds_has_no_type_and_says_why(declared):
    assert column_type(declared) is None
    assert decimal_hint(declared) == HINT


@pytest.mark.parametrize("declared", ["decimal", "json", "time(3)", "array(decimal(5,6))", 42])
def test_the_hint_is_only_for_a_decimal_with_parameters(declared):
    assert decimal_hint(declared) == ""


def _column(declared, **more):
    return Column("c", declared, column_type(declared), **more)


@pytest.mark.parametrize(
    "declared, levels",
    [
        ("enum('a (b)', 'c, d')", ("a (b)", "c, d")),
        ("ENUM('IE', 'GB')", ("IE", "GB")),
        ("enum(gold, in review)", ("gold", "in review")),
        ("enum('a', 'a', 'b')", ("a", "b")),
        ("enum()", ()),
        ("enum('a' 'b')", ()),
        ("string", ()),
        ("varchar(10)", ()),
        ("decimal(5,2)", ()),
    ],
)
def test_a_column_lists_the_levels_of_its_enum_type(declared, levels):
    assert _column(declared).levels == levels


def test_the_levels_of_the_type_follow_the_ones_the_contract_adds_once_each():
    column = _column("enum('a', 'b')", enum=("b", "z"))
    assert column.levels == ("b", "z", "a")
    assert _column("string", enum=("b", "z")).levels == ("b", "z")


def test_a_level_of_the_type_is_nfc_as_the_contract_texts_are():
    decomposed = "Cafe" + chr(0x301)
    composed = "Caf" + chr(0xE9)
    column = _column(f"enum('{decomposed}', 'x')")
    assert column.levels == (composed, "x")
    assert _column(f"enum('{composed}')", enum=(composed,)).levels == (composed,)


def test_a_column_with_no_type_lists_only_what_the_contract_adds():
    column = Column("c", "enum('a', 'b')", None, enum=("z",))
    assert column.levels == ("z",)
    assert Column("c", "enum('a', 'b')").levels == ()


def test_a_column_reads_its_levels_once_however_often_it_is_asked():
    column = _column("enum('a', 'b')", enum=("b", "z"))
    levels = column.levels
    level_set = column.level_set
    assert column.levels is levels
    assert column.level_set is level_set
    assert column.level_set == frozenset(("a", "b", "z"))


def test_many_literals_against_a_column_of_many_levels_check_quickly():
    from fluid_build import fluid_sql as fs
    from fluid_build.fluid_sql._types import Model

    # The levels and the literals grow together: the cost may follow their sum, not their
    # product, which is what re-reading every level for each literal would cost. Growing only
    # one of them would read as linear even then. A ratio, not a time, so a busy machine that
    # slows both runs alike does not fail it.
    def build(size):
        levels = tuple(f"l{i}" for i in range(size * 625))
        items = ", ".join(f"'l{i * 625}'" for i in range(size))
        return levels, items

    def run(material):
        levels, items = material
        column = Column("c", "string", column_type("string"), enum=levels)
        fs.check(fs.parse(f"c IN ({items})"), Model("m", {"c": column}), fs.PREDICATE)

    assert_linear_growth(build, run, small=19, rounds=2)
