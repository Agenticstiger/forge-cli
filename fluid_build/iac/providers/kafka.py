# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Kafka IaC plugin: a FLUID contract's topics (and their registry subjects) on a Kafka-API broker.

A ``platform: kafka`` expose with ``format: kafka_topic`` becomes a ``kafka_topic`` of the
Mongey/kafka provider (MIT; https://github.com/Mongey/terraform-provider-kafka): its name from
``binding.location.topic``, its partitions, replication factor and settings from
``binding.properties.topic`` and ``lifecycle`` (``iac/kafka_topics.py``). The topic's value
subject, when ``binding.properties.registry`` is ``kind: confluent``, is registered as the
confluent plugin registers it (``emit_confluent_subjects``), so Apache Kafka with Confluent
Platform's registry is served end to end. Redpanda and Karapace are not claimed: nothing
has proved them here.

**A companion cloud.** ``kafka`` provisions a plane beside another cloud's, never instead
of it (``provider_match.COMPANION_CLOUDS``): automatic resolution drops it when the contract
declares another cloud, so every contract that applies today applies unchanged, and
``--provider kafka`` selects it on any contract. That pass has its own state
(``fluid/<id>/kafka/...``, the provider being a segment of every key) and its own plan.

**Where the broker is.** From the operator, never the contract: ``KAFKA_BOOTSTRAP_SERVERS``
(comma separated ``host:port``). The Mongey provider has no environment default for it, so
the module carries the list: not a secret, and it makes a saved plan bound to the cluster it
was made for. A contract's ``location.host`` must be one of those brokers, or the run is
refused: the operator's SASL password goes only where the operator pointed. Credentials
(``KAFKA_SASL_*``, ``KAFKA_ENABLE_TLS``, the certificates) are read by the provider from the
environment and never written into the module.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ...schema_registry.produced import cloud_bound
from ...schema_registry.reference import RegistryShapeError, produced_subjects
from ..base import UnsupportedBindingError
from ..importer import ImportBlock
from ..kafka_topics import TopicSpec, topic_config, topic_findings, topic_specs
from ..naming import safe_ident
from ..versions import required_providers

#: The operator's brokers: comma separated ``host:port``.
BOOTSTRAP_ENV = "KAFKA_BOOTSTRAP_SERVERS"
#: The operator's opt-in to send a SASL credential in plain text to a loopback broker.
PLAINTEXT_LOOPBACK_ENV = "FLUID_KAFKA_ALLOW_PLAINTEXT_LOOPBACK"

#: SASL mechanisms the Mongey provider serves that this plugin takes: user name and password.
_SASL_MECHANISMS = ("plain", "scram-sha256", "scram-sha512")

#: Addresses no broker is ever at: cloud metadata services. Refused even when the operator
#: lists one, so a mistyped or hijacked list cannot reach a credential endpoint.
_METADATA_NAMES = frozenset({"metadata", "metadata.google.internal", "instance-data"})
_METADATA_ADDRESSES = frozenset({"169.254.169.254", "100.100.100.200", "fd00:ec2::254"})

#: ``schemaEvolution.compatibility`` as a registry mode, on this plugin's topics only: the
#: confluent and Glue plugins keep their own default (an existing contract's registry mode
#: does not move). ``breaking`` says every change is allowed, which the registry calls NONE.
_EVOLUTION_MODES = {
    "backward_compatible": "BACKWARD_TRANSITIVE",
    "forward_compatible": "FORWARD_TRANSITIVE",
    "full_compatible": "FULL_TRANSITIVE",
    "breaking": "NONE",
}

#: What the operator must set, per refusal that the environment alone decides.
_ENVIRONMENT = {
    "kafka-bootstrap-unset": (f"{BOOTSTRAP_ENV} names the brokers (comma separated host:port)"),
    "kafka-host-not-operator": (
        f"{BOOTSTRAP_ENV} lists the broker the contract's location.host names"
    ),
    "kafka-bootstrap-invalid": f"{BOOTSTRAP_ENV} holds host:port entries only",
    "kafka-metadata-address": f"{BOOTSTRAP_ENV} names brokers, not a metadata address",
    "kafka-sasl-mechanism": "KAFKA_SASL_MECHANISM is plain, scram-sha256 or scram-sha512",
    "kafka-skip-verify": "KAFKA_SKIP_VERIFY is unset",
    "kafka-plaintext-credentials": "TLS is on for the SASL credential (KAFKA_ENABLE_TLS)",
}


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"kafka-{kind}", message, tuple(remediation))


def _truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in ("1", "t", "true", "yes", "on")


def _falsy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in ("0", "f", "false", "no", "off")


def split_broker(entry: str) -> Optional[Tuple[str, Optional[int]]]:
    """``(host, port)`` of one ``host:port`` (``[v6]:port`` too), ``None`` when unreadable."""
    text = entry.strip()
    if not text or any(c in text for c in " /@?#") or any(not c.isprintable() for c in text):
        return None
    has_port = False
    if text.startswith("["):
        host, closed, rest = text[1:].partition("]")
        if not closed or (rest and not rest.startswith(":")):
            return None
        port_text, has_port = rest[1:], bool(rest)
    elif text.count(":") == 1:
        host, _, port_text = text.partition(":")
        has_port = True
    else:
        host, port_text = text, ""
    if not host:
        return None
    if has_port:
        if not (port_text.isascii() and port_text.isdigit()) or not 0 < int(port_text) < 65536:
            return None
        return host.lower(), int(port_text)
    return host.lower(), None


def operator_brokers(environ: Mapping[str, str]) -> List[str]:
    """The brokers in ``KAFKA_BOOTSTRAP_SERVERS``, as the operator wrote them (``[]`` if unset)."""
    raw = str(environ.get(BOOTSTRAP_ENV) or "")
    return [part.strip() for part in raw.split(",") if part.strip()]


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_metadata(host: str) -> bool:
    host = host.rstrip(".").lower()
    if host in _METADATA_NAMES or host in _METADATA_ADDRESSES:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # ``2852039166`` and ``0xa9fea9fe`` are 169.254.169.254 to a resolver (inet_aton).
        try:
            address = ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, ValueError):
            return False
    # An IPv4 address written as an IPv4-mapped IPv6 one is the same address.
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None and (mapped.is_link_local or str(mapped) in _METADATA_ADDRESSES):
        return True
    return address.is_link_local or str(address) in _METADATA_ADDRESSES


def _binds_confluent(contract: Mapping[str, Any]) -> bool:
    """Whether an expose binds ``platform: confluent``: that plugin registers the subjects."""
    from ..provider_match import is_cloud

    return any(
        is_cloud((e.get("binding") or {}), "confluent")
        for e in contract.get("exposes") or []
        if isinstance(e, Mapping)
    )


def _confluent_subjects_here(contract: Mapping[str, Any]) -> bool:
    """Whether this plugin registers the contract's Confluent subjects: it does when it
    creates the topics and no confluent-bound expose lets the confluent plugin do it."""
    if _binds_confluent(contract):
        return False
    try:
        subjects = produced_subjects(contract)
    except RegistryShapeError:
        return False
    return any(s.ref.kind == "confluent" for s in subjects)


def _evolution_fallback(contract: Mapping[str, Any]) -> Optional[str]:
    evolution = contract.get("schemaEvolution")
    value = evolution.get("compatibility") if isinstance(evolution, Mapping) else None
    return _EVOLUTION_MODES.get(str(value)) if value is not None else None


def contract_refusals(contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """The refusals the contract alone decides: a topic that is invalid, has no block or no partitions."""
    found: List[UnsupportedBindingError] = []
    specs = list(topic_specs(contract))
    errors, _warnings, _notes = topic_findings(contract)
    for message in errors:
        found.append(_refusal("topic-invalid", message))
    for spec in specs:
        if spec.block is None:
            found.append(
                _refusal(
                    "topic-block-missing",
                    f"{spec.where}.binding.properties.topic is not declared, so topic "
                    f"{spec.name!r} has no partition count, and a topic created with one "
                    "partition by omission is a production surprise.",
                    "Declare binding.properties.topic with at least partitions (and "
                    "replicationFactor, cleanupPolicy, config as needed).",
                )
            )
    return found


def refusals(
    contract: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None
) -> List[UnsupportedBindingError]:
    """Every refusal ``emit`` would raise, the ones the contract alone decides first."""
    env = os.environ if environ is None else environ
    found = contract_refusals(contract)
    specs = list(topic_specs(contract))
    if specs:
        found.extend(_environment_refusals(contract, specs, env))
    return found


def _broker_list(
    env: Mapping[str, str],
) -> Tuple[List[Tuple[str, Optional[int]]], List[UnsupportedBindingError]]:
    """``(hosts, refusals)``: the operator's brokers parsed, or the one refusal that stops the run."""
    brokers = operator_brokers(env)
    if not brokers:
        return [], [
            _refusal(
                "bootstrap-unset",
                f"{BOOTSTRAP_ENV} is not set. The brokers come from the operator's environment, "
                "never from the contract: the SASL credential is sent where the operator "
                "pointed, not where a contract names.",
                f"Set {BOOTSTRAP_ENV} to the brokers, comma separated host:port.",
            )
        ]
    parsed = [split_broker(b) for b in brokers]
    hosts = [p for p in parsed if p is not None]
    if len(hosts) != len(parsed):
        return [], [
            _refusal(
                "bootstrap-invalid",
                f"{BOOTSTRAP_ENV} holds an entry that is not host:port.",
                f"Write {BOOTSTRAP_ENV} as host:port entries separated by commas "
                "(an IPv6 host as [::1]:9092).",
            )
        ]
    return hosts, []


def _metadata_refusals(hosts: Sequence[Tuple[str, Optional[int]]]) -> List[UnsupportedBindingError]:
    if not any(_is_metadata(host) for host, _port in hosts):
        return []
    return [
        _refusal(
            "metadata-address",
            f"{BOOTSTRAP_ENV} lists a cloud metadata or link-local address, which no "
            "broker is at and which is refused even when listed.",
            f"Remove it from {BOOTSTRAP_ENV}.",
        )
    ]


def _names_operator_broker(raw: Any, hosts: Sequence[Tuple[str, Optional[int]]]) -> bool:
    """Whether every broker a contract's ``location.host`` names is one the operator lists."""
    wanted = [split_broker(part) for part in str(raw).split(",")]
    if any(w is None for w in wanted):
        return False
    return all(
        any(w[0] == h and (w[1] is None or h_port is None or w[1] == h_port) for h, h_port in hosts)
        for w in wanted
        if w is not None
    )


def _host_refusals(
    specs: Sequence[TopicSpec], hosts: Sequence[Tuple[str, Optional[int]]]
) -> List[UnsupportedBindingError]:
    found: List[UnsupportedBindingError] = []
    for spec in specs:
        raw = ((spec.expose.get("binding") or {}).get("location") or {}).get("host")
        if raw is not None and not _names_operator_broker(raw, hosts):
            found.append(
                _refusal(
                    "host-not-operator",
                    f"{spec.where}.binding.location.host names a broker that "
                    f"{BOOTSTRAP_ENV} does not list. A contract cannot move the operator's "
                    "credentials to a host the operator did not name.",
                    f"List that broker in {BOOTSTRAP_ENV}, or remove location.host.",
                )
            )
    return found


def _transport_refusals(
    env: Mapping[str, str], hosts: Sequence[Tuple[str, Optional[int]]]
) -> List[UnsupportedBindingError]:
    """The SASL mechanism, TLS verification and plain-text credential rules."""
    found: List[UnsupportedBindingError] = []
    mechanism = str(env.get("KAFKA_SASL_MECHANISM") or "").strip().lower()
    if mechanism and mechanism not in _SASL_MECHANISMS:
        found.append(
            _refusal(
                "sasl-mechanism",
                f"KAFKA_SASL_MECHANISM is {mechanism!r}; this release takes "
                f"{', '.join(_SASL_MECHANISMS)} (user name and password).",
                "Use one of those, or create the topic outside forge-cli.",
            )
        )
    if _truthy(env.get("KAFKA_SKIP_VERIFY")):
        found.append(
            _refusal(
                "skip-verify",
                "KAFKA_SKIP_VERIFY is set: TLS certificates would not be checked, and the "
                "credential could go to any host that answers.",
                "Unset KAFKA_SKIP_VERIFY and give the provider the CA (KAFKA_CA_CERT).",
            )
        )
    sends_credential = bool(env.get("KAFKA_SASL_USERNAME") or env.get("KAFKA_SASL_PASSWORD"))
    if sends_credential and _falsy(env.get("KAFKA_ENABLE_TLS")):
        loopback = all(_is_loopback(host) for host, _port in hosts)
        if not (loopback and _truthy(env.get(PLAINTEXT_LOOPBACK_ENV))):
            found.append(
                _refusal(
                    "plaintext-credentials",
                    "A SASL credential is set and KAFKA_ENABLE_TLS is off, so the password "
                    "would travel in plain text.",
                    "Turn TLS on (unset KAFKA_ENABLE_TLS), or, for a broker on this machine "
                    f"only, set {PLAINTEXT_LOOPBACK_ENV}=1.",
                )
            )
    return found


def _environment_refusals(
    contract: Mapping[str, Any], specs: Sequence[TopicSpec], env: Mapping[str, str]
) -> List[UnsupportedBindingError]:
    hosts, stopped = _broker_list(env)
    if stopped:
        return stopped
    return [
        *_metadata_refusals(hosts),
        *_host_refusals(specs, hosts),
        *_transport_refusals(env, hosts),
    ]


class KafkaIacPlugin:
    """``IacProviderPlugin`` for the topics of a Kafka-API broker."""

    name = "kafka"
    required_providers = required_providers("kafka")
    #: Read by the provider (and by the confluent provider for a registered subject) from the
    #: environment, never written into the module. Exact names, no family: the provider reads
    #: no other. ``KAFKA_BOOTSTRAP_SERVERS`` is read by forge and goes into the module.
    credential_env_vars = (
        "KAFKA_SASL_USERNAME",
        "KAFKA_SASL_PASSWORD",
        "KAFKA_SASL_MECHANISM",
        "KAFKA_ENABLE_TLS",
        "KAFKA_CA_CERT",
        "KAFKA_CLIENT_CERT",
        "KAFKA_CLIENT_KEY",
        "SCHEMA_REGISTRY_ID",
        "SCHEMA_REGISTRY_REST_ENDPOINT",
        "SCHEMA_REGISTRY_API_KEY",
        "SCHEMA_REGISTRY_API_SECRET",
    )
    credential_env_prefixes: Tuple[str, ...] = ()
    #: ``tofu`` reads the module and the lock file under this name.
    dependency_lock = "kafka.terraform.lock.hcl"
    #: The refusals that depend on the environment alone: ``fluid plan`` warns instead of
    #: failing, since the plan and the apply may run with different variables.
    environment_refusals = _ENVIRONMENT
    #: ``fluid plan`` compares each schema this plugin registers with the version the apply's
    #: state holds, under the subject's mode (``cli/_plan_schema_compat.py``).
    checks_schema_compatibility = True

    def required_providers_for(self, contract: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
        """``kafka``, and ``confluent`` only when this plugin registers a subject."""
        if _confluent_subjects_here(contract):
            return required_providers("kafka", "confluent")
        return dict(self.required_providers)

    def emit_refusals(self, contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
        """The refusals ``emit`` would raise, with no network and no credential."""
        return refusals(contract)

    def emit_offline(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """The resources ``emit`` writes, with the contract's refusals but not the environment's:
        ``fluid plan`` compares schemas whatever brokers or credentials this shell has."""
        found = contract_refusals(contract)
        if found:
            raise found[0]
        return self._resources(contract)

    def emit(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        found = refusals(contract)
        if found:
            raise found[0]
        return self._resources(contract)

    def _resources(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        resources: Dict[str, Dict[str, Any]] = {}
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        for spec in topic_specs(contract):
            block = dict(spec.block or {})
            body: Dict[str, Any] = {
                "name": spec.name,
                "partitions": int(block["partitions"]),
                "replication_factor": int(block.get("replicationFactor", -1)),
            }
            config = topic_config(spec)
            if config:
                body["config"] = dict(sorted(config.items()))
            resources.setdefault("kafka_topic", {})[safe_ident(f"{cid}_{spec.name}")] = body
        if _confluent_subjects_here(contract):
            # Function-local: reading this cloud's plugin must not load the confluent one.
            from .confluent import emit_confluent_subjects

            emit_confluent_subjects(
                resources,
                contract,
                cid,
                refuse_foreign=False,
                compatibility_fallback=_evolution_fallback(contract),
            )
        return resources

    def emit_data(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        return {}

    def credential_env(self, env: Mapping[str, str]) -> Dict[str, str]:
        """The provider reads its own ``KAFKA_*`` variables: nothing to derive."""
        return {}

    def discover_imports(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[ImportBlock]:
        """A topic that already exists is not adopted in this release: ``tofu apply`` says so."""
        return []

    def provider_block(self) -> Dict[str, Any]:
        return {}

    def provider_block_for(self, contract: Mapping[str, Any]) -> Dict[str, Any]:
        """The brokers, from the operator's environment: not a secret, and the one setting
        the provider has no environment default for. Empty when unset (``emit`` refuses)."""
        brokers = operator_brokers(os.environ)
        return {"bootstrap_servers": brokers} if brokers else {}
