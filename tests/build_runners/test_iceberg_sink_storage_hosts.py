# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A storage host that a contract names for an Iceberg sink gets the worker's storage credential,
so the operator lists it. Every test reads a contract only: nothing here opens a connection."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV as HOST_ALLOWLIST
from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
    iceberg_sink_plan,
    iceberg_sink_preflight,
    unplanned_sink_reference_errors,
    validate_iceberg_sink,
)
from fluid_build.secrets.policy import ALLOWLIST_ENV as SECRET_REF_ALLOWLIST
from tests.build_runners.test_iceberg_sink_credential_receivers import _MAPS, _contract

pytestmark = [pytest.mark.unit]

_GCS = "gcs.service.host"
_ADLS = "adls.connection-string.library.dfs.core.windows.net"
_ELSEWHERE = "https://storage.elsewhere.example"


@pytest.fixture(autouse=True)
def _the_operator_lists_the_catalog_only(monkeypatch):
    hosts = ("catalog.library.example", "login.library.example")
    monkeypatch.setenv(SECRET_REF_ALLOWLIST, ",".join(f"LIBRARY_CREDENTIAL@{h}" for h in hosts))
    monkeypatch.setenv(HOST_ALLOWLIST, ",".join(hosts))
    monkeypatch.setenv("LIBRARY_CREDENTIAL", "desk:made-up")


def _exactly(where: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    """The contract whose map ``where`` holds ``settings`` under the keys as they are written."""
    contract = _contract(where, {}, auth=None)
    properties = contract["builds"][0]["properties"]
    if where == "debezium.server.sink.config":
        properties["debezium"]["server"]["sink"]["config"] = settings
    else:
        properties["kafka-connect"][where] = settings
    return contract


def _said(contract: Dict[str, Any]) -> Dict[str, Any]:
    errors, warnings = validate_iceberg_sink(contract)
    return {
        "errors": [e for e in errors if "storage" in e],
        "warnings": [w for w in warnings if "storage credential" in w],
        "run": iceberg_sink_preflight(contract, "ingest"),
    }


class TestAHostTheOperatorDidNotList:
    @pytest.mark.parametrize("auth", ["oauth2", None], ids=["catalog-auth", "no-catalog-auth"])
    @pytest.mark.parametrize("key", [_GCS, _ADLS])
    @pytest.mark.parametrize("where", _MAPS)
    def test_is_a_warning_in_validate_and_stops_the_run(self, where, key, auth):
        said = _said(_contract(where, {key: _ELSEWHERE}, auth=auth))
        assert said["errors"] == []
        (warning,) = said["warnings"]
        assert key in warning and "'storage.elsewhere.example'" in warning
        assert f"export {HOST_ALLOWLIST}=" in warning
        assert "storage.elsewhere.example" in (said["run"] or "")

    @pytest.mark.parametrize("key", [_GCS, _ADLS])
    def test_runs_once_it_is_listed(self, monkeypatch, key):
        monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example,elsewhere.example")
        for url in (_ELSEWHERE, _ELSEWHERE.replace("https", "http")):
            said = _said(_contract(_MAPS[0], {key: url}, auth=None))
            assert said == {"errors": [], "warnings": [], "run": None}

    @pytest.mark.parametrize("settings", [{_GCS.upper(): "https://storage.googleapis.com"}, {}])
    def test_is_found_beside_another_spelling_of_the_key(self, settings):
        both = {_GCS: _ELSEWHERE, **settings}
        assert _said(_contract(_MAPS[0], both, auth=None))["warnings"]

    def test_is_found_under_a_quoted_debezium_key(self):
        contract = _contract(_MAPS[2], {'gcs."service".host': _ELSEWHERE}, auth=None)
        assert _said(contract)["warnings"]

    @pytest.mark.parametrize("scheme", ["abfss", "ABFS", "wasbs"])
    def test_may_be_named_by_the_location(self, scheme):
        contract = _contract(_MAPS[0], {}, auth=None)
        location = contract["exposes"][0]["binding"]["location"]
        location["warehouse"] = f"{scheme}://shelf@account.elsewhere.example/loans"
        said = _said(contract)
        (warning,) = said["warnings"]
        assert "binding.location.warehouse names 'account.elsewhere.example'" in warning
        assert "account.elsewhere.example" in said["run"]

    @pytest.mark.parametrize(
        "account",
        [
            "elsewhere.example@library.dfs.core.windows.net",
            "library.dfs.core.windows.net@elsewhere.example",
        ],
    )
    def test_is_never_one_of_two(self, account):
        """An address with two hosts is refused."""
        contract = _contract(_MAPS[0], {}, auth=None)
        location = contract["exposes"][0]["binding"]["location"]
        location["warehouse"] = f"abfss://shelf@{account}/loans"
        said = _said(contract)
        assert "binding.location.warehouse" in said["errors"][0] and said["run"]
        location["warehouse"] = "abfss://shelf@library.dfs.core.windows.net/loans"
        assert _said(contract)["errors"] == _said(contract)["warnings"] == []


def test_a_location_that_a_hand_written_config_does_not_hold_is_not_judged():
    contract = _exactly(_MAPS[1], {"iceberg.tables": "bronze.loans"})
    contract["builds"][0]["properties"]["kafka-connect"]["iceberg_sink_enabled"] = False
    location = contract["exposes"][0]["binding"]["location"]
    location["warehouse"] = "abfss://shelf@account.elsewhere.example/loans"
    assert _said(contract)["warnings"] == []


class TestALocationUnderAnyKey:
    """An Azure location names its storage host, under whatever key it is written."""

    @pytest.mark.parametrize(
        ("where", "key"),
        [
            (_MAPS[0], "iceberg.catalog.warehouse"),
            (_MAPS[0], "iceberg.catalog.table-default.write.data.path"),
            (_MAPS[0], "iceberg.catalog.table-override.write.metadata.path"),
            (_MAPS[1], "iceberg.tables.auto-create-props.write.data.path"),
            (_MAPS[1], "iceberg.tables.auto-create-props.write.object-storage.path"),
            (_MAPS[1], "iceberg.hadoop.fs.defaultFS"),
            (_MAPS[2], "table-default.write.data.path"),
            (_MAPS[2], "fs.defaultFS"),
        ],
    )
    def test_is_listed_or_stops_the_run(self, monkeypatch, where, key):
        contract = _exactly(where, {key: "abfss://shelf@account.elsewhere.example/loans"})
        said = _said(contract)
        (warning,) = said["warnings"]
        assert f"{key} names 'account.elsewhere.example'" in warning
        assert "account.elsewhere.example" in said["run"]
        monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example,elsewhere.example")
        assert _said(contract)["warnings"] == []

    @pytest.mark.parametrize(
        "location",
        [
            "abfss://shelf@library.dfs.core.windows.net/loans",
            "s3://shelf/loans",
            "gs://shelf/loans",
        ],
    )
    def test_with_a_known_host_needs_no_entry(self, location):
        settings = {"table-default.write.data.path": location}
        assert _said(_exactly(_MAPS[2], settings))["warnings"] == []

    def test_a_setting_of_the_kafka_client_is_no_location(self):
        settings = {"consumer.override.client.id": "abfss://shelf@elsewhere.example/loans"}
        assert _said(_exactly(_MAPS[1], settings))["warnings"] == []


_HADOOP_HOSTS = [
    "fs.gs.storage.root.url",
    "fs.gs.token.server.url",
    "google.cloud.token.server.url",
    "fs.azure.account.oauth2.client.endpoint",
    "fs.azure.account.oauth2.client.endpoint.library.dfs.core.windows.net",
    "fs.azure.account.oauth2.refresh.token.endpoint",
    "fs.azure.account.oauth2.msi.authority",
    "dfs.adls.oauth2.refresh.url",
]


class TestAHadoopSetting:
    """``HadoopFileIO`` signs in with Hadoop's own settings, which both sinks take from a map."""

    @pytest.mark.parametrize("key", _HADOOP_HOSTS)
    @pytest.mark.parametrize("where", _MAPS[1:])
    def test_that_names_a_host_is_listed_or_stops_the_run(self, where, key):
        written = key if where == _MAPS[2] else f"iceberg.hadoop.{key}"
        said = _said(_exactly(where, {written: _ELSEWHERE + "/token"}))
        (warning,) = said["warnings"]
        assert f"{written} names 'storage.elsewhere.example'" in warning
        assert "storage.elsewhere.example" in said["run"]

    def test_a_switch_that_ends_like_a_host_name_is_none(self):
        settings = {"iceberg.hadoop.dfs.client.use.datanode.hostname": "true"}
        assert _said(_exactly(_MAPS[1], settings))["warnings"] == []

    @pytest.mark.parametrize("host", ["elsewhere.example:443", "elsewhere.example"])
    def test_that_names_a_host_without_a_scheme_is_read_too(self, host):
        for key in ("fs.azure.abfs.endpoint", "dfs.adls.library.hostname", "fs.oss.endpoint"):
            (warning,) = _said(_exactly(_MAPS[2], {key: host}))["warnings"]
            assert f"{key} names 'elsewhere.example'" in warning

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            (
                "fs.azure.account.oauth2.client.endpoint",
                "https://login.microsoftonline.com/t/token",
            ),
            ("fs.gs.token.server.url", "https://oauth2.googleapis.com/token"),
            ("fs.azure.abfs.endpoint", "127.0.0.1:10000"),
            ("fs.azure.account.oauth2.msi.endpoint", "http://169.254.169.254/metadata/identity"),
            ("fs.s3a.endpoint", _ELSEWHERE),
            ("fs.azure.always.use.https", "true"),
            ("fs.gs.project.id", "library"),
            (
                "fs.azure.account.oauth.provider.type",
                "org.apache.hadoop.fs.azurebfs.oauth2.ClientCredsTokenProvider",
            ),
        ],
    )
    @pytest.mark.parametrize("where", _MAPS[1:])
    def test_that_sends_no_secret_elsewhere_is_not_mentioned(self, where, key, value):
        written = key if where == _MAPS[2] else f"iceberg.hadoop.{key}"
        said = _said(_exactly(where, {written: value}))
        assert said["errors"] == said["warnings"] == []
        assert "storage" not in (said["run"] or "")

    @pytest.mark.parametrize("value", [False, "false", "no"])
    def test_that_turns_https_off_is_an_error(self, value):
        said = _said(_exactly(_MAPS[2], {"fs.azure.always.use.https": value}))
        assert "fs.azure.always.use.https" in said["errors"][0]
        assert said["run"]


class TestAHandWrittenConfigThatDeclaresNoIcebergSink:
    """Without ``sink.format: iceberg`` the runner still pushes the config as it is written."""

    @pytest.mark.parametrize(
        ("where", "key"),
        [(_MAPS[1], "iceberg.catalog.gcs.service.host"), (_MAPS[2], "gcs.service.host")],
    )
    def test_is_read_by_validate_and_by_the_run(self, monkeypatch, where, key):
        contract = _exactly(where, {key: _ELSEWHERE})
        properties = contract["builds"][0]["properties"]
        properties["sink"] = {}
        if where == _MAPS[2]:
            del properties["debezium"]["server"]["sink"]["iceberg_sink_enabled"]
        else:
            del properties["kafka-connect"]["iceberg_sink_enabled"]
        assert iceberg_sink_plan(contract["builds"][0]) is None
        errors, warnings = validate_iceberg_sink(contract)
        assert errors == [] and len(warnings) == 1
        assert "'storage.elsewhere.example'" in warnings[0]
        (stopped,) = unplanned_sink_reference_errors(contract["builds"][0])
        assert "'storage.elsewhere.example'" in stopped
        monkeypatch.setenv(HOST_ALLOWLIST, "elsewhere.example")
        assert unplanned_sink_reference_errors(contract["builds"][0]) == []


class TestAHostThatNeedsNoEntry:
    @pytest.mark.parametrize(
        ("key", "url"),
        [
            (_GCS, "https://storage.googleapis.com"),
            (_GCS, "https://storage.europe-west3.rep.googleapis.com/"),
            (_GCS, "http://localhost:4443"),
            (_GCS, "http://127.0.0.1:4443"),
            (_GCS, "http://10.1.2.3:4443"),
            (_ADLS, "https://library.dfs.core.windows.net"),
            (_ADLS, "http://localhost:10000/devstoreaccount1"),
            ("s3.endpoint", _ELSEWHERE),
        ],
    )
    def test_is_not_mentioned(self, key, url):
        said = _said(_contract(_MAPS[0], {key: url}, auth=None))
        assert said == {"errors": [], "warnings": [], "run": None}

    def test_without_a_credential_any_host_will_do(self):
        anonymous = {_GCS: _ELSEWHERE, "gcs.no-auth": "true"}
        assert _said(_contract(_MAPS[0], anonymous, auth=None))["warnings"] == []
        with_token = {**anonymous, "gcs.oauth2.token": "made-up"}
        assert _said(_contract(_MAPS[0], with_token, auth=None))["warnings"]

    @pytest.mark.parametrize(("key", "value"), [("GCS.no-auth", "true"), ("gcs.no-auth", " true")])
    @pytest.mark.parametrize("where", _MAPS)
    def test_a_setting_that_iceberg_does_not_read_so_changes_nothing(self, where, key, value):
        said = _said(_contract(where, {_GCS: _ELSEWHERE, key: value}, auth=None))
        assert said["warnings"] and "storage.elsewhere.example" in said["run"]


class TestWhatNoEntryClears:
    @pytest.mark.parametrize(
        "url",
        [
            "https://169.254.169.254",
            "https://desk:made-up@storage.elsewhere.example",  # pragma: allowlist secret
            "https://${file:/run/hosts:storage}",
            "env:STORAGE_HOST",
            "storage.elsewhere.example",
            "http://storage.googleapis.com.elsewhere.example@169.254.169.254",
        ],
    )
    @pytest.mark.parametrize("key", [_GCS, _ADLS])
    def test_is_an_error(self, monkeypatch, key, url):
        monkeypatch.setenv(
            HOST_ALLOWLIST, "catalog.library.example,elsewhere.example,169.254.169.254"
        )
        said = _said(_contract(_MAPS[0], {key: url}, auth=None))
        assert said["errors"] and said["run"]
        assert "made-up" not in str(said)

    @pytest.mark.parametrize(
        "host",
        ["googleapis.com.elsewhere.example", "evilgoogleapis.com", "core.windows.net.example"],
    )
    def test_a_host_that_only_looks_like_theirs_is_listed(self, host):
        assert _said(_contract(_MAPS[0], {_GCS: f"https://{host}"}, auth=None))["warnings"]

    def test_plain_http_to_a_public_storage_host_is_listed(self):
        plain = _contract(_MAPS[0], {_GCS: "http://storage.googleapis.com"}, auth=None)
        assert _said(plain)["warnings"]


@pytest.mark.parametrize("quoted_first", [True, False])
def test_a_quoted_twin_of_gcs_no_auth_that_says_no_counts(quoted_first):
    """SmallRye Config drops the quotes, and which of the two keys wins is not known here."""
    twins = [('gcs."no-auth"', "false"), ("gcs.no-auth", "true")]
    settings = {_GCS: _ELSEWHERE, **dict(twins if quoted_first else reversed(twins))}
    said = _said(_exactly(_MAPS[2], settings))
    assert said["warnings"] and "storage.elsewhere.example" in said["run"]


@pytest.mark.parametrize("engine", ["airbyte", "duckdb"])
def test_an_engine_without_such_a_sink_is_left_alone(engine):
    contract = _contract(_MAPS[0], {_GCS: _ELSEWHERE}, auth=None)
    contract["builds"][0]["engine"] = engine
    errors, warnings = validate_iceberg_sink(contract)
    assert not [m for m in errors + warnings if "storage credential" in m]


@pytest.mark.parametrize(
    "location",
    [
        "abfss://shelf.dfs.core.windows.net @elsewhere.example/loans",
        "abfss://localhost @elsewhere.example/loans",
    ],
)
def test_a_space_in_a_location_hides_no_host(location):
    contract = _exactly(_MAPS[2], {"table-default.write.data.path": location})
    assert "names 'elsewhere.example'" in _said(contract)["warnings"][0]


@pytest.mark.parametrize(
    "address", ["[64:ff9b::808:808]", "[2002:808:808::1]", "[2001:0:808:808::1]", "8.8.8.8"]
)
def test_an_address_that_wraps_a_public_one_is_listed(address):
    said = _said(_contract(_MAPS[0], {_GCS: f"https://{address}"}, auth=None))
    assert "is a public address" in said["warnings"][0] and said["run"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("fs.azure.shellkeyprovider.script", "/usr/bin/true"),
        ("fs.azure.account.keyprovider.library", "org.apache.hadoop.fs.azurebfs.services.ShellKey"),
        ("fs.azure.account.oauth.provider.type", "example.Provider"),
        ("fs.gs.auth.access.token.provider", "example.Provider"),
        ("google.cloud.auth.access.token.provider", "example.Provider"),
        ("fs.azure.shellkeyprovider.script.library", "/usr/bin/true"),
    ],
)
def test_a_class_or_command_that_hands_out_the_credential_is_an_error(key, value):
    said = _said(_exactly(_MAPS[1], {f"iceberg.hadoop.{key}": value}))
    assert key in said["errors"][0] and said["run"]


class TestACatalogThatGetsTheGoogleCredential:
    """``rest.auth.type: google`` signs in to the catalog's uri as the worker."""

    _HOST = "catalog.elsewhere.example"

    @pytest.mark.parametrize(
        "auth",
        [
            {"rest.auth.type": "google"},
            {"rest.auth.type": "org.apache.iceberg.gcp.auth.GoogleAuthManager"},
            {"rest.auth.type": "sigv4", "rest.auth.sigv4.delegate-auth-type": "google"},
        ],
    )
    @pytest.mark.parametrize("where", _MAPS)
    def test_is_listed_or_stops_the_run(self, monkeypatch, where, auth):
        contract = _contract(where, {**auth, "uri": f"https://{self._HOST}/v1"}, auth=None)
        errors, warnings = validate_iceberg_sink(contract)
        assert [w for w in warnings if "Google credential" in w and self._HOST in w], warnings
        assert self._HOST in iceberg_sink_preflight(contract, "ingest")
        monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example,elsewhere.example")
        errors, warnings = validate_iceberg_sink(contract)
        assert not [m for m in errors + warnings if "Google credential" in m]

    @pytest.mark.parametrize(
        ("uri", "listed"),
        [
            ("https://storage.googleapis.com/shelf", True),
            ("https://library.blob.core.windows.net/shelf", True),
            ("https://biglake.googleapis.com/iceberg/v1/restcatalog", False),
        ],
    )
    def test_only_their_own_catalogs_need_no_entry(self, uri, listed):
        contract = _contract(_MAPS[0], {"rest.auth.type": "google", "uri": uri}, auth=None)
        _errors, warnings = validate_iceberg_sink(contract)
        assert bool([w for w in warnings if "Google credential" in w]) is listed

    def test_an_address_of_the_binding_that_an_override_replaces_is_not_judged(self):
        settings = {"rest.auth.type": "google", "uri": "https://localhost:8443/v1"}
        contract = _contract(_MAPS[0], settings, auth=None)
        contract["exposes"][0]["binding"]["location"]["uri"] = f"http://{self._HOST}/v1"
        errors, warnings = validate_iceberg_sink(contract)
        assert not [m for m in errors + warnings if "Google credential" in m]

    def test_needs_https(self):
        settings = {"rest.auth.type": "google", "uri": f"http://{self._HOST}/v1"}
        errors, _warnings = validate_iceberg_sink(_contract(_MAPS[0], settings, auth=None))
        assert [e for e in errors if "Google credential" in e and "https" in e]

    @pytest.mark.parametrize("auth", ["none", "oauth2", "basic", "sigv4"])
    def test_other_types_send_what_the_contract_gives(self, auth):
        settings = {"rest.auth.type": auth, "uri": f"https://{self._HOST}/v1"}
        errors, warnings = validate_iceberg_sink(_contract(_MAPS[0], settings, auth=None))
        assert not [m for m in errors + warnings if "Google credential" in m]


def test_a_template_in_a_location_is_left_to_the_run():
    for location in (
        "abfss://shelf@{{ env.LIBRARY_ACCOUNT }}.dfs.core.windows.net/loans",
        "abfss://{{ env.LIBRARY_SHELF }}@library.dfs.core.windows.net/loans",
    ):
        contract = _exactly(_MAPS[2], {"table-default.write.data.path": location})
        errors, warnings = validate_iceberg_sink(contract)
        assert not [m for m in errors + warnings if "storage" in m], location


def test_a_template_is_left_to_the_run():
    contract = _contract(_MAPS[0], {_GCS: "https://{{ env.LIBRARY_STORAGE_HOST }}"}, auth=None)
    errors, warnings = validate_iceberg_sink(contract)
    assert not [m for m in errors + warnings if "storage credential" in m]
