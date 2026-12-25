# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The keys a BigQuery dataset declares, read by the adapter's own SQL.

DuckDB answers the queries from tables with the columns that Google documents for the three views
(https://docs.cloud.google.com/bigquery/docs/information-schema-key-column-usage and its
neighbours), filled as BigQuery fills them: CONSTRAINT_COLUMN_USAGE names the referenced columns of
a foreign key and gives them no order. No request leaves the process.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.copilot.catalog.bigquery import BigQueryCatalogAdapter

duckdb = pytest.importorskip("duckdb")
pytestmark = pytest.mark.unit

#: One key: its table, name and columns; for a foreign key also the target's table and columns.
Key = Tuple[str, str, Sequence[str], Optional[str], Sequence[str]]


class _Client:
    """A BigQuery client over a dataset ``library.lending`` that declares ``keys``."""

    def __init__(self, *keys: Key, refuse: str = "") -> None:
        self._refuse = refuse
        self._db = duckdb.connect()
        self._db.execute(
            "CREATE TABLE TABLE_CONSTRAINTS (constraint_name TEXT, table_name TEXT,"
            " constraint_type TEXT);"
            "CREATE TABLE KEY_COLUMN_USAGE (constraint_name TEXT, table_schema TEXT,"
            " table_name TEXT, column_name TEXT, ordinal_position BIGINT,"
            " position_in_unique_constraint BIGINT);"
            "CREATE TABLE CONSTRAINT_COLUMN_USAGE (table_catalog TEXT, table_schema TEXT,"
            " table_name TEXT, column_name TEXT, constraint_name TEXT)"
        )
        primary = {table: columns for table, _, columns, target, _ in keys if target is None}
        for table, name, columns, target, to_columns in keys:
            kind = "PRIMARY KEY" if target is None else "FOREIGN KEY"
            self._add("TABLE_CONSTRAINTS", name, table, kind)
            for at, column in enumerate(columns, 1):
                pointed = None
                if target is not None:
                    order = primary.get(target, to_columns)
                    pointed = list(order).index(to_columns[at - 1]) + 1
                self._add("KEY_COLUMN_USAGE", name, "lending", table, column, at, pointed)
            # The view's own order says nothing: here it is the alphabet backwards.
            schema, _, short = (target or table).rpartition(".")
            for column in sorted(to_columns or columns, reverse=True):
                self._add(
                    "CONSTRAINT_COLUMN_USAGE", "library", schema or "lending", short, column, name
                )

    def _add(self, view: str, *row: Any) -> None:
        self._db.execute(f"INSERT INTO {view} VALUES ({', '.join('?' * len(row))})", list(row))

    def get_table(self, fqn: str) -> Any:
        return SimpleNamespace(
            schema=[],
            time_partitioning=None,
            range_partitioning=None,
            clustering_fields=None,
            description=None,
            labels={},
            modified=None,
        )

    def query(self, sql: str) -> Any:
        if self._refuse and self._refuse in sql:
            raise PermissionError("Access Denied: bigquery.tables.get")
        sql = sql.replace("`library`.`lending`.INFORMATION_SCHEMA.", "")
        assert "`" not in sql and not re.search(r"INFORMATION_SCHEMA", sql)
        found = self._db.execute(sql)
        names = [column[0] for column in found.description]
        rows = [dict(zip(names, row, strict=True)) for row in found.fetchall()]
        return SimpleNamespace(result=lambda: rows)


def _read(client: _Client, table: str = "loans") -> Any:
    adapter = BigQueryCatalogAdapter.__new__(BigQueryCatalogAdapter)
    missed: List[str] = []
    keys = adapter._fetch_foreign_keys(client, "`library`", "`lending`", table, missed)
    return {key.constraint_name: key for key in keys}, missed


def _pairs(key: Any) -> Dict[str, str]:
    return dict(zip(key.from_columns, key.to_columns, strict=True))


BOOKS: Key = ("books", "books.pk$", ["shelf", "book_no"], None, [])
READERS: Key = ("readers", "readers.pk$", ["card"], None, [])


def test_a_key_of_two_columns_is_two_pairs() -> None:
    fk: Key = ("loans", "loans.copy", ["place", "copy_no"], "books", ["shelf", "book_no"])

    keys, missed = _read(_Client(BOOKS, fk))

    assert _pairs(keys["loans.copy"]) == {"place": "shelf", "copy_no": "book_no"}
    assert len(keys["loans.copy"].from_columns) == 2
    assert keys["loans.copy"].to_table == "library.lending.books" and missed == []


def test_the_pairs_follow_the_position_and_not_the_order_written() -> None:
    fk: Key = ("loans", "loans.copy", ["copy_no", "place"], "books", ["book_no", "shelf"])

    keys, _ = _read(_Client(BOOKS, fk))

    assert _pairs(keys["loans.copy"]) == {"place": "shelf", "copy_no": "book_no"}


def test_two_keys_to_one_table_stay_two() -> None:
    lent: Key = ("loans", "loans.reader", ["reader"], "readers", ["card"])
    back: Key = ("loans", "loans.returner", ["returned_by"], "readers", ["card"])

    keys, _ = _read(_Client(READERS, lent, back))

    assert {name: _pairs(key) for name, key in keys.items()} == {
        "loans.reader": {"reader": "card"},
        "loans.returner": {"returned_by": "card"},
    }


def test_the_keys_of_another_table_are_not_read() -> None:
    other: Key = ("fines", "fines.reader", ["reader"], "readers", ["card"])
    assert _read(_Client(READERS, other)) == ({}, [])


def test_a_target_in_another_dataset() -> None:
    one: Key = ("loans", "loans.reader", ["reader"], "people.readers", ["card"])
    two: Key = ("loans", "loans.copy", ["place", "copy_no"], "stock.books", ["shelf", "book_no"])

    keys, missed = _read(_Client(one, two))

    # One column can point at one only. Of two, nothing here says which is which.
    assert set(keys) == {"loans.reader"} and _pairs(keys["loans.reader"]) == {"reader": "card"}
    assert keys["loans.reader"].to_table == "library.people.readers"
    assert missed == ["foreign keys"]


def test_a_key_whose_target_is_not_shown_is_noted() -> None:
    fk: Key = ("loans", "loans.reader", ["reader"], "readers", ["card"])
    client = _Client(READERS, fk)
    client._db.execute("DELETE FROM CONSTRAINT_COLUMN_USAGE")
    assert _read(client) == ({}, ["foreign keys"])


@pytest.mark.parametrize(
    ("refuse", "missed"),
    [("", []), ("'FOREIGN KEY'", ["foreign keys"]), ("'PRIMARY KEY'", ["primary keys"])],
)
def test_a_refused_read_is_told_from_a_table_without_keys(
    monkeypatch: pytest.MonkeyPatch, refuse: str, missed: List[str]
) -> None:
    adapter = BigQueryCatalogAdapter.__new__(BigQueryCatalogAdapter)
    client = _Client(refuse=refuse)
    monkeypatch.setattr(adapter, "_client", lambda: client, raising=False)
    table = adapter.get_table("library.lending.loans")

    assert table.foreign_keys == [] and table.not_read == missed
