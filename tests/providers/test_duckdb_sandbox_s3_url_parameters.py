# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The sandbox reads an S3 URL as a name: no per-request settings in it, on either DuckDB line.

Before the lock, every sandboxed connection turns the URL parameters off: DuckDB 2.x with
``s3_enable_deprecated_url_parameters = false``, DuckDB 1.5.x with ``s3_url_compatibility_mode``.
The second also reads a glob literally, so on 1.5.x an S3 glob is refused before anything runs,
in contract SQL and in a declared location; on 2.x a glob lists the bucket as before.
"""

from __future__ import annotations

from typing import Any, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers import _object_store_policy as policy  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    _turn_off_s3_url_parameters,
    confine_sql_paths,
)
from tests.providers.test_duckdb_sandbox_secret_statements import (  # noqa: E402
    _connect,
    _listener,
    _own_secret,
    query_relation,
)

IS_2X = int(duckdb.__version__.split(".")[0]) >= 2


class _Con:
    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str) -> None:
        self.statements.append(sql)


class _Module:
    def __init__(self, version: str) -> None:
        self.__version__ = version


class TestTheSettingIsMadeByVersion:
    def test_2x_turns_the_deprecated_parameters_off_and_nothing_else(self) -> None:
        con = _Con()
        _turn_off_s3_url_parameters(con, _Module("2.0.1"))
        assert con.statements == ["SET GLOBAL s3_enable_deprecated_url_parameters = false"]

    def test_1_5_turns_compatibility_mode_on_and_never_tries_the_2x_setting(self) -> None:
        con = _Con()
        _turn_off_s3_url_parameters(con, _Module("1.5.6"))
        assert con.statements == ["SET GLOBAL s3_url_compatibility_mode = true"]


def _connect_httpfs(endpoint: str) -> Any:
    try:
        return _connect(extensions=["httpfs"], before_lock=_own_secret(endpoint))
    except duckdb.Error as exc:  # httpfs is not installed and there is no network
        pytest.skip(f"httpfs is not available: {exc}")


def test_the_setting_is_in_place_and_the_lock_holds_it() -> None:
    con = _connect_httpfs("127.0.0.1:9")
    try:
        name = "s3_enable_deprecated_url_parameters" if IS_2X else "s3_url_compatibility_mode"
        wanted = False if IS_2X else True
        assert con.execute(f"SELECT current_setting('{name}')").fetchall() == [(wanted,)]
        with pytest.raises(duckdb.Error):
            con.execute(f"SET {name} = {str(not wanted).lower()}")
        assert con.execute(f"SELECT current_setting('{name}')").fetchall() == [(wanted,)]
    finally:
        con.close()


def test_a_url_built_at_run_time_never_reaches_another_endpoint() -> None:
    own, own_seen = _listener()
    other, other_seen = _listener()
    try:
        con = _connect_httpfs(f"127.0.0.1:{own.server_port}")
        try:
            built = (
                "SELECT * FROM read_csv('s3://garden/beds.csv' || chr(63) || "
                f"'s3_endpoint=127.0.0.1:{other.server_port}&s3_use_ssl=false"
                "&s3_url_style=path')"
            )
            with pytest.raises(duckdb.Error):
                query_relation(con, built)
        finally:
            con.close()
        assert own_seen, "the engine's own endpoint was not used"
        assert not other_seen, "a setting carried in the URL reached another endpoint"
    finally:
        for server in (own, other):
            server.shutdown()
            server.server_close()


def test_an_exact_key_still_reads_through_the_engines_own_endpoint() -> None:
    own, own_seen = _listener()
    try:
        con = _connect_httpfs(f"127.0.0.1:{own.server_port}")
        try:
            with pytest.raises(duckdb.Error):
                query_relation(con, "SELECT * FROM read_csv('s3://garden/beds.csv')")
        finally:
            con.close()
        assert "/garden/beds.csv" in own_seen
    finally:
        own.shutdown()
        own.server_close()


@pytest.mark.skipif(not IS_2X, reason="a glob is expanded on DuckDB 2.x only")
def test_a_glob_lists_the_bucket_on_2x() -> None:
    own, own_seen = _listener()
    try:
        con = _connect_httpfs(f"127.0.0.1:{own.server_port}")
        try:
            with pytest.raises(duckdb.Error):
                query_relation(con, "SELECT * FROM read_csv('s3://garden/*.csv')")
        finally:
            con.close()
        assert any("list-type=2" in path for path in own_seen), own_seen
    finally:
        own.shutdown()
        own.server_close()


GLOBS = [
    "s3://garden/beds/*.csv",
    "s3://garden/**/beds.csv",
    "s3://garden/beds-[0-9].csv",
    "s3://garden/beds.{csv,tsv}",
    "S3://garden/beds/*.csv",
    "s3a://garden/beds/*.csv",
    "gs://garden/beds/*.csv",
    "gcs://garden/beds/*.csv",
    "r2://garden/beds/*.csv",
]


@pytest.fixture
def without_globs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(policy, "_duckdb_expands_s3_globs", lambda: False)


@pytest.mark.usefixtures("without_globs")
class TestAGlobIsRefusedOnDuckDB15:
    @pytest.mark.parametrize("url", GLOBS)
    def test_a_declared_location_with_a_glob(self, url: str) -> None:
        with pytest.raises(policy.ObjectStoreNotAllowedError) as caught:
            policy.check_object_store_location(url)
        text = f"{caught.value.what} {caught.value.why} {caught.value.fix}"
        assert "S3 globs need DuckDB 2.x (Python 3.11 or newer)" in text
        assert "On Python 3.11 or newer, upgrade DuckDB to 2.x." in text
        assert "On Python 3.10, which stays on DuckDB 1.5.x, name each object" in text

    @pytest.mark.parametrize("url", GLOBS)
    def test_a_url_literal_in_contract_sql(self, url: str) -> None:
        allow = DuckDBAllowlist.none().with_remote("s3://garden/")
        with pytest.raises(policy.ObjectStoreNotAllowedError):
            confine_sql_paths(f"SELECT * FROM read_csv('{url}')", allow)

    @pytest.mark.parametrize(
        "url",
        [
            "s3://garden/beds/2024-01.csv",
            "s3://garden/beds/part_1.parquet",
            "s3://garden/a(b)c.csv",
            "https://garden.example/beds/*.csv",
            "/data/beds/*.csv",
        ],
    )
    def test_a_name_without_a_glob_or_not_on_s3_is_left_alone(self, url: str) -> None:
        policy.refuse_s3_glob(url)
        allow = DuckDBAllowlist.none().with_remote("s3://garden/")
        confine_sql_paths(f"SELECT * FROM read_csv('{url}')", allow)


@pytest.mark.usefixtures("without_globs")
class TestWhereAGlobIsRefused:
    def test_a_pattern_in_a_string_is_text_when_no_remote_prefix_is_granted(self) -> None:
        sql = "SELECT regexp_matches(uri, 's3://[a-z0-9-]+/.+') FROM t"
        confine_sql_paths(sql, DuckDBAllowlist.none())
        with pytest.raises(policy.ObjectStoreNotAllowedError):
            confine_sql_paths(sql, DuckDBAllowlist.none().with_remote("s3://garden/"))

    def test_a_query_string_is_refused_with_or_without_a_remote_prefix(self) -> None:
        with pytest.raises(policy.ObjectStoreNotAllowedError):
            confine_sql_paths("SELECT 's3://garden/k?versionId=3'", DuckDBAllowlist.none())

    def test_a_declared_input_with_a_glob_is_refused_by_the_local_provider(self) -> None:
        from fluid_build.providers.local.local import _s3_bucket_regions

        with pytest.raises(policy.ObjectStoreNotAllowedError):
            _s3_bucket_regions([{"path": "s3://garden/beds/*.parquet"}])
        assert _s3_bucket_regions([{"path": "s3://garden/beds/a.parquet"}]) == {"garden": None}

    def test_discovery_refuses_a_remote_glob_before_it_connects(self) -> None:
        from fluid_build.cli.discover import filesystem

        with pytest.raises(policy.ObjectStoreNotAllowedError):
            filesystem._columns_for("s3://garden/beds/*.csv", "csv")


class TestACursorReadsTheSameSetting:
    def test_a_cursor_of_a_connection_with_httpfs_keeps_the_setting(self) -> None:
        con = _connect(extensions=["httpfs"])
        name = "s3_enable_deprecated_url_parameters" if IS_2X else "s3_url_compatibility_mode"
        want = False if IS_2X else True
        assert con.execute(f"SELECT current_setting('{name}')").fetchone()[0] is want
        assert con.cursor().execute(f"SELECT current_setting('{name}')").fetchone()[0] is want


class TestAGlobIsLeftAloneOnDuckDB2:
    @pytest.mark.parametrize("url", GLOBS)
    def test_nothing_is_refused(self, url: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(policy, "_duckdb_expands_s3_globs", lambda: True)
        policy.refuse_s3_glob(url)
        allow = DuckDBAllowlist.none().with_remote("s3://garden/")
        confine_sql_paths(f"SELECT * FROM read_csv('{url}')", allow)


def test_the_installed_duckdb_decides() -> None:
    if IS_2X:
        policy.refuse_s3_glob("s3://garden/beds/*.csv")
    else:
        with pytest.raises(policy.ObjectStoreNotAllowedError):
            policy.refuse_s3_glob("s3://garden/beds/*.csv")
