# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""String literals read back as their value whatever the server's literal settings are.

PostgreSQL reads a backslash in a plain ``'...'`` literal as an escape when an operator
sets ``standard_conforming_strings`` off (servers up to 18), so a value ending in a
backslash could end the literal early. :func:`quote_string_literal_for` now writes such a
value as an ``E'...'`` string, which reads escapes on every setting.

Spark SQL (Databricks) keeps its form: its lexer pairs a backslash with the next character
whether or not ``spark.sql.parser.escapedStringLiterals`` is set, so the lexer ends no
literal early; with the setting on, the value reads back with its escapes kept. The live
proofs are ``test_sql_literal_postgres_live.py`` and, where pyspark is installed,
:func:`test_spark_reads_one_literal_in_both_modes` below.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Optional, Tuple

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fluid_build.providers._sql_safety import quote_string_literal_for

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


@settings(max_examples=300, deadline=None)
@given(value=_TEXT, dialect=st.sampled_from(["spark", "databricks"]))
def test_spark_literal_is_one_token(value: str, dialect: str) -> None:
    literal = quote_string_literal_for(dialect, value)
    match = _SPARK_STRING.match(literal + " AS v")
    assert match is not None and match.end() == len(literal)


_SPARK = os.environ.get("FLUID_TEST_PYSPARK") == "1"


@pytest.mark.skipif(not _SPARK, reason="set FLUID_TEST_PYSPARK=1 with pyspark and Java installed")
def test_spark_reads_one_literal_in_both_modes() -> None:
    pyspark_sql = pytest.importorskip("pyspark.sql")
    spark = (
        pyspark_sql.SparkSession.builder.master("local[1]")
        .config("spark.ui.enabled", "false")
        .getOrCreate()
    )
    try:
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
    finally:
        spark.stop()
