# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile`` of Kafka records written by Confluent's own serializers, through its registry.

The records come from the console producers in the registry's image (its Java serializers), so
neither the frame nor the Avro encoding is written by code of this repository or by fastavro.

The job ``confluent-schema-registry`` in ``.github/workflows/integration-emulated-heavy.yml`` sets
``FLUID_KAFKA_LIVE_BOOTSTRAP`` (see test_profile_kafka_live.py), ``FLUID_SR_LIVE_ENDPOINT``, the
registry's address, and ``FLUID_SR_LIVE_CONTAINER``, its container; the broker is ``kafka:19092``
from there. Without them every test here skips.

The test of a login needs a second registry on the same broker that asks for one. It skips unless
``FLUID_SR_LIVE_SECURE_ENDPOINT`` names it and ``FLUID_SR_LIVE_SECURE_LOGIN`` is a ``user:password``
it accepts.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from decimal import Decimal
from typing import Any, Dict, Sequence

import pytest

pytest.importorskip("flux_stats")
pytest.importorskip("duckdb")
pytest.importorskip("confluent_kafka")

from fluid_build.profiler import sources  # noqa: E402
from fluid_build.profiler.sources import SourceError  # noqa: E402
from tests.integration import test_profile_kafka_live as live  # noqa: E402
from tests.profiler import _kafka as topics  # noqa: E402
from tests.profiler import _registry  # noqa: E402

ENDPOINT = os.environ.get("FLUID_SR_LIVE_ENDPOINT", "")
CONTAINER = os.environ.get("FLUID_SR_LIVE_CONTAINER", "")
SECURE = os.environ.get("FLUID_SR_LIVE_SECURE_ENDPOINT", "")
USER, _, PASSWORD = os.environ.get("FLUID_SR_LIVE_SECURE_LOGIN", "").partition(":")
INSIDE = "kafka:19092"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.slow,
    pytest.mark.timeout(600),
    pytest.mark.skipif(
        not (live.BOOTSTRAP and ENDPOINT and CONTAINER and live._answers()),
        reason="set FLUID_KAFKA_LIVE_BOOTSTRAP, FLUID_SR_LIVE_ENDPOINT and FLUID_SR_LIVE_CONTAINER "
        "to a running Kafka broker and schema registry to profile records written through it",
    ),
]

broker = live.broker

MONEY = {"type": "bytes", "logicalType": "decimal", "precision": 6, "scale": 2}
FIELDS: Sequence[Dict[str, Any]] = [
    {"name": "id", "type": "long"},
    {"name": "tags", "type": {"type": "array", "items": "string"}},
    {"name": "paid", "type": MONEY},
    {"name": "day", "type": {"type": "int", "logicalType": "date"}},
    {"name": "at", "type": {"type": "long", "logicalType": "timestamp-millis"}},
    {"name": "level", "type": {"type": "enum", "name": "Level", "symbols": ["LOW", "HIGH"]}},
    {"name": "room", "type": ["null", "string"], "default": None},
    {"name": "score", "type": "double"},
    {"name": "ok", "type": "boolean"},
]
COLUMNS = ["id", "paid", "day", "at", "level", "room", "ok"]


def _produce(kind: str, topic: str, schema: str, rows: Sequence[Dict[str, Any]]) -> None:
    """Write *rows* with Confluent's console producer for *kind*, which registers *schema*."""
    # json.dumps escapes every character past ASCII: Avro's JSON spells a byte as U+0000 to U+00FF
    lines = "".join(json.dumps(row) + "\n" for row in rows)
    done = subprocess.run(  # noqa: S603, S607 - the container's own tool, no shell
        ["docker", "exec", "-i", CONTAINER, f"kafka-{kind}-console-producer"]
        + ["--bootstrap-server", INSIDE, "--topic", topic]
        + ["--property", "schema.registry.url=http://localhost:8081"]
        + ["--property", f"value.schema={schema}"],
        input=lines,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0 and "Exception" not in done.stderr, done.stderr[-2000:]


def _row(at: int, **more: Any) -> Dict[str, Any]:
    cents = (at * 125 - 5000).to_bytes(3, "big", signed=True).decode("latin-1")
    return {
        "id": at * 10**15,
        "tags": ["a", "Zürich"][: at % 3],
        "paid": cents,
        "day": 19_000 + at,
        "at": 1_700_000_000_123 + at,
        "level": "HIGH" if at % 2 else "LOW",
        "room": {"string": f"Räume {at}"} if at % 4 else None,
        "score": at / 7,
        "ok": at % 5 == 0,
        **more,
    }


def _expected(at: int) -> Dict[str, Any]:
    moment = datetime.datetime(2023, 11, 14, 22, 13, 20, tzinfo=datetime.timezone.utc)
    return {
        "id": at * 10**15,
        "paid": Decimal(at * 125 - 5000).scaleb(-2),
        "day": sources.midnight_utc(datetime.date(1970, 1, 1) + datetime.timedelta(19_000 + at)),
        "at": sources._rfc3339(moment + datetime.timedelta(milliseconds=123 + at)),
        "level": "HIGH" if at % 2 else "LOW",
        "room": f"Räume {at}" if at % 4 else None,
        "ok": at % 5 == 0,
    }


def _read(topic: str, count: int, columns: Sequence[str]) -> Dict[str, Any]:
    read = sources.read_columns(f"kafka:{topic}", list(columns), offsets=f"0:0-{count}")
    return {name: list(read.values[name]) for name in columns}


@pytest.fixture(autouse=True)
def the_registry(monkeypatch):
    monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", ENDPOINT)
    for name in ("SCHEMA_REGISTRY_API_KEY", "SCHEMA_REGISTRY_API_SECRET"):
        monkeypatch.delenv(name, raising=False)


def _two_versions(broker: Any) -> str:
    """A topic of 40 Avro records, the last 20 by a later version of the schema."""
    topic = broker.topic("visits")
    first = {"type": "record", "name": "Visit", "namespace": "gym", "fields": list(FIELDS)}
    added = {"name": "door", "type": ["null", "int"], "default": None}
    second = {**first, "fields": [added, *FIELDS]}
    _produce("avro", topic, json.dumps(first), [_row(at) for at in range(20)])
    later = [_row(at, door={"int": at}) for at in range(20, 40)]
    _produce("avro", topic, json.dumps(second), later)
    return topic


def test_avro_records_of_two_schema_versions_are_read_as_they_were_written(broker):
    topic = _two_versions(broker)
    rows = [_expected(at) for at in range(40)]
    assert _read(topic, 40, COLUMNS) == {name: [row[name] for row in rows] for name in COLUMNS}
    with pytest.raises(SourceError, match="offset 0 .* which has no column 'door'"):
        _read(topic, 40, ["door"])
    with pytest.raises(SourceError, match="types column 'score' as a double"):
        _read(topic, 40, ["score"])


def test_json_schema_records_are_read_as_plain_ones(broker):
    topic = broker.topic("rooms")
    schema = {"type": "object", "properties": {"id": {"type": "integer"}, "n": {"type": "string"}}}
    rows = [{"id": at, "n": f"Räume {at}"} for at in range(10)]
    _produce("json-schema", topic, json.dumps(schema), rows)
    topics.send(broker.producer, topic, [(0, b'{"id": 10, "n": "plain"}')])
    assert _read(topic, 11, ["id", "n"]) == {
        "id": list(range(11)),
        "n": [*(row["n"] for row in rows), "plain"],
    }


def test_what_is_not_supported_is_named(broker):
    topic = broker.topic("wages")
    schema = 'syntax = "proto3"; message Wage { int64 id = 1; }'
    _produce("protobuf", topic, schema, [{"id": 1}])
    with pytest.raises(SourceError, match="is Protobuf: only Avro and JSON schemas are supported"):
        _read(topic, 1, ["id"])


def test_an_id_the_registry_does_not_have_is_named(broker):
    topic = broker.topic("visits")
    topics.send(broker.producer, topic, [(0, _registry.framed(2_000_000_000, b"\x02"))])
    with pytest.raises(SourceError, match=r"has no schema with this id \(40403\)"):
        _read(topic, 1, ["id"])


@pytest.mark.skipif(
    not (SECURE and PASSWORD),
    reason="set FLUID_SR_LIVE_SECURE_* to a registry on the same broker that asks for a login",
)
def test_a_registry_that_asks_for_a_login_gets_it(broker, monkeypatch):
    topic = _two_versions(broker)
    monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", SECURE)
    with pytest.raises(SourceError, match="wants a login: set SCHEMA_REGISTRY_API_KEY and"):
        _read(topic, 40, ["id"])
    monkeypatch.setenv("SCHEMA_REGISTRY_API_KEY", USER)
    monkeypatch.setenv("SCHEMA_REGISTRY_API_SECRET", "not-the-password")
    with pytest.raises(SourceError, match="does not accept SCHEMA_REGISTRY_API_KEY") as refused:
        _read(topic, 40, ["id"])
    assert "not-the-password" not in str(refused.value) and USER not in str(refused.value)
    monkeypatch.setenv("SCHEMA_REGISTRY_API_SECRET", PASSWORD)
    assert _read(topic, 40, ["id"])["id"] == [at * 10**15 for at in range(40)]
