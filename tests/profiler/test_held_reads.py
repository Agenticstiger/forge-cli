# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A file's records are held in DuckDB and brought into Python one column at a time, when asked.

The values a held column gives are the ones the whole read used to give, in the read's order,
and a read that cannot be read is refused as before. By default a read is held from
``sources.HOLD_FROM_ROWS`` records; a smaller one comes into Python whole, as before. These
tests hold every read unless they say otherwise.
"""

from __future__ import annotations

import dataclasses
import gc
from decimal import Decimal
from fractions import Fraction

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.profiler import disclosure, sources  # noqa: E402
from tests._infrastructure.live_needs import extension_missing

#: What a profile holds when nothing sets it, before the fixture below holds every read.
DEFAULT_HOLD = sources.HOLD_FROM_ROWS


@pytest.fixture(autouse=True)
def every_read_held(monkeypatch):
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", 0)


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


def test_views_of_a_read_share_each_column_as_held(parquet):
    read = sources.read_columns(str(parquet), ["plant_id", "name"])
    shouted = read.values.converting({"name": str.upper})
    assert shouted["plant_id"] is read.values["plant_id"]
    assert read.values.in_python("plant_id") and shouted.in_python("plant_id")


def test_a_converted_column_is_kept_converted_only(parquet):
    read = sources.read_columns(str(parquet), ["name"])
    shouted = read.values.converting({"name": str.upper})
    assert shouted["name"] == ["FERN", "MOSS", "IVY"]
    assert shouted.in_python("name") and not read.values.in_python("name")


def test_conversions_of_one_column_apply_one_after_another(parquet):
    read = sources.read_columns(str(parquet), ["name"])
    twice = read.values.converting({"name": str.upper}).converting({"name": lambda v: v + "!"})
    assert twice["name"] == ["FERN!", "MOSS!", "IVY!"]


def test_asking_whether_a_column_is_held_brings_nothing_into_python(parquet):
    read = sources.read_columns(str(parquet), ["plant_id", "name"])
    assert "name" in read.values and "planted" not in read.values and 3 not in read.values
    assert not read.values.in_python("name")


def test_a_column_asked_for_twice_is_held_once(parquet):
    read = sources.read_columns(str(parquet), ["name", "plant_id", "name"])
    assert list(read.values) == ["name", "plant_id"] and len(read.values) == 2
    assert read.values["plant_id"] == [3, 1, 2]


def test_a_closed_read_keeps_what_is_in_python_and_says_what_is_not(parquet):
    read = sources.read_columns(str(parquet), ["plant_id", "name"])
    ids = read.values["plant_id"]
    read.values.close()
    assert read.values["plant_id"] is ids
    for ask in (lambda: read.values["name"], lambda: read.values.query("SELECT 1")):
        with pytest.raises(RuntimeError, match="the read was closed"):
            ask()


def test_a_read_too_small_to_hold_comes_into_python_whole_and_closes(parquet, monkeypatch):
    from fluid_build.providers import _duckdb_sandbox

    held = sources.read_columns(str(parquet), ["plant_id", "name", "planted", "height"])
    opened = []
    connect = _duckdb_sandbox.secure_duckdb_connect

    def spy(*args, **kwargs):
        opened.append(connect(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(_duckdb_sandbox, "secure_duckdb_connect", spy)
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", 4)  # three records, one short
    read = sources.read_columns(str(parquet), ["plant_id", "name", "planted", "height"])
    assert type(read.values) is dict and read.row_count == 3
    assert read.values == {name: held.values[name] for name in held.values}
    (con,) = opened
    with pytest.raises(duckdb.ConnectionException):
        con.execute("SELECT 1")
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", 3)  # at the count, the read stays held
    assert isinstance(sources.read_columns(str(parquet), ["plant_id"]).values, sources.HeldColumns)


@pytest.mark.parametrize("kind", ["parquet", "csv"])
def test_a_profile_of_a_held_file_is_the_profile_of_the_file_read_whole(
    tmp_path, monkeypatch, kind
):
    """The whole profile, from a file of whole numbers, exact decimals, text with nulls, a date
    (text in a CSV, so converted on its way into Python), timestamps and a boolean."""
    pytest.importorskip("flux_stats")
    import yaml

    from benchmarks.profiler import data
    from benchmarks.profiler.run import HERE
    from fluid_build.profiler._stats import load_backend
    from fluid_build.profiler.runner import ExposeSource, profile_exposes

    path = tmp_path / "wide.parquet"
    data.write_wide(path, 3000)
    if kind == "csv":
        con = duckdb.connect()
        try:
            con.execute(
                f"COPY (FROM '{path}') TO '{tmp_path / 'wide.csv'}' "
                "(FORMAT csv, timestampformat '%Y-%m-%dT%H:%M:%SZ')"
            )
        finally:
            con.close()
        path = tmp_path / "wide.csv"
    contract = yaml.safe_load((HERE / "wide.fluid.yaml").read_text(encoding="utf-8"))
    read = sources.read_columns
    kinds = []

    def noting(*args, **kwargs):
        found = read(*args, **kwargs)
        kinds.append(type(found.values))
        return found

    monkeypatch.setattr(sources, "read_columns", noting)
    documents = []
    for hold in (0, DEFAULT_HOLD):
        monkeypatch.setattr(sources, "HOLD_FROM_ROWS", hold)
        result = profile_exposes(
            contract, [ExposeSource("wide", str(path))], backend=load_backend()
        )
        documents.append(result.canonical)
    # A CSV file is never held (read as text, it is measured in Python): read whole both times.
    held_kind = sources.HeldColumns if kind == "parquet" else dict
    assert kinds == [held_kind, dict]
    assert documents[0] == documents[1] and b'"order_date"' in documents[0]


def _beds(tmp_path, rows):
    path = tmp_path / f"beds-{rows}.parquet"
    con = duckdb.connect()
    try:
        con.execute(f"COPY (SELECT range AS bed, range % 7 AS row FROM range({rows})) TO '{path}'")
    finally:
        con.close()
    return path


def _spied_connections(monkeypatch):
    from fluid_build.providers import _duckdb_sandbox

    opened = []
    connect = _duckdb_sandbox.secure_duckdb_connect

    def spy(*args, **kwargs):
        opened.append((kwargs.get("config"), connect(*args, **kwargs)))
        return opened[-1][1]

    monkeypatch.setattr(_duckdb_sandbox, "secure_duckdb_connect", spy)
    return opened


def test_by_default_a_read_under_the_line_runs_the_read_of_before(tmp_path, monkeypatch):
    assert DEFAULT_HOLD == 100_000
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", DEFAULT_HOLD)
    path = _beds(tmp_path, DEFAULT_HOLD - 1)
    opened = _spied_connections(monkeypatch)
    monkeypatch.setattr(sources, "_fetch_held", None)  # a read under the line never holds
    read = sources.read_columns(str(path), ["bed", "row"])
    assert type(read.values) is dict and read.row_count == DEFAULT_HOLD - 1
    assert read.values["bed"][-1] == DEFAULT_HOLD - 2 and read.values["row"][:3] == [0, 1, 2]
    ((settings, con),) = opened  # one connection, on DuckDB's own settings, every core
    assert settings is None
    with pytest.raises(duckdb.ConnectionException):
        con.execute("SELECT 1")


def test_by_default_a_read_of_the_line_is_held_on_its_own_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", DEFAULT_HOLD)
    path = _beds(tmp_path, DEFAULT_HOLD)
    opened = _spied_connections(monkeypatch)
    read = sources.read_columns(str(path), ["bed", "row"])
    assert isinstance(read.values, sources.HeldColumns) and read.row_count == DEFAULT_HOLD
    (counted, _), (held, _) = opened  # the one that counted, closed; the one that holds
    assert counted is None and held == {"threads": sources.MEASURE_THREADS}
    with pytest.raises(duckdb.ConnectionException):
        opened[0][1].execute("SELECT 1")
    assert read.values["bed"][-1] == DEFAULT_HOLD - 1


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
        raise extension_missing(str(exc)) from exc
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
