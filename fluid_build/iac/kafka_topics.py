# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Kafka topics a contract declares, and what ``binding.properties.topic`` makes of them.

Shared by ``fluid validate`` (``schema_manager``) and the ``kafka`` OpenTofu plugin
(``iac/providers/kafka.py``) so both read one contract the same way: which exposes are
topics, the topic's name, its settings and what the settings may not say. A pure
module: no network, no environment, no OpenTofu.

The settings follow the ``kafka_topic`` resource of Mongey/terraform-provider-kafka (MIT):
``name``, ``partitions``, ``replication_factor`` and a ``config`` map of strings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from .naming import safe_ident

#: A topic name as Kafka allows it: at most 249 characters of letters, digits, ``.``, ``_``
#: and ``-``, and neither ``.`` nor ``..``.
_NAME = re.compile(r"[A-Za-z0-9._-]{1,249}")

#: A topic setting name (``min.insync.replicas``, ``message.timestamp.type``): the key of the
#: ``config`` map goes into the module, where an OpenTofu template in a key would be evaluated.
_CONFIG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

#: The settings ``binding.properties.topic`` types: a ``config`` entry may not set them.
TYPED_CONFIG_KEYS = ("partitions", "replication.factor", "cleanup.policy", "retention.ms")

#: Label names a contract may use to try to set a topic: they are not read, and the
#: author is told so rather than left to believe they are.
UNREAD_LABELS = ("partitions", "retention", "key", "replication", "cleanup")


@dataclass(frozen=True)
class TopicSpec:
    """One topic expose: where it is, its name, and the block's settings."""

    index: int
    expose_id: str
    name: str
    block: Optional[Mapping[str, Any]]
    expose: Mapping[str, Any]

    @property
    def where(self) -> str:
        return f"exposes[{self.index}]"


def is_kafka_topic(binding: Any) -> bool:
    """``platform: kafka`` with ``format: kafka_topic``: the topics this module provisions."""
    return (
        isinstance(binding, Mapping)
        and str(binding.get("platform") or "").strip().lower() == "kafka"
        and binding.get("format") == "kafka_topic"
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def topic_specs(contract: Mapping[str, Any]) -> Iterator[TopicSpec]:
    """Every Kafka-bound topic expose, in the contract's order."""
    for index, expose in enumerate(contract.get("exposes") or []):
        if not isinstance(expose, Mapping):
            continue
        binding = _mapping(expose.get("binding"))
        if not is_kafka_topic(binding):
            continue
        expose_id = str(expose.get("exposeId") or index)
        raw = _mapping(binding.get("location")).get("topic") or expose.get("exposeId")
        block = _mapping(binding.get("properties")).get("topic")
        yield TopicSpec(
            index,
            expose_id,
            str(raw) if isinstance(raw, (str, int)) else "",
            block if isinstance(block, Mapping) else None,
            expose,
        )


def declares_topic_block(contract: Mapping[str, Any]) -> bool:
    """Whether any Kafka topic expose declares ``binding.properties.topic``: the contract's
    own word that forge-cli is to create its topics. An existing product that names topics
    only to describe them has none, and nothing about its apply changes."""
    return any(spec.block is not None for spec in topic_specs(contract))


def retention_ms(expose: Mapping[str, Any]) -> Optional[int]:
    """``lifecycle.retention`` in milliseconds when ``lifecycle.expire`` is true, else ``None``.

    The rule the S3 and BigQuery emitters follow: a retention period is a declaration until
    ``expire: true`` says forge may delete data by it. ``ValueError`` for an unreadable period.
    """
    lifecycle = _mapping(expose.get("lifecycle"))
    if lifecycle.get("expire") is not True or not lifecycle.get("retention"):
        return None
    from ..util.iso_duration import iso_duration_seconds

    # The longest reading of a month or a year: the broker deletes by this, so it must not
    # delete earlier than the period the contract declares.
    return iso_duration_seconds(lifecycle["retention"], longest=True) * 1000


def topic_config(spec: TopicSpec) -> Dict[str, str]:
    """The ``config`` map of the topic's ``kafka_topic``: typed settings, then the free ones.

    ``cleanup.policy`` from ``cleanupPolicy``; ``retention.ms`` from the lifecycle; every
    ``config`` entry as written. Overlaps are refused by :func:`topic_findings`, so a
    validated contract has none.
    """
    block = spec.block or {}
    config: Dict[str, str] = {}
    if block.get("cleanupPolicy"):
        config["cleanup.policy"] = str(block["cleanupPolicy"])
    millis = retention_ms(spec.expose)
    if millis is not None:
        config["retention.ms"] = str(millis)
    for name, value in _mapping(block.get("config")).items():
        config[str(name)] = str(value)
    return config


#: The keys of ``binding.properties.topic``, as the 0.7.7 schema lists them.
_BLOCK_KEYS = frozenset({"partitions", "replicationFactor", "cleanupPolicy", "key", "config"})
_CLEANUP_POLICIES = ("delete", "compact", "compact,delete")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _block_findings(spec: TopicSpec, errors: List[str], where: str) -> None:
    """The limits the 0.7.7 schema puts on the block, held in code too: an older schema
    version takes any ``binding.properties``, and ``generate iac`` reads a contract unvalidated."""
    block = spec.block or {}
    at = f"{where}.properties.topic"
    for name in sorted(str(k) for k in block if k not in _BLOCK_KEYS):
        errors.append(
            f"{at}.{name}: is not a topic setting. The block takes partitions, "
            "replicationFactor, cleanupPolicy, key and config."
        )
    partitions = block.get("partitions")
    if not _is_int(partitions) or partitions < 1:
        errors.append(
            f"{at}.partitions: must be an integer of at least 1 (a topic has no default)."
        )
    factor = block.get("replicationFactor")
    if factor is not None and (not _is_int(factor) or (factor != -1 and factor < 1)):
        errors.append(f"{at}.replicationFactor: must be -1 (the broker's default) or at least 1.")
    policy = block.get("cleanupPolicy")
    if policy is not None and policy not in _CLEANUP_POLICIES:
        errors.append(f"{at}.cleanupPolicy: must be one of {', '.join(_CLEANUP_POLICIES)}.")
    key = block.get("key")
    if key is not None and not (isinstance(key, list) and all(isinstance(n, str) for n in key)):
        errors.append(f"{at}.key: must be a list of column names.")
    config = block.get("config")
    if config is not None and not isinstance(config, Mapping):
        errors.append(f"{at}.config: must be a map of setting names to strings.")


def _label_notes(spec: TopicSpec, notes: List[str]) -> None:
    """A topic that declares no block but carries labels that look like settings."""
    hits = [k for k in _mapping(spec.expose.get("labels")) if str(k).lower() in UNREAD_LABELS]
    if hits:
        notes.append(
            f"{spec.where}.labels {', '.join(sorted(map(str, hits)))}: labels "
            "are not read, so they set nothing on the topic. Declare "
            "binding.properties.topic (partitions, replicationFactor, cleanupPolicy, "
            "config) to have `fluid apply --provider kafka` create it with them."
        )


def _config_findings(spec: TopicSpec, errors: List[str], where: str) -> None:
    """The ``config`` map: no typed setting in it, and every key a setting name."""
    config = _mapping((spec.block or {}).get("config"))
    for typed in TYPED_CONFIG_KEYS:
        if typed in config:
            errors.append(
                f"{where}.properties.topic.config.{typed}: set by "
                f"{_typed_home(typed)}, so it is not accepted here. Remove it from config."
            )
    for name in config:
        if not _CONFIG_NAME.fullmatch(str(name)):
            errors.append(
                f"{where}.properties.topic.config: a key is not a Kafka topic setting name "
                "(letters, digits, '.', '_' and '-', starting with a letter or digit, "
                "at most 128 characters). Write the setting's name as the broker documents it."
            )


def _key_findings(spec: TopicSpec, errors: List[str], where: str) -> None:
    """Each ``key`` column is a column of the expose's schema."""
    key = (spec.block or {}).get("key")
    if not (isinstance(key, list) and all(isinstance(name, str) for name in key)):
        return
    columns = {
        str(c.get("name"))
        for c in (_mapping(spec.expose.get("contract")).get("schema") or [])
        if isinstance(c, Mapping)
    }
    for name in key:
        if name not in columns:
            errors.append(
                f"{where}.properties.topic.key: {name!r} is not a column of "
                f"{spec.where}.contract.schema. Name the columns that make the key."
            )


def topic_findings(contract: Mapping[str, Any]) -> Tuple[List[str], List[str], List[str]]:
    """``(errors, warnings, notes)`` for the topics of ``contract``, offline.

    A topic expose that carries no ``binding.properties.topic`` block gets notes only, whatever
    it is called, so an existing product keeps validating: it names the topic to describe it,
    forge creates nothing for it (what a missing block means is for the plugin, when a run asks
    it to create the topic), and the rules that guard a topic forge creates, its name and its
    one resource, have nothing to guard. Such an expose claims no name either, so it never
    collides with one that declares the block.
    """
    errors: List[str] = []
    notes: List[str] = []
    seen: Dict[str, str] = {}
    folded: Dict[str, str] = {}
    for spec in topic_specs(contract):
        if spec.block is None:
            _label_notes(spec, notes)
            continue
        where = f"{spec.where}.binding"
        _name_findings(spec, errors, seen, folded, where)
        _block_findings(spec, errors, where)
        _config_findings(spec, errors, where)
        _key_findings(spec, errors, where)
        try:
            retention_ms(spec.expose)
        except ValueError as exc:
            errors.append(f"{spec.where}.lifecycle.retention: {exc}")
    return errors, [], notes


def _typed_home(key: str) -> str:
    return {
        "partitions": "binding.properties.topic.partitions",
        "replication.factor": "binding.properties.topic.replicationFactor",
        "cleanup.policy": "binding.properties.topic.cleanupPolicy",
        "retention.ms": "lifecycle.retention with lifecycle.expire: true",
    }[key]


def _name_findings(
    spec: TopicSpec, errors: List[str], seen: Dict[str, str], folded: Dict[str, str], where: str
) -> None:
    """The topic name's grammar, and one resource per topic, of an expose that declares the block."""
    if not spec.name or spec.name in (".", "..") or not _NAME.fullmatch(spec.name):
        errors.append(
            f"{where}.location.topic: {spec.name!r} is not a Kafka topic name. A name is 1 to "
            "249 characters of letters, digits, '.', '_' and '-', and not '.' or '..'."
        )
        return
    if spec.name in seen:
        errors.append(
            f"{where}.location.topic: topic {spec.name!r} is also declared by "
            f"{seen[spec.name]}. One topic is one expose."
        )
        return
    seen[spec.name] = spec.where
    # Names that differ only in '.' versus '_' collide in a Kafka broker's metrics and are
    # warned about by Kafka itself; here they would also share one OpenTofu resource name.
    key = safe_ident(spec.name)
    if key in folded and folded[key] != spec.name:
        errors.append(
            f"{where}.location.topic: {spec.name!r} and {folded[key]!r} differ only in "
            "punctuation, which Kafka treats as one name in its metrics and forge as one "
            "OpenTofu resource. Rename one topic."
        )
    folded.setdefault(key, spec.name)
