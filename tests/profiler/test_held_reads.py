# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A file's records are held in DuckDB and brought into Python one column at a time, when asked.

The values a held column gives are the ones the whole read used to give, in the read's order,
and a read that cannot be read is refused as before.
"""

from __future__ import annotations

import dataclasses
import gc
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.profiler import disclosure, sources  # noqa: E402


@pytest.fixture
def parquet(tmp_path):
    path = tmp_path / "plants.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT * FROM (VALUES "
            "(3, 'fern', DATE '2024-02-29', TIMESTAMP '2024-01-01 10:00:00.250', 1.50::DECIMAL(6,2)),"
            "(1, 'moss', NULL, NULL, NULL),"
            "(2, 'ivy', DATE '2023-12-31', TIMESTAMP '2023-06-30 23:59:59', -0.25::DECIMAL(6,2))"
            ") AS t(plant_id, name, planted, watered, height)) "
            f"TO '{path}' (FORMAT parquet)"
        )
    finally:
        con.close()
    return path


def test_a_held_read_gives_each_column_as_the_whole_read_did(parquet):
    read = sources.read_columns(str(parquet), ["plant_id", "name", "planted", "watered", "height"])
    assert isinstance(read.values, sources.HeldColumns)
    assert read.row_count == 3
    assert list(read.values) == ["plant_id", "name", "planted", "watered", "height"]
    assert not any(read.values.in_python(name) for name in read.values)
    assert read.values["plant_id"] == [3, 1, 2]  # the file's order
    assert read.values["name"] == ["fern", "moss", "ivy"]
    assert read.values["planted"] == ["2024-02-29T00:00:00.000Z", None, "2023-12-31T00:00:00.000Z"]
    assert read.values["watered"] == ["2024-01-01T10:00:00.250Z", None, "2023-06-30T23:59:59.000Z"]
    assert read.values["height"] == [Decimal("1.50"), None, Decimal("-0.25")]
    assert read.values.in_python("name") and read.values["name"] is read.values["name"]
    assert read.values.types["height"] == "DECIMAL(6,2)"


def test_only_the_columns_asked_for_are_held(parquet):
    read = sources.read_columns(str(parquet), ["name"])
    assert list(read.values) == ["name"]
    with pytest.raises(KeyError):
        read.values["plant_id"]


def test_a_conversion_applies_as_a_column_comes_into_python(parquet):
    read = sources.read_columns(str(parquet), ["plant_id", "name"])
    shouted = read.values.converting({"name": str.upper})
    assert shouted["name"] == ["FERN", "MOSS", "IVY"]
    assert shouted.converts("name") and not shouted.converts("plant_id")
    assert read.values["name"] == ["fern", "moss", "ivy"]  # the view it came from is unchanged


def test_a_view_keeps_the_records_after_the_read_is_gone(parquet):
    view = sources.read_columns(str(parquet), ["plant_id"]).values.converting({})
    gc.collect()
    assert view["plant_id"] == [3, 1, 2]


def test_an_infinite_date_is_refused_naming_its_column(tmp_path):
    path = tmp_path / "frost.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT * FROM (VALUES (DATE '2024-01-01', 'infinity'::DATE), "
            "(DATE 'infinity', DATE '2024-01-02')) AS t(first_frost, last_frost)) "
            f"TO '{path}' (FORMAT parquet)"
        )
    finally:
        con.close()
    with pytest.raises(sources.SourceError, match="'last_frost' holds an infinite date"):
        sources.read_columns(str(path), ["first_frost", "last_frost"])


@pytest.mark.parametrize(
    "values",
    [
        [],
        [0, 0, 0],
        [5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5],
        [1, 2] * 8,
        list(range(-20, 21)),
        [1000] + [1] * 30,
        [400, 300] + [1] * 30,
        [Fraction(1, 3), Fraction(2, 7), Fraction(5, 2)] * 6,
    ],
)
def test_a_sum_checked_by_its_shape_decides_as_by_its_values(values):
    rule = disclosure.DisclosureRule("test", 10, False, 5, 2, "0.90", "0.10")
    _, scaled = disclosure._on_common_scale(values)
    by_shape = disclosure.check_sum_shape(disclosure.sum_shape(scaled, rule), rule)
    assert by_shape == disclosure.check_sum(values, rule)
    # and on any positive multiple of the contributions
    tripled = disclosure.check_sum_shape(disclosure.sum_shape([3 * v for v in scaled], rule), rule)
    assert tripled == by_shape


@pytest.mark.parametrize("named", ["rowid", "RowID"])
def test_a_column_named_rowid_keeps_every_record_in_line(tmp_path, named):
    """A source column named like DuckDB's row number does not reorder what is read."""
    path = tmp_path / "beds.parquet"
    con = duckdb.connect(config={"threads": 2})
    try:
        con.execute(
            f'COPY (SELECT i % 3 AS "{named}", i AS a, i AS b FROM range(300000) t(i)) '
            f"TO '{path}' (FORMAT parquet, ROW_GROUP_SIZE 10000)"
        )
    finally:
        con.close()
    read = sources.read_columns(str(path), [named, "a", "b"])
    assert read.values["a"] == list(range(300000))
    assert read.values["b"] == read.values["a"]
    assert read.values[named] == [i % 3 for i in range(300000)]


def test_a_held_query_that_fails_names_its_class_never_its_text(parquet):
    read = sources.read_columns(str(parquet), ["name"])
    column = read.values.sql("name")
    with pytest.raises(sources.SourceError) as raised:
        read.values.query(f"SELECT CAST({column} AS INTEGER) FROM fluid_profile_read")
    assert "fern" not in str(raised.value) and "its message is not shown" in str(raised.value)


@pytest.mark.parametrize(
    "statement",
    [
        "ATTACH '{tmp}/other.duckdb' AS elsewhere",
        "INSTALL sqlite",
        "LOAD sqlite",
        "SET enable_external_access = true",
    ],
)
def test_a_files_held_connection_refuses_to_reach_anything_else(parquet, tmp_path, statement):
    read = sources.read_columns(str(parquet), ["name"])
    with pytest.raises(Exception):  # noqa: B017 - any refusal: the sandbox's, or DuckDB's
        read.values._con.execute(statement.format(tmp=tmp_path))


def test_a_database_read_closes_its_connection_and_holds_nothing(tmp_path, monkeypatch):
    """A database's records come into Python whole, and the connection that read them is closed
    before anything is measured: no statement reaches it after the read."""
    import sqlite3

    from fluid_build.cli.discover import _jdbc_introspect

    names = ["plain", 'say "hi"', "x; DROP TABLE beds; --"]
    path = tmp_path / "garden.sqlite"
    db = sqlite3.connect(path)
    try:
        quoted = ", ".join('"' + name.replace('"', '""') + '" TEXT' for name in names)
        db.execute(f"CREATE TABLE beds ({quoted})")
        db.executemany("INSERT INTO beds VALUES (?, ?, ?)", [("a", "b", "c"), ("d", "e", "f")])
        db.commit()
    finally:
        db.close()
    opened = []
    ran = []
    attach = _jdbc_introspect.attach_jdbc_source

    class Recorded:
        """The attached connection, with every statement run on it written down."""

        def __init__(self, con):
            self.con = con

        def execute(self, sql, *args):
            ran.append(sql)
            return self.con.execute(sql, *args)

        def close(self):
            self.con.close()

    def spy(*args, **kwargs):
        attached = attach(*args, **kwargs)
        opened.append(attached.connection)
        return dataclasses.replace(attached, connection=Recorded(attached.connection))

    monkeypatch.setattr(_jdbc_introspect, "attach_jdbc_source", spy)
    try:
        read = sources.read_columns(f"sqlite:///{path}", names, table="beds")
    except sources.SourceError as exc:  # pragma: no cover - the sqlite scanner is not installed
        pytest.skip(str(exc))
    assert not isinstance(read.values, sources.HeldColumns)
    assert [read.values[name] for name in names] == [["a", "d"], ["b", "e"], ["c", "f"]]
    (con,) = opened
    with pytest.raises(duckdb.ConnectionException):
        con.execute("SELECT 1")
    # Only the engine's own two statements, built from quoted names, ran where the scanner is.
    assert [sql.split(" ", 1)[0] for sql in ran] == ["DESCRIBE", "SELECT"]


def test_a_files_held_query_passes_the_check_for_contract_sql_and_runs(parquet, monkeypatch):
    from fluid_build.providers import _duckdb_sandbox

    checked = []
    check = _duckdb_sandbox.confine_connection_sql

    def spy(con, sql):
        checked.append(sql)
        check(con, sql)

    monkeypatch.setattr(_duckdb_sandbox, "confine_connection_sql", spy)
    read = sources.read_columns(str(parquet), ["plant_id", "name"])
    assert _duckdb_sandbox._scanners_in_catalog(read.values._con) == frozenset()
    sql = f"SELECT max({read.values.sql('plant_id')}) FROM fluid_profile_read"
    assert read.values.query(sql) == [(3,)]
    assert checked == [sql]


def test_sql_on_a_connection_that_reads_a_database_is_refused(tmp_path):
    """Held columns over the connection a database is attached to run no SQL at all: the
    scanner there reaches what the sandbox does not hold."""
    import sqlite3

    from fluid_build.cli.discover._jdbc_introspect import attach_jdbc_source
    from fluid_build.providers._duckdb_sandbox import DuckDBSandboxError

    path = tmp_path / "garden.sqlite"
    db = sqlite3.connect(path)
    try:
        db.execute("CREATE TABLE beds (name TEXT)")
        db.execute("INSERT INTO beds VALUES ('fern')")
        db.commit()
    finally:
        db.close()
    try:
        attached = attach_jdbc_source(
            "sqlite", f"sqlite:///{path}", operator_supplied=True, read_only=True
        )
    except duckdb.Error as exc:  # pragma: no cover - the sqlite scanner is not installable here
        pytest.skip(str(exc))
    held = sources.HeldColumns(attached.connection, [], {}, "the beds")
    try:
        for sql in (
            f"SELECT name FROM {attached.alias}.beds",
            f"SELECT name FROM sqlite_scan('{path}', 'beds')",
        ):
            with pytest.raises(DuckDBSandboxError, match="reads a source database"):
                held.query(sql)
    finally:
        attached.connection.close()


def test_a_column_named_rowid_leaves_the_infinite_column_named_as_read(tmp_path):
    path = tmp_path / "frost.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            "COPY (SELECT * FROM (VALUES (9, DATE '2024-01-01', 'infinity'::DATE), "
            "(1, 'infinity'::DATE, DATE '2024-01-02')) AS t(rowid, first_frost, last_frost)) "
            f"TO '{path}' (FORMAT parquet)"
        )
    finally:
        con.close()
    with pytest.raises(sources.SourceError, match="'last_frost' holds an infinite date"):
        sources.read_columns(str(path), ["rowid", "first_frost", "last_frost"])
