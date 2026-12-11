# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``binding.properties.topic``: the typed settings of a Kafka topic expose.

A topic expose declares its columns, but not its partitions, replication or retention:
``labels`` that look like them are read by nothing. The block types them, and
``fluid validate`` checks it offline.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.iac.kafka_topics import (
    TopicSpec,
    is_kafka_topic,
    retention_ms,
    topic_config,
    topic_findings,
    topic_specs,
)
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

COLUMNS = [
    {"name": "alarm_id", "type": "string", "required": True},
    {"name": "site_id", "type": "string", "required": True},
]


def _topic(
    name: str = "demo.alarms.v1",
    block: Optional[Dict[str, Any]] = None,
    *,
    expose_id: str = "alarms_stream",
    lifecycle: Optional[Dict[str, Any]] = None,
    labels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "topic",
        "binding": {
            "platform": "kafka",
            "format": "kafka_topic",
            "location": {"topic": name},
            "serialization": {"value": "json"},
        },
        "contract": {"schema": copy.deepcopy(COLUMNS)},
    }
    if block is not None:
        expose["binding"]["properties"] = {"topic": block}
    if lifecycle:
        expose["lifecycle"] = lifecycle
    if labels:
        expose["labels"] = labels
    return expose


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.alarms",
        "name": "Alarms",
        "domain": "demo",
        "metadata": {"layer": "Bronze", "owner": {"team": "demo-team"}},
        "exposes": list(exposes),
    }


def _validate(contract: Dict[str, Any]):
    return FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)


BLOCK = {"partitions": 3, "cleanupPolicy": "delete"}


class TestTheSchema:
    def test_the_issue_block_is_valid(self) -> None:
        contract = _contract(
            _topic(
                block={**BLOCK, "replicationFactor": 3, "key": ["site_id"]},
                lifecycle={"retention": "P7D", "expire": True},
            )
        )
        result = _validate(contract)
        assert result.is_valid, result.errors

    @pytest.mark.parametrize(
        "block",
        [
            {},  # partitions is required
            {"partitions": 0},
            {"partitions": "3"},
            {"partitions": 3, "replicationFactor": 0},
            {"partitions": 3, "replicationFactor": -2},
            {"partitions": 3, "cleanupPolicy": "purge"},
            {"partitions": 3, "key": []},
            {"partitions": 3, "key": ["a", "a"]},
            {"partitions": 3, "config": {"min.insync.replicas": 2}},
            {"partitions": 3, "retention": "P7D"},
        ],
    )
    def test_a_malformed_block_is_refused(self, block: Dict[str, Any]) -> None:
        assert not _validate(_contract(_topic(block=block))).is_valid

    @pytest.mark.parametrize("factor", [-1, 1, 3])
    def test_replication_factor_is_minus_one_or_positive(self, factor: int) -> None:
        result = _validate(_contract(_topic(block={"partitions": 1, "replicationFactor": factor})))
        assert result.is_valid, result.errors


class TestTheRules:
    def _errors(self, *exposes: Dict[str, Any]) -> List[str]:
        return topic_findings(_contract(*exposes))[0]

    def test_a_clean_block_has_no_finding(self) -> None:
        assert topic_findings(_contract(_topic(block=BLOCK))) == ([], [], [])

    def test_a_typed_setting_in_config_is_refused_with_its_home(self) -> None:
        block = {
            "partitions": 3,
            "config": {"cleanup.policy": "compact", "retention.ms": "1", "partitions": "9"},
        }
        errors = self._errors(_topic(block=block))
        text = " ".join(errors)
        assert len(errors) == 3
        assert "binding.properties.topic.cleanupPolicy" in text
        assert "lifecycle.retention with lifecycle.expire: true" in text

    def test_a_key_column_that_is_not_in_the_schema_is_refused(self) -> None:
        errors = self._errors(_topic(block={"partitions": 1, "key": ["nope"]}))
        assert errors and "'nope' is not a column" in errors[0]

    @pytest.mark.parametrize("name", [".", "..", "a b", "a/b", "x" * 250, "tópic"])
    def test_a_name_outside_kafkas_grammar_is_refused(self, name: str) -> None:
        errors = self._errors(_topic(name=name, block=BLOCK))
        assert any("is not a Kafka topic name" in e for e in errors)

    def test_two_exposes_naming_one_topic_are_refused(self) -> None:
        errors = self._errors(_topic(block=BLOCK), _topic(block=BLOCK, expose_id="second_stream"))
        assert any("is also declared by exposes[0]" in e for e in errors)

    def test_names_that_differ_only_in_punctuation_are_refused(self) -> None:
        errors = self._errors(_topic("a.b", BLOCK), _topic("a_b", BLOCK, expose_id="other_stream"))
        assert any("differ only in punctuation" in e for e in errors)

    def test_an_unreadable_retention_is_refused(self) -> None:
        errors = self._errors(
            _topic(block=BLOCK, lifecycle={"retention": "7 days", "expire": True})
        )
        assert errors and "lifecycle.retention" in errors[0]

    def test_labels_that_look_like_settings_get_a_note_never_an_error(self) -> None:
        errors, warnings, notes = topic_findings(
            _contract(_topic(labels={"partitions": "3", "retention": "P7D", "team": "x"}))
        )
        assert errors == [] and warnings == []
        assert len(notes) == 1
        assert "labels are not read" in notes[0] and "partitions, retention" in notes[0]

    def test_a_topic_with_no_block_still_validates(self) -> None:
        result = _validate(_contract(_topic()))
        assert result.is_valid, result.errors

    def test_the_findings_reach_fluid_validate(self) -> None:
        result = _validate(_contract(_topic(block={"partitions": 1, "key": ["nope"]})))
        assert not result.is_valid
        message = next(e for e in result.errors if "'nope'" in e)
        assert result.issue_meta[message][0] == "contract_kafka_topic"
        assert result.issue_meta[message][1].startswith("/exposes/0")


class TestTheConfigMap:
    def _spec(self, expose: Dict[str, Any]) -> TopicSpec:
        return next(topic_specs(_contract(expose)))

    def test_the_issues_topic_config(self) -> None:
        spec = self._spec(_topic(block=BLOCK, lifecycle={"retention": "P7D", "expire": True}))
        assert topic_config(spec) == {"cleanup.policy": "delete", "retention.ms": "604800000"}

    def test_retention_is_a_declaration_without_expire(self) -> None:
        expose = _topic(block=BLOCK, lifecycle={"retention": "P7D"})
        assert retention_ms(expose) is None
        assert "retention.ms" not in topic_config(self._spec(expose))
        expose = _topic(block=BLOCK, lifecycle={"retention": "P7D", "expire": False})
        assert retention_ms(expose) is None

    def test_free_settings_are_carried_as_strings(self) -> None:
        spec = self._spec(_topic(block={"partitions": 1, "config": {"min.insync.replicas": "2"}}))
        assert topic_config(spec) == {"min.insync.replicas": "2"}

    def test_only_kafka_topic_bindings_are_topics(self) -> None:
        confluent = _topic()
        confluent["binding"]["platform"] = "confluent"
        table = _topic()
        table["binding"]["format"] = "parquet"
        assert not is_kafka_topic(confluent["binding"])
        assert not is_kafka_topic(table["binding"])
        assert list(topic_specs(_contract(confluent, table))) == []


def test_a_topic_name_with_a_final_newline_is_not_a_kafka_topic_name() -> None:
    """``$`` matches before a final newline: ``demo.alarms\\n`` would have passed the grammar."""
    from fluid_build.iac.kafka_topics import topic_findings

    contract = {
        "exposes": [
            {
                "exposeId": "alarms",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "demo.alarms\n"},
                    "properties": {"topic": {"partitions": 3}},
                },
            }
        ]
    }
    errors, _warnings, _notes = topic_findings(contract)
    assert any("is not a Kafka topic name" in message for message in errors)


def _config_contract(key: str) -> dict:
    return {
        "exposes": [
            {
                "exposeId": "alarms",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "demo.alarms.v1"},
                    "properties": {"topic": {"partitions": 3, "config": {key: "x"}}},
                },
            }
        ]
    }


@pytest.mark.parametrize(
    "key",
    ['${file("/etc/passwd")}', "%{ for x in [1] }a%{ endfor }", "a b", "", "-lead", "a\n"],
)
def test_a_config_key_that_is_not_a_setting_name_is_refused(key: str) -> None:
    from fluid_build.iac.kafka_topics import topic_findings

    errors, _warnings, _notes = topic_findings(_config_contract(key))
    assert any("not a Kafka topic setting name" in message for message in errors)
    assert not any(key and key in message for message in errors)  # the key is not echoed


@pytest.mark.parametrize("key", ["min.insync.replicas", "message.timestamp.type", "x_y-z.1"])
def test_a_setting_name_is_accepted(key: str) -> None:
    from fluid_build.iac.kafka_topics import topic_findings

    errors, _warnings, _notes = topic_findings(_config_contract(key))
    assert errors == []
