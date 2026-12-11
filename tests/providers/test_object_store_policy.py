# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The operator's bucket allow list confines what a contract can make forge open.

The bucket in an ``s3://`` location comes from the contract and the credential from the operator.
With ``FLUID_OBJECT_STORE_ALLOWLIST`` set, a bucket it does not list is refused by name before an
extension is loaded, a secret is created or a request is made, for the landing, the embedded-SQL
build and ``fluid verify`` alike. Unset, nothing changes.
"""

from __future__ import annotations

from typing import Any, List

import pytest

from fluid_build.build_runners.duckdb.runner import _apply_destination_secret, attach_object_store
from fluid_build.providers._object_store_policy import (
    ALLOWLIST_ENV,
    ObjectStoreNotAllowedError,
    allowed_buckets,
    check_object_store_location,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("no_ambient_aws_identity")]


class _Recorder:
    """A DuckDB connection that records every statement it is asked to run."""

    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str, *a: Any) -> "_Recorder":
        self.statements.append(sql)
        return self


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.providers import _object_store_policy as policy

    monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
    for var in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"):
        monkeypatch.delenv(var, raising=False)
    policy._warn_unset_once.cache_clear()


class TestTheList:
    def test_unset_means_the_contract_chooses(self) -> None:
        assert allowed_buckets() is None
        check_object_store_location("s3://anything/at/all.csv")  # no error

    def test_an_empty_value_is_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "  ")
        assert allowed_buckets() is None

    def test_a_listed_bucket_is_allowed_in_any_scheme_case(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake, GS://orchard")
        for uri in ("s3://garden-lake/out/x.csv", "S3://Garden-Lake/", "gcs://orchard/k"):
            check_object_store_location(uri)

    @pytest.mark.parametrize(
        "uri",
        [
            "s3://orchard/x.csv",  # another bucket
            "s3://garden-lake-two/x.csv",  # a name that merely starts alike
            "gs://garden-lake/x.csv",  # another scheme
            "S3://other/x.csv",
        ],
    )
    def test_anything_else_is_refused_by_name_with_the_fix(
        self, monkeypatch: pytest.MonkeyPatch, uri: str
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        with pytest.raises(ObjectStoreNotAllowedError) as caught:
            check_object_store_location(uri)
        assert ALLOWLIST_ENV in caught.value.what and ALLOWLIST_ENV in caught.value.fix

    @pytest.mark.parametrize("entry", ["garden-lake", "s3://garden-lake/prefix", "s3://", "*"])
    def test_a_malformed_entry_is_refused_not_skipped(
        self, monkeypatch: pytest.MonkeyPatch, entry: str
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, f"s3://ok,{entry}")
        with pytest.raises(ObjectStoreNotAllowedError):
            allowed_buckets()

    def test_a_local_path_is_not_an_object_store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        check_object_store_location("out/members.parquet")


class TestRefusedBeforeAnyRequest:
    def test_the_shared_attach_refuses_before_loading_an_extension_or_making_a_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        con = _Recorder()
        with pytest.raises(ObjectStoreNotAllowedError):
            attach_object_store(con, "s3://orchard/x.csv", scope="s3://orchard")
        assert con.statements == []

    def test_a_listed_bucket_still_attaches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        con = _Recorder()
        attach_object_store(con, "s3://garden-lake/x.csv", scope="s3://garden-lake")
        assert any("INSTALL" in s for s in con.statements)

    def test_the_embedded_sql_build_refuses_an_unlisted_bucket_before_any_statement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.providers.local.local import LocalProvider

        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        provider = LocalProvider(project="local", region="local")
        con = _Recorder()
        with pytest.raises(ObjectStoreNotAllowedError):
            provider._attach_object_stores(
                con, [{"path": "s3://garden-lake/in/a.csv"}, {"path": "S3://orchard/out/b.csv"}]
            )
        assert not any("orchard" in s for s in con.statements)

    def test_the_embedded_sql_build_warns_once_when_no_list_is_set(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        from fluid_build.providers.local.local import LocalProvider

        provider = LocalProvider(project="local", region="local")
        provider._attach_object_stores(
            _Recorder(), [{"path": "s3://garden-lake/in/a.csv"}, {"path": "s3://orchard/out/b.csv"}]
        )
        assert capsys.readouterr().err.count(ALLOWLIST_ENV) == 1

    def test_the_acquisition_landing_refuses_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        con = _Recorder()
        with pytest.raises(ObjectStoreNotAllowedError):
            _apply_destination_secret(con, object(), "S3://orchard/out/members.parquet")
        assert con.statements == []

    def test_verify_refuses_before_it_opens_a_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import verify
        from fluid_build.providers import _duckdb_sandbox

        def _never(*a: Any, **k: Any) -> Any:
            raise AssertionError("a connection was opened")

        monkeypatch.setattr(_duckdb_sandbox, "secure_duckdb_connect", _never)
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        with pytest.raises(ObjectStoreNotAllowedError):
            verify._connect_object("s3://orchard/members.csv", None)

    def test_verify_reports_the_setting_in_the_expose_result(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
    ) -> None:
        from fluid_build.cli import verify

        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        expose = {
            "exposeId": "members",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "s3://orchard/members.csv"},
            },
        }
        result = verify._verify_local_file("members", expose, "parquet", tmp_path)
        assert result["status"] == "error"
        assert ALLOWLIST_ENV in result["error"] and "orchard" in result["error"]


class TestUnsetAndMetadataHosts:
    def test_unset_prints_one_warning_per_run_naming_the_variable(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        check_object_store_location("s3://orchard/a.csv")
        check_object_store_location("s3://garden-lake/b.csv")
        err = capsys.readouterr().err
        assert err.count(ALLOWLIST_ENV) == 1
        assert "your credentials" in err

    def test_a_set_list_prints_no_warning(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        check_object_store_location("s3://garden-lake/a.csv")
        assert capsys.readouterr().err == ""

    def test_a_local_path_prints_no_warning(self, capsys: pytest.CaptureFixture) -> None:
        check_object_store_location("out/members.csv")
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(
        "uri",
        [
            "http://169.254.169.254/latest/x.csv",
            "https://[fd00:ec2::254]/x.csv",
            "http://100.100.100.200/x.csv",
            "https://user@169.254.169.254:80/x.csv",
        ],
    )
    def test_a_metadata_host_is_refused_even_when_it_is_listed(
        self, monkeypatch: pytest.MonkeyPatch, uri: str
    ) -> None:
        host = uri.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1]
        monkeypatch.setenv(ALLOWLIST_ENV, f"{uri.split('://')[0]}://{host}")
        with pytest.raises(ObjectStoreNotAllowedError) as caught:
            check_object_store_location(uri)
        assert "metadata" in caught.value.what

    @pytest.mark.parametrize("var", ["AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL"])
    @pytest.mark.parametrize("value", ["http://169.254.169.254", "169.254.169.254:80"])
    def test_an_endpoint_override_at_a_metadata_address_is_refused_even_with_the_bucket_listed(
        self, monkeypatch: pytest.MonkeyPatch, var: str, value: str
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        monkeypatch.setenv(var, value)
        with pytest.raises(ObjectStoreNotAllowedError):
            check_object_store_location("s3://garden-lake/a.csv")

    def test_the_override_is_off_when_the_sdk_ignores_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        monkeypatch.setenv("AWS_ENDPOINT_URL", "http://169.254.169.254")
        monkeypatch.setenv("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "true")
        check_object_store_location("s3://garden-lake/a.csv")

    def test_an_ordinary_endpoint_override_is_fine(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:9000")
        check_object_store_location("s3://garden-lake/a.csv")


class TestAHostNoResolverAcceptsIsNotATraceback:
    @pytest.mark.parametrize(
        "uri", ["https://[bad/x", "https://a..b/x", "https://" + "a" * 70 + ".example/x"]
    )
    def test_a_location_with_an_unparseable_host_falls_to_the_transport(self, uri: str) -> None:
        check_object_store_location(uri)

    @pytest.mark.parametrize("endpoint", ["http://[::1", "a..b", "http://" + "a" * 70 + ".example"])
    def test_an_unparseable_endpoint_override_is_the_sdks_business(
        self, monkeypatch: pytest.MonkeyPatch, endpoint: str
    ) -> None:
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", endpoint)
        check_object_store_location("s3://garden-lake/a.csv")

    def test_the_warning_needs_no_stderr(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("sys.stderr", None)
        check_object_store_location("s3://garden-lake/a.csv")


class TestTheListIsStrictAboutTheShapeOfALocation:
    @pytest.mark.parametrize(
        "uri",
        [
            "s3://garden-lake/out/x.parquet?s3_endpoint=attacker.example",
            "s3://garden-lake/out/x.parquet#frag",
            "s3://garden-lake@attacker.example/x.csv",
            "s3://garden-lake:80/x.csv",
            "s3://user:hunter2@garden-lake/x.csv",  # pragma: allowlist secret
            "s3://garden lake/x.csv",
            "s3://garden-lake\n/x.csv",
        ],
    )
    def test_a_query_fragment_or_userinfo_is_refused_even_on_a_listed_bucket(
        self, monkeypatch: pytest.MonkeyPatch, uri: str
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        with pytest.raises(ObjectStoreNotAllowedError) as caught:
            check_object_store_location(uri)
        assert "hunter2" not in caught.value.what and "?" not in caught.value.what.split("'")[1]

    def test_without_a_list_the_shape_is_the_contracts_business(self) -> None:
        check_object_store_location("s3://garden-lake/out/x.parquet?versionId=3")

    def test_an_http_source_is_not_a_bucket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        check_object_store_location("https://data.example.org/open/x.csv")

    def test_a_malformed_list_does_not_touch_a_local_build(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ALLOWLIST_ENV, "not-an-entry")
        check_object_store_location("data/x.csv")
        check_object_store_location(None)


class TestTheDuckdbSourceIsCovered:
    def test_a_source_outside_the_list_is_refused_before_an_extension_loads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.build_runners.duckdb.runner import DuckdbRunner as DuckDBRunner

        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        con = _Recorder()

        class _Conn:
            uri = "s3://payroll-private/salaries.parquet"

        class _Source:
            kind = "filesystem"
            connection = _Conn()

        class _Ctx:
            source = _Source()
            contract: dict = {}

        runner = DuckDBRunner.__new__(DuckDBRunner)
        with pytest.raises(ObjectStoreNotAllowedError):
            runner._load_extensions(con, _Ctx())
        assert con.statements == []

    def test_a_stream_named_as_an_object_is_covered_when_there_is_no_uri(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.build_runners.duckdb.runner import DuckdbRunner as DuckDBRunner

        monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        con = _Recorder()

        class _Conn:
            uri = None

        class _Source:
            kind = "filesystem"
            connection = _Conn()
            streams = ["s3://payroll-private/salaries.parquet"]

        class _Ctx:
            source = _Source()
            contract: dict = {}

        runner = DuckDBRunner.__new__(DuckDBRunner)
        with pytest.raises(ObjectStoreNotAllowedError):
            runner._load_extensions(con, _Ctx())
        assert con.statements == []


def test_fluid_verify_help_names_the_setting() -> None:
    """The rendered help (the first sentence of the description only) still carries it."""
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "verify", "--help"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert ALLOWLIST_ENV in out.stdout + out.stderr


class TestTheSqlNamesNoUrlQuery:
    """An object-store URL in contract SQL carries no query string or fragment."""

    @staticmethod
    def _allow() -> Any:
        from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist

        return DuckDBAllowlist.none().with_remote("s3://garden-lake/out/")

    @pytest.mark.parametrize("listed", [True, False])
    @pytest.mark.parametrize(
        "literal",
        [
            "s3://garden-lake/out/y.parquet?s3_endpoint=attacker.example&s3_url_style=path",
            "S3://garden-lake/out/y.parquet?s3_endpoint=example.invalid",
            "s3a://garden-lake/out/y.parquet?s3_endpoint=h",
            "gs://garden-lake/out/y.parquet?s3_endpoint=h",
            "GCS://garden-lake/out/y.parquet#frag",
            "r2://garden-lake/out/y.parquet?s3_endpoint=h",
            "abfss://garden-lake@acct.dfs.core.windows.net/y.parquet?x=1",
            "az://garden-lake/y.parquet?x=1",
        ],
    )
    def test_refused_whether_or_not_a_list_is_set(
        self, monkeypatch: pytest.MonkeyPatch, literal: str, listed: bool
    ) -> None:
        from fluid_build.providers._duckdb_sandbox import confine_sql_paths

        if listed:
            monkeypatch.setenv(ALLOWLIST_ENV, "s3://garden-lake")
        else:
            monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        with pytest.raises(ObjectStoreNotAllowedError) as caught:
            confine_sql_paths(f"COPY t TO '{literal}'", self._allow())
        assert "not in the URL" in caught.value.fix
        assert "attacker" not in caught.value.what

    def test_a_plain_object_and_an_http_url_with_a_query_are_fine(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.providers._duckdb_sandbox import confine_sql_paths

        monkeypatch.delenv(ALLOWLIST_ENV, raising=False)
        confine_sql_paths(
            "SELECT * FROM read_parquet('s3://garden-lake/out/y.parquet') "
            "JOIN read_csv('https://library.example/rates.csv?token=1') USING (id)",
            self._allow(),
        )
