# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid_build.util.column_type`` steps over quoted text when it splits a column type."""

from __future__ import annotations

import random

import pytest

from fluid_build.util.column_type import (
    param_number,
    read_enum_list,
    read_type_enum_levels,
    split_param_list,
    split_type_params,
    write_enum_list,
)
from tests._growth_support import assert_linear_growth

pytestmark = pytest.mark.unit

TAB = chr(9)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("decimal(18,4)", ("decimal", "18,4")),
        ("  varchar ( 255 )  ", ("varchar", "255")),
        ("string", ("string", None)),
        ("varchar()", ("varchar", "")),
        ("enum('a)b', 'c')", ("enum", "'a)b', 'c'")),
        ("enum('O''Brien')", ("enum", "'O''Brien'")),
        ('enum("a)""b")', ("enum", '"a)""b"')),
        ("enum('(')", ("enum", "'('")),
        ("enum('a'", ("enum('a'", None)),
        ("enum('a)", ("enum", "'a")),
        ("varchar(a'b)", ("varchar", "a'b")),
        ("varchar(255')", ("varchar", "255'")),
        ("enum(a", ("enum(a", None)),
        ("map(string, array(int))", ("map(string, array(int))", None)),
        ("decimal(10,2) extra", ("decimal(10,2) extra", None)),
    ],
)
def test_split_type_params(text, expected):
    assert split_type_params(text) == expected


@pytest.mark.parametrize(
    "params, expected",
    [
        ("18, 4", ["18", "4"]),
        ("'a, b', 'c'", ["'a, b'", "'c'"]),
        ("'O''Brien', \"x,y\"", ["'O''Brien'", '"x,y"']),
        ("a,,b", ["a", "", "b"]),
        ("", [""]),
        ("'unclosed, x", ["'unclosed", "x"]),
        ("a'b, c", ["a'b", "c"]),
    ],
)
def test_split_param_list(params, expected):
    assert split_param_list(params) == expected


@pytest.mark.parametrize(
    "prefix, unit, suffix, small",
    [
        ("x(", "'", "", 6_250),
        ("x(", "'\"", "", 3_125),
        ("x(", "a''", "'", 1_875),
        ("x(", "''", "", 3_125),
        ("x('", "a, ", "", 3_125),
        ("x('", "a''", "", 1_875),
        ("x(", "'a', ", "'", 1_875),
        ("x(", "', \"", "", 1_875),
        ("x(", "'a, '' ", "x", 1_250),
        ("x(", "''' , ", "", 1_875),
        ("x('", "''", "x, y", 3_125),
    ],
    ids=[
        "unclosed-run",
        "alternating-quotes",
        "doubled-then-closed",
        "doubled-run",
        "list-unclosed-before-commas",
        "list-doubled-never-closed",
        "list-quoted-values",
        "list-alternating-quotes",
        "list-doubled-inside-values",
        "list-odd-quote-runs",
        "list-text-after-doubled-run",
    ],
)
def test_hostile_quotes_split_in_linear_time(prefix, unit, suffix, small):
    # The cost may grow with the length of the text, not faster. A ratio, not a time, so a busy
    # machine that slows both runs alike does not fail it.
    def read(text):
        split_type_params(text)
        split_param_list(text[2:])
        read_enum_list(text[2:])
        read_enum_list(text[2:], "|,")

    assert_linear_growth(
        lambda n: prefix + unit * n + suffix, read, small=small, factor=8, rounds=2
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        ("'a, b', 'c'", ["a, b", "c"]),
        ("'O''Brien', 'x'", ["O'Brien", "x"]),
        ('"a, b", "say ""hi"""', ["a, b", 'say "hi"']),
        ("'Dr.', '>10000', 'a (b)'", ["Dr.", ">10000", "a (b)"]),
        ("IE, United Kingdom", ["IE", "United Kingdom"]),
        ("'a, b', United Kingdom", ["a, b", "United Kingdom"]),
        ("' a ', ''", [" a ", ""]),
        ("  'a'  ,  'b'  ", ["a", "b"]),
        ("'a',", ["a"]),
        # A quote that does not open a value is an ordinary character, as before.
        ("O'Brien, D'Arcy", ["O'Brien", "D'Arcy"]),
        ("'80s, '90s", ["'80s", "'90s"]),
        ("'a'b, c", ["'a'b", "c"]),
        ("'unclosed, x", ["'unclosed", "x"]),
        ("x 'a, b'", ["x 'a", "b'"]),
        # A quoted string may not hold a control character (the 0.7.7 pattern).
        ("'a" + TAB + "b', c", ["'a" + TAB + "b'", "c"]),
        ("", []),
        (" , ,", []),
    ],
)
def test_read_enum_list(text, expected):
    assert read_enum_list(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("A | B", ["A", "B"]),
        ("'a|b' | c", ["a|b", "c"]),
        ("'a, b' | 'c'", ["a, b", "c"]),
        ("a|b, c", ["a", "b", "c"]),
    ],
)
def test_read_enum_list_at_pipes_too(text, expected):
    assert read_enum_list(text, "|,") == expected


@pytest.mark.parametrize(
    "values, text",
    [
        (["base_fee", "usage"], "base_fee, usage"),
        (["base_fee", "fee, late", "O'Brien"], "'base_fee', 'fee, late', 'O''Brien'"),
        (["", "a"], "'', 'a'"),
        ([" a", "b"], "' a', 'b'"),
        (['"a"', "b"], "'\"a\"', 'b'"),
        (["'a", "b'"], "'''a', 'b'''"),
        (["O'Brien", "b"], "O'Brien, b"),
    ],
)
def test_write_enum_list_reads_back(values, text):
    assert write_enum_list(values) == text
    assert read_enum_list(text) == values


def test_any_list_without_a_control_character_reads_back():
    rng = random.Random(20261118)
    alphabet = ("a", "B", " ", ",", "|", "'", '"', "-")
    for _ in range(20000):
        values = [
            "".join(rng.choices(alphabet, k=rng.randint(0, 5))) for _ in range(rng.randint(1, 4))
        ]
        assert read_enum_list(write_enum_list(values)) == values, values


@pytest.mark.parametrize(
    "declared, expected",
    [
        ("enum('a (b)', 'c, d', 'O''Brien')", ("a (b)", "c, d", "O'Brien")),
        ("enum('IE', 'GB')", ("IE", "GB")),
        ("Enum('IE', 'GB')", ("IE", "GB")),
        ("ENUM( 'x'  ,'y' )", ("x", "y")),
        ('enum("say ""hi""", "a, b")', ('say "hi"', "a, b")),
        # A level keeps the text as written: its case and the spaces inside it.
        ("enum('a  B', ' c')", ("a  B", " c")),
        ("enum('')", ("",)),
        # An unquoted level is a word list, as the 0.7.7 type pattern writes it.
        ("enum(gold, in review)", ("gold", "in review")),
        ("enum(a-b_c 1, 'x')", ("a-b_c 1", "x")),
        ("enum('a', 'a')", ("a", "a")),
    ],
)
def test_read_type_enum_levels(declared, expected):
    assert read_type_enum_levels(declared) == expected


@pytest.mark.parametrize(
    "declared",
    [
        # Not an enum, or an enum that lists nothing.
        "string",
        "varchar(10)",
        "decimal(5,2)",
        "enum",
        "enum()",
        "enum(  )",
        # A list the 0.7.7 grammar refuses names no level: the schema reports it, not the lint.
        "enum('a' 'b')",
        "enum('a', )",
        "enum(, 'a')",
        "enum(a b!)",
        "enum('a" + TAB + "b')",
        "enum('a'",
        "enum('a', 'b') extra",
        "enum(enum('a'))",
        "xenum('a')",
        "enum ('a') (b)",
        "",
        None,
        42,
    ],
)
def test_a_type_that_lists_no_enum_level_reads_as_none(declared):
    assert read_type_enum_levels(declared) == ()


def test_an_enum_type_may_hold_a_space_before_the_list():
    assert read_type_enum_levels("enum ('a', 'b')") == ("a", "b")


def test_read_type_enum_levels_reads_each_level_back_from_what_write_enum_list_wrote():
    rng = random.Random(20261206)
    alphabet = ("a", "B", " ", ",", "(", ")", "'", '"', "-", "|")
    for _ in range(5000):
        values = [
            "".join(rng.choices(alphabet, k=rng.randint(0, 5))) for _ in range(rng.randint(1, 4))
        ]
        quoted = "enum(" + ", ".join("'" + v.replace("'", "''") + "'" for v in values) + ")"
        assert read_type_enum_levels(quoted) == tuple(values), values


@pytest.mark.parametrize(
    "prefix, unit, suffix, small",
    [
        ("enum(", "'a',", "'z')", 1_250),
        ("enum(", "'", ")", 2_500),
        ("enum(", "a ", ")", 1_250),
        ("enum('", "a''", "')", 1_250),
    ],
    ids=["many-levels", "quote-run", "unquoted-words", "doubled-quotes"],
)
def test_a_hostile_enum_type_reads_in_linear_time(prefix, unit, suffix, small):
    # The cost may grow with the length of the type, not faster. A ratio, not a time, so a busy
    # machine that slows both runs alike does not fail it.
    assert_linear_growth(
        lambda n: prefix + unit * n + suffix, read_type_enum_levels, small=small, rounds=2
    )


@pytest.mark.parametrize(
    "digits, significant_digits, number",
    [
        ("65535", 4, 10_000),
        ("65535", 12, 65_535),
        ("0000255", 12, 255),
        ("999999999999", 12, 999_999_999_999),
        ("9" * 13, 12, 10**12),
        ("9" * 100_000, 12, 10**12),
        ("", 12, 0),
    ],
)
def test_param_number_reads_as_many_digits_as_it_is_given_room_for(
    digits: str, significant_digits: int, number: int
):
    assert param_number(digits, significant_digits) == number
