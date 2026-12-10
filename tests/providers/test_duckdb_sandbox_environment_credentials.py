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
    _calls_a_refused_function,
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
        "SHOW http_proxy",
        "show s3_secret_access_key",
        "SELECT * FROM (SHOW threads)",
        "SELECT 1; SHOW http_proxy",
        "CREATE TEMP TABLE t AS SHOW 'home_directory'",
        'CREATE TEMP TABLE t AS SHOW "temp_directory"',
        "CREATE VIEW v AS SHOW 'secret_directory'",
        "SELECT 1 -- x\rSHOW http_proxy",
        "INSERT INTO t SHOW http_proxy",
        "SELECT 'a' AS http_proxy UNION BY NAME SHOW http_proxy",
        "SELECT * FROM (SUMMARIZE SHOW http_proxy)",
        "CREATE TEMP TABLE x AS SUMMARIZE SHOW http_proxy",
        "SUMMARIZE SHOW http_proxy",
        "SELECT 'x' UNION ALL SHOW http_proxy",
        "SELECT 1 EXCEPT SHOW http_proxy",
        "CREATE TABLE t AS SHOW http_proxy",
        "CREATE VIEW v AS SHOW http_proxy",
        "SELECT * FROM load_aws_credentials()",
        "SELECT 1 /* a */ ; -- b\n show http_proxy",
    ],
)
def test_a_statement_that_reads_a_setting_is_refused(sql: str) -> None:
    assert names_duckdb_setting_reader(sql)
    assert _calls_a_refused_function(sql)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        # A form this DuckDB does not parse never runs; one it does parse is refused here.
        with pytest.raises((DuckDBSandboxError, duckdb.ParserException)):
            query_relation(con, sql)
    finally:
        con.close()


def test_a_show_in_a_cte_is_refused_where_the_parser_takes_it() -> None:
    sql = "WITH s AS (SHOW http_proxy) SELECT * FROM s"
    assert names_duckdb_setting_reader(sql)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        with pytest.raises((DuckDBSandboxError, duckdb.ParserException)):
            query_relation(con, sql)
    finally:
        con.close()


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id AS show FROM public.customers",
        "SELECT id FROM public.customers WHERE note = '(show me)'",
        "SELECT t.show FROM t",
        "SELECT 1 AS show",
        'SELECT "show" FROM t',
        "SELECT 1 /* (show */",
        "SELECT id FROM public.customers -- (show",
    ],
)
def test_a_plain_use_of_the_word_is_not_a_show_query(sql: str) -> None:
    assert not names_duckdb_setting_reader(sql)
    assert not _calls_a_refused_function(sql)


def test_a_column_that_shares_the_name_is_not_a_call() -> None:
    assert not names_duckdb_setting_reader("SELECT current_setting FROM t")
    assert not names_duckdb_setting_reader("SELECT 'SHOW x' AS note")
    assert not names_duckdb_setting_reader('SELECT sum("show" * 2) FROM t')
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        rel = query_relation(con, 'SELECT sum("show" * 2) FROM (SELECT 3 AS "show")')
        assert rel.fetchall() == [(6,)]
    finally:
        con.close()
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
                "zz_fluid_environment_gcs",
                "zz_fluid_environment_r2",
                "zz_fluid_environment_s3",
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
        assert "zz_fluid_environment_s3" not in names and "forge_garden" in names
    finally:
        con.close()


# ── the proxy ────────────────────────────────────────────────────────────


def test_the_proxy_address_is_not_in_the_settings_and_a_proxied_read_still_goes_through_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.server
    import threading

    seen: list = []

    class _Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(self.headers.get("Proxy-Authorization"))
            body = b"bed,flowers\nnorth,3\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), _Proxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = (
        f"http://beds:proxy-pass-value@127.0.0.1:{server.server_port}"  # pragma: allowlist secret
    )
    monkeypatch.setenv("HTTP_PROXY", address)
    monkeypatch.setenv("http_proxy", address)
    allow = DuckDBAllowlist.none().with_remote("http://garden.test/")
    try:
        try:
            con = secure_duckdb_connect(":memory:", allow=allow, extensions=["httpfs"])
        except duckdb.Error as exc:
            pytest.skip(f"httpfs is not available: {exc}")
        try:
            for name in (
                "http_proxy",
                "azure_http_proxy",
                "http_proxy_username",
                "http_proxy_password",
            ):
                try:
                    value = con.execute(f"SELECT current_setting('{name}')").fetchall()
                except duckdb.Error:
                    continue  # this DuckDB has no such setting
                assert value in ([("",)], [(None,)]), name
            shown = repr(con.execute("SELECT * FROM duckdb_secrets()").fetchall())
            assert "proxy-pass-value" not in shown
            try:
                query_relation(
                    con, "SELECT * FROM read_csv('http://garden.test/beds.csv')"
                ).fetchall()
            except duckdb.Error:
                pass  # what the stand-in proxy answers is not under test: that it was asked is
            assert seen and all(header and header.startswith("Basic ") for header in seen)
        finally:
            con.close()
    finally:
        server.shutdown()


def test_a_connection_with_only_azure_loaded_has_no_proxy_address_in_its_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = "http://beds:proxy-pass-value@127.0.0.1:3128"  # pragma: allowlist secret
    monkeypatch.setenv("HTTP_PROXY", address)
    monkeypatch.setenv("http_proxy", address)
    try:
        con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none(), extensions=["azure"])
    except duckdb.Error as exc:  # azure is not installed and there is no network
        pytest.skip(f"azure is not available: {exc}")
    try:
        for name in ("http_proxy", "azure_http_proxy"):
            try:
                value = con.execute(f"SELECT current_setting('{name}')").fetchall()
            except duckdb.Error:
                continue
            assert value in ([("",)], [(None,)]), name
    finally:
        con.close()


class _RecordingConnection:
    """A connection that records what it is asked and answers every query with one empty row."""

    def __init__(self) -> None:
        self.statements: list = []

    def execute(self, sql: str) -> Any:
        self.statements.append(sql)
        return self

    def fetchall(self) -> list:
        return [("",)]


def test_a_connection_with_only_httpfs_loaded_never_names_an_azure_setting() -> None:
    from fluid_build.providers._duckdb_sandbox import _clear_environment_credentials

    recording = _RecordingConnection()
    _clear_environment_credentials(recording, duckdb, frozenset({"httpfs"}))
    assert not [sql for sql in recording.statements if "azure" in sql.lower()]
    recording = _RecordingConnection()
    _clear_environment_credentials(recording, duckdb, frozenset({"httpfs", "azure"}))
    assert [sql for sql in recording.statements if "azure_http_proxy" in sql]


def test_a_secret_scoped_to_one_bucket_does_not_stand_in_for_the_whole_scheme(
    aws_environment: None,
) -> None:
    def own(con: Any) -> None:
        con.execute(
            "CREATE SECRET forge_garden (TYPE s3, KEY_ID 'AKIAOWN', SECRET 'own-value', "
            "SCOPE 's3://garden')"
        )

    con = _connect_httpfs(before_lock=own)
    try:
        rows = con.execute("SELECT name, scope FROM duckdb_secrets()").fetchall()
        names = sorted(row[0] for row in rows)
        assert "forge_garden" in names and "zz_fluid_environment_s3" in names
        scopes = {row[0]: list(row[1]) for row in rows}
        assert scopes["forge_garden"] == ["s3://garden"]
        assert "s3a://" in scopes["zz_fluid_environment_s3"]
        assert names == sorted(names) and names[-1].startswith("zz_fluid_environment_")
    finally:
        con.close()


def test_a_connection_with_no_extension_has_no_proxy_address_in_its_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    address = "http://beds:proxy-pass-value@127.0.0.1:3128"  # pragma: allowlist secret
    monkeypatch.setenv("HTTP_PROXY", address)
    monkeypatch.setenv("http_proxy", address)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert con.execute("SELECT current_setting('http_proxy')").fetchall() in (
            [("",)],
            [(None,)],
        )
        assert "proxy-pass-value" not in repr(
            con.execute("SELECT * FROM duckdb_secrets()").fetchall()
        )
        for sql in (
            "INSERT INTO t SHOW http_proxy",
            "SELECT * FROM (SUMMARIZE SHOW http_proxy)",
            "SUMMARIZE SHOW http_proxy",
        ):
            with pytest.raises((DuckDBSandboxError, duckdb.ParserException)):
                query_relation(con, sql)
    finally:
        con.close()


def test_a_proxy_address_that_cannot_be_read_is_dropped_with_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers import _duckdb_sandbox

    warned: list = []
    monkeypatch.setattr(_duckdb_sandbox._log, "warning", lambda *a, **k: warned.append(a))
    monkeypatch.setenv("HTTP_PROXY", "http://[broken")
    monkeypatch.setenv("http_proxy", "http://[broken")
    plain = duckdb.connect()
    try:
        if not plain.execute("SELECT current_setting('http_proxy')").fetchone()[0]:
            pytest.skip("this DuckDB does not take its proxy from the environment")
    finally:
        plain.close()
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert con.execute("SELECT current_setting('http_proxy')").fetchall() in (
            [("",)],
            [(None,)],
        )
    finally:
        con.close()
    assert warned and "duckdb_proxy_not_held" in warned[0][0] and "broken" not in repr(warned)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 " + "/**/" * 10_000,
        "SELECT 1 " + "/*" * 10_000,
        "SELECT " + "/* a " * 20_000,
        "SELECT " + "/* " * 40_000,
        "SELECT " + "'a" * 10_000,
        "SELECT " + '"a' * 10_000,
        "SELECT 1 " + "--x" * 10_000,
        "SELECT " + "(" * 20_000,
        "SELECT " + "a " * 50_000,
    ],
)
def test_the_text_check_reads_a_long_run_of_marks_in_linear_time(sql: str) -> None:
    import time

    started = time.monotonic()
    names_duckdb_setting_reader(sql)
    assert time.monotonic() - started < 1.0


_FORMAT_CHARACTERS = ["\u200b", "\u2060", "\ufeff"]
_HIDDEN_NAMES = [
    "SELECT {c}current_setting('s3_secret_access_key')",
    "SELECT * FROM {c}load_aws_credentials()",
    "SELECT * FROM {c}duckdb_secrets()",
    "SELECT * FROM {c}which_secret('s3://b/k', 's3')",
    "SELECT * FROM {c}query('SELECT 1')",
    "{c}SHOW http_proxy",
    "SELECT 1; {c}SHOW http_proxy",
    "SELECT * FROM {c}read_csv('x.csv')",
]


@pytest.mark.parametrize("character", _FORMAT_CHARACTERS)
@pytest.mark.parametrize("template", _HIDDEN_NAMES)
def test_an_invisible_format_character_outside_a_string_is_refused(
    character: str, template: str
) -> None:
    sql = template.format(c=character)
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        with pytest.raises(DuckDBSandboxError, match="invisible Unicode format character"):
            query_relation(con, sql)
        from fluid_build.providers._duckdb_sandbox import confine_sql_paths

        with pytest.raises(DuckDBSandboxError, match="invisible Unicode format character"):
            confine_sql_paths(sql, DuckDBAllowlist.none())
    finally:
        con.close()


@pytest.mark.parametrize("character", _FORMAT_CHARACTERS)
@pytest.mark.parametrize(
    "template",
    [
        "SELECT '{c}' AS a",
        'SELECT 1 AS "a{c}b"',
        "SELECT 1 -- note {c}",
        "SELECT 1 /* note {c} */",
    ],
)
def test_a_format_character_inside_a_string_a_quoted_name_or_a_comment_is_allowed(
    character: str, template: str
) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        assert query_relation(con, template.format(c=character)).fetchall() in (
            [(1,)],
            [("%s" % character,)],
        )
    finally:
        con.close()
