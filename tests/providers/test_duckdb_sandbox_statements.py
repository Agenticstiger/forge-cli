# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build's own SQL writes no file of its own.

The files a local run writes are the ones the provider writes and checks. SQL in a
build is read as statements before any runs, and only the kinds a build's SQL needs are
allowed (queries, and the statements that change tables in memory). A statement that
writes a file or a database of its own (``COPY`` in either direction, ``EXPORT DATABASE``,
``COPY FROM DATABASE``, ``ATTACH``) is refused with the fix, as is every other kind. Reading
stays as it was.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    duckdb_version,
    secure_duckdb_connect,
)
from fluid_build.providers.local.local import LocalProvider  # noqa: E402


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    """A contract folder with a members file, as the working directory."""
    monkeypatch.delenv("FLUID_DUCKDB_ALLOWED_DIRS", raising=False)
    folder = tmp_path / "club"
    (folder / "runtime" / "out").mkdir(parents=True)
    (folder / "members.csv").write_text(
        "member_id,name,email\n1,Alder,alder.library\n2,Birch,birch.library\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(folder)
    return {"folder": folder.resolve()}


def _connect(work: Dict[str, Path]):
    return secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_dirs(work["folder"]))


def _refused(work: Dict[str, Path], sql: str) -> DuckDBSandboxError:
    con = _connect(work)
    try:
        with pytest.raises(DuckDBSandboxError) as caught:
            query_relation(con, sql)
    finally:
        con.close()
    return caught.value


def _runs(work: Dict[str, Path], sql: str):
    con = _connect(work)
    try:
        rel = query_relation(con, sql)
        return None if rel is None else rel.fetchall()
    finally:
        con.close()


SIDE = "runtime/out/side.csv"
COPY_TEXT = f"COPY (SELECT 1 AS n) TO ''{SIDE}''"  # as it reads inside a quoted string


@pytest.mark.parametrize(
    "sql",
    [
        f"COPY (SELECT 1 AS n) TO '{SIDE}'",
        f"copy (select 1 as n) to '{SIDE}' (format csv, header)",
        f"COPY (SELECT 1 AS n) TO '{SIDE}' (FORMAT PARQUET)",
        f"CREATE TABLE t AS SELECT 1 AS n; COPY t TO '{SIDE}'",
        f"COPY (SELECT 1 AS n) TO '{SIDE}'; SELECT 2 AS n",
        f"SELECT 2 AS n; COPY (SELECT 1 AS n) TO '{SIDE}'",
        f"-- a comment\nCOPY (SELECT 1 AS n) TO '{SIDE}';",
        f"/* a comment */ COPY (SELECT 1 AS n) TO '{SIDE}'",
        "CREATE TABLE m (n INTEGER); COPY m FROM 'members.csv' (HEADER)",
        "CREATE TABLE m (n INTEGER); COPY m FROM 'members.csv' (SAMPLE_SIZE -1)",
        "EXPORT DATABASE 'runtime/out/dump'",
        "ATTACH 'runtime/out/side.duckdb' AS side",
        "ATTACH 'runtime/out/side.duckdb' AS side (READ_ONLY)",
        "ATTACH 'runtime/out/side.duckdb' AS side (READ_ONLY false)",
        "ATTACH 'runtime/out/side.duckdb' AS side (ACCESS_MODE READ_ONLY)",
        "ATTACH IF NOT EXISTS 'runtime/out/side.duckdb' AS side",
        "ATTACH ':memory:' AS m",
        f"PREPARE p AS COPY (SELECT 1 AS n) TO '{SIDE}'; EXECUTE p",
        f"EXPLAIN ANALYZE COPY (SELECT 1 AS n) TO '{SIDE}'",
        f"FROM query('{COPY_TEXT}')",
        f"SELECT * FROM query('{COPY_TEXT}')",
        "CALL enable_logging(storage = 'file')",
        "FROM enable_logging(storage = 'file')",
        "SET threads = 1",
        "PRAGMA threads = 1",
        "INSTALL httpfs",
        "LOAD httpfs",
        "COPY FROM DATABASE a TO b",
        "-- a comment\nCOPY FROM DATABASE a TO b",
        "/* a comment */ COPY FROM DATABASE a TO b",
        "COPY FROM DATABASE a TO b (SCHEMA)",
        "BEGIN",
        "BEGIN; SELECT 1 AS n; COMMIT",
        # the name refusal, in every spelling and in every statement kind the list admits
        f"SELECT * FROM \"query\"('{COPY_TEXT}')",
        f"SELECT * FROM \"QUERY\"('{COPY_TEXT}')",
        f"SELECT * FROM Query('{COPY_TEXT}')",
        f"SELECT * FROM main.query('{COPY_TEXT}')",
        f"SELECT * FROM system.main.query('{COPY_TEXT}')",
        f"SELECT * FROM system.main.\"query\" ('{COPY_TEXT}')",
        f"CREATE MACRO m() AS TABLE FROM query('{COPY_TEXT}')",
        f"CREATE VIEW v AS FROM query('{COPY_TEXT}')",
        f"CREATE TABLE t AS FROM query('{COPY_TEXT}')",
        f"INSERT INTO t FROM query('{COPY_TEXT}')",
        f"CREATE TABLE t (n INTEGER); DELETE FROM t WHERE n IN (SELECT * FROM query('{COPY_TEXT}'))",
        "SELECT json_execute_serialized_sql('{}')",
        "SELECT * FROM histogram_values(t, n)",
        "SELECT * FROM duckdb_logs",
        # a statement DuckDB 2 reads as one of kind MULTI says what it does by its first word
        f"COPY (PIVOT sales ON k USING sum(n)) TO '{SIDE}'",
        f"/* c */ COPY (WITH p AS (PIVOT sales ON k USING sum(n)) SELECT * FROM p) TO '{SIDE}'",
        "EXPLAIN ANALYZE PIVOT sales ON k USING sum(n)",
        "SET VARIABLE v = (PIVOT sales ON k USING sum(n))",
        # a comment between the name and its bracket hides nothing
        f"SELECT * FROM query/**/('{COPY_TEXT}')",
        f"SELECT * FROM query -- c\n('{COPY_TEXT}')",
        "SELECT * FROM enable_logging/**/(storage = 'file')",
    ],
)
def test_a_statement_a_build_may_not_hold_is_refused_before_any_statement_runs(work, sql):
    refused = _refused(work, sql)
    assert refused.fix and refused.code == "DuckDBSandboxError"
    assert not (work["folder"] / "runtime" / "out" / "side.csv").exists()
    assert not (work["folder"] / "runtime" / "out" / "dump").exists()
    assert not (work["folder"] / "runtime" / "out" / "side.duckdb").exists()


@pytest.mark.parametrize(
    "sql, said",
    [
        (f"COPY (SELECT 1 AS n) TO '{SIDE}'", "COPY"),
        ("COPY t FROM 'members.csv'", "COPY"),
        ("EXPORT DATABASE 'dump'", "EXPORT"),
        ("ATTACH 'x.duckdb' AS side", "ATTACH"),
        ("SET threads = 1", "kind SET"),
    ],
)
def test_the_refusal_names_the_kind_and_not_the_sql(work, sql, said):
    refused = _refused(work, sql)
    text = f"{refused.what} {refused.why} {refused.fix}"
    assert said in refused.what
    assert "members.csv" not in text and SIDE not in text and "x.duckdb" not in text
    assert "read_csv" in refused.fix


@pytest.mark.skipif(
    duckdb_version(duckdb) < (2, 0, 0), reason="a statement kind the Python enum lacks is 2.x's"
)
def test_a_statement_kind_the_enum_does_not_know_is_refused(work):
    assert _refused(work, "UPDATE EXTENSIONS").fix


@pytest.mark.skipif(
    duckdb_version(duckdb) < (2, 0, 0), reason="a backtick-quoted name parses on DuckDB 2 only"
)
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM `query`('SELECT 1')",
        "SELECT * FROM main.`query`('SELECT 1')",
        "SELECT * FROM `duckdb_logs`",
        "SELECT * FROM `enable_logging` (storage = 'file')",
    ],
)
def test_a_backtick_quoted_refused_name_is_refused(work, sql):
    assert _refused(work, sql).fix


def test_a_statement_that_does_not_parse_is_left_to_the_parser(work):
    con = _connect(work)
    try:
        with pytest.raises(duckdb.Error) as caught:
            query_relation(con, "COPY ((( TO")
    finally:
        con.close()
    assert not isinstance(caught.value, DuckDBSandboxError)


@pytest.mark.parametrize(
    "sql, rows",
    [
        ("SELECT 1 AS n", [(1,)]),
        (
            "SELECT * FROM read_csv('members.csv') ORDER BY member_id",
            [(1, "Alder", "alder.library"), (2, "Birch", "birch.library")],
        ),
        ("CREATE TABLE t AS SELECT 5 AS n; SELECT * FROM t", [(5,)]),
        (
            "CREATE TABLE m (member_id INTEGER, name VARCHAR, email VARCHAR); "
            "INSERT INTO m SELECT * FROM read_csv('members.csv'); SELECT count(*) FROM m",
            [(2,)],
        ),
        ("CREATE TABLE t AS SELECT 1 AS n; UPDATE t SET n = 2; SELECT * FROM t", [(2,)]),
        ("CREATE TABLE t AS SELECT 1 AS n; DELETE FROM t; SELECT count(*) FROM t", [(0,)]),
        ("CREATE TABLE t AS SELECT 1 AS n; DROP TABLE t; SELECT 3 AS n", [(3,)]),
        ("CREATE VIEW v AS SELECT 4 AS n; SELECT * FROM v", [(4,)]),
        ("WITH a AS (SELECT 6 AS n) SELECT * FROM a", [(6,)]),
        ("VALUES (1, 'a'), (2, 'b')", [(1, "a"), (2, "b")]),
        ("SELECT 'COPY x TO y' AS s", [("COPY x TO y",)]),
        ("-- COPY (SELECT 1) TO 'x.csv'\nSELECT 7 AS n", [(7,)]),
        ("/* ATTACH 'x' AS y */ SELECT 8 AS n", [(8,)]),
    ],
)
def test_reading_statements_run_as_before(work, sql, rows):
    assert _runs(work, sql) == rows


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'enable_logging(' AS s",
        "SELECT 'query(x)' AS s",
        "-- avoid query() here\nSELECT 1 AS n",
        "/* enable_logging( */ SELECT 1 AS n",
        "CREATE TABLE query (id INTEGER); INSERT INTO query (id) VALUES (1); SELECT * FROM query",
        "WITH query (n) AS (SELECT 2) SELECT * FROM query",
    ],
)
def test_a_refused_name_that_is_not_a_call_is_not_refused(work, sql):
    assert _runs(work, sql)


def test_a_pivot_without_an_in_list_runs(work):
    """DuckDB reads it as several statements (on 2.x, one of kind MULTI)."""
    rows = _runs(
        work,
        "CREATE TABLE sales AS SELECT * FROM (VALUES ('a', 1), ('b', 2)) v(k, n); "
        "PIVOT sales ON k USING sum(n)",
    )
    assert rows == [(1, 2)]


def test_a_pivot_that_creates_a_table_runs(work):
    rows = _runs(
        work,
        "CREATE TABLE sales AS SELECT * FROM (VALUES ('a', 1), ('b', 2)) v(k, n); "
        "CREATE TABLE wide AS PIVOT sales ON k USING sum(n); SELECT * FROM wide",
    )
    assert rows == [(1, 2)]


class _Kind:
    def __init__(self, name: str) -> None:
        self.name = name


class _StatementWithoutText:
    """A statement as DuckDB 1.5.0 gives one for what a PIVOT is rewritten into: its kind is
    known and reading its text raises."""

    def __init__(self, kind: str) -> None:
        self.type = _Kind(kind)

    @property
    def query(self) -> str:
        raise IndexError("basic_string::substr: __pos (which is 72) > this->size() (which is 0)")


class _ConnectionOf:
    def __init__(self, *statements: object) -> None:
        self._statements = list(statements)

    def extract_statements(self, sql: str):
        return self._statements


@pytest.mark.parametrize("kind", ["CREATE", "DROP", "MULTI", "TRANSACTION"])
def test_a_statement_whose_text_cannot_be_read_does_not_raise_from_the_reader(kind):
    from fluid_build.providers._duckdb_sandbox import _refuse_file_writing_statements

    sql = "CREATE TABLE wide AS PIVOT sales ON k USING sum(n)"
    try:
        _refuse_file_writing_statements(_ConnectionOf(_StatementWithoutText(kind)), sql)
    except DuckDBSandboxError:
        assert kind == "MULTI"  # a MULTI with no text is refused, as one that begins oddly is
    except IndexError as error:  # pragma: no cover - the failure this test pins
        pytest.fail(f"the text of a {kind} statement was read unguarded: {error}")


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE SECRET s (TYPE s3, KEY_ID 'a', SECRET 'b')",
        "create or replace temporary secret s (TYPE s3)",
        "SELECT 1; DROP SECRET s",
    ],
)
def test_a_secret_statement_is_refused_when_the_text_of_its_statement_cannot_be_read(sql):
    from fluid_build.providers._duckdb_sandbox import _refuse_file_writing_statements

    with pytest.raises(DuckDBSandboxError):
        _refuse_file_writing_statements(_ConnectionOf(_StatementWithoutText("CREATE")), sql)


def test_a_table_named_secret_is_not_refused_when_the_text_cannot_be_read():
    from fluid_build.providers._duckdb_sandbox import _refuse_file_writing_statements

    _refuse_file_writing_statements(
        _ConnectionOf(_StatementWithoutText("CREATE")),
        "CREATE TABLE secret AS PIVOT sales ON k USING sum(n)",
    )


def test_a_connection_this_module_did_not_open_is_not_checked():
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    con = duckdb.connect()
    try:
        confine_connection_sql(con, "COPY (SELECT 1) TO 'x.csv'")
    finally:
        con.close()


# ── the places that run a build's SQL ────────────────────────────────────


def test_the_local_sql_action_refuses_the_side_copy_of_a_masked_build(work):
    """A build copies its raw rows beside the masked expose."""
    provider = LocalProvider(anchor_dir=work["folder"])
    action = {
        "op": "sql",
        "sql": (
            f"COPY (SELECT * FROM members_raw) TO '{SIDE}';\n"
            "SELECT member_id, sha256(email) AS email FROM members_raw"
        ),
        "inputs": [{"table": "members_raw", "path": "members.csv", "format": "csv"}],
        "outputs": [],
    }
    with pytest.raises(PermissionError) as refused:
        provider._run_sql_action(0, action)
    assert "COPY" in str(refused.value)
    assert not os.path.exists(work["folder"] / "runtime" / "out" / "side.csv")


def test_the_local_sql_action_still_runs_a_select(work):
    provider = LocalProvider(anchor_dir=work["folder"])
    action = {
        "op": "sql",
        "sql": "SELECT member_id, sha256(email) AS email FROM members_raw",
        "inputs": [{"table": "members_raw", "path": "members.csv", "format": "csv"}],
        "outputs": [],
    }
    result = provider._run_sql_action(0, action)
    assert result["rows"] == 2
