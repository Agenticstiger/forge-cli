# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``judge_rules`` says what a connection lacks, before it runs a query."""

from __future__ import annotations

from typing import Any, List

import pytest

from fluid_build.data_rules import _judge as judge
from tests.data_rules.test_judge_table_of import garden


class _NoFetch:
    def __init__(self) -> None:
        self.ran: List[str] = []

    def execute(self, sql: str) -> None:
        self.ran.append(sql)


class _NoExecute:
    def fetchall(self) -> list:
        return []


class _Cursor:
    def __init__(self) -> None:
        self.closed = False

    def execute(self, sql: str) -> None:  # pragma: no cover - must not run
        raise AssertionError("a query ran")

    def close(self) -> None:
        self.closed = True


class _CursorWithoutFetch:
    def __init__(self) -> None:
        self.opened = _Cursor()

    def cursor(self) -> Any:
        return self.opened


@pytest.mark.parametrize(
    ("connection", "lacks"),
    [(_NoFetch(), "fetchall"), (_NoExecute(), "execute"), (_CursorWithoutFetch(), "fetchall")],
)
def test_a_connection_without_the_methods_is_refused_by_name_before_any_query(
    connection: Any, lacks: str
) -> None:
    with pytest.raises(TypeError) as caught:
        judge.judge_rules(
            connection,
            garden(),
            dialect="duckdb",
            table_of={"beds": '"b"', "plots": '"p"'},
        )
    assert lacks in str(caught.value) and "No query was run" in str(caught.value)
    assert getattr(connection, "ran", []) == []


def test_the_cursor_that_was_opened_is_closed_when_it_is_refused() -> None:
    connection = _CursorWithoutFetch()
    with pytest.raises(TypeError):
        judge.judge_rules(
            connection, garden(), dialect="duckdb", table_of={"beds": '"b"', "plots": '"p"'}
        )
    assert connection.opened.closed is True


def test_the_docstring_names_the_sqlite3_requirement() -> None:
    assert "sqlite3" in (judge.judge_rules.__doc__ or "")
    assert "regexp_matches" in (judge.judge_rules.__doc__ or "")
