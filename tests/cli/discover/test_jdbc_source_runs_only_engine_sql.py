# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The connection a JDBC source is attached to runs only the engine's own SQL.

The scanner that reads the source stays loaded after the sandbox locks, and through DuckDB 1.5
it reaches what the lock does not hold: ``sqlite_scan`` and ``ATTACH ... (TYPE sqlite)`` open
any SQLite file the process can read. So the check every place that runs SQL from a contract
calls first refuses any SQL on such a connection, while the engine's own queries still read the
source.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli.discover._jdbc_introspect import (  # noqa: E402
    AttachedSource,
    attach_jdbc_source,
)
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBSandboxError,
    confine_connection_sql,
)

pytestmark = pytest.mark.unit


def _seed(db: Path, table: str) -> None:
    with sqlite3.connect(db) as seeded:
        seeded.execute(f"CREATE TABLE {table} (name TEXT)")
        seeded.execute(f"INSERT INTO {table} VALUES ('fern')")


def _attached(tmp_path: Path) -> AttachedSource:
    db = tmp_path / "garden.sqlite"
    _seed(db, "beds")
    try:
        return attach_jdbc_source(
            "sqlite", f"sqlite:///{db}", operator_supplied=True, read_only=True
        )
    except duckdb.Error as exc:
        raise pytest.skip.Exception(
            "the sqlite extension is not installable here (offline)"
        ) from exc


def test_sql_checked_for_a_contract_is_refused_on_the_attached_source(tmp_path):
    other = tmp_path / "shed.sqlite"
    _seed(other, "tools")
    attached = _attached(tmp_path)
    try:
        for sql in (
            f"ATTACH '{other}' AS z (TYPE sqlite)",
            f"SELECT name FROM sqlite_scan('{other}', 'tools')",
            f"SELECT name FROM {attached.alias}.beds",
        ):
            for con in (attached.connection, attached.connection.cursor()):
                with pytest.raises(DuckDBSandboxError, match="reads a source database"):
                    confine_connection_sql(con, sql)
    finally:
        attached.connection.close()


def test_the_engine_s_own_query_still_reads_the_source(tmp_path):
    attached = _attached(tmp_path)
    try:
        rows = attached.connection.execute(f"SELECT name FROM {attached.alias}.beds").fetchall()
    finally:
        attached.connection.close()
    assert rows == [("fern",)]
