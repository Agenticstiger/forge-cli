# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""0.7.7 types ``binding.properties.topic`` on a Kafka topic binding only.

forge-cli reads the block on ``platform: kafka`` with ``format: kafka_topic``
(:func:`fluid_build.iac.kafka_topics.is_kafka_topic`). On every other binding the member holds
any value, as in 0.7.6.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.iac.kafka_topics import is_kafka_topic
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit


def _contract(platform: str, fmt: str, topic: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "orders",
        "name": "Orders",
        "domain": "sales",
        "metadata": {"layer": "Bronze", "owner": {"team": "data"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "topic",
                "binding": {
                    "platform": platform,
                    "format": fmt,
                    "location": {"topic": "orders", "project": "p"},
                    "properties": {"topic": topic},
                },
                "contract": {"schema": [{"name": "amount", "type": "int"}]},
            }
        ],
    }


def _errors(platform: str, fmt: str, topic: Any) -> List[str]:
    contract = _contract(platform, fmt, topic)
    result = FluidSchemaManager().validate_contract(contract, "0.7.7", offline_only=True)
    return list(result.errors)


#: Bindings forge-cli does not read the block on.
_OTHER = [
    ("gcp", "pubsub_topic"),
    ("confluent", "kafka_topic"),
    ("kafka", "parquet"),
    ("other", "kafka_topic"),
    ("local", "csv"),
]


@pytest.mark.parametrize("topic", ["orders", {"name": "orders"}, ["a", "b"], 3, None])
@pytest.mark.parametrize(("platform", "fmt"), _OTHER)
def test_the_member_holds_any_value_off_a_kafka_topic(platform: str, fmt: str, topic: Any) -> None:
    assert not is_kafka_topic({"platform": platform, "format": fmt})
    assert _errors(platform, fmt, topic) == []


@pytest.mark.parametrize(
    "topic", [{"partitions": 3}, {"partitions": 1, "cleanupPolicy": "compact"}]
)
def test_a_topic_block_is_accepted_on_a_kafka_topic(topic: Dict[str, Any]) -> None:
    assert _errors("kafka", "kafka_topic", topic) == []


@pytest.mark.parametrize(
    "topic",
    [
        "orders",
        {},
        {"partitions": 0},
        {"partitions": 3, "name": "orders"},
        {"partitions": 3, "cleanupPolicy": "keep"},
    ],
    ids=["text", "no partitions", "zero partitions", "unknown member", "unknown policy"],
)
def test_a_wrong_block_is_refused_on_a_kafka_topic(topic: Any) -> None:
    errors = _errors("kafka", "kafka_topic", topic)
    assert any("exposes[0].binding.properties.topic" in error for error in errors), errors


def test_a_text_topic_on_a_kafka_topic_says_what_it_wants() -> None:
    errors = _errors("kafka", "kafka_topic", "orders")
    assert any("'orders' is not of type 'object'" in error for error in errors), errors
