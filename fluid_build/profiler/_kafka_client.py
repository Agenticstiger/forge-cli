# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How the profiler's Kafka client reaches the brokers: the operator's environment, and only it.

The variables are the ones ``fluid apply --provider kafka`` hands its provider
(:mod:`fluid_build.iac.providers.kafka`), held to the same refusals: no metadata address, no
credential in plain text, no switched-off certificate check. TLS is on unless
``KAFKA_ENABLE_TLS`` turns it off, as it is there. A contract, a request and ``--source`` name no
broker and no credential, and a project's own ``.env`` cannot set the variables that say where a
credential goes (:mod:`fluid_build.credentials.protected_env`).

The settings built here are librdkafka's (its CONFIGURATION.md, BSD-2-Clause). No message holds
the value of a variable.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping

from fluid_build.profiler.sources import SourceError

__all__ = ["client_settings"]

_MECHANISMS = {
    "plain": "PLAIN",
    "scram-sha256": "SCRAM-SHA-256",
    "scram-sha512": "SCRAM-SHA-512",
}

#: The PEM variables, by librdkafka's setting for a file and for the text itself.
_CERTIFICATES = {
    "KAFKA_CA_CERT": ("ssl.ca.location", "ssl.ca.pem"),
    "KAFKA_CLIENT_CERT": ("ssl.certificate.location", "ssl.certificate.pem"),
    "KAFKA_CLIENT_KEY": ("ssl.key.location", "ssl.key.pem"),
}


def client_settings(environ: Mapping[str, str]) -> Dict[str, Any]:
    """librdkafka's connection settings from the operator's variables in *environ*."""
    from fluid_build.iac.providers import kafka

    refused = kafka.connection_refusals(environ)
    if refused:
        raise SourceError(" ".join([str(refused[0]), *refused[0].remediation]))
    settings: Dict[str, Any] = {"bootstrap.servers": ",".join(kafka.operator_brokers(environ))}
    tls = not kafka._falsy(environ.get("KAFKA_ENABLE_TLS"))
    username, password = environ.get("KAFKA_SASL_USERNAME"), environ.get("KAFKA_SASL_PASSWORD")
    if bool(username) != bool(password):
        raise SourceError(
            "KAFKA_SASL_USERNAME and KAFKA_SASL_PASSWORD go together: one of them is not set"
        )
    settings["security.protocol"] = ("SASL_" if username else "") + ("SSL" if tls else "PLAINTEXT")
    if username:
        named = str(environ.get("KAFKA_SASL_MECHANISM") or "").strip().lower() or "plain"
        settings.update(
            {
                "sasl.mechanism": _MECHANISMS[named],
                "sasl.username": username,
                "sasl.password": password,
            }
        )
    if tls:
        # librdkafka's own default, stated: the broker's certificate must name the host dialled.
        settings["ssl.endpoint.identification.algorithm"] = "https"
        settings["enable.ssl.certificate.verification"] = True
        settings.update(_certificates(environ))
    return settings


def _certificates(environ: Mapping[str, str]) -> Dict[str, str]:
    """The certificate settings: each variable holds a file's path or the PEM text itself."""
    if bool(environ.get("KAFKA_CLIENT_CERT")) != bool(environ.get("KAFKA_CLIENT_KEY")):
        raise SourceError(
            "KAFKA_CLIENT_CERT and KAFKA_CLIENT_KEY go together: one of them is not set"
        )
    found: Dict[str, str] = {}
    for variable, (location, pem) in _CERTIFICATES.items():
        value = environ.get(variable)
        if value:
            found[pem if "-----BEGIN" in value else location] = value
    return found
