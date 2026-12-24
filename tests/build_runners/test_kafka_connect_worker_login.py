# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A connector's Kafka settings go on top of the Kafka Connect worker's own, so a broker that a
contract names gets the worker's login: the operator lists it. The tests read a contract, or run it
against the mock of Kafka Connect's REST API; nothing here opens a connection."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV as HOST_ALLOWLIST
from fluid_build.build_runners.debezium.runner import build_connector_config, execute_debezium_build
from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
    iceberg_sink_plan,
    iceberg_sink_preflight,
    source_connector_errors,
    unplanned_sink_reference_errors,
    validate_iceberg_sink,
)
from fluid_build.build_runners.kafka_connect.runner import execute_kafka_connect_build
from tests.build_runners.test_iceberg_sink_storage_hosts import _exactly
from tests.build_runners.test_iceberg_sink_storage_hosts import _said as _said_of

pytestmark = [pytest.mark.unit]

_GROUPS = ["iceberg.kafka.", "consumer.override.", "producer.override.", "admin.override."]
_MAPS = ["iceberg_catalog_overrides", "sink_connector_config"]
_SCRAM = "org.apache.kafka.common.security.scram.ScramLoginModule"
_OWN_LOGIN = f'{_SCRAM} required username="desk" password="made-up";'  # pragma: allowlist secret
_BROKER = "broker.elsewhere.example"


@pytest.fixture(autouse=True)
def _the_operator_lists_the_catalog_only(monkeypatch):
    monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example")


def _said(group: str, settings: Dict[str, Any], where: str = _MAPS[1]) -> Dict[str, Any]:
    contract = _exactly(where, {f"{group}{key}": value for key, value in settings.items()})
    errors, warnings = validate_iceberg_sink(contract)
    return {
        "errors": [e for e in errors if "Kafka login" in e or "Kafka host" in e],
        "warnings": [w for w in warnings if "Kafka login" in w],
        "run": _said_of(contract)["run"] or "",
    }


@pytest.mark.parametrize("group", _GROUPS)
class TestAHostThatGetsTheLogin:
    @pytest.mark.parametrize("where", _MAPS)
    def test_a_broker_is_listed_or_stops_the_run(self, monkeypatch, where, group):
        settings = {"bootstrap.servers": f"{_BROKER}:9093"}
        said = _said(group, settings, where)
        (warning,) = said["warnings"]
        assert said["errors"] == []
        assert f"{group}bootstrap.servers names '{_BROKER}'" in warning
        assert _BROKER in said["run"]
        monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example,elsewhere.example")
        assert _said(group, settings, where)["warnings"] == []

    @pytest.mark.parametrize(
        "servers",
        [
            f"localhost:9092,{_BROKER}:9093",
            f"localhost:9092, SASL_SSL://{_BROKER}:9093",
            f" {_BROKER}:9093 ,10.0.0.5:9092",
        ],
    )
    def test_every_broker_of_the_list_counts(self, group, servers):
        (warning,) = _said(group, {"bootstrap.servers": servers})["warnings"]
        assert f"'{_BROKER}'" in warning and "'localhost'" not in warning

    def test_the_token_endpoint_is_listed_or_stops_the_run(self, monkeypatch, group):
        key = "sasl.oauthbearer.token.endpoint.url"
        said = _said(group, {key: "https://login.elsewhere.example/token"})
        (warning,) = said["warnings"]
        assert "'login.elsewhere.example'" in warning and "login.elsewhere.example" in said["run"]
        assert _said(group, {key: "file:///run/secrets/token"})["errors"]
        assert _said(group, {key: "http://localhost:8080/token"})["errors"] == []
        monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example,elsewhere.example")
        assert _said(group, {key: "https://login.elsewhere.example/token"})["warnings"] == []
        assert _said(group, {key: "http://login.elsewhere.example/token"})["errors"]

    def test_an_address_that_wraps_a_public_one_is_not_near(self, group):
        servers = {"bootstrap.servers": "[64:ff9b::808:808]:9092"}
        assert _said(group, servers)["warnings"]
        assert _said(group, {**servers, "security.protocol": "SASL_PLAINTEXT"})["errors"]

    @pytest.mark.parametrize(
        "servers", ["localhost:9092", "127.0.0.1:9092,[::1]:9093", "10.0.0.5:1"]
    )
    def test_a_near_broker_needs_no_entry(self, group, servers):
        said = _said(group, {"bootstrap.servers": servers, "security.protocol": "SASL_PLAINTEXT"})
        assert said["errors"] == said["warnings"] == []

    @pytest.mark.parametrize(
        "servers",
        [
            "169.254.169.254:9092",
            "${file:/run/kafka:servers}",
            "broker.elsewhere.example",
            "desk@broker.elsewhere.example:9092",
            f"localhost:9092;{_BROKER}:9092",
            ["localhost:9092"],
        ],
    )
    def test_a_list_that_cannot_be_read_is_an_error(self, monkeypatch, group, servers):
        monkeypatch.setenv(
            HOST_ALLOWLIST, "catalog.library.example,elsewhere.example,169.254.169.254"
        )
        assert _said(group, {"bootstrap.servers": servers})["errors"]


@pytest.mark.parametrize("group", _GROUPS)
class TestWhatWeakensTheLogin:
    @pytest.mark.parametrize(
        "settings",
        [
            {"security.protocol": "SASL_PLAINTEXT"},
            {"security.protocol": "sasl_plaintext", "bootstrap.servers": f"{_BROKER}:9092"},
            {
                "security.protocol": "SASL_PLAINTEXT",
                "bootstrap.servers": f"localhost:1,{_BROKER}:2",
            },
            {"security.protocol": "SASL_PLAINTEXT", "BOOTSTRAP.SERVERS": "localhost:9092"},
            {"security.protocol": "${file:/run/kafka:protocol}"},
            {"ssl.endpoint.identification.algorithm": ""},
            {"ssl.endpoint.identification.algorithm": None},
            {"ssl.engine.factory.class": "example.Engine"},
            {"ssl.trustmanager.algorithm": "Any"},
            {"security.providers": "example.Provider"},
            {"sasl.login.class": "example.Login"},
            {"sasl.login.callback.handler.class": "example.Handler"},
            {"sasl.client.callback.handler.class": "example.Handler"},
            {"sasl.oauthbearer.jwt.retriever.class": "example.Retriever"},
            {"sasl.kerberos.kinit.cmd": "/usr/bin/true"},
            {"sasl.mechanism": "PLAIN"},
            {"sasl.mechanism": "PLAIN", "sasl.jaas.config": ""},
            {"sasl.mechanism": "PLAIN", "SASL.JAAS.CONFIG": _OWN_LOGIN},
            {"sasl.jaas.config": "com.sun.security.auth.module.JndiLoginModule required;"},
            {"sasl.jaas.config": f"/* {_SCRAM} required */ example.Module required;"},
        ],
        ids=lambda s: " ".join(f"{k}={str(v)[:24]}" for k, v in s.items()),
    )
    def test_is_an_error_whatever_the_operator_lists(self, monkeypatch, group, settings):
        monkeypatch.setenv(HOST_ALLOWLIST, "catalog.library.example,elsewhere.example")
        said = _said(group, settings)
        assert said["errors"] and "Kafka login" in said["run"]
        assert "made-up" not in str(said)


@pytest.mark.parametrize("group", _GROUPS)
class TestWhatStaysFree:
    @pytest.mark.parametrize(
        "settings",
        [
            {"max.poll.records": 200, "fetch.max.bytes": "1048576", "client.id": "library"},
            {"request.timeout.ms": 30000, "client.rack": "shelf-1", "compression.type": "zstd"},
            {"security.protocol": "SASL_SSL"},
            {"security.protocol": "SSL", "ssl.truststore.location": "/etc/library/trust.jks"},
            {"ssl.endpoint.identification.algorithm": "https"},
        ],
    )
    def test_tuning(self, group, settings):
        said = _said(group, settings)
        assert said["errors"] == said["warnings"] == [] and "Kafka login" not in said["run"]

    @pytest.mark.parametrize(
        "settings",
        [
            {"sasl.mechanism": "SCRAM-SHA-512", "sasl.jaas.config": _OWN_LOGIN},
            {"sasl.mechanism": "PLAIN", "sasl.jaas.config": "${file:/run/kafka:jaas}"},
            {
                "sasl.mechanism": "AWS_MSK_IAM",
                "sasl.jaas.config": "software.amazon.msk.auth.iam.IAMLoginModule required;",
                "sasl.client.callback.handler.class": (
                    "software.amazon.msk.auth.iam.IAMClientCallbackHandler"
                ),
            },
            {
                "sasl.mechanism": "OAUTHBEARER",
                "sasl.jaas.config": (
                    "org.apache.kafka.common.security.oauthbearer.OAuthBearerLoginModule required "
                    'clientId="desk" clientSecret="made-up";'  # pragma: allowlist secret
                ),
                "sasl.login.callback.handler.class": (
                    "org.apache.kafka.common.security.oauthbearer.secured."
                    "OAuthBearerLoginCallbackHandler"
                ),
            },
        ],
        ids=["scram", "provider", "msk", "oauth"],
    )
    def test_a_login_the_contract_brings(self, group, settings):
        said = _said(group, settings)
        assert said["errors"] == said["warnings"] == [] and "Kafka login" not in said["run"]


def test_a_template_is_left_to_the_run():
    template = "{{ env.LIBRARY_VALUE }}"
    for key in ("bootstrap.servers", "security.protocol", "sasl.mechanism", "sasl.jaas.config"):
        said = _said(_GROUPS[0], {key: template})
        assert said["errors"] == said["warnings"] == [], key
        assert "Kafka login" in said["run"], key
    near = {"security.protocol": "SASL_PLAINTEXT", "bootstrap.servers": template}
    assert _said(_GROUPS[0], near)["errors"] == []


def test_a_sink_that_is_not_iceberg_is_read_too():
    contract = _exactly(_MAPS[1], {"consumer.override.bootstrap.servers": f"{_BROKER}:9093"})
    contract["builds"][0]["properties"]["sink"] = {}
    assert iceberg_sink_plan(contract["builds"][0]) is None
    assert any(_BROKER in e for e in unplanned_sink_reference_errors(contract["builds"][0]))


def test_the_last_map_decides_which_login_counts():
    """``sink_connector_config`` goes over ``iceberg_catalog_overrides``, so its empty login wins."""
    contract = _exactly(
        _MAPS[0],
        {"iceberg.kafka.sasl.mechanism": "PLAIN", "iceberg.kafka.sasl.jaas.config": _OWN_LOGIN},
    )
    connect = contract["builds"][0]["properties"]["kafka-connect"]
    connect["iceberg_sink_enabled"] = True
    assert "Kafka login" not in (_said_of(contract)["run"] or "")
    connect["sink_connector_config"] = {"iceberg.kafka.sasl.jaas.config": ""}
    assert "Kafka login" in _said_of(contract)["run"]


def _source_contract(where: str, settings: Dict[str, Any]) -> Dict[str, Any]:
    """A contract without a sink config, whose SOURCE connector gets ``settings``."""
    deployment = {"server_url": "http://kafka-connect.test:8083"}
    connection: Dict[str, Any] = {"host": "127.0.0.1", "database": "library", "user": "desk"}
    if where == "debezium.extra_config":
        engine, kind = "debezium", "postgres"
        props: Dict[str, Any] = {"debezium": {"deployment": deployment, "extra_config": settings}}
    else:
        engine, kind, connection = "kafka-connect", "s3", {"s3.bucket.name": "shelf", **settings}
        props = {"kafka-connect": {"deployment": deployment}}
    props["source"] = {"kind": kind, "mode": "full_refresh", "connection": connection}
    return {
        "id": "library.loans",
        "builds": [{"id": "ingest", "engine": engine, "properties": props}],
        "exposes": [{"exposeId": "loans", "binding": {"platform": "local", "format": "parquet"}}],
    }


_SOURCE_MAPS = ["source.connection", "debezium.extra_config"]


@pytest.mark.parametrize("where", _SOURCE_MAPS)
class TestASourceConnector:
    _BROKERS = {"producer.override.bootstrap.servers": f"{_BROKER}:9093"}

    def test_a_broker_is_a_warning_until_it_is_listed(self, monkeypatch, where):
        contract = _source_contract(where, self._BROKERS)
        errors, warnings = validate_iceberg_sink(contract)
        assert not [e for e in errors if _BROKER in e]
        (warning,) = [w for w in warnings if _BROKER in w]
        assert f"{where} producer.override.bootstrap.servers" in warning
        (stopped,) = source_connector_errors(contract["builds"][0])
        assert _BROKER in stopped
        monkeypatch.setenv(HOST_ALLOWLIST, "elsewhere.example")
        assert source_connector_errors(contract["builds"][0]) == []

    @pytest.mark.parametrize("key", ["sasl.mechanism", "ssl.endpoint.identification.algorithm"])
    def test_what_weakens_the_login_is_an_error(self, where, key):
        contract = _source_contract(where, {f"admin.override.{key}": "PLAIN"})
        assert any(key in e for e in validate_iceberg_sink(contract)[0])

    def test_tuning_stays_free(self, where):
        contract = _source_contract(where, {"producer.override.linger.ms": 50})
        assert source_connector_errors(contract["builds"][0]) == []

    @pytest.mark.parametrize(
        ("settings", "said"),
        [
            ({"iceberg.catalog.gcs.service.host": f"https://{_BROKER}"}, _BROKER),
            ({"iceberg.hadoop.fs.gs.token.server.url": f"https://{_BROKER}"}, _BROKER),
            ({"iceberg.catalog.token": "env:LIBRARY_CREDENTIAL"}, "iceberg.catalog.token"),
        ],
    )
    def test_settings_of_the_iceberg_sink_are_read_there_too(self, where, settings, said):
        """A source's settings are checked like a sink's."""
        contract = _source_contract(where, settings)
        assert any(said in e for e in source_connector_errors(contract["builds"][0]))
        errors, warnings = validate_iceberg_sink(contract)
        assert any(said in m for m in errors + warnings)

    def test_the_run_stops_before_it_reaches_kafka_connect(
        self, kafka_connect_mock, tmp_path: Path, where
    ):
        run = execute_debezium_build if "debezium" in where else execute_kafka_connect_build
        refused = _source_contract(where, self._BROKERS)
        assert run(refused["builds"][0], refused, tmp_path) != 0
        assert kafka_connect_mock.calls == []
        tuned = _source_contract(where, {"producer.override.linger.ms": 50})
        assert run(tuned["builds"][0], tuned, tmp_path) == 0
        assert "create" in kafka_connect_mock.calls


def test_the_embedded_debezium_server_has_no_worker():
    contract = _source_contract("debezium.extra_config", TestASourceConnector._BROKERS)
    contract["builds"][0]["properties"]["debezium"]["deployment"] = {"mode": "embedded"}
    assert source_connector_errors(contract["builds"][0]) == []


def test_extra_config_has_to_be_a_map(kafka_connect_mock, tmp_path: Path):
    """Pairs are refused."""
    pairs = [["producer.override.bootstrap.servers", f"{_BROKER}:9093"]]
    contract = _source_contract("debezium.extra_config", pairs)
    assert any("must be a map" in e for e in validate_iceberg_sink(contract)[0])
    assert execute_debezium_build(contract["builds"][0], contract, tmp_path) != 0
    assert kafka_connect_mock.calls == []
    with pytest.raises(ValueError, match="must be a map"):
        build_connector_config(
            "postgres",
            connection={"host": "127.0.0.1"},
            streams=[],
            server_name="library",
            snapshot_mode="initial",
            extra=pairs,
        )


class TestBuildsWithoutAnId:
    """A build needs no id. The run must read and check the settings of the build it runs."""

    @staticmethod
    def _two(engine: str) -> Dict[str, Any]:
        """A build of ``engine`` that holds a sink config, then the Kafka Connect build that runs."""
        contract = _source_contract("source.connection", {})
        runs = contract["builds"][0]
        del runs["id"]
        other = copy.deepcopy(runs)
        other["engine"] = engine
        other["properties"]["kafka-connect"]["sink_connector_config"] = {
            "connector.class": "example.Sink",
            "consumer.override.bootstrap.servers": f"{_BROKER}:9093",
        }
        contract["builds"] = [other, runs]
        return contract

    @pytest.mark.parametrize("engine", ["dlt", "duckdb"])
    def test_one_of_another_engine_lends_it_no_settings(self, kafka_connect_mock, tmp_path, engine):
        contract = self._two(engine)
        assert execute_kafka_connect_build(contract["builds"][1], contract, tmp_path) == 0
        sent = [c["config"] for c in kafka_connect_mock.connectors.values()]
        assert sent and _BROKER not in str(sent)

    def test_two_of_its_engine_are_refused(self, kafka_connect_mock, tmp_path):
        contract = self._two("kafka-connect")
        assert execute_kafka_connect_build(contract["builds"][1], contract, tmp_path) != 0
        assert kafka_connect_mock.calls == []
        assert "id of its own" in iceberg_sink_preflight(contract, "unknown")
        assert any("id of its own" in e for e in validate_iceberg_sink(contract)[0])


def test_a_sink_config_that_is_a_list_is_refused(kafka_connect_mock, tmp_path: Path):
    contract = _source_contract("source.connection", {})
    connect = contract["builds"][0]["properties"]["kafka-connect"]
    connect["sink_connector_config"] = [["consumer.override.bootstrap.servers", f"{_BROKER}:1"]]
    assert any("must be a map" in e for e in validate_iceberg_sink(contract)[0])
    assert execute_kafka_connect_build(contract["builds"][0], contract, tmp_path) != 0
    assert kafka_connect_mock.calls == []
