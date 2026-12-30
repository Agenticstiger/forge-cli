# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The operator lists the hosts of a JDBC catalog, and of an endpoint for Glue or DynamoDB, like
those of a REST, Nessie or Hive catalog. One form of a JDBC address is read; any other is refused.
Every test reads a contract only."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV as HOST_ALLOWLIST
from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
    iceberg_sink_preflight,
    validate_iceberg_sink,
)
from tests.build_runners.test_iceberg_sink_credential_receivers import _MAPS, _contract

pytestmark = [pytest.mark.unit]

HOST = "db.elsewhere.example"
DRIVERS = ["postgresql", "mysql", "mariadb"]
SECRET = "not-for-a-message"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _the_operator_lists_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HOST_ALLOWLIST, raising=False)


def _sink(where: Any, uri: str, **settings: str) -> Dict[str, Any]:
    named = {name.replace("__", "."): value for name, value in settings.items()}
    contract = _contract(where, {"type": "jdbc", "uri": uri, **named}, auth=None)
    contract["exposes"][0]["binding"]["location"]["catalog"] = "jdbc"
    return contract


def _in_the_binding(uri: str) -> Dict[str, Any]:
    contract = _contract(_MAPS[0], {}, auth=None)
    contract["exposes"][0]["binding"]["location"].update(uri=uri, catalog="jdbc")
    return contract


def _about(contract: Dict[str, Any], word: str) -> "tuple[List[str], List[str], Optional[str]]":
    """The errors and the warnings of ``validate`` with ``word`` in them, and why the run stops."""
    errors, warnings = validate_iceberg_sink(contract)
    stops = iceberg_sink_preflight(contract, "ingest")
    return [e for e in errors if word in e], [w for w in warnings if word in w], stops


class TestTheAddressThatIsRead:
    @pytest.mark.parametrize("driver", DRIVERS)
    @pytest.mark.parametrize("where", _MAPS)
    def test_its_host_is_listed_or_stops_the_run(self, monkeypatch, where, driver):
        contract = _sink(where, f"jdbc:{driver}://{HOST}:5432/iceberg")
        errors, (warning,), stops = _about(contract, HOST)
        assert errors == [] and f"names '{HOST}'" in warning
        assert stops is not None and HOST in stops
        monkeypatch.setenv(HOST_ALLOWLIST, "elsewhere.example")
        assert _about(contract, "jdbc") == ([], [], None)

    def test_the_one_of_the_binding_counts_too(self, monkeypatch):
        contract = _in_the_binding(f"jdbc:postgresql://{HOST}/iceberg")
        errors, (warning,), stops = _about(contract, HOST)
        assert errors == [] and f"binding.location.uri names '{HOST}'" in warning
        assert stops is not None and HOST in stops
        monkeypatch.setenv(HOST_ALLOWLIST, HOST)
        assert iceberg_sink_preflight(contract, "ingest") is None

    @pytest.mark.parametrize("where", _MAPS)
    def test_each_of_several_hosts_counts(self, monkeypatch, where):
        monkeypatch.setenv(HOST_ALLOWLIST, "one.example")
        contract = _sink(where, f"jdbc:postgresql://one.example,localhost:1,{HOST}:2/iceberg")
        _errors, (warning,), stops = _about(contract, "names '")
        assert HOST in warning and "'one.example'" not in warning
        assert stops is not None and HOST in stops

    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "10.0.0.5", "[::1]", "[fd00::5]"])
    @pytest.mark.parametrize("where", _MAPS)
    def test_a_near_one_needs_no_entry(self, where, host):
        contract = _sink(where, f"jdbc:postgresql://{host}:5432/iceberg")
        assert _about(contract, "uri") == ([], [], None)

    @pytest.mark.parametrize("host", ["169.254.169.254", "[fd00:ec2::254]"])
    def test_a_metadata_address_is_an_error_at_both(self, monkeypatch, host):
        monkeypatch.setenv(HOST_ALLOWLIST, host.strip("[]"))
        errors, _warnings, stops = _about(_sink(_MAPS[0], f"jdbc:mysql://{host}/c"), "metadata")
        assert len(errors) == 1 and stops is not None and "metadata" in stops


OTHER_FORMS = [
    f"jdbc:postgresql://{HOST}/iceberg?socketFactory=x",
    f"jdbc:postgresql://localhost/iceberg?PGHOST={HOST}",
    f"jdbc:postgresql://localhost@{HOST}/iceberg",
    f"jdbc:postgresql://reader:{SECRET}@{HOST}/iceberg",
    "jdbc:postgresql:iceberg",
    "jdbc:postgresql://localhost",
    "jdbc:postgresql://localhost/iceberg/more",
    "jdbc:postgresql://loc%61lhost/iceberg",
    "jdbc:postgresql://:5432/iceberg",
    f"jdbc:mysql://address=(host={HOST})(port=3306)/iceberg",
    f"jdbc:mysql://(host={HOST},port=3306)/iceberg",
    f"jdbc:mysql://[localhost,{HOST}]/iceberg",
    f"jdbc:mysql:loadbalance://{HOST}/iceberg",
    f"jdbc:mysql:replication://localhost,{HOST}/iceberg",
    f"jdbc:mysql+srv://{HOST}/iceberg",
    f"jdbc:mariadb:sequential://{HOST}/iceberg",
    f"jdbc:oracle:thin:@{HOST}:1521/iceberg",
    f"jdbc:sqlserver://{HOST};databaseName=iceberg",
    f"jdbc:h2:tcp://{HOST}/iceberg",
    f"jdbc:aws-wrapper:postgresql://{HOST}/iceberg",
    f"jdbc:sqlite::resource:https://{HOST}/iceberg.db",
    f"jdbc:sqlite://{HOST}/share/iceberg.db",
    f"jdbc:sqlite:\\\\{HOST}\\share\\iceberg.db",
    "jdbc:sqlite:iceberg.db?enable_load_extension=true",
    "jdbc:postgresql://localhost/${file:/etc/x:y}",
    "JDBC:POSTGRESQL://localhost/iceberg",
    "jdbc:postgresql://localhost/iceberg\n",
    # A driver may decode the scheme before it looks at it.
    f"jdbc%3Amysql://{HOST}/iceberg",
    f"%6Adbc:mysql://{HOST}/iceberg",
    f"jdbc%3Amysql:loadbalance://localhost,{HOST}/iceberg",
    f"jdbc%3amysql://localhost/iceberg?socksProxyHost={HOST}",
    f"mysql%2Bsrv://{HOST}/iceberg",
    f"{HOST}:5432/iceberg",
    f"jdbc:sqlite:file:%2F%2F{HOST}/share/iceberg.db",
    f"jdbc:sqlite:%5C%5C{HOST}/share/iceberg.db",
]


class TestAnyOtherAddress:
    @pytest.mark.parametrize("uri", OTHER_FORMS)
    @pytest.mark.parametrize("where", _MAPS)
    def test_is_refused_whatever_the_operator_lists(self, monkeypatch, where, uri):
        monkeypatch.setenv(HOST_ALLOWLIST, "elsewhere.example")
        errors, _warnings, stops = _about(_sink(where, uri), "jdbc:sqlite: with a plain file path")
        # The sink's settings are trimmed, so a line break at the end is none.
        if uri.endswith("\n"):
            assert errors == [] and stops is None
            return
        assert len(errors) == 1 and stops is not None
        assert "jdbc:postgresql://catalog-db:5432/iceberg" in errors[0]
        assert "outside the contract" in errors[0]
        assert SECRET not in errors[0] + stops and HOST not in errors[0]

    @pytest.mark.parametrize("uri", ["jdbc:h2:mem:x", f"jdbc%3Amysql://{HOST}/iceberg"])
    def test_in_the_binding_too(self, uri):
        read_as = "jdbc:sqlite: with a plain file path"
        errors, _warnings, stops = _about(_in_the_binding(uri), read_as)
        assert len(errors) == 1 and stops is not None and read_as in stops

    def test_with_a_catalog_class_of_its_own_too(self):
        """A binding's address counts as soon as the settings choose the catalog."""
        contract = _in_the_binding(f"jdbc:postgresql://{HOST}/iceberg")
        settings = contract["builds"][0]["properties"]["kafka-connect"]
        settings["iceberg_catalog_overrides"] = {"iceberg.catalog.catalog-impl": "example.Mine"}
        stops = iceberg_sink_preflight(contract, "ingest")
        assert stops is not None and HOST in stops

    @pytest.mark.parametrize(
        "uri",
        [
            "jdbc:sqlite::memory:",
            "jdbc:sqlite:iceberg.db",
            "jdbc:sqlite:/var/lib/iceberg/catalog.db",
            "jdbc:sqlite:file:/var/lib/iceberg/catalog.db",
            "jdbc:sqlite:C:/iceberg/catalog.db",
        ],
    )
    @pytest.mark.parametrize("where", _MAPS)
    def test_a_file_of_sqlite_names_no_host(self, where, uri):
        assert _about(_sink(where, uri), "uri") == ([], [], None)


class TestATemplate:
    """``fluid validate`` sees a template that the run renders."""

    def test_in_the_database_hides_no_host(self):
        contract = _sink(_MAPS[0], f"jdbc:postgresql://{HOST}/{{{{ env.LIBRARY_DB }}}}")
        errors, warnings = validate_iceberg_sink(contract)
        assert [w for w in warnings if f"names '{HOST}'" in w]
        assert not [e for e in errors if "is not read here" in e]

    def test_in_the_host_is_left_to_the_run(self):
        contract = _sink(_MAPS[0], "jdbc:postgresql://{{ env.LIBRARY_HOST }}/iceberg")
        errors, _warnings = validate_iceberg_sink(contract)
        assert not [e for e in errors if "is not read here" in e]


class TestTheSettingsOfTheDriver:
    URI = "jdbc:postgresql://localhost:5432/iceberg"

    @pytest.mark.parametrize(
        "name",
        [
            "PGHOST",
            "service",
            "socketFactory",
            "sslfactory",
            "loggerFile",
            "authenticationPluginClassName",
            "socksProxyHost",
            "SocksProxyHost",
            "dnsSrv",
            "host",
            "propertiesTransform",
            "allowLoadLocalInfile",
            "a-new-one",
        ],
    )
    @pytest.mark.parametrize("where", _MAPS)
    def test_one_that_is_not_known_is_refused_without_its_value(self, where, name):
        contract = _sink(where, self.URI, **{f"jdbc__{name}": SECRET})
        errors, _warnings, stops = _about(contract, f"jdbc.{name}")
        assert len(errors) == 1 and stops is not None and f"jdbc.{name}" in stops
        assert SECRET not in errors[0] + stops and "outside the contract" in errors[0]

    def test_a_quoted_key_of_debezium_is_the_same_key(self):
        contract = _sink(_MAPS[2], self.URI, **{'"jdbc__service"': SECRET})
        assert _about(contract, "jdbc.service")[2] is not None

    def test_the_names_are_shown_as_the_drivers_spell_them(self):
        (error,), _warnings, _stops = _about(_sink(_MAPS[0], self.URI, jdbc__x="1"), "jdbc.x")
        for name in ("sslmode", "useSSL", "currentSchema", "ApplicationName", "connectTimeout"):
            assert name in error

    @pytest.mark.parametrize(
        "name",
        [
            "user",
            "password",
            "ssl",
            "sslmode",
            "sslMode",
            "sslrootcert",
            "useSSL",
            "requireSSL",
            "verifyServerCertificate",
            "connectTimeout",
            "socketTimeout",
            "loginTimeout",
            "tcpKeepAlive",
            "currentSchema",
            "ApplicationName",
            "schema-version",
            "strict-mode",
            "init-catalog-tables",
        ],
    )
    @pytest.mark.parametrize("where", _MAPS)
    def test_a_plain_one_is_accepted(self, where, name):
        contract = _sink(where, self.URI, **{f"jdbc__{name}": "V1"})
        assert _about(contract, "jdbc.") == ([], [], None)


class TestAnEndpointOfGlueOrDynamoDb:
    """Its answer names the file with a table's metadata, as that of any other catalog."""

    @pytest.mark.parametrize("key", ["glue.endpoint", "dynamodb.endpoint"])
    @pytest.mark.parametrize("where", _MAPS)
    def test_is_listed_or_stops_the_run(self, monkeypatch, where, key):
        contract = _contract(where, {key: f"https://{HOST}"}, auth=None)
        errors, (warning,), stops = _about(contract, HOST)
        assert errors == [] and f"{key} names '{HOST}'" in warning
        assert stops is not None and HOST in stops
        monkeypatch.setenv(HOST_ALLOWLIST, HOST)
        assert _about(contract, key)[:2] == ([], [])

    @pytest.mark.parametrize(
        "host",
        [
            "{service}.eu-west-1.amazonaws.com",
            "{service}-fips.us-east-1.amazonaws.com",
            "{service}.cn-north-1.amazonaws.com.cn",
            "{service}.eu-west-1.api.aws",
            "localhost:4566",
            "10.0.0.5:4566",
        ],
    )
    @pytest.mark.parametrize("service", ["glue", "dynamodb"])
    def test_the_service_itself_and_a_near_one_need_no_entry(self, host, service):
        settings = {f"{service}.endpoint": f"https://{host.format(service=service)}"}
        for where in _MAPS:
            assert _about(_contract(where, settings, auth=None), "endpoint")[:2] == ([], [])

    @pytest.mark.parametrize(
        "host",
        [
            "glue.s3.amazonaws.com",
            "library-1.eu-west-1.elb.amazonaws.com",
            "abc.execute-api.eu-west-1.amazonaws.com",
            "glue.eu-west-1.amazonaws.com.elsewhere.example",
            "glue.eu-west-1.amazonaws.com@elsewhere.example",
        ],
    )
    def test_another_host_of_that_cloud_is_no_exception(self, host):
        contract = _contract(_MAPS[0], {"glue.endpoint": f"https://{host}"}, auth=None)
        errors, warnings, stops = _about(contract, "glue.endpoint")
        assert errors + warnings and stops is not None
