# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Edge cases of the kafka plugin that a contract or an environment can reach.

Each test names the input that used to give the wrong answer: a Glue-registry topic that lost its
AWS region, a broker entry the parser read loosely, a metadata address spelled another way, a
partition count nobody validated, and a retention that deleted earlier than declared.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.cli import _verify_kafka
from fluid_build.iac import provider_match
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.kafka_topics import retention_ms
from fluid_build.iac.providers import kafka
from fluid_build.util.iso_duration import iso_duration_seconds

pytestmark = pytest.mark.unit


def _msk_contract(*, block: bool = False) -> Dict[str, Any]:
    """The MSK shape: a Kafka topic with a Glue registry and a region, and no cloud named."""
    properties: Dict[str, Any] = {"registry": {"kind": "glue", "registryName": "r"}}
    if block:
        properties["topic"] = {"partitions": 3}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.msk",
        "exposes": [
            {
                "exposeId": "e",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"region": "eu-west-1", "topic": "t"},
                    "properties": properties,
                },
            }
        ],
    }


class TestRegionFallback:
    def test_a_kafka_topic_that_names_no_block_leaves_the_region_to_decide(self) -> None:
        assert provider_match.detect_clouds(_msk_contract()) == ["aws"]

    def test_a_topic_block_is_the_contracts_word_that_forge_creates_the_topics(self) -> None:
        assert provider_match.detect_clouds(_msk_contract(block=True)) == ["kafka"]


class TestBrokerEntries:
    @pytest.mark.parametrize(
        "entry", ["host:²", "host:٣", "[::1]junk", "[::1", "host:", "host:0", "host:65536", ":9092"]
    )
    def test_a_malformed_entry_is_refused_not_read_loosely(self, entry: str) -> None:
        assert kafka.split_broker(entry) is None

    @pytest.mark.parametrize(
        "entry,expected",
        [
            ("Kafka-1.Example.net:9093", ("kafka-1.example.net", 9093)),
            ("[::1]:9092", ("::1", 9092)),
            ("[::1]", ("::1", None)),
            ("broker", ("broker", None)),
            ("::1", ("::1", None)),
        ],
    )
    def test_a_well_formed_entry_still_parses(self, entry: str, expected: Any) -> None:
        assert kafka.split_broker(entry) == expected

    @pytest.mark.parametrize(
        "host",
        [
            "169.254.169.254",
            "metadata.google.internal.",
            "METADATA.GOOGLE.INTERNAL",
            "2852039166",
            "0xa9fea9fe",
            "fd00:ec2::254",
        ],
    )
    def test_a_metadata_address_is_refused_however_it_is_spelled(self, host: str) -> None:
        assert kafka._is_metadata(host)

    @pytest.mark.parametrize("host", ["kafka-1.example.net", "10.0.0.5", "localhost", "127.0.0.1"])
    def test_an_ordinary_host_is_not_metadata(self, host: str) -> None:
        assert not kafka._is_metadata(host)


class TestPartitions:
    @pytest.mark.parametrize(
        "block", [{}, {"partitions": 0}, {"partitions": "x"}, {"partitions": True}]
    )
    def test_a_partition_count_that_is_not_a_positive_integer_is_refused(
        self, block: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka-1.example.net:9093")
        contract = _msk_contract()
        contract["exposes"][0]["binding"]["properties"]["topic"] = block
        with pytest.raises(UnsupportedBindingError):
            kafka.KafkaIacPlugin().emit(contract)


class TestRetention:
    def test_a_month_is_read_at_its_longest_so_the_broker_never_deletes_early(self) -> None:
        expose = {"lifecycle": {"retention": "P1M", "expire": True}}
        assert retention_ms(expose) == 31 * 86400 * 1000
        assert iso_duration_seconds("P1M") == 28 * 86400  # the shortest reading stays the default
        assert (
            retention_ms({"lifecycle": {"retention": "P1Y", "expire": True}}) == 366 * 86400 * 1000
        )


class TestVerifyNestedTypes:
    def test_a_nested_field_that_differs_is_a_type_mismatch(self) -> None:
        held = [{"name": "n", "type": "struct", "fields": [{"name": "a", "type": "string"}]}]
        declared = [{"name": "n", "type": "struct", "fields": [{"name": "a", "type": "integer"}]}]
        diff = _verify_kafka._diff(declared, held)
        assert [m["field"] for m in diff["type_mismatches"]] == ["n"]

    def test_an_array_element_that_differs_is_a_type_mismatch(self) -> None:
        held = [{"name": "xs", "type": "array", "items": {"type": "string"}}]
        declared = [{"name": "xs", "type": "array", "items": {"type": "integer"}}]
        assert _verify_kafka._diff(declared, held)["type_mismatches"]

    def test_the_same_nested_shape_matches(self) -> None:
        column = {"name": "n", "type": "struct", "fields": [{"name": "a", "type": "string"}]}
        diff = _verify_kafka._diff([dict(column)], [dict(column)])
        assert diff["type_mismatches"] == [] and diff["matching"] == ["n"]


class TestBlockLimitsInCode:
    """An older schema takes any binding.properties, and generate iac reads an unvalidated contract."""

    @pytest.mark.parametrize(
        "block,needle",
        [
            ({"partitions": 0}, "partitions"),
            ({}, "partitions"),
            ({"partitions": None}, "partitions"),
            ({"partitions": 2.7}, "partitions"),
            ({"partitions": 3, "replicationFactor": 0}, "replicationFactor"),
            ({"partitions": 3, "replicationFactor": "3"}, "replicationFactor"),
            ({"partitions": 3, "cleanupPolicy": "foo"}, "cleanupPolicy"),
            ({"partitions": 3, "key": [["a"]]}, "key"),
            ({"partitions": 3, "key": "a"}, "key"),
            ({"partitions": 3, "config": ["a"]}, "config"),
            ({"partitions": 3, "retentions": 1}, "retentions"),
        ],
    )
    def test_a_block_outside_the_schemas_limits_is_an_error(
        self, block: Dict[str, Any], needle: str
    ) -> None:
        from fluid_build.iac.kafka_topics import topic_findings

        contract = _msk_contract()
        contract["exposes"][0]["binding"]["properties"]["topic"] = block
        errors, _warnings, _notes = topic_findings(contract)
        assert any(needle in message for message in errors), errors

    @pytest.mark.parametrize(
        "block",
        [
            {"partitions": 1},
            {"partitions": 6, "replicationFactor": -1, "cleanupPolicy": "compact,delete"},
            {"partitions": 3, "replicationFactor": 3, "key": ["a"], "config": {"x.y": "1"}},
        ],
    )
    def test_a_block_inside_the_limits_is_accepted(self, block: Dict[str, Any]) -> None:
        from fluid_build.iac.kafka_topics import topic_findings

        contract = _msk_contract()
        contract["exposes"][0]["binding"]["properties"]["topic"] = {
            **block,
            **({"key": ["a"]} if "key" in block else {}),
        }
        contract["exposes"][0]["contract"] = {"schema": [{"name": "a", "type": "string"}]}
        errors, _warnings, _notes = topic_findings(contract)
        assert errors == []


def test_every_refusal_the_environment_alone_decides_is_one_plan_only_warns_about() -> None:
    """``fluid plan`` fails hard on a refusal it does not know depends on the environment."""
    import re

    source = open(kafka.__file__, encoding="utf-8").read()
    start = source.index("def _environment_refusals")
    end = source.index("class KafkaIacPlugin")
    kinds = {f"kafka-{kind}" for kind in re.findall(r'_refusal\(\s*"([a-z-]+)"', source[start:end])}
    assert kinds and kinds <= set(kafka.KafkaIacPlugin.environment_refusals), kinds


class TestBrokerLowEdges:
    @pytest.mark.parametrize("entry", ["a\nb:9092", "a\rb", "a\x00b:9092", "a​b:9092"])
    def test_a_control_or_invisible_character_in_an_entry_is_refused(self, entry: str) -> None:
        assert kafka.split_broker(entry) is None

    @pytest.mark.parametrize("host", ["::ffff:100.100.100.200", "::ffff:169.254.169.254"])
    def test_an_ipv4_metadata_address_in_mapped_form_is_refused(self, host: str) -> None:
        assert kafka._is_metadata(host)
