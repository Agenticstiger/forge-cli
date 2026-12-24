# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The profiler's Kafka connection comes from the operator's environment, and refuses to leak."""

from __future__ import annotations

import pytest

from fluid_build.credentials.protected_env import is_protected_env_key
from fluid_build.profiler._kafka_client import client_settings
from fluid_build.profiler.sources import SourceError

pytestmark = pytest.mark.unit

BROKERS = {"KAFKA_BOOTSTRAP_SERVERS": "b1.example.com:9093, b2.example.com:9093"}
LOGIN = {
    "KAFKA_SASL_USERNAME": "coach",
    "KAFKA_SASL_PASSWORD": "whistle-word",  # pragma: allowlist secret
}
PEM = "-----BEGIN CERTIFICATE-----\nbm90IG9uZQ==\n-----END CERTIFICATE-----\n"


def test_tls_is_on_unless_the_operator_turns_it_off():
    assert client_settings(BROKERS) == {
        "bootstrap.servers": "b1.example.com:9093,b2.example.com:9093",
        "security.protocol": "SSL",
        "ssl.endpoint.identification.algorithm": "https",
        "enable.ssl.certificate.verification": True,
    }
    plain = client_settings({**BROKERS, "KAFKA_ENABLE_TLS": "false"})
    assert plain["security.protocol"] == "PLAINTEXT" and "ssl.ca.location" not in plain


@pytest.mark.parametrize(
    "named, sent",
    [
        (None, "PLAIN"),
        (" ", "PLAIN"),
        ("plain", "PLAIN"),
        ("SCRAM-SHA256", "SCRAM-SHA-256"),
        ("scram-sha512", "SCRAM-SHA-512"),
    ],
)
def test_a_login_goes_over_tls_with_the_mechanism_the_operator_names(named, sent):
    given = {**BROKERS, **LOGIN, **({"KAFKA_SASL_MECHANISM": named} if named else {})}
    found = client_settings(given)
    assert found["security.protocol"] == "SASL_SSL" and found["sasl.mechanism"] == sent
    assert (found["sasl.username"], found["sasl.password"]) == ("coach", "whistle-word")


def test_a_certificate_is_a_file_or_its_text():
    given = {"KAFKA_CA_CERT": "/etc/ca.pem", "KAFKA_CLIENT_CERT": PEM, "KAFKA_CLIENT_KEY": "/k.pem"}
    found = client_settings({**BROKERS, **given})
    assert found["ssl.ca.location"] == "/etc/ca.pem" and found["ssl.key.location"] == "/k.pem"
    assert found["ssl.certificate.pem"] == PEM and "ssl.certificate.location" not in found


@pytest.mark.parametrize(
    "given",
    [
        {},
        {"KAFKA_BOOTSTRAP_SERVERS": "coach:whistle-word@b1.example.com:9093"},
        {"KAFKA_BOOTSTRAP_SERVERS": "169.254.169.254:9092"},
        {**BROKERS, **LOGIN, "KAFKA_ENABLE_TLS": "false"},
        {**BROKERS, **LOGIN, "KAFKA_SKIP_VERIFY": "true"},
        {**BROKERS, **LOGIN, "KAFKA_SASL_MECHANISM": "gssapi"},
        {**BROKERS, "KAFKA_SASL_USERNAME": "coach"},
        {**BROKERS, "KAFKA_SASL_PASSWORD": "whistle-word"},  # pragma: allowlist secret
        {**BROKERS, "KAFKA_CLIENT_CERT": PEM},
        {**BROKERS, "KAFKA_CLIENT_KEY": "/k.pem"},
    ],
)
def test_settings_that_would_leak_or_half_work_are_refused_without_their_values(given):
    with pytest.raises(SourceError) as refused:
        client_settings(given)
    assert "KAFKA_" in str(refused.value)
    for secret in ("whistle-word", "coach", "example.com", "BEGIN"):
        assert secret not in str(refused.value)


@pytest.mark.parametrize(
    "variable",
    [
        "KAFKA_BOOTSTRAP_SERVERS",
        "KAFKA_ENABLE_TLS",
        "KAFKA_SKIP_VERIFY",
        "KAFKA_CA_CERT",
        "KAFKA_SASL_MECHANISM",
    ],
)
def test_a_projects_own_env_file_cannot_say_where_a_login_goes(variable):
    assert is_protected_env_key(variable)
