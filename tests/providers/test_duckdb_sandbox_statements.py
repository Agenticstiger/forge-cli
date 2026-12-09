# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build's own SQL writes no file of its own.

The files a local run writes are the ones the provider writes and checks. SQL in a
build is read as statements before any runs, and a statement that writes a file or
a database of its own (``COPY ... TO``, ``EXPORT DATABASE``, ``COPY FROM DATABASE``,
an ``ATTACH`` that is not read-only) is refused with the fix. Reading stays as it was.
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
        "member_id,name,email\n1,Ada,ada@library.example\n2,Bo,bo@library.example\n",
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
        "EXPORT DATABASE 'runtime/out/dump'",
        "ATTACH 'runtime/out/side.duckdb' AS side",
        "ATTACH 'runtime/out/side.duckdb' AS side (READ_ONLY false)",
        "ATTACH IF NOT EXISTS 'runtime/out/side.duckdb' AS side",
    ],
)
def test_a_statement_that_writes_a_file_is_refused_before_any_statement_runs(work, sql):
    refused = _refused(work, sql)
    assert refused.fix and refused.code == "DuckDBSandboxError"
    assert not (work["folder"] / "runtime" / "out" / "side.csv").exists()
    assert not (work["folder"] / "runtime" / "out" / "dump").exists()
    assert not (work["folder"] / "runtime" / "out" / "side.duckdb").exists()


def test_the_refusal_names_the_statement_and_not_the_sql(work):
    refused = _refused(work, f"COPY (SELECT 'ada@library.example' AS email) TO '{SIDE}'")
    text = f"{refused.what} {refused.why} {refused.fix}"
    assert "COPY" in refused.what
    assert "ada@library.example" not in text and SIDE not in text


def test_copy_from_database_is_refused(work):
    con = _connect(work)
    try:
        con.execute("ATTACH ':memory:' AS other")
    except duckdb.Error:  # the lock refuses an ATTACH after it: the check does not need one
        pass
    finally:
        con.close()
    assert _refused(work, "COPY FROM DATABASE a TO b").fix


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
            [(1, "Ada", "ada@library.example"), (2, "Bo", "bo@library.example")],
        ),
        ("CREATE TABLE t AS SELECT 5 AS n; SELECT * FROM t", [(5,)]),
        ("SELECT 'COPY x TO y' AS s", [("COPY x TO y",)]),
        ("-- COPY (SELECT 1) TO 'x.csv'\nSELECT 7 AS n", [(7,)]),
    ],
)
def test_reading_statements_run_as_before(work, sql, rows):
    assert _runs(work, sql) == rows


def test_copy_from_a_file_runs_as_before(work):
    rows = _runs(
        work,
        "CREATE TABLE m (member_id INTEGER, name VARCHAR, email VARCHAR); "
        "COPY m FROM 'members.csv' (HEADER); SELECT count(*) FROM m",
    )
    assert rows == [(2,)]


def test_a_read_only_attach_of_a_database_file_is_not_refused_by_the_statement_check(work):
    from fluid_build.providers import _duckdb_sandbox as sandbox

    sandbox._refuse_file_writing_statements(
        _connect(work), "ATTACH 'members.duckdb' AS m (READ_ONLY)"
    )
    sandbox._refuse_file_writing_statements(_connect(work), "ATTACH ':memory:' AS m")


def test_a_connection_this_module_did_not_open_is_not_checked():
    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    con = duckdb.connect()
    try:
        confine_connection_sql(con, "COPY (SELECT 1) TO 'x.csv'")
    finally:
        con.close()


# ── the places that run a build's SQL ────────────────────────────────────


def test_the_local_sql_action_refuses_the_side_copy_of_a_masked_build(work):
    """The card's contract: a build copies its raw rows beside the masked expose."""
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
