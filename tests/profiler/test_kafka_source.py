# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A range of a Kafka topic gives the profile its records give in a Parquet file, or is refused."""

from __future__ import annotations

import json
import sys

import pytest

pytest.importorskip("flux_stats")
pytest.importorskip("duckdb")
kafka = pytest.importorskip("confluent_kafka")

from fluid_build.cli import main  # noqa: E402
from fluid_build.profiler import _batches, _kafka_source, sources  # noqa: E402
from fluid_build.profiler.sources import SourceError  # noqa: E402
from tests.profiler import _duck_world as world  # noqa: E402
from tests.profiler import _kafka as topics  # noqa: E402

pytestmark = pytest.mark.unit

VISITS = "kafka:gym.visits"
EMPTY = "1:0-0,2:0-0,3:0-0"


@pytest.fixture
def brokers(monkeypatch):
    with topics.brokers(monkeypatch) as producer:
        yield producer


def _records(count, start=0):
    return [(0, json.dumps({"id": at, "room": f"r{at}"}).encode()) for at in range(start, count)]


def _ids(offsets):
    return list(sources.read_columns(VISITS, ["id"], offsets=offsets).values["id"])


def _refused(offsets, columns=("id",)):
    with pytest.raises(SourceError) as refused:
        sources.read_columns(VISITS, list(columns), offsets=offsets)
    return str(refused.value)


# --- The same records, the same profile ---------------------------------------------------------


@pytest.mark.parametrize(
    "shape, partitions, hold_from",
    [
        ("plain", 1, None),
        ("plain", 4, 0),
        ("nulls", 3, 0),
        ("nulls", 4, None),
        ("ties", 3, 200),
        ("huge", 4, 0),
        ("orphans", 4, 200),
        ("shared-keys", 1, 0),
        ("empty-child", 4, 0),
    ],
)
def test_a_topic_gives_the_profile_its_records_give_as_parquet(
    tmp_path, monkeypatch, brokers, shape, partitions, hold_from
):
    folder = tmp_path / "gym"
    world.write_tables(folder, members=240, seed=7, shape=shape)
    world.write_contract(folder)
    as_parquet = world.profile(monkeypatch, folder, held=False)
    assert as_parquet.startswith("{")
    offsets = {}
    for at, table in enumerate(world.TABLES):
        sent = topics.spread(topics.rows_of(folder / f"{table}.parquet"), partitions, seed=at)
        if not sent:  # a topic is made by its first record
            sent = [(0, b'{"not": "read"}')]
            offsets[table] = "0:1-1," + EMPTY
        else:
            offsets[table] = topics.ranges(sent, topics.MOCK_PARTITIONS)
        topics.send(brokers, f"gym.{table}", sent)
        (folder / f"{table}.parquet").unlink()
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", hold_from)
    monkeypatch.setattr(_batches, "BATCH_ROWS", 97)
    monkeypatch.chdir(folder)
    out = folder / "topic.profile.json"
    assert main(topics.argv(folder, out, offsets)) == 0
    assert out.read_text(encoding="utf-8") == as_parquet


def test_records_come_by_partition_and_offset_each_once(brokers):
    sent = [(at % 3, json.dumps({"id": at}).encode()) for at in range(30)]
    topics.send(brokers, "gym.visits", sent)
    expected = [at for partition in range(3) for at in range(30) if at % 3 == partition]
    assert _ids("2:0-10,0:0-10,1:0-10,3:0-0") == expected


def test_a_range_starts_at_its_start_and_stops_before_its_end(brokers):
    topics.send(brokers, "gym.visits", _records(10))
    assert _ids(f"0:3-7,{EMPTY}") == [3, 4, 5, 6]
    assert _ids(f"0:9-10,{EMPTY}") == [9]
    assert _ids(f"0:4-4,{EMPTY}") == []


def test_named_bounds_become_numbers_once_and_later_records_are_not_read(brokers):
    topics.send(brokers, "gym.visits", _records(6))
    named = "0:earliest-latest,1:earliest-latest,2:2-2,3:0-0"
    (numbers,) = _kafka_source.resolve([(VISITS, named)])
    assert numbers == "0:0-6,1:0-0,2:2-2,3:0-0"
    topics.send(brokers, "gym.visits", _records(9, start=6))
    assert _ids(numbers) == [0, 1, 2, 3, 4, 5]


def test_two_tables_of_one_topic_get_the_same_end(brokers, monkeypatch):
    topics.send(brokers, "gym.visits", _records(4))
    real = _kafka_source._Client._checked

    def then_more(self, topic, asked):
        found = real(self, topic, asked)
        if asked.partition == 3:  # the last one of a table: records come before the next table
            topics.send(brokers, "gym.visits", _records(2))
        return found

    monkeypatch.setattr(_kafka_source._Client, "_checked", then_more)
    first, second = _kafka_source.resolve([(VISITS, f"0:0-latest,{EMPTY}")] * 2)
    assert first == second == f"0:0-4,{EMPTY}"


# --- What is refused ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "offsets, said",
    [
        (f"0:0-11,{EMPTY}", "committed records up to offset 10 now, and --offsets ends at 11"),
        (f"0:11-latest,{EMPTY}", "from offset 11, past its end 10"),
        ("0:0-10,1:0-0,2:0-0", "leaves out partition 3 of kafka:gym.visits"),
        (f"0:0-10,{EMPTY},4:0-0", "names partition 4, and kafka:gym.visits has 4 (0, 1, 2, 3)"),
        ("0-10", "--offsets is <partition>:<start>-<end>"),
    ],
)
def test_a_range_the_topic_does_not_hold_is_refused_never_cut(brokers, offsets, said):
    topics.send(brokers, "gym.visits", _records(10))
    assert said in _refused(offsets)


def test_an_unknown_topic_is_refused_and_not_made(brokers):
    topics.send(brokers, "gym.members", _records(1))
    assert "there is no such topic" in _refused(f"0:0-1,{EMPTY}")
    assert list(brokers.list_topics(timeout=10).topics) == ["gym.members"]


SECRET = "whistle-word"  # pragma: allowlist secret


@pytest.mark.parametrize(
    "value, said",
    [
        (None, "has no value: it marks a deleted key"),
        (SECRET.encode(), "is not JSON"),
        (b"", "is not JSON"),
        (b"\xff" + SECRET.encode(), "is not UTF-8 text"),
        (json.dumps([SECRET]).encode(), "is a JSON list, not an object"),
        (json.dumps({"room": SECRET}).encode(), "column 'id' is absent from"),
        (b'{"id": NaN, "room": "whistle-word"}', "not a finite number"),
        (json.dumps({"id": 1, "room": SECRET * 9}).encode(), "a value of more than 64 bytes"),
    ],
)
def test_a_record_no_row_can_be_read_from_is_refused_by_its_place(
    brokers, monkeypatch, value, said
):
    monkeypatch.setattr(_kafka_source, "MAX_VALUE_BYTES", 64)
    topics.send(brokers, "gym.visits", [*_records(3), (0, value)])
    message = _refused(f"0:0-4,{EMPTY}")
    assert said in message and "kafka:gym.visits partition 0 offset 3" in message
    assert SECRET not in message and "a key" not in message
    assert _ids(f"0:0-3,{EMPTY}") == [0, 1, 2]


def test_a_value_of_the_largest_size_is_read(brokers, monkeypatch):
    value = b'{"id": 1}'
    topics.send(brokers, "gym.visits", [(0, value)])
    monkeypatch.setattr(_kafka_source, "MAX_VALUE_BYTES", len(value))
    assert _ids(f"0:0-1,{EMPTY}") == [1]
    monkeypatch.setattr(_kafka_source, "MAX_VALUE_BYTES", len(value) - 1)
    assert "more than" in _refused(f"0:0-1,{EMPTY}")


def test_only_a_caller_that_gives_offsets_reads_a_topic(tmp_path):
    with pytest.raises(SourceError, match="only fluid profile reads one, with --offsets"):
        sources.read_columns(VISITS, ["id"])
    with pytest.raises(SourceError, match="--offsets names records of a kafka:<topic>"):
        sources.read_columns(str(tmp_path / "visits.parquet"), ["id"], offsets="0:0-1")


def test_a_missing_client_says_what_to_install(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example.com:9093")
    monkeypatch.setitem(sys.modules, "confluent_kafka", None)
    assert "pip install 'data-product-forge[kafka]'" in _refused("0:0-1")


def test_brokers_that_do_not_answer_are_named_by_the_variable_alone(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:1")
    monkeypatch.setenv("KAFKA_ENABLE_TLS", "false")
    monkeypatch.setattr(_kafka_source, "ANSWER_SECONDS", 0.5)
    monkeypatch.setattr(_kafka_source, "ATTEMPT_SECONDS", 0.2)
    message = _refused("0:0-1")
    assert "no broker in KAFKA_BOOTSTRAP_SERVERS answers" in message or "in time" in message
    assert "127.0.0.1" not in message


def test_a_setting_the_client_does_not_take_is_not_repeated(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example.com:9093")
    pem = f"-----BEGIN CERTIFICATE-----\n{SECRET}\n-----END CERTIFICATE-----"
    monkeypatch.setenv("KAFKA_CA_CERT", pem)
    message = _refused("0:0-1")
    assert "did not take its settings" in message and SECRET not in message


# --- What the brokers can send between the records ----------------------------------------------


class _Message:
    def __init__(self, offset, code=None, partition=0):
        self._offset, self._code, self._partition = offset, code, partition

    def partition(self):
        return self._partition

    def error(self):
        return None if self._code is None else kafka.KafkaError(self._code)

    def offset(self):
        return self._offset

    def value(self):
        return json.dumps({"id": self._offset}).encode()


class _Scripted:
    """A client whose topic has one partition, and whose polls give what a test wrote."""

    def __init__(self, polls, held=(0, 10)):
        self.polls, self.held, self.settings, self.closed = list(polls), held, {}, False

    def __call__(self, settings):
        self.settings = settings
        return self

    def list_topics(self, topic, timeout):
        described = type("Topic", (), {"error": None, "partitions": {0: None}})()
        return type("Cluster", (), {"topics": {topic: described}})()

    def get_watermark_offsets(self, _partition, timeout):
        return self.held

    def assign(self, _partitions):
        pass

    def poll(self, timeout):
        return self.polls.pop(0) if self.polls and timeout else None

    def close(self):
        self.closed = True


@pytest.fixture
def scripted(monkeypatch):
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "broker.example.com:9093")
    monkeypatch.setattr(_kafka_source, "NO_PROGRESS_SECONDS", 0.05)

    def start(*polls, **given):
        client = _Scripted(polls, **given)
        monkeypatch.setattr(kafka, "Consumer", client)
        return client

    return start


END = kafka.KafkaError._PARTITION_EOF


def test_offsets_with_no_record_are_passed_over(scripted):
    scripted(_Message(0), _Message(3), _Message(10, END))
    assert _ids("0:0-10") == [0, 3]


def test_the_first_record_past_the_range_ends_it_and_is_not_read(scripted):
    for past in (5, 7):  # the offset of the range's end itself, after a gap, and a later one
        scripted(_Message(0), _Message(past), _Message(past + 1))
        assert _ids("0:0-5") == [0]


def test_an_account_with_no_permission_on_a_group_still_reads(scripted):
    denied = _Message(0, kafka.KafkaError.GROUP_AUTHORIZATION_FAILED)
    scripted(denied, _Message(0), denied, _Message(1))
    assert _ids("0:0-2") == [0, 1]


def test_a_read_nothing_comes_of_names_the_permission_the_brokers_denied(scripted):
    scripted(_Message(0, kafka.KafkaError.GROUP_AUTHORIZATION_FAILED))
    message = _refused("0:0-2")
    assert "may not use the consumer group 'fluid-profile'" in message
    assert "GROUP_AUTHORIZATION_FAILED" in message
    # once a record came, that permission is not what is missing
    denied = _Message(0, kafka.KafkaError.GROUP_AUTHORIZATION_FAILED)
    scripted(denied, _Message(0), denied)
    assert "(_TIMED_OUT)" in _refused("0:0-2")


@pytest.mark.parametrize(
    "codes, told",
    [
        (
            ["GROUP_AUTHORIZATION_FAILED", "TOPIC_AUTHORIZATION_FAILED"],
            "TOPIC_AUTHORIZATION_FAILED",
        ),
        (
            ["TOPIC_AUTHORIZATION_FAILED", "GROUP_AUTHORIZATION_FAILED"],
            "TOPIC_AUTHORIZATION_FAILED",
        ),
        (["GROUP_AUTHORIZATION_FAILED", "_AUTO_OFFSET_RESET"], "_AUTO_OFFSET_RESET"),
        (["GROUP_AUTHORIZATION_FAILED", "_TRANSPORT"], "GROUP_AUTHORIZATION_FAILED"),
        (["_TRANSPORT", "GROUP_AUTHORIZATION_FAILED"], "GROUP_AUTHORIZATION_FAILED"),
    ],
)
def test_a_denied_group_is_named_only_when_the_read_ran_out_of_time(scripted, codes, told):
    scripted(*(_Message(0, getattr(kafka.KafkaError, code)) for code in codes))
    assert f"({told})" in _refused("0:0-2")


def test_a_rejected_credential_is_named_before_a_denied_group(scripted):
    client = scripted(_Message(0, kafka.KafkaError.GROUP_AUTHORIZATION_FAILED))
    given = client.poll

    def poll(timeout):
        message = given(timeout)
        if timeout and message is None:
            client.settings["error_cb"](kafka.KafkaError(kafka.KafkaError._AUTHENTICATION))
        return message

    client.poll = poll
    assert "(_AUTHENTICATION)" in _refused("0:0-2")


@pytest.mark.parametrize(
    "polls, said",
    [
        ([_Message(0)], "did not answer in time (_TIMED_OUT)"),
        ([_Message(0), _Message(4, END)], "did not answer in time (_TIMED_OUT)"),
        ([_Message(0), _Message(10, END, partition=3)], "did not answer in time (_TIMED_OUT)"),
        (
            [_Message(0), _Message(1, kafka.KafkaError._AUTO_OFFSET_RESET)],
            "its records were deleted while they were read (_AUTO_OFFSET_RESET)",
        ),
        ([_Message(0, kafka.KafkaError._BAD_MSG)], "Kafka error (_BAD_MSG)"),
        ([_Message(0), _Message(1), _Message(1)], "offset 1 came out of turn"),
        ([_Message(0), _Message(12, partition=3)], "partition 3 offset 12 came out of turn"),
    ],
)
def test_a_read_that_stops_before_its_end_is_an_error_not_a_short_profile(scripted, polls, said):
    client = scripted(*polls)
    assert said in _refused("0:0-10")
    assert client.closed


def test_a_start_the_topic_no_longer_holds_is_refused(scripted):
    scripted(held=(6, 10))
    message = _refused("0:2-10")
    assert "starts at offset 6 now" in message and "are deleted" in message
    # an empty range leaves a partition out, whatever it still holds
    assert _ids("0:0-0") == []


@pytest.mark.parametrize("code, said", [("_AUTHENTICATION", "credential"), ("_SSL", "TLS")])
def test_a_rejected_credential_is_said_at_once(scripted, monkeypatch, code, said):
    client = scripted()
    monkeypatch.setattr(_kafka_source, "NO_PROGRESS_SECONDS", 3600)

    def poll(timeout):
        client.settings["error_cb"](kafka.KafkaError(getattr(kafka.KafkaError, code)))
        return _Message(0, kafka.KafkaError._TRANSPORT)

    client.poll = poll
    message = _refused("0:0-10")
    assert said in message and code in message


def test_the_client_reads_committed_records_and_leaves_nothing_behind(scripted):
    client = scripted(_Message(0))
    _ids("0:0-1")
    assert client.closed
    settings = client.settings
    assert settings["isolation.level"] == "read_committed"
    assert settings["auto.offset.reset"] == "error" and settings["check.crcs"] is True
    for off in (
        "enable.auto.commit",
        "enable.auto.offset.store",
        "allow.auto.create.topics",
        "enable.metrics.push",
    ):
        assert settings[off] is False
    # its own log, which names hosts and users, reaches no handler of the application
    assert settings["logger"].parent is None


def test_a_long_list_of_partitions_is_cut_short():
    most = _kafka_source.LISTED_PARTITIONS
    assert _kafka_source._listed(range(most)).endswith(str(most - 1))
    assert _kafka_source._listed(range(most + 1)).endswith(f"{most - 1}, ...")


# --- The command --------------------------------------------------------------------------------


def _command(tmp_path, monkeypatch, brokers, offsets):
    folder = tmp_path / "gym"
    folder.mkdir()
    world.write_contract(folder)
    lockers = [
        (0, json.dumps({"locker_id": at, "member_id": at, "size": "sml"[at % 3]}).encode())
        for at in range(60)
    ]
    topics.send(brokers, "gym.lockers", lockers)
    monkeypatch.chdir(folder)
    given = ["gym.fluid.yaml", "--expose", "locker", "--source", "KAFKA:gym.lockers"]
    return main(["profile", *given, "--offsets", offsets, "--allow-non-dp-release"])


def test_the_command_prints_the_offsets_it_reads(tmp_path, monkeypatch, brokers, capsys):
    assert _command(tmp_path, monkeypatch, brokers, "0:earliest-latest," + EMPTY) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert f"Reading kafka:gym.lockers at --offsets 0:0-60,{EMPTY}" in out
    assert "they are for you, not for whoever gets the profile" in out
    assert "hold no committed record" not in out


def test_the_command_says_when_offsets_of_the_range_hold_no_record(
    tmp_path, monkeypatch, brokers, capsys
):
    real = _kafka_source._Client.records

    def compacted(self, topic, asked):
        return (each for each in real(self, topic, asked) if each[0] != 5)

    monkeypatch.setattr(_kafka_source._Client, "records", compacted)
    assert _command(tmp_path, monkeypatch, brokers, "0:0-60," + EMPTY) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "Some offsets of kafka:gym.lockers hold no committed record" in out


def test_the_command_writes_nothing_when_a_range_is_refused(tmp_path, monkeypatch, brokers, capsys):
    assert _command(tmp_path, monkeypatch, brokers, "0:0-61," + EMPTY) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert "profile_source_unreadable" in out and "up to offset 60 now" in out
    assert not list((tmp_path / "gym").glob("*.profile.json"))


@pytest.mark.parametrize("role", ["--source", "--synthetic"])
def test_the_privacy_audit_reads_no_topic(tmp_path, monkeypatch, capsys, role):
    world.write_tables(tmp_path, members=30, seed=1)
    world.write_contract(tmp_path)
    monkeypatch.chdir(tmp_path)
    given = {"--source": "locker.parquet", "--synthetic": "locker.parquet", role: VISITS}
    command = ["privacy-audit", "gym.fluid.yaml", "--expose", "locker", "--without-holdout"]
    assert main([*command, *(part for pair in given.items() for part in pair)]) == 1
    assert "is a Kafka topic: only fluid profile reads one" in " ".join(
        capsys.readouterr().out.split()
    )
