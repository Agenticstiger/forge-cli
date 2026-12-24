# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Next to ``sink.catalogAuth``, no override map chooses who receives the credential.

The operator pairs the credential with the catalog and the token endpoint. Every
test reads a contract only: nothing here opens a connection.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV as HOST_ALLOWLIST
from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
    iceberg_sink_preflight,
    validate_iceberg_sink,
)
from fluid_build.secrets.policy import ALLOWLIST_ENV as SECRET_REF_ALLOWLIST

pytestmark = [pytest.mark.unit]

_AUTHS: Dict[str, Dict[str, Any]] = {
    "oauth2": {
        "type": "oauth2",
        "credentialEnv": "LIBRARY_CREDENTIAL",
        "oauth2ServerUri": "https://login.library.example/token",
        "scope": "catalog",
    },
    "bearer": {"type": "bearer", "tokenEnv": "LIBRARY_CREDENTIAL"},
}
_ELSEWHERE = "https://elsewhere.example/sign"
_REASON = "goes only to the hosts the operator paired with it"
_RECEIVERS = [
    "s3.signer.uri",
    "s3.signer.endpoint",
    "signer.uri",
    "signer.endpoint",
    "rest.remote-signing.endpoint",
    "rest.remote-signing.config",
    "client.credentials-provider",
    "client.credentials-provider.credentials.uri",
    "client.refresh-credentials-endpoint",
    "gcs.oauth2.refresh-credentials-endpoint",
    "adls.refresh-credentials-endpoint",
    "header.host",
    "header.Host",
    "header.host ",
    "S3.Signer.URI",
    "Client.Refresh-Credentials-Endpoint",
]
_MAPS = ["iceberg_catalog_overrides", "sink_connector_config", "debezium.server.sink.config"]


@pytest.fixture(autouse=True)
def _the_operator_pairs_the_catalog_and_the_token_endpoint(monkeypatch):
    hosts = ("catalog.library.example", "login.library.example")
    monkeypatch.setenv(SECRET_REF_ALLOWLIST, ",".join(f"LIBRARY_CREDENTIAL@{h}" for h in hosts))
    monkeypatch.setenv(HOST_ALLOWLIST, ",".join(hosts))
    monkeypatch.setenv("LIBRARY_CREDENTIAL", "desk:made-up")


def _contract(where: str, settings: Dict[str, Any], auth: Optional[str] = "oauth2"):
    """An Iceberg sink whose map ``where`` holds ``settings``, as the engine spells them."""
    sink: Dict[str, Any] = {"format": "iceberg"}
    if auth:
        sink["catalogAuth"] = dict(_AUTHS[auth])
    properties: Dict[str, Any] = {"source": {"kind": "postgres"}, "sink": sink}
    if where == "debezium.server.sink.config":
        engine = "debezium"
        properties["debezium"] = {
            "deployment": {"mode": "embedded"},
            "server": {
                "sink": {"type": "iceberg", "iceberg_sink_enabled": True, "config": settings}
            },
        }
    else:
        engine = "kafka-connect"
        connect: Dict[str, Any] = {where: {f"iceberg.catalog.{k}": v for k, v in settings.items()}}
        if where == "sink_connector_config":
            connect["iceberg_sink_enabled"] = True
        properties["kafka-connect"] = connect
    return {
        "id": "library.loans",
        "builds": [{"id": "ingest", "engine": engine, "properties": properties}],
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "local",
                    "format": "iceberg",
                    "location": {
                        "catalog": "lakekeeper",
                        "uri": "https://catalog.library.example/catalog",
                        "warehouse": "library",
                        "database": "bronze",
                        "table": "loans",
                    },
                },
            }
        ],
    }


def _refusals(contract) -> list:
    return [e for e in validate_iceberg_sink(contract)[0] if _REASON in e]


class TestAMapThatChoosesTheReceiver:
    @pytest.mark.parametrize("key", _RECEIVERS)
    @pytest.mark.parametrize("where", _MAPS)
    def test_is_refused_by_validate_and_by_the_run(self, where, key):
        contract = _contract(where, {key: _ELSEWHERE})
        errors = validate_iceberg_sink(contract)[0]
        assert len(errors) == 1 and where in errors[0] and key in errors[0], errors
        assert _REASON in errors[0]
        assert _ELSEWHERE not in errors[0]
        stopped = iceberg_sink_preflight(contract, "ingest")
        assert stopped is not None and key in stopped

    @pytest.mark.parametrize("where", _MAPS)
    def test_is_refused_with_a_bearer_token_too(self, where):
        assert len(_refusals(_contract(where, {"s3.signer.uri": _ELSEWHERE}, "bearer"))) == 1

    @pytest.mark.parametrize("where", _MAPS)
    def test_has_one_message_for_all_its_keys(self, where):
        both = {"s3.signer.uri": _ELSEWHERE, "client.refresh-credentials-endpoint": "env:OTHER"}
        errors = validate_iceberg_sink(_contract(where, both))[0]
        assert len(errors) == 1, errors
        assert all(key in errors[0] for key in both)


class TestAQuotedKeyOnDebezium:
    """Debezium Server reads ``"uri"`` as ``uri``."""

    @pytest.mark.parametrize("auth", sorted(_AUTHS))
    @pytest.mark.parametrize(
        "key",
        [
            '"s3.signer.uri"',
            '"client.refresh-credentials-endpoint"',
            '"uri"',
            '"oauth2-server-uri"',
            '"token"',
            's3."signer.uri"',
            "s3.signer\\.uri",
        ],
    )
    def test_is_refused_by_validate_and_by_the_run(self, key, auth):
        contract = _contract("debezium.server.sink.config", {key: _ELSEWHERE}, auth)
        errors = validate_iceberg_sink(contract)[0]
        assert len(errors) == 1 and key in errors[0], errors
        assert "without a quote or a backslash" in errors[0]
        assert _ELSEWHERE not in errors[0]
        stopped = iceberg_sink_preflight(contract, "ingest")
        assert stopped is not None and "without a quote or a backslash" in stopped

    def test_has_one_message_whatever_its_value(self):
        contract = _contract("debezium.server.sink.config", {'"s3.region"': "env:OTHER"})
        errors = validate_iceberg_sink(contract)[0]
        assert len(errors) == 1 and "without a quote or a backslash" in errors[0], errors

    def test_is_left_alone_without_catalog_auth(self):
        contract = _contract("debezium.server.sink.config", {'"s3.region"': "x"}, auth=None)
        assert not any("without a quote" in e for e in validate_iceberg_sink(contract)[0])


class TestWhatStaysAllowed:
    @pytest.mark.parametrize("where", _MAPS)
    def test_signing_at_the_catalog_and_the_storage_settings(self, where):
        settings = {
            "s3.remote-signing-enabled": "true",
            "s3.endpoint": "https://storage.library.example",
            "client.refresh-credentials-enabled": "false",
            "client.region": "eu-central-1",
        }
        contract = _contract(where, settings)
        assert validate_iceberg_sink(contract)[0] == []
        assert iceberg_sink_preflight(contract, "ingest") is None

    @pytest.mark.parametrize("where", _MAPS)
    def test_a_sink_without_catalog_auth(self, where):
        assert _refusals(_contract(where, {"s3.signer.uri": _ELSEWHERE}, auth=None)) == []

    def test_a_kafka_connect_key_iceberg_does_not_read(self):
        contract = _contract("sink_connector_config", {})
        connect = contract["builds"][0]["properties"]["kafka-connect"]
        connect["sink_connector_config"] = {
            "consumer.override.client.refresh-credentials-endpoint": "x"
        }
        assert _refusals(contract) == []
