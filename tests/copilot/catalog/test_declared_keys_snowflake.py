# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The keys a Snowflake table declares, read with ``SHOW PRIMARY KEYS`` and ``SHOW IMPORTED KEYS``.

The answers have the columns and the kinds of values of recorded ones, under other names. Snowflake
does not document ``SHOW IMPORTED KEYS``; the names of its columns are those in the test data of
Snowflake's JDBC driver, and fit the recorded values one by one. What a role gets that may not see
the other table was never measured, so fewer rows and an error are both tried. No connection is made.
"""

from __future__ import annotations

import datetime
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from fluid_build.copilot.catalog.credentials import SnowflakeCredentials
from fluid_build.copilot.catalog.snowflake import SnowflakeCatalogAdapter

pytestmark = pytest.mark.unit

_PRIMARY = (
    "created_on database_name schema_name table_name column_name key_sequence constraint_name"
    " rely comment"
).split()
_IMPORTED = (
    "created_on pk_database_name pk_schema_name pk_table_name pk_column_name fk_database_name"
    " fk_schema_name fk_table_name fk_column_name key_sequence update_rule delete_rule fk_name"
    " pk_name deferrability rely comment"
).split()


_CREATED = datetime.datetime(2026, 12, 23, 13, 41, tzinfo=datetime.timezone.utc)


def _imported(name: str, at: int, column: str, target: str, to_column: str) -> Tuple[Any, ...]:
    schema, _, table = target.rpartition(".")
    row: Dict[str, Any] = dict.fromkeys(_IMPORTED)
    row.update(
        created_on=_CREATED,
        fk_database_name="LIBRARY",
        fk_schema_name="LENDING",
        fk_table_name="LOANS",
        update_rule="NO ACTION",
        delete_rule="NO ACTION",
        pk_name="PK",
        deferrability="NOT DEFERRABLE",
        rely="false",
        pk_database_name="LIBRARY",
        pk_schema_name=schema or "LENDING",
        pk_table_name=table,
        pk_column_name=to_column,
        fk_column_name=column,
        key_sequence=at,
        fk_name=name,
    )
    return tuple(row[key] for key in _IMPORTED)


class _Cursor:
    """Answers each statement by what it asks for; a statement in ``refuse`` fails."""

    def __init__(
        self,
        imported: List[Tuple[Any, ...]],
        primary: Tuple[str, ...] = (),
        declared: Optional[int] = None,
        refuse: Tuple[str, ...] = (),
    ) -> None:
        self.imported, self.primary, self.refuse = imported, primary, refuse
        self.declared = len({row[_IMPORTED.index("fk_name")] for row in imported})
        if declared is not None:
            self.declared = declared
        self.asked: List[str] = []
        self.description: Any = None
        self._rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str, values: Any = None) -> None:
        self.asked.append(sql)
        self.description = None
        if any(part in sql for part in self.refuse):
            raise PermissionError("002003 (02000): does not exist or not authorized")
        if "KEY_COLUMN_USAGE" in sql:
            raise RuntimeError("002003 (42S02): Object 'KEY_COLUMN_USAGE' does not exist")
        if sql.startswith("SHOW PRIMARY KEYS"):
            self.description = [(name,) for name in _PRIMARY]
            order = list(enumerate(self.primary, 1))[::-1]
            table = (_CREATED, "LIBRARY", "LENDING", "BOOKS")
            self._rows = [(*table, column, at, "PK", "false", None) for at, column in order]
        elif sql.startswith("SHOW IMPORTED KEYS"):
            self.description = [(name,) for name in _IMPORTED]
            self._rows = self.imported
        elif "TABLE_CONSTRAINTS" in sql:
            self._rows = [(self.declared,)]
        elif "INFORMATION_SCHEMA.COLUMNS" in sql:
            self._rows = [(c, "TEXT", "YES", None, 1, None, None) for c in ("SHELF", "BOOK_NO")]
        else:
            self._rows = []

    def fetchone(self) -> Any:
        return (None, None, None)

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return self._rows

    def close(self) -> None:
        pass


def _table(monkeypatch: pytest.MonkeyPatch, cursor: _Cursor, name: str = "LOANS") -> Any:
    adapter = SnowflakeCatalogAdapter(
        credentials=SnowflakeCredentials(account="library", user="reader", auth_method="password")
    )

    class _Connection:
        def cursor(self) -> _Cursor:
            return cursor

    @contextmanager
    def connect() -> Iterator[Any]:
        yield _Connection()

    monkeypatch.setattr(adapter, "_connect", connect)
    return adapter.get_table(f"LIBRARY.LENDING.{name}")


COPY = [
    # The answer need not be in key order.
    _imported("FK_COPY", 2, "COPY_NO", "BOOKS", "BOOK_NO"),
    _imported("FK_COPY", 1, "PLACE", "BOOKS", "SHELF"),
]


def test_a_foreign_key_comes_with_its_columns_in_key_order(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _table(monkeypatch, _Cursor(COPY))

    (key,) = table.foreign_keys
    assert (key.constraint_name, key.to_table) == ("FK_COPY", "LIBRARY.LENDING.BOOKS")
    assert key.from_columns == ["PLACE", "COPY_NO"] and key.to_columns == ["SHELF", "BOOK_NO"]
    assert table.not_read == []


def test_two_keys_to_one_table_stay_two(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _imported("FK_READER", 1, "READER", "PEOPLE.READERS", "CARD"),
        _imported("FK_RETURNER", 1, "RETURNED_BY", "PEOPLE.READERS", "CARD"),
    ]

    keys = _table(monkeypatch, _Cursor(rows)).foreign_keys

    assert [(key.from_columns, key.to_table) for key in keys] == [
        (["READER"], "LIBRARY.PEOPLE.READERS"),
        (["RETURNED_BY"], "LIBRARY.PEOPLE.READERS"),
    ]


def test_the_primary_key_marks_its_columns_in_key_order(monkeypatch: pytest.MonkeyPatch) -> None:
    table = _table(monkeypatch, _Cursor([], primary=("SHELF", "BOOK_NO")), "BOOKS")

    assert table.primary_key_columns == ["SHELF", "BOOK_NO"]
    assert all(column.primary_key for column in table.columns)


def test_a_table_name_is_quoted(monkeypatch: pytest.MonkeyPatch) -> None:
    cursor = _Cursor([])
    _table(monkeypatch, cursor, 'loans"; DROP TABLE books; --')

    shown = [sql for sql in cursor.asked if sql.startswith("SHOW")]
    assert shown == [
        f'SHOW {kind} KEYS IN TABLE "LIBRARY"."LENDING"."loans""; DROP TABLE books; --"'
        for kind in ("PRIMARY", "IMPORTED")
    ]


@pytest.mark.parametrize(
    ("cursor", "kept", "missed"),
    [
        (_Cursor([]), 0, []),
        (_Cursor([], refuse=("SHOW IMPORTED",)), 0, ["foreign keys"]),
        (_Cursor([], refuse=("SHOW PRIMARY",)), 0, ["primary keys"]),
        (_Cursor([], refuse=("SHOW",)), 0, ["primary keys", "foreign keys"]),
        # Fewer keys than the table declares, and no error.
        (_Cursor([], declared=1), 0, ["foreign keys"]),
        (_Cursor(COPY, declared=2), 1, ["foreign keys"]),
        # Half of a key is no key.
        (_Cursor(COPY[:1]), 0, ["foreign keys"]),
        # Nobody can say whether the answer is whole.
        (_Cursor(COPY, refuse=("TABLE_CONSTRAINTS",)), 1, ["foreign keys"]),
    ],
    ids=["none", "refused", "primary", "both", "none shown", "one shown", "half", "not counted"],
)
def test_what_a_role_may_not_see_is_said(
    monkeypatch: pytest.MonkeyPatch, cursor: _Cursor, kept: int, missed: List[str]
) -> None:
    table = _table(monkeypatch, cursor)

    assert len(table.foreign_keys) == kept and table.not_read == missed


def test_a_target_the_role_may_not_name_is_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    row = list(_imported("FK_READER", 1, "READER", "READERS", "CARD"))
    row[_IMPORTED.index("pk_table_name")] = None

    table = _table(monkeypatch, _Cursor([tuple(row)]))

    assert table.foreign_keys == [] and table.not_read == ["foreign keys"]
