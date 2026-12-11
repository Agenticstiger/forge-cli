# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The checks on the names a statement uses read what the parser read, not the raw text.

DuckDB's tokenizer joins a word to the name after it when a Unicode space or an invisible format
character lies between them (``SELECT<NBSP>current_setting``), and keeps such a character at the
start of the next token, so a name read from the raw text no longer matches the name it spells.
The parser's own text of a statement (``extract_statements()[i].query``) has a plain space there,
and a string or a quoted name keeps what it holds. The checks read that text.
"""

from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    _refuse_file_writing_statements,
    secure_duckdb_connect,
)

SPACE_LIKE = [
    " ",  # no-break space
    " ",  # em space
    " ",  # narrow no-break space
    " ",  # medium mathematical space
    "　",  # ideographic space
    "​",  # zero-width space
    "⁠",  # word joiner
    "﻿",  # byte order mark
]

JOINED_NAMES = [
    "SELECT{c}current_setting('threads')",
    "SELECT * FROM{c}query('SELECT 7')",
    "SELECT * FROM{c}duckdb_secrets()",
    "SELECT{c}* FROM which_secret('s3://b/k', 's3')",
    "SELECT * FROM{c}load_aws_credentials()",
    "{c}SHOW http_proxy",
    "SELECT 1 UNION ALL{c}SHOW threads",
    "SELECT $$'$$ FROM{c}load_aws_credentials(); SELECT{c}current_setting('x') FROM (SELECT $$'$$)",
    "SELECT $t$'$t$ FROM{c}duckdb_secrets(); SELECT{c}current_setting('x')",
    "/* /* */ ` */ SELECT{c}current_setting('threads'); /* ` */",
]

STILL_RUNS = [
    "SELECT '{c}' AS a",
    'SELECT 1 AS "a{c}b"',
    "SELECT 1 -- note {c}",
    "SELECT 1 /* note {c} */",
    "SELECT $${c}$$ AS a",
    "SELECT E'a{c}b' AS a",
    "{c}SELECT 1 AS a",
]


@pytest.mark.parametrize("character", SPACE_LIKE)
@pytest.mark.parametrize("template", JOINED_NAMES)
def test_a_space_that_joins_a_word_to_a_refused_name_never_runs(
    character: str, template: str
) -> None:
    sql = template.format(c=character)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        # Refused here, or not parsed by this DuckDB (UNION ALL SHOW is no query on 1.5).
        with pytest.raises((DuckDBSandboxError, duckdb.ParserException)):
            query_relation(con, sql)
    finally:
        con.close()


@pytest.mark.parametrize("character", SPACE_LIKE)
@pytest.mark.parametrize("template", STILL_RUNS)
def test_a_space_in_a_string_a_quoted_name_a_comment_or_before_the_statement_still_runs(
    character: str, template: str
) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert len(query_relation(con, template.format(c=character)).fetchall()) == 1
    finally:
        con.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 AS می‌خواهم",
        "SELECT 1 AS a­b",
        "SELECT '\U0001f469‍\U0001f4bb' AS e",
        "﻿SELECT 1 AS bom",
    ],
)
def test_valid_sql_with_a_format_character_in_a_word_or_a_leading_mark_still_runs(
    sql: str,
) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert len(query_relation(con, sql).fetchall()) == 1
    finally:
        con.close()


class _UnreadableStatement:
    """A statement as DuckDB 1.5.0 gives one for what a PIVOT is rewritten into."""

    type = type("Kind", (), {"name": "SELECT"})()

    @property
    def query(self) -> str:
        raise IndexError("no text")


class _ConnectionOf:
    def __init__(self, *statements: object) -> None:
        self._statements = list(statements)

    def extract_statements(self, sql: str):
        return self._statements


@pytest.mark.parametrize("character", SPACE_LIKE)
def test_a_statement_with_no_text_and_a_space_like_character_in_the_input_is_refused(
    character: str,
) -> None:
    sql = f"SELECT{character}current_setting('threads')"
    with pytest.raises(DuckDBSandboxError):
        _refuse_file_writing_statements(_ConnectionOf(_UnreadableStatement()), sql)


def test_a_statement_with_no_text_is_read_from_the_raw_input_when_it_has_no_such_character() -> (
    None
):
    _refuse_file_writing_statements(_ConnectionOf(_UnreadableStatement()), "SELECT 1")
    with pytest.raises(DuckDBSandboxError):
        _refuse_file_writing_statements(
            _ConnectionOf(_UnreadableStatement()), "SELECT current_setting('threads')"
        )
