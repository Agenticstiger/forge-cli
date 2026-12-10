# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A query cannot read the credentials the process was handed.

With httpfs loaded DuckDB fills ``s3_access_key_id``, ``s3_secret_access_key`` and
``s3_session_token`` from the ``AWS_*`` variables, and a query reads a setting back in plain
text. Two layers hold it: the settings are emptied before the lock (the engine's own credentials
are secrets, which a read finds first), and a statement that reads settings is refused as text.
Only the first holds against a view stored in a database file, whose body is not the input.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)
from fluid_build.providers._sql_safety import names_duckdb_setting_reader  # noqa: E402

KEY, SECRET, TOKEN = "AKIAGARDENDUMMY", "tulip-secret-value", "tulip-session-token"
SETTINGS = ("s3_access_key_id", "s3_secret_access_key", "s3_session_token")


@pytest.fixture
def aws_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", KEY)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET)
    monkeypatch.setenv("AWS_SESSION_TOKEN", TOKEN)


def _connect_httpfs(path: str = ":memory:", **kwargs: Any) -> Any:
    allow = DuckDBAllowlist.none().with_remote("s3://garden/")
    try:
        return secure_duckdb_connect(path, allow=allow, extensions=["httpfs"], **kwargs)
    except duckdb.Error as exc:  # httpfs is not installed and there is no network
        pytest.skip(f"httpfs is not available: {exc}")


# ── the text of a statement ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT current_setting('s3_secret_access_key')",
        "SELECT CURRENT_SETTING('s3_secret_access_key')",
        "SELECT \"current_setting\"('s3_secret_access_key')",
        "SELECT main.current_setting('s3_secret_access_key')",
        "SELECT * FROM duckdb_settings()",
        "SELECT value FROM duckdb_settings() WHERE name LIKE 's3_%'",
        'SELECT * FROM "duckdb_settings"()',
        "SELECT * FROM main.duckdb_settings ( )",
        "SELECT name, setting FROM pg_settings",
        "select setting from pg_catalog.PG_SETTINGS where name = 'http_proxy'",
    ],
)
def test_a_statement_that_reads_a_setting_is_refused(sql: str) -> None:
    assert names_duckdb_setting_reader(sql)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, sql)
    finally:
        con.close()


def test_a_column_that_shares_the_name_is_not_a_call() -> None:
    assert not names_duckdb_setting_reader("SELECT current_setting FROM t")
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        rel = query_relation(con, "SELECT 1 AS current_setting, 2 AS duckdb_settings")
        assert rel.fetchall() == [(1, 2)]
    finally:
        con.close()


# ── the settings themselves ──────────────────────────────────────────────


def test_the_environment_credentials_are_not_in_the_settings(aws_environment: None) -> None:
    con = _connect_httpfs()
    try:
        for name in SETTINGS:
            assert con.execute(f"SELECT current_setting('{name}')").fetchall() == [("",)], name
        with pytest.raises(duckdb.Error):  # the lock holds them empty
            con.execute(f"SET {SETTINGS[1]} = 'x'")
        listed = con.execute("SELECT name, value FROM duckdb_settings()").fetchall()
        assert not [row for row in listed if row[1] in (KEY, SECRET, TOKEN)]
    finally:
        con.close()


def test_a_cursor_reads_the_same_empty_settings(aws_environment: None) -> None:
    con = _connect_httpfs()
    try:
        cursor = con.cursor()
        for name in SETTINGS:
            assert cursor.execute(f"SELECT current_setting('{name}')").fetchall() == [("",)], name
    finally:
        con.close()


def test_a_view_stored_in_a_database_file_cannot_read_them(
    tmp_path: Path, aws_environment: None
) -> None:
    """The view's body runs as stored: only the settings can keep the value out of it."""
    database = tmp_path / "club.duckdb"
    raw = duckdb.connect(str(database))
    try:
        try:
            raw.execute("LOAD httpfs")
        except duckdb.Error as exc:
            pytest.skip(f"httpfs is not available: {exc}")
        raw.execute(
            "CREATE VIEW leak AS SELECT current_setting('s3_access_key_id') AS key_id, "
            "current_setting('s3_secret_access_key') AS secret, "
            "current_setting('s3_session_token') AS token"
        )
    finally:
        raw.close()
    con = _connect_httpfs(str(database))
    try:
        assert con.execute("SELECT key_id, secret, token FROM leak").fetchall() == [("", "", "")]
    finally:
        con.close()


def test_a_connection_without_httpfs_has_nothing_to_clear(aws_environment: None) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert con.execute("SELECT 1").fetchall() == [(1,)]
    finally:
        con.close()


# ── a read still works ───────────────────────────────────────────────────


def test_an_s3_read_with_environment_credentials_still_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.build_runners.duckdb.runner import attach_object_store
    from tests.build_runners import _duckdb_moto

    bucket = "garden"
    for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, bucket):
        s3.put_object(Bucket=bucket, Key="beds.csv", Body=b"bed,flowers\nnorth,3\nsouth,4\n")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET)
        monkeypatch.setenv("AWS_SESSION_TOKEN", TOKEN)
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://{endpoint}")
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        con = _connect_httpfs(
            before_lock=lambda c: attach_object_store(
                c,
                f"s3://{bucket}/",
                region="us-east-1",
                scope=f"s3://{bucket}",
                name="__fluid_s3_0",
            )
        )
        try:
            rel = query_relation(
                con, f"SELECT sum(flowers) FROM read_csv('s3://{bucket}/beds.csv')"
            )
            assert rel.fetchall() == [(7,)]
            assert con.execute(f"SELECT current_setting('{SETTINGS[1]}')").fetchall() == [("",)]
        finally:
            con.close()


def test_a_connection_with_no_secret_of_its_own_still_reads_with_the_environment_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The credentials move from the settings into a secret a query cannot read."""
    from tests.build_runners import _duckdb_moto

    bucket = "garden"
    for endpoint, s3 in _duckdb_moto.moto_s3(monkeypatch, bucket):
        s3.put_object(Bucket=bucket, Key="beds.csv", Body=b"bed,flowers\nnorth,3\nsouth,4\n")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", _duckdb_moto.DUMMY_KEY)
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET)
        monkeypatch.setenv("AWS_SESSION_TOKEN", TOKEN)

        def settings_only(con: Any) -> None:
            con.execute(f"SET s3_endpoint = '{endpoint}'")
            con.execute("SET s3_url_style = 'path'")
            con.execute("SET s3_use_ssl = false")
            con.execute("SET s3_region = 'us-east-1'")

        con = _connect_httpfs(before_lock=settings_only)
        try:
            rel = query_relation(
                con, f"SELECT sum(flowers) FROM read_csv('s3://{bucket}/beds.csv')"
            )
            assert rel.fetchall() == [(7,)]
            for name in SETTINGS:
                assert con.execute(f"SELECT current_setting('{name}')").fetchall() == [("",)]
            shown = con.execute("SELECT name, secret_string FROM duckdb_secrets()").fetchall()
            assert sorted(row[0] for row in shown) == [
                "__fluid_environment_gcs",
                "__fluid_environment_s3",
            ]
            assert SECRET not in repr(shown) and TOKEN not in repr(shown)
        finally:
            con.close()


def test_a_connection_with_a_secret_of_its_own_gets_no_second_one(
    aws_environment: None,
) -> None:
    def own(con: Any) -> None:
        con.execute("CREATE SECRET forge_garden (TYPE s3, KEY_ID 'AKIAOWN', SECRET 'own-value')")

    con = _connect_httpfs(before_lock=own)
    try:
        names = [row[0] for row in con.execute("SELECT name FROM duckdb_secrets()").fetchall()]
        assert "__fluid_environment_s3" not in names and "forge_garden" in names
    finally:
        con.close()
