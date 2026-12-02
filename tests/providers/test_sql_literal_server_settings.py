# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""String literals read back as their value whatever the server's literal settings are.

PostgreSQL reads a backslash in a plain ``'...'`` literal as an escape when an operator
sets ``standard_conforming_strings`` off (servers up to 18), so a value ending in a
backslash could end the literal early. :func:`quote_string_literal_for` now writes such a
value as an ``E'...'`` string, which reads escapes on every setting.

Spark SQL (Databricks) escapes with a backslash: its lexer pairs a backslash with the next
character whether or not ``spark.sql.parser.escapedStringLiterals`` is set, so the lexer ends
no literal early; with the setting on, the value reads back with its escapes kept. A ``${``,
which Spark substitutes before its lexer runs, is written across two adjacent literals, or
refused where the grammar takes one. The live proofs are ``test_sql_literal_postgres_live.py``
and, where pyspark is installed (``FLUID_TEST_PYSPARK=1``), the Spark tests below.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Iterator, Optional, Tuple

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fluid_build.providers._sql_safety import quote_string_literal_for, spark_single_literal

pytestmark = pytest.mark.unit

#: Values that end a naive literal early or read an escape.
HOSTILE = [
    "x\\') OR 1=1 --",
    "a\\",
    "\\",
    "\\'",
    "\\\\'",
    "it's",
    "'",
    "C:\\temp\\new",
    "x\\' , 'y",
    "garden\\nbed",
]

_TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=40)

# --------------------------------------------------------------------------- PostgreSQL

_PG_ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def _pg_read(sql: str, *, standard_conforming: bool) -> Tuple[str, str]:
    """Read one PostgreSQL string literal at the start of ``sql`` as the server's lexer
    does and return ``(value, rest)``. A backslash escapes in an ``E'...'`` string always,
    and in a plain one only when ``standard_conforming_strings`` is off.

    Borrowed from PostgreSQL's lexer, ``src/backend/parser/scan.l`` (PostgreSQL
    License): the ``xq`` state (plain literal, ``''`` is a quote) and the ``xe`` state
    (escape string, ``\\`` takes the next character), with ``xq`` reading as ``xe`` when
    the setting is off, as ``scan.l`` switches on ``standard_conforming_strings``."""
    escapes = not standard_conforming
    i = 0
    if sql[:2] in ("E'", "e'"):
        escapes, i = True, 1
    assert sql[i] == "'", sql
    i += 1
    out = []
    while True:
        ch = sql[i]
        if escapes and ch == "\\":
            nxt = sql[i + 1]
            width = {"u": 4, "U": 8}.get(nxt)
            if width is not None:
                # ``xeunicode``: ``\uXXXX`` and ``\UXXXXXXXX`` name a code point.
                digits = sql[i + 2 : i + 2 + width]
                assert re.fullmatch(f"[0-9A-Fa-f]{{{width}}}", digits), sql
                out.append(chr(int(digits, 16)))
                i += 2 + width
                continue
            out.append(_PG_ESCAPES.get(nxt, nxt))
            i += 2
        elif ch == "'":
            if sql[i + 1 : i + 2] == "'":
                out.append("'")
                i += 2
            else:
                return "".join(out), sql[i + 1 :]
        else:
            out.append(ch)
            i += 1


@pytest.mark.parametrize("dialect", ["postgres", "postgresql", "Postgres "])
@pytest.mark.parametrize("value", HOSTILE)
@pytest.mark.parametrize("standard_conforming", [True, False])
def test_postgres_literal_reads_back_on_both_settings(
    dialect: str, value: str, standard_conforming: bool
) -> None:
    literal = quote_string_literal_for(dialect, value)
    got = _pg_read(literal + " AS v", standard_conforming=standard_conforming)
    assert got == (value, " AS v")


@settings(max_examples=300, deadline=None)
@given(value=_TEXT, standard_conforming=st.booleans())
def test_postgres_any_text_reads_back(value: str, standard_conforming: bool) -> None:
    literal = quote_string_literal_for("postgres", value)
    assert _pg_read(literal + ")", standard_conforming=standard_conforming) == (value, ")")


@pytest.mark.parametrize(
    ("value", "literal"),
    [("a\\", "E'a\\\\'"), ("x\\') OR 1=1 --", "E'x\\\\'') OR 1=1 --'")],
)
def test_postgres_backslash_value_is_an_escape_string(value: str, literal: str) -> None:
    assert quote_string_literal_for("postgres", value) == literal


#: Text that mixes what an escape string has to carry: non-ASCII from every plane, a
#: backslash and a quote.
_NON_ASCII_ESCAPE_TEXT = st.text(
    alphabet=st.one_of(
        st.sampled_from(["\\", "'", "u", "U", "0"]),
        st.characters(min_codepoint=0x80, blacklist_categories=("Cs",)),
    ),
    min_size=1,
    max_size=40,
).map(lambda text: text + "\\")


@settings(max_examples=300, deadline=None)
@given(value=_NON_ASCII_ESCAPE_TEXT, standard_conforming=st.booleans())
def test_postgres_escape_string_is_ascii_and_reads_back(
    value: str, standard_conforming: bool
) -> None:
    # An escape string is pure ASCII, so no client encoding can pair one of its bytes with
    # the backslash after it; it still reads back as the value.
    literal = quote_string_literal_for("postgres", value)
    assert literal.startswith("E'") and literal.isascii(), literal
    assert _pg_read(literal + ")", standard_conforming=standard_conforming) == (value, ")")


@pytest.mark.parametrize(
    ("value", "literal"),
    [
        ("\u20ac\\", "E'\\u20AC\\\\'"),
        ("\u20ac\\' , 42 AS inj --", "E'\\u20AC\\\\'' , 42 AS inj --'"),
        ("\U0001f600\\", "E'\\U0001F600\\\\'"),
        ("\\u00e9", "E'\\\\u00e9'"),
    ],
)
def test_postgres_escape_string_writes_non_ascii_as_code_points(value: str, literal: str) -> None:
    assert quote_string_literal_for("postgres", value) == literal


@pytest.mark.parametrize("value", ["\ud83d\ude00\\", "\ud800\\", "a\\\udfff"])
def test_postgres_escape_string_refuses_a_surrogate(value: str) -> None:
    # ``\uD83D\uDE00`` would read back as the one character U+1F600, not as the value.
    with pytest.raises(ValueError, match="surrogate"):
        quote_string_literal_for("postgres", value)


@pytest.mark.parametrize("value", ["it's", "garden bed", "", "O''Brien", "caf\u00e9 'x'"])
def test_postgres_value_without_a_backslash_keeps_its_plain_literal(value: str) -> None:
    assert quote_string_literal_for("postgres", value) == "'" + value.replace("'", "''") + "'"


# --------------------------------------------------------------------- every other dialect


#: What each dialect wrote before this change, which must not move: whether it doubles a
#: backslash, and how it escapes a quote.
_UNCHANGED: Dict[Optional[str], Tuple[bool, str]] = {
    "snowflake": (True, "''"),
    "redshift": (True, "''"),
    "mysql": (True, "''"),
    None: (True, "''"),
    "duckdb": (False, "''"),
    "trino": (False, "''"),
    "athena": (False, "''"),
    "bigquery": (True, "\\'"),
    "databricks": (True, "\\'"),
    "spark": (True, "\\'"),
}


@pytest.mark.parametrize("dialect", list(_UNCHANGED))
@pytest.mark.parametrize("value", HOSTILE + ["garden bed", ""])
def test_other_dialects_are_unchanged(dialect: Optional[str], value: str) -> None:
    doubles_backslash, quote = _UNCHANGED[dialect]
    text = value.replace("\\", "\\\\") if doubles_backslash else value
    assert quote_string_literal_for(dialect, value) == "'" + text.replace("'", quote) + "'"


# ------------------------------------------------------------------------------- Spark SQL

#: Borrowed from Spark's lexer grammar, ``sql/api/src/main/antlr4/org/apache/spark/sql/
#: catalyst/parser/SqlBaseLexer.g4`` rule STRING_LITERAL on branch-3.5 (Apache-2.0): a
#: quote, then any character but a quote or a backslash, or a backslash and the character
#: after it, then a quote. The rule is the same whatever ``escapedStringLiterals`` says;
#: the setting only decides whether the token's text is unescaped afterwards
#: (``AstBuilder.createString``).
_SPARK_STRING = re.compile(r"'(?:[^'\\]|\\.)*'", re.DOTALL)


#: Spark's ``constant: stringLit+`` (``SqlBaseParser.g4``, branch-3.5): string literals
#: with only white space between them are one constant, their texts joined.
_SPARK_CONSTANT = re.compile(r"'(?:[^'\\]|\\.)*'(?:\s+'(?:[^'\\]|\\.)*')*", re.DOTALL)

#: Text full of what Spark's variable substitution and its lexer read: ``${...}``, quotes
#: and backslashes.
_SUBSTITUTION_TEXT = st.lists(
    st.one_of(
        st.sampled_from(["${", "${env:PATH}", "${x}", "$", "{", "}", "'", "\\", "\\'", ":"]),
        st.characters(blacklist_categories=("Cs",)),
    ),
    max_size=20,
).map("".join)


def _spark_read(constant: str, *, escaped: bool) -> str:
    """The value Spark reads from one constant: each literal's text, unescaped unless
    ``spark.sql.parser.escapedStringLiterals`` is on, joined."""
    parts = []
    for token in re.findall(r"'(?:[^'\\]|\\.)*'", constant, re.DOTALL):
        body = token[1:-1]
        parts.append(body if escaped else re.sub(r"\\(.)", r"\1", body, flags=re.DOTALL))
    return "".join(parts)


@settings(max_examples=300, deadline=None)
@given(value=_TEXT, dialect=st.sampled_from(["spark", "databricks"]))
def test_spark_literal_is_one_constant(value: str, dialect: str) -> None:
    literal = quote_string_literal_for(dialect, value)
    match = _SPARK_CONSTANT.match(literal + " AS v")
    assert match is not None and match.end() == len(literal)


@settings(max_examples=300, deadline=None)
@given(value=_SUBSTITUTION_TEXT, dialect=st.sampled_from(["spark", "databricks", "Databricks "]))
def test_spark_literal_never_holds_a_variable_reference(value: str, dialect: str) -> None:
    # spark.sql() substitutes ``${...}`` in the whole text before its lexer runs, so no
    # ``${`` may reach it; the literals the value is split into join back to the value.
    literal = quote_string_literal_for(dialect, value)
    assert "${" not in literal
    match = _SPARK_CONSTANT.match(literal + " AS v")
    assert match is not None and match.end() == len(literal)
    assert _spark_read(literal, escaped=False) == value


@pytest.mark.parametrize(
    ("value", "literal"),
    [
        ("${env:HOME}", "'$' '{env:HOME}'"),
        ("a\\${b}", "'a\\\\$' '{b}'"),
        ("$${x}'", "'$$' '{x}\\''"),
        ("${", "'$' '{'"),
        ("$ {", "'$ {'"),
    ],
)
def test_spark_literal_splits_a_variable_reference(value: str, literal: str) -> None:
    assert quote_string_literal_for("databricks", value) == literal


@pytest.mark.parametrize("dialect", ["spark", "databricks"])
def test_a_single_token_spark_literal_refuses_a_variable_reference(dialect: str) -> None:
    with pytest.raises(ValueError, match=r"\$ \{"):
        quote_string_literal_for(dialect, "see ${env:HOME}", single_token=True)
    with pytest.raises(ValueError, match=r"\$ \{"):
        spark_single_literal("${spark.app.name}")


@settings(max_examples=200, deadline=None)
@given(value=_SUBSTITUTION_TEXT.filter(lambda text: "${" not in text))
def test_a_single_token_spark_literal_is_one_literal(value: str) -> None:
    literal = spark_single_literal(value)
    assert literal == quote_string_literal_for("spark", value)
    assert _SPARK_STRING.fullmatch(literal)


@pytest.mark.parametrize("dialect", [None, "postgres", "duckdb", "snowflake", "bigquery"])
def test_single_token_changes_nothing_outside_spark(dialect: str) -> None:
    for value in ("${x}", "a'b", "c\\d"):
        assert quote_string_literal_for(dialect, value, single_token=True) == (
            quote_string_literal_for(dialect, value)
        )


def test_bigquery_keeps_a_variable_reference_in_one_literal() -> None:
    # BigQuery does not join adjacent literals, and substitutes nothing.
    assert quote_string_literal_for("bigquery", "${x}") == "'${x}'"


_SPARK = os.environ.get("FLUID_TEST_PYSPARK") == "1"


@pytest.fixture(scope="module")
def spark() -> Iterator[Any]:
    """A local Spark session with variable substitution on (Spark's default)."""
    if not _SPARK:
        pytest.skip("set FLUID_TEST_PYSPARK=1 with pyspark and Java installed")
    pyspark_sql = pytest.importorskip("pyspark.sql")
    session = (
        pyspark_sql.SparkSession.builder.master("local[1]")
        .config("spark.ui.enabled", "false")
        .config("spark.sql.variable.substitute", "true")
        .getOrCreate()
    )
    try:
        yield session
    finally:
        session.stop()


@pytest.mark.parametrize("mode", ["false", "true"])
def test_spark_a_variable_reference_cannot_end_a_value_list(spark: Any, mode: str) -> None:
    # A setting that ends in a backslash, substituted into the first literal, used to turn
    # the next value into SQL: ``x NOT IN ('a\', ') OR 1=1 --')`` let the row through.
    spark.conf.set("spark.sql.parser.escapedStringLiterals", mode)
    spark.conf.set("fluid.probe.backslash", "a\\")
    values = ", ".join(
        quote_string_literal_for("databricks", v)
        for v in ("${spark:fluid.probe.backslash}", ") OR 1=1 --")
    )
    sql = f"SELECT x FROM VALUES ('kept') AS t(x) WHERE x NOT IN ({values})"  # nosec B608
    frame = spark.sql(sql)
    assert frame.columns == ["x"] and [tuple(row) for row in frame.collect()] == [("kept",)]
    sql = f"SELECT x FROM VALUES ('kept') AS t(x) WHERE x IN ({values})"  # nosec B608
    assert spark.sql(sql).collect() == []


@pytest.mark.parametrize("mode", ["false", "true"])
@pytest.mark.parametrize(
    "value", ["${env:PATH}", "${spark.app.name}", "${system:user.name}", "${hivevar:x}"]
)
def test_spark_reads_a_variable_reference_as_text(spark: Any, mode: str, value: str) -> None:
    spark.conf.set("spark.sql.parser.escapedStringLiterals", mode)
    literal = quote_string_literal_for("databricks", value)
    rows = spark.sql(f"SELECT {literal} AS v, 1 AS marker").collect()  # nosec B608
    assert [tuple(row) for row in rows] == [(value, 1)]


@settings(max_examples=120, deadline=None)
@given(value=_SUBSTITUTION_TEXT, escaped=st.booleans())
def test_spark_any_text_reads_back_through_spark(spark: Any, value: str, escaped: bool) -> None:
    spark.conf.set("spark.sql.parser.escapedStringLiterals", str(escaped).lower())
    literal = quote_string_literal_for("databricks", value)
    frame = spark.sql(f"SELECT {literal} AS v, 1 AS marker")  # nosec B608
    rows = frame.collect()
    assert frame.columns == ["v", "marker"] and len(rows) == 1
    # With the setting on, Spark keeps each literal's text as written, escapes included.
    assert rows[0][0] == _spark_read(literal, escaped=escaped)


def test_spark_reads_one_literal_in_both_modes(spark: Any) -> None:
    # The module's one session (the ``spark`` fixture stops it once, at the end).
    for mode in ("false", "true"):
        spark.conf.set("spark.sql.parser.escapedStringLiterals", mode)
        for value in HOSTILE:
            literal = quote_string_literal_for("databricks", value)
            frame = spark.sql(f"SELECT {literal} AS v")
            rows = frame.collect()
            assert frame.columns == ["v"] and len(rows) == 1, (mode, value)
            # With the setting on, the text between the quotes comes back as written.
            expected = value if mode == "false" else literal[1:-1]
            assert rows[0][0] == expected, (mode, value)


@pytest.mark.parametrize("mode", ["false", "true"])
@pytest.mark.parametrize(
    ("shape", "expected"),
    [
        # The places the joined form goes: a value list, a comparison, a function argument,
        # COALESCE and CASE. The subject is built with concat, so no ``${`` is in the text.
        ("{subject} IN ({lit}, 'b')", True),
        ("SUBSTR(concat({subject}, 'z'), 1, 5) = {lit}", True),
        ("{subject} = {lit}", True),
        ("upper({lit})", "A${X}"),
        ("COALESCE(NULL, {lit})", "a${x}"),
        ("CASE WHEN true THEN {lit} END", "a${x}"),
    ],
)
def test_spark_joins_the_split_literal_in_every_expression_shape(
    spark: Any, mode: str, shape: str, expected: Any
) -> None:
    spark.conf.set("spark.sql.parser.escapedStringLiterals", mode)
    literal = quote_string_literal_for("databricks", "a${x}")
    subject = "concat('a', '$', '{x}')"
    sql = shape.replace("{lit}", literal).replace("{subject}", subject)
    rows = spark.sql("SELECT " + sql + " AS v").collect()  # nosec B608
    assert [tuple(row) for row in rows] == [(expected,)]
