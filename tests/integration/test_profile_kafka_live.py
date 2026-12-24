# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --source kafka:<topic>`` against a real Kafka broker.

tests/profiler/test_kafka_source.py reads from librdkafka's mock cluster, which has no
transactions, retention, compaction or accounts. What only a broker can show is checked here: the
profile of a topic of seven partitions is the profile of the same records in Parquet, byte for
byte; the records of an aborted and of an open transaction are not read, and the end of the
committed records is where an open one begins; a start that was deleted is refused; a compacted
topic is read as it is now; and a read leaves no group and makes no topic on the broker.

The job ``confluent-schema-registry`` in ``.github/workflows/integration-emulated-heavy.yml`` sets
``FLUID_KAFKA_LIVE_BOOTSTRAP``, the ``host:port`` of a broker's listener without TLS on this
machine. With it unset, or nothing answering, every test here skips.

The tests of an account need a second listener of that broker, SASL_SSL with SCRAM-SHA-512, and an
authorizer that lets the first listener do everything. They skip unless
``FLUID_KAFKA_LIVE_SECURE_BOOTSTRAP`` names it, ``FLUID_KAFKA_LIVE_SECURE_CA`` holds the path of
the authority that signed its certificate, and ``FLUID_KAFKA_LIVE_SECURE_READER`` the
``user:password`` of an account with no permission of its own.
"""

from __future__ import annotations

import os
import socket
import time
import uuid
from typing import Any, Dict, Iterator, List

import pytest

pytest.importorskip("flux_stats")
pytest.importorskip("duckdb")
pytest.importorskip("confluent_kafka")

from confluent_kafka import Producer, TopicPartition  # noqa: E402
from confluent_kafka.admin import (  # noqa: E402
    AclBinding,
    AclOperation,
    AclPermissionType,
    AdminClient,
    NewTopic,
    ResourcePatternType,
    ResourceType,
)

from fluid_build.cli import main  # noqa: E402
from fluid_build.profiler import _kafka_source, sources  # noqa: E402
from fluid_build.profiler.sources import SourceError  # noqa: E402
from tests.profiler import _duck_world as world  # noqa: E402
from tests.profiler import _kafka as topics  # noqa: E402

BOOTSTRAP = os.environ.get("FLUID_KAFKA_LIVE_BOOTSTRAP", "")
SECURE = os.environ.get("FLUID_KAFKA_LIVE_SECURE_BOOTSTRAP", "")
SECURE_CA = os.environ.get("FLUID_KAFKA_LIVE_SECURE_CA", "")
READER, _, READER_PASSWORD = os.environ.get("FLUID_KAFKA_LIVE_SECURE_READER", "").partition(":")
WAIT = 30


def _answers() -> bool:
    host, _, port = BOOTSTRAP.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=5):
            return True
    except (OSError, ValueError):
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.slow,
    pytest.mark.timeout(600),
    pytest.mark.skipif(
        not (BOOTSTRAP and _answers()),
        reason="set FLUID_KAFKA_LIVE_BOOTSTRAP to a running Kafka broker to profile its topics",
    ),
]
secured = pytest.mark.skipif(
    not (SECURE and SECURE_CA and READER_PASSWORD),
    reason="set FLUID_KAFKA_LIVE_SECURE_* to a SASL_SSL listener of the broker",
)


class _Broker:
    """The broker as its administrator, and the topics one test made on it."""

    def __init__(self) -> None:
        self.settings = {"bootstrap.servers": BOOTSTRAP, "log_level": 0}
        self.admin = AdminClient(self.settings)
        self.producer = Producer(self.settings)
        self.run = f"fluid-ci-profile-{uuid.uuid4().hex[:8]}"
        self.made: List[str] = []

    def topic(self, name: str, partitions: int = 1, **config: str) -> str:
        full = f"{self.run}.{name}"
        self.made.append(full)
        new = NewTopic(full, partitions, 1, config=config)
        self.admin.create_topics([new])[full].result(WAIT)
        return full

    def send(self, topic: str, ids: range) -> None:
        topics.send(self.producer, topic, [(0, topics.as_json({"id": at})) for at in ids])

    def transaction(self, topic: str, ids: range) -> Producer:
        """A transaction that wrote *ids* and is still open."""
        producer = Producer({**self.settings, "transactional.id": f"{topic}-{ids.start}"})
        producer.init_transactions(WAIT)
        producer.begin_transaction()
        topics.send(producer, topic, [(0, topics.as_json({"id": at})) for at in ids])
        return producer

    def groups(self) -> List[str]:
        listed = self.admin.list_consumer_groups(request_timeout=WAIT).result().valid
        return [each.group_id for each in listed]

    def names(self) -> List[str]:
        """The topics there are, but for the broker's own (it makes ``__consumer_offsets`` when
        the first client of any kind asks for a group's coordinator)."""
        found = self.admin.list_topics(timeout=WAIT).topics
        return sorted(name for name in found if not name.startswith("__"))


@pytest.fixture
def broker(monkeypatch) -> Iterator[_Broker]:
    found = _Broker()
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", BOOTSTRAP)
    monkeypatch.setenv("KAFKA_ENABLE_TLS", "false")
    for name in ("USERNAME", "PASSWORD", "MECHANISM"):
        monkeypatch.delenv(f"KAFKA_SASL_{name}", raising=False)
    try:
        yield found
    finally:
        if found.made:
            for done in found.admin.delete_topics(found.made).values():
                done.result(WAIT)


def _ids(topic: str, offsets: str) -> List[Any]:
    read = sources.read_columns(f"kafka:{topic}", ["id"], offsets=offsets)
    return list(read.values["id"])


def _numbers(topic: str, offsets: str) -> str:
    return _kafka_source.resolve([(f"kafka:{topic}", offsets)])[0]


def _refused(topic: str, offsets: str) -> str:
    with pytest.raises(SourceError) as refused:
        _ids(topic, offsets)
    return str(refused.value)


def _profile_both(monkeypatch, tmp_path, broker: _Broker, *, members: int, hold: int) -> None:
    folder = tmp_path / "gym"
    world.write_tables(folder, members=members, seed=11, shape="nulls")
    world.write_contract(folder)
    as_parquet = world.profile(monkeypatch, folder, held=False)
    assert as_parquet.startswith("{")
    offsets: Dict[str, str] = {}
    named: Dict[str, str] = {}
    for at, table in enumerate(world.TABLES):
        named[table] = broker.topic(table, partitions=7)
        sent = topics.spread(topics.rows_of(folder / f"{table}.parquet"), 7, seed=at)
        topics.send(broker.producer, named[table], sent)
        offsets[table] = ",".join(f"{partition}:earliest-latest" for partition in range(7))
        (folder / f"{table}.parquet").unlink()
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", hold)
    monkeypatch.chdir(folder)
    out = folder / "topic.profile.json"
    command = [
        each.replace("kafka:gym.", f"kafka:{broker.run}.")
        for each in topics.argv(folder, out, offsets)
    ]
    assert main(command) == 0
    assert out.read_text(encoding="utf-8") == as_parquet


@pytest.mark.parametrize("hold", [0, 10**9], ids=["held", "in-python"])
def test_a_topic_gives_the_profile_its_records_give_as_parquet(tmp_path, monkeypatch, broker, hold):
    before = broker.names()
    _profile_both(monkeypatch, tmp_path, broker, members=2_000, hold=hold)
    assert broker.names() == sorted({*before, *broker.made})
    assert _kafka_source.CLIENT_NAME not in broker.groups()


def test_only_committed_records_are_read_and_an_open_transaction_ends_them(broker):
    topic = broker.topic("visits")
    broker.send(topic, range(0, 10))  # offsets 0 to 9
    broker.transaction(topic, range(10, 15)).commit_transaction(WAIT)  # 10 to 14, marker 15
    broker.transaction(topic, range(90, 95)).abort_transaction(WAIT)  # 16 to 20, marker 21
    open_one = broker.transaction(topic, range(20, 23))  # 22 to 24
    broker.send(topic, range(30, 34))  # 25 to 28, behind the open one
    assert _numbers(topic, "0:earliest-latest") == "0:0-22"
    assert _ids(topic, "0:0-22") == list(range(15))
    # a range that ends on a marker, or among the aborted records, is read to its end
    assert _ids(topic, "0:0-16") == list(range(15))
    assert _ids(topic, "0:12-18") == [12, 13, 14]
    assert _ids(topic, "0:16-22") == []
    assert "committed records up to offset 22 now" in _refused(topic, "0:0-25")
    open_one.commit_transaction(WAIT)
    assert _numbers(topic, "0:earliest-latest") == "0:0-30"
    assert _ids(topic, "0:0-30") == [*range(15), 20, 21, 22, 30, 31, 32, 33]


def test_a_start_that_was_deleted_is_refused(broker):
    topic = broker.topic("visits")
    broker.send(topic, range(10))
    broker.admin.delete_records([TopicPartition(topic, 0, 6)])
    until = time.monotonic() + WAIT
    while _numbers(topic, "0:earliest-latest") != "0:6-10" and time.monotonic() < until:
        time.sleep(0.2)
    assert "starts at offset 6 now, and --offsets starts at 2" in _refused(topic, "0:2-10")
    assert _ids(topic, "0:6-10") == [6, 7, 8, 9]


def test_a_compacted_topic_is_read_as_it_is_now(broker):
    config = {
        "cleanup.policy": "compact",
        "segment.ms": "100",
        "min.cleanable.dirty.ratio": "0.01",
        "max.compaction.lag.ms": "100",
    }
    topic = broker.topic("rooms", **config)
    until = time.monotonic() + 120
    while time.monotonic() < until:
        # one key: compaction keeps its last record, and those of the segment still open
        broker.send(topic, range(5))
        ends = _numbers(topic, "0:earliest-latest")
        last = int(ends.rpartition("-")[2])
        kept = _ids(topic, f"0:0-{last}")
        if len(kept) < last:
            break
        time.sleep(1)
    else:
        pytest.fail("the broker compacted nothing in 120 s")
    assert kept[-1] == 4


def test_an_unknown_topic_is_refused_and_not_made(broker):
    before = broker.names()
    assert "there is no such topic" in _refused(f"{broker.run}.ghost", "0:0-1")
    time.sleep(1)
    assert broker.names() == before


def _sign_in(monkeypatch, password: str, ca: str = SECURE_CA) -> None:
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", SECURE)
    monkeypatch.delenv("KAFKA_ENABLE_TLS", raising=False)
    monkeypatch.setenv("KAFKA_SASL_MECHANISM", "scram-sha512")
    monkeypatch.setenv("KAFKA_SASL_USERNAME", READER)
    monkeypatch.setenv("KAFKA_SASL_PASSWORD", password)
    if ca:
        monkeypatch.setenv("KAFKA_CA_CERT", ca)
    else:
        monkeypatch.delenv("KAFKA_CA_CERT", raising=False)


def _allow(broker: _Broker, topic: str) -> None:
    granted = [
        AclBinding(
            ResourceType.TOPIC,
            topic,
            ResourcePatternType.LITERAL,
            f"User:{READER}",
            "*",
            operation,
            AclPermissionType.ALLOW,
        )
        for operation in (AclOperation.READ, AclOperation.DESCRIBE)
    ]
    for done in broker.admin.create_acls(granted).values():
        done.result(WAIT)


@secured
def test_an_account_that_may_read_the_topic_alone_reads_it_over_tls(broker, monkeypatch):
    topic, other = broker.topic("visits"), broker.topic("wages")
    broker.send(topic, range(500))
    broker.send(other, range(5))
    _allow(broker, topic)
    _sign_in(monkeypatch, READER_PASSWORD)
    assert _numbers(topic, "0:earliest-latest") == "0:0-500"
    assert _ids(topic, "0:0-500") == list(range(500))
    message = _refused(other, "0:0-5")
    # the topic's own error, never the group's; a broker may also hide the topic
    assert "(TOPIC_AUTHORIZATION_FAILED)" in message or "there is no such topic" in message
    assert _kafka_source.CLIENT_NAME not in broker.groups()


@secured
def test_a_wrong_password_and_an_unknown_authority_are_named_without_a_secret(broker, monkeypatch):
    topic = broker.topic("visits")
    _sign_in(monkeypatch, "not-the-password")
    asked = time.monotonic()
    message = _refused(topic, "0:0-1")
    assert "the brokers do not accept the credential (_AUTHENTICATION)" in message
    _sign_in(monkeypatch, READER_PASSWORD, ca="")
    second = _refused(topic, "0:0-1")
    assert "check KAFKA_CA_CERT (_SSL)" in second
    # both are said at once, not after every attempt is spent
    assert time.monotonic() - asked < _kafka_source.ANSWER_SECONDS
    for each in (message, second):
        assert "not-the-password" not in each and READER_PASSWORD not in each
        assert SECURE not in each and READER not in each
