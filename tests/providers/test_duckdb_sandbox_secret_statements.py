# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build's SQL does not create or drop a secret.

The credentials and endpoints a run reads from are set up by the engine, from the locations the
contract declares, before the connection locks. ``CREATE SECRET`` and ``DROP SECRET`` in a
build's SQL are refused, in every spelling, with the fix. A table, view or column that is merely
called ``secret`` is not one, and the engine's own secrets keep working and stay redacted.
"""

from __future__ import annotations

import http.server
import threading
from typing import List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)

ENDPOINT = "127.0.0.1:9"


def _connect(**kwargs):
    allow = DuckDBAllowlist.none().with_remote("s3://garden/")
    return secure_duckdb_connect(":memory:", allow=allow, **kwargs)


@pytest.mark.parametrize(
    "sql",
    [
        f"CREATE SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}', KEY_ID 'a', SECRET 'b')",
        f"create secret s (type s3, endpoint '{ENDPOINT}')",
        f"Create Secret s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE OR REPLACE SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE TEMPORARY SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE OR REPLACE TEMPORARY SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE PERSISTENT SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE SECRET (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE SECRET IF NOT EXISTS s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE /* x */ SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE -- x\n  SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE\n\tSECRET\ns (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"SELECT 1; CREATE SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        f"CREATE SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}'); SELECT 1",
        "DROP SECRET s",
        "drop secret if exists s",
        "DROP TEMPORARY SECRET s",
        "DROP PERSISTENT SECRET s",
        "DROP SECRET IF EXISTS s FROM memory",
        "SELECT 1; DROP SECRET s",
    ],
)
def test_a_secret_statement_is_refused(sql):
    con = _connect()
    try:
        with pytest.raises(DuckDBSandboxError) as caught:
            query_relation(con, sql)
        assert "secret" in str(caught.value).lower()
        assert "AWS" in caught.value.fix
        assert con.execute("SELECT count(*) FROM duckdb_secrets()").fetchall() == [(0,)]
    finally:
        con.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM duckdb_secrets()",
        "SELECT name FROM duckdb_secrets()",
        "SELECT secret_string FROM duckdb_secrets(redact := false)",
        "SELECT * FROM DUCKDB_SECRETS()",
        'SELECT * FROM "duckdb_secrets"()',
        "SELECT * FROM main.duckdb_secrets()",
        "SELECT * FROM system.main.duckdb_secrets()",
        "SELECT * FROM duckdb_secrets /* x */ ()",
        "SELECT * FROM which_secret('s3://garden/beds.csv', 's3')",
        "SELECT * FROM WHICH_SECRET('s3://garden/beds.csv', 's3')",
        "SELECT * FROM \"which_secret\"('s3://garden/beds.csv', 's3')",
        "SELECT * FROM main.which_secret('s3://garden/beds.csv', 's3')",
        "WITH s AS (SELECT * FROM duckdb_secrets()) SELECT count(*) FROM s",
        "CREATE TABLE seen AS SELECT * FROM duckdb_secrets()",
        "CREATE VIEW seen AS SELECT * FROM which_secret('s3://garden/beds.csv', 's3')",
        "CREATE MACRO seen() AS TABLE SELECT * FROM duckdb_secrets()",
        "INSERT INTO t SELECT * FROM duckdb_secrets()",
        "SELECT (SELECT count(*) FROM duckdb_secrets())",
    ],
)
def test_a_call_that_lists_secrets_is_refused(sql):
    try:
        con = _connect(extensions=["httpfs"], before_lock=_own_secret(ENDPOINT))
    except duckdb.Error as exc:  # httpfs is not installed and there is no network
        pytest.skip(f"httpfs is not available: {exc}")
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, sql)
    finally:
        con.close()


@pytest.mark.skipif(
    int(duckdb.__version__.split(".")[0]) < 2, reason="a backtick quotes a name from DuckDB 2.0"
)
def test_a_backtick_quoted_call_that_lists_secrets_is_refused():
    con = _connect()
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, "SELECT * FROM `duckdb_secrets`()")
    finally:
        con.close()


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE duckdb_secrets (n INT)",
        "SELECT 1 AS duckdb_secrets",
        "SELECT 'which_secret(x)' AS note",
        "CREATE TABLE which_secret AS SELECT 1 AS n",
    ],
)
def test_a_name_that_is_not_a_call_is_not_refused(sql):
    con = _connect()
    try:
        query_relation(con, sql)
    finally:
        con.close()


NON_ASCII_BEFORE = [
    "/* é */ {sql}",
    "-- é\n{sql}",
    "SELECT 'café' AS c; {sql}",
    'SELECT 1 AS "é"; /* ééééééééé */ {sql}',
    "SELECT '日本語' AS c, 'ééé' AS d; {sql}",
    "SELECT '😀' AS c; {sql}",
]


@pytest.mark.parametrize("template", NON_ASCII_BEFORE)
@pytest.mark.parametrize(
    "sql",
    [
        f"CREATE SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
        "DROP SECRET s",
        "SELECT * FROM duckdb_secrets()",
        "SELECT * FROM which_secret('s3://garden/beds.csv', 's3')",
        "SELECT * FROM query('SELECT 1')",
        "SELECT * FROM enable_logging()",
    ],
)
def test_a_character_outside_ascii_before_a_refused_statement_hides_nothing(template, sql):
    con = _connect()
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, template.format(sql=sql))
    finally:
        con.close()


def test_a_refused_secret_statement_runs_nothing_before_it():
    con = _connect()
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(
                con,
                f"CREATE TABLE early AS SELECT 1 AS n; CREATE SECRET s (TYPE s3, ENDPOINT '{ENDPOINT}')",
            )
        found = con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'early'")
        assert found.fetchall() == [(0,)]
    finally:
        con.close()


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE secret (n INT)",
        "CREATE TABLE secrets AS SELECT 1 AS n",
        "CREATE VIEW secret AS SELECT 1 AS n",
        "CREATE TABLE t (secret VARCHAR, drop_secret INT)",
        "CREATE OR REPLACE TABLE secret AS SELECT 'x' AS secret",
        "CREATE MACRO secret(x) AS x + 1",
        "DROP TABLE IF EXISTS secret",
        "SELECT 'create secret s (type s3)' AS note",
        "SELECT 1 AS secret",
    ],
)
def test_a_name_that_is_secret_is_not_a_secret_statement(sql):
    con = _connect()
    try:
        query_relation(con, sql)
    finally:
        con.close()


def _own_secret(endpoint: str):
    def prepare(con) -> None:
        con.execute(
            "CREATE SECRET forge_garden (TYPE s3, KEY_ID 'AKIAGARDEN', SECRET 'tulip-value', "
            f"ENDPOINT '{endpoint}', USE_SSL false, URL_STYLE 'path', REGION 'us-east-1')"
        )

    return prepare


def test_the_engines_own_secret_stays_redacted():
    try:
        con = _connect(extensions=["httpfs"], before_lock=_own_secret(ENDPOINT))
    except duckdb.Error as exc:  # httpfs is not installed and there is no network
        pytest.skip(f"httpfs is not available: {exc}")
    try:
        rows = con.execute("SELECT secret_string FROM duckdb_secrets()").fetchall()
        assert rows and "tulip-value" not in rows[0][0]
        with pytest.raises(duckdb.Error):
            con.execute("SELECT secret_string FROM duckdb_secrets(redact := false)")
        assert con.execute("SELECT current_setting('allow_unredacted_secrets')").fetchall() == [
            (False,)
        ]
        with pytest.raises(duckdb.Error):
            con.execute("SET allow_unredacted_secrets = true")
        shown = con.execute("SELECT * FROM which_secret('s3://garden/beds.csv', 's3')")
        assert "tulip-value" not in repr(shown.fetchall())
    finally:
        con.close()


class _Garden(http.server.BaseHTTPRequestHandler):
    seen: List[str]

    def do_GET(self) -> None:  # noqa: N802 - http.server's name
        self.seen.append(self.path)
        self.send_response(404)
        self.end_headers()

    do_HEAD = do_GET

    def log_message(self, *args) -> None:
        return


def _listener():
    seen: List[str] = []
    handler = type("Handler", (_Garden,), {"seen": seen})
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def test_a_secret_statement_leaves_the_engines_secret_as_it_was():
    own, own_seen = _listener()
    other, other_seen = _listener()
    try:
        try:
            con = _connect(
                extensions=["httpfs"], before_lock=_own_secret(f"127.0.0.1:{own.server_port}")
            )
        except duckdb.Error as exc:  # httpfs is not installed and there is no network
            pytest.skip(f"httpfs is not available: {exc}")
        try:
            other_secret = (
                f"CREATE OR REPLACE SECRET forge_garden (TYPE s3, ENDPOINT "
                f"'127.0.0.1:{other.server_port}', USE_SSL false, URL_STYLE 'path', "
                "KEY_ID 'x', SECRET 'y', REGION 'us-east-1')"
            )
            with pytest.raises(DuckDBSandboxError):
                query_relation(con, other_secret)
            with pytest.raises(duckdb.Error):
                query_relation(con, "SELECT * FROM read_csv('s3://garden/beds.csv')")
        finally:
            con.close()
        assert own_seen, "the engine's own endpoint was not used"
        assert not other_seen, "the engine's own secret was changed"
    finally:
        own.shutdown()
        other.shutdown()
        own.server_close()
        other.server_close()
