# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The gym's tables (tests/profiler/_duck_world.py) as the records of Kafka topics.

:func:`brokers` starts librdkafka's own mock cluster, in this process and on loopback ports, so
these tests need no Kafka. A topic of it has four partitions. A record is one JSON object, its
numbers written digit for digit and its dates as a JSON-lines file holds them.
"""

from __future__ import annotations

import contextlib
import json
import random
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from fluid_build.profiler import sources
from tests.profiler import _duck_world as world

#: The partitions a topic of the mock cluster has; the client gives no way to ask for others.
MOCK_PARTITIONS = 4


@contextlib.contextmanager
def brokers(monkeypatch: Any) -> Iterator[Any]:
    """A mock cluster the profiler is pointed at; yields the producer that holds it."""
    from confluent_kafka import Producer

    producer = Producer(
        {"bootstrap.servers": "127.0.0.1:1", "test.mock.num.brokers": 2, "log_level": 0}
    )
    listed = producer.list_topics(timeout=20).brokers.values()
    monkeypatch.setenv(
        "KAFKA_BOOTSTRAP_SERVERS", ",".join(f"{each.host}:{each.port}" for each in listed)
    )
    monkeypatch.setenv("KAFKA_ENABLE_TLS", "false")
    for name in ("KAFKA_SASL_USERNAME", "KAFKA_SASL_PASSWORD", "KAFKA_SASL_MECHANISM"):
        monkeypatch.delenv(name, raising=False)
    yield producer
    producer.flush(5)


def send(producer: Any, topic: str, values: Sequence[Tuple[int, Optional[bytes]]]) -> None:
    """Send each ``(partition, value)`` in turn, and wait until every one is taken."""
    failed: List[Any] = []
    for partition, value in values:
        producer.produce(
            topic,
            value=value,
            key=b"a key",
            partition=partition,
            on_delivery=lambda error, _message: failed.append(error) if error else None,
        )
        producer.poll(0)
    assert producer.flush(30) == 0 and not failed, failed


def as_json(row: Mapping[str, Any]) -> bytes:
    """One record's value: a decimal as its digits, a date as a JSON-lines file writes it."""

    def shown(item: Any) -> str:
        return format(item, "f") if isinstance(item, Decimal) else json.dumps(sources._wire(item))

    cells = ", ".join(f"{json.dumps(name)}: {shown(item)}" for name, item in row.items())
    return ("{" + cells + "}").encode("utf-8")


def rows_of(parquet: Path) -> List[Dict[str, Any]]:
    import duckdb

    con = duckdb.connect()
    try:
        read = con.execute(f"SELECT * FROM '{parquet}'")
        names = [each[0] for each in read.description]
        return [dict(zip(names, row, strict=True)) for row in read.fetchall()]
    finally:
        con.close()


def spread(
    rows: Sequence[Mapping[str, Any]], partitions: int, seed: int
) -> List[Tuple[int, Optional[bytes]]]:
    """The records in another order, each on one of *partitions* partitions."""
    drawn = random.Random(seed)  # noqa: S311 - a fixed order for a test, no secret
    shuffled = list(rows)
    drawn.shuffle(shuffled)
    return [(drawn.randrange(partitions), as_json(row)) for row in shuffled]


def ranges(sent: Sequence[Tuple[int, Optional[bytes]]], partitions: int) -> str:
    """The ``--offsets`` of everything *sent* to a topic that held nothing."""
    counts = [sum(1 for at, _ in sent if at == partition) for partition in range(partitions)]
    return ",".join(f"{partition}:0-{count}" for partition, count in enumerate(counts))


def argv(folder: Path, out: Path, offsets: Mapping[str, str]) -> List[str]:
    """The command of :func:`_duck_world.argv`, its tables read from topics ``gym.<table>``."""
    found: List[str] = []
    for given in world.argv(folder, out):
        table, sep, rest = given.partition("=")
        if sep and rest.endswith(".parquet"):
            found += [f"{table}=kafka:gym.{table}", "--offsets", f"{table}={offsets[table]}"]
        else:
            found.append(given)
    return found
