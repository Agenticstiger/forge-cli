# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A statement is read only when the parser reads its text back as the same text.

DuckDB 2.x runs each statement by parsing its text again, and a relation reads it again later.
The part of the parser that turns a Unicode space or a format character into a plain space starts
fresh each time, with its own idea of where a string or a comment ends (it knows ``'``, ``"``,
dollar quotes and ``--``, not ``/* */`` or the backslash escapes of an E string). A text that
reads back as itself reads back as itself every time, so what the checks read is what runs.
"""

from __future__ import annotations

from typing import Any

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    _refuse_unstable_text,
    secure_duckdb_connect,
)

HIDDEN = ["​", "⁠", "﻿", " "]

UNSTABLE = [
    "SELECT 1 AS a /* ' */; SELECT 1 AS b,{c}current_setting('threads') AS t",
    "SELECT 1 AS a, E'\\'' AS e; SELECT 1 AS b,{c}current_setting('threads') AS t",
    "SELECT 1 AS a /* ' */; SELECT 1 AS b,{c}query('SELECT 7') AS t",
]

STILL_RUNS = [
    "SELECT 1 AS a /* it's */; SELECT 2 AS b",
    "SELECT 1 AS a; SELECT 'x{c}y' AS s",
    'SELECT 1 AS a; SELECT 1 AS "p{c}q"',
    "SELECT 1 AS a; SELECT 2 AS b; -- done",
    "SELECT 1 AS a -- it's\n; SELECT 2 AS b",
]


@pytest.mark.parametrize("character", HIDDEN)
@pytest.mark.parametrize("template", UNSTABLE)
def test_a_text_the_parser_reads_differently_the_second_time_never_runs(
    character: str, template: str
) -> None:
    sql = template.format(c=character)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        # Refused by the guard, or an error of this DuckDB's parse of the whole text: never run.
        with pytest.raises((DuckDBSandboxError, duckdb.Error)):
            query_relation(con, sql)
    finally:
        con.close()


@pytest.mark.parametrize("character", HIDDEN)
@pytest.mark.parametrize("template", STILL_RUNS)
def test_a_text_that_reads_back_as_itself_still_runs(character: str, template: str) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert query_relation(con, template.format(c=character)).fetchall()
    finally:
        con.close()


class _Statement:
    def __init__(self, text: str) -> None:
        self.query = text


class _Reader:
    """A connection whose parser reads a text back as ``answer`` (a list of texts)."""

    def __init__(self, answer: Any) -> None:
        self._answer = answer

    def extract_statements(self, text: str):
        if isinstance(self._answer, Exception):
            raise self._answer
        return [_Statement(t) for t in self._answer]


def test_a_text_that_reads_back_as_itself_is_let_through() -> None:
    _refuse_unstable_text(_Reader(["SELECT 1"]), "SELECT 1")
    _refuse_unstable_text(_Reader([" SELECT 1 "]), "SELECT 1")  # white space around it is not text


@pytest.mark.parametrize(
    "answer",
    [["SELECT 2"], ["SELECT 1", "SELECT 2"], [], duckdb.ParserException("no")],
)
def test_a_text_whose_second_reading_differs_is_refused(answer: Any) -> None:
    with pytest.raises(DuckDBSandboxError, match="differently the second time"):
        _refuse_unstable_text(_Reader(answer), "SELECT 1")
