# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A range of a Kafka topic gives the profile its records give in a Parquet file, or is refused."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import timezone
from pathlib import Path

import pytest

pytest.importorskip("flux_stats")
pytest.importorskip("duckdb")
kafka = pytest.importorskip("confluent_kafka")

from fluid_build.cli import main  # noqa: E402
from fluid_build.profiler import _batches, _kafka_registry, _kafka_source, sources  # noqa: E402
from fluid_build.profiler.sources import SourceError  # noqa: E402
from fluid_build.schema_registry import clients  # noqa: E402
from tests.profiler import _duck_world as world  # noqa: E402
from tests.profiler import _kafka as topics  # noqa: E402
from tests.profiler import _registry  # noqa: E402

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


WORLDS = pytest.mark.parametrize(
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


@WORLDS
def test_a_topic_gives_the_profile_its_records_give_as_parquet(
    tmp_path, monkeypatch, brokers, shape, partitions, hold_from
):
    _same_profile(tmp_path, monkeypatch, brokers, shape, partitions, hold_from, None)


@WORLDS
def test_records_of_a_schema_registry_give_the_profile_they_give_as_parquet(
    tmp_path, monkeypatch, brokers, shape, partitions, hold_from
):
    pytest.importorskip("fastavro")
    with _registry.registry() as registry:
        monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", registry.url)
        _same_profile(tmp_path, monkeypatch, brokers, shape, partitions, hold_from, registry)
        assert len(registry.asked) >= 3 * (len(world.TABLES) - 1)


def _same_profile(tmp_path, monkeypatch, brokers, shape, partitions, hold_from, registry):
    folder = tmp_path / "gym"
    world.write_tables(folder, members=240, seed=7, shape=shape)
    world.write_contract(folder)
    as_parquet = world.profile(monkeypatch, folder, held=False)
    assert as_parquet.startswith("{")
    offsets = {}
    for at, table in enumerate(world.TABLES):
        parquet = folder / f"{table}.parquet"
        written = registry and topics.Framed(registry, parquet, first=100 * at + 1)
        sent = topics.spread(topics.rows_of(parquet), partitions, seed=at, written=written)
        if not sent:  # a topic is made by its first record
            sent = [(0, b'{"not": "read"}')]
            offsets[table] = "0:1-1," + EMPTY
        else:
            offsets[table] = topics.ranges(sent, topics.MOCK_PARTITIONS)
        topics.send(brokers, f"gym.{table}", sent)
        parquet.unlink()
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


def test_every_avro_type_gives_the_value_a_parquet_file_gives(tmp_path, brokers, monkeypatch):
    """The types the worlds above do not hold, at the ends of their range."""
    import io

    import duckdb

    fastavro = pytest.importorskip("fastavro")
    unit = {"timestamp-millis": "TIMESTAMP_MS", "timestamp-micros": "TIMESTAMPTZ"}
    unit["local-timestamp-micros"] = "TIMESTAMP"
    kinds = {
        "id": ("long", "BIGINT", ["-9223372036854775808", "9223372036854775807"]),
        "small": ("int", "INTEGER", ["-2147483648", "2147483647"]),
        "level": (
            {"type": "enum", "name": "L", "symbols": ["LOW", "HIGH"]},
            "VARCHAR",
            ["LOW", "HIGH"],
        ),
        "tag": (
            {"type": "string", "logicalType": "uuid"},
            "UUID",
            ["00000000-0000-0000-0000-000000000000", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11"],
        ),
        "day": ({"type": "int", "logicalType": "date"}, "DATE", ["0001-01-01", "9999-12-31"]),
        "paid": (
            {"type": "bytes", "logicalType": "decimal", "precision": 38, "scale": 9},
            "DECIMAL(38,9)",
            ["-" + "9" * 29 + "." + "9" * 9, "0.000000001"],
        ),
        **{
            name.replace("-", "_"): (
                {"type": "long", "logicalType": name},
                kind,
                ["0001-01-01 00:00:00", "9999-12-31 23:59:59.999"],
            )
            for name, kind in unit.items()
        },
    }
    parquet = tmp_path / "all.parquet"
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    rows = " UNION ALL ".join(
        "SELECT "
        + ", ".join(f"'{held[at]}'::{sql} AS {name}" for name, (_, sql, held) in kinds.items())
        for at in (0, 1)
    )
    con.execute(f"COPY ({rows}) TO '{parquet}' (FORMAT parquet)")
    written = con.execute(f"SELECT * FROM '{parquet}'").fetchall()
    con.close()
    fields = [{"name": name, "type": avro} for name, (avro, _, _) in kinds.items()]
    schema = {"type": "record", "name": "R", "fields": fields}
    sent = []
    for row in written:
        # DuckDB gives a TIMESTAMP_MS without a zone, which fastavro would write as local time
        row = [
            each.replace(tzinfo=timezone.utc) if name == "timestamp_millis" else each
            for name, each in zip(kinds, row, strict=True)
        ]
        out = io.BytesIO()
        fastavro.schemaless_writer(
            out, fastavro.parse_schema(schema), dict(zip(kinds, row, strict=True))
        )
        sent.append((0, _registry.framed(9, out.getvalue())))
    with _registry.registry() as registry:
        monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", registry.url)
        registry.holds(9, schema)
        topics.send(brokers, "gym.visits", sent)
        ours = sources.read_columns(VISITS, list(kinds), offsets=f"0:0-2,{EMPTY}").values
    theirs = sources.read_columns(str(parquet), list(kinds), hold=False).values
    for name in kinds:
        assert list(ours[name]) == list(theirs[name]), name
        assert [str(each) for each in ours[name]] == [str(each) for each in theirs[name]], name


def test_framed_json_records_give_what_plain_ones_give(brokers, monkeypatch):
    plain = _records(4)
    with _registry.registry() as registry:
        monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", registry.url)
        for schema_id in (3, 300):
            registry.holds(schema_id, {"type": "object"}, schemaType="JSON")
        ids = [3, None, 300, 3]  # a plain record between framed ones is read as it is
        sent = [
            (0, value if schema_id is None else _registry.framed(schema_id, value))
            for schema_id, (_, value) in zip(ids, plain, strict=True)
        ]
        topics.send(brokers, "gym.visits", sent)
        assert _ids(f"0:0-4,{EMPTY}") == [0, 1, 2, 3]
        assert [path for path, _ in registry.asked] == ["/schemas/ids/3", "/schemas/ids/300"]


def _avro(kind, name="id"):
    return {"type": "record", "name": "R", "fields": [{"name": name, "type": kind}]}


@pytest.mark.parametrize(
    "schema, data, said",
    [
        (_avro("long"), b"\x02\x02", "0 does not fit the Avro schema its frame names (id 9): its"),
        (_avro("long"), b"", "offset 0 does not fit the Avro schema"),
        (_avro("long", "TOLD"), b"\x02", "schema id 9, which has no column 'id'"),
        (_avro("double"), b"\x00" * 8, "id 9, which types column 'id' as a double, which holds no"),
        (_avro(["null", "R"]), b"\x00", "id 9, which refers to itself, which is not supported"),
        ("TOLD", b"\x00", "with schema id 9, which is not JSON that can be read"),
    ],
)
def test_an_avro_record_that_is_not_read_is_refused_by_its_place_and_schema(
    brokers, monkeypatch, schema, data, said
):
    with _registry.registry() as registry:
        monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", registry.url)
        registry.holds(9, schema)
        topics.send(brokers, "gym.visits", [(0, _registry.framed(9, data))])
        message = _refused(f"0:0-1,{EMPTY}")
    assert f"{VISITS} partition 0 offset 0 " in message and said in message
    assert "TOLD" not in message


def test_a_decimal_of_a_registry_is_held_at_the_scale_its_type_states(brokers, monkeypatch):
    money = {"type": "bytes", "logicalType": "decimal", "precision": 6, "scale": 3}
    with _registry.registry() as registry:
        monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", registry.url)
        registry.holds(9, _avro(money))
        values = [_registry.framed(9, b"\x04" + n.to_bytes(2, "big")) for n in (1250, 1255)]
        topics.send(brokers, "gym.visits", [(0, value) for value in values])

        def held(offsets):
            read = sources.read_columns(VISITS, ["id"], offsets=offsets, scales={"id": 2})
            return [str(item) for item in read.values["id"]]

        assert held(f"0:0-1,{EMPTY}") == ["1.25"]
        with pytest.raises(SourceError, match="offset 1: column 'id' holds a number with more"):
            held(f"0:0-2,{EMPTY}")


def test_an_id_in_a_record_header_is_refused_by_the_records_place(brokers):
    brokers.produce(
        "gym.visits", value=b"\x02", partition=0, headers=[("__value_schema_id", b"\x01")]
    )
    assert brokers.flush(30) == 0
    assert _refused(f"0:0-1,{EMPTY}").startswith(f"{VISITS} partition 0 offset 0 names its schema")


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


def test_fluid_apply_brings_no_reader_of_topics_and_asks_no_registry_by_it():
    """The commands that deploy import the profiler's package, and nothing that reads a topic or
    asks the operator's registry for a schema without an entry on the allowlist."""
    script = (
        "import sys\n"
        "import fluid_build.cli.apply, fluid_build.cli.verify, fluid_build.cli.plan\n"
        "import fluid_build.build_runners, fluid_build.schema_registry.verify\n"
        "import fluid_build.profiler.sources\n"
        "from fluid_build.schema_registry.clients import ConfluentRegistry\n"
        "assert not ConfluentRegistry('https://registry.example')._operator_supplied\n"
        "names = ('_avro', '_kafka_registry', '_kafka_source', '_kafka_client')\n"
        "print([name for name in names if f'fluid_build.profiler.{name}' in sys.modules])\n"
    )
    done = subprocess.run(  # noqa: S603 - this interpreter, on the text above
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120
    )
    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr[-2000:]
    package = Path(sources.__file__).parents[1]
    texts = {
        str(each.relative_to(package)): each.read_text(encoding="utf-8")
        for each in package.rglob("*.py")
    }

    def holding(pattern):
        return {name for name, text in texts.items() if re.search(pattern, text)}

    inside = r"\((?:[^()]|\([^()]*\))*"  # a call's arguments, up to what is looked for
    assert holding(r"\b_kafka_registry\b") == {"profiler/_kafka_source.py"}
    assert holding(r"\b_kafka_source\b(?!\.py)") == {
        "cli/_profile_offsets.py",
        "profiler/sources.py",
    }
    assert holding(rf"\bConfluentRegistry{inside}operator_supplied=") == {
        "profiler/_kafka_registry.py"
    }
    assert holding(rf"\bread_columns{inside}\boffsets=") == {"profiler/runner.py"}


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

    def headers(self):
        return None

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


def test_headers_are_asked_for_only_where_a_value_needs_them(scripted, monkeypatch):
    asked = []

    def record(offset, value):
        made = _Message(offset)
        made.value = lambda: value
        made.headers = lambda: asked.append(offset) or [("__value_schema_id", b"\x01")]
        return made

    # a JSON object is read as it is, whatever its headers say
    scripted(record(0, b'{"id": 5}'), record(1, b' {"id": 6}'), held=(0, 2))
    assert _ids("0:0-2") == [5, 6] and asked == []
    # an object that lacks the column is told as that
    scripted(record(0, b'{"no": 5}'), held=(0, 1))
    assert "column 'id' is absent" in _refused("0:0-1") and asked == []
    # no object, and a value whose first bytes only look like a frame: no registry is asked
    monkeypatch.delenv("SCHEMA_REGISTRY_REST_ENDPOINT", raising=False)
    for at, value in enumerate([b"\x02\xff", b"\x04ab", b"\x00", b"\x00\x00\x00\x00\x05\x02"]):
        scripted(record(0, value), held=(0, 1))
        assert "names its schema in the record header __value_schema_id" in _refused("0:0-1")
        assert len(asked) == at + 1
    # a framed record is asked once, though its value is no JSON object either
    monkeypatch.setattr(
        _kafka_registry.Schemas,
        "of",
        lambda _self, at, _where: clients.RegisteredSchema(at, "JSON", "{}", False, False),
    )
    framed = record(0, _registry.framed(7, b"[]"))
    framed.headers = lambda: asked.append("framed")
    scripted(framed, held=(0, 1))
    assert "names its schema" not in _refused("0:0-1")
    assert asked.count("framed") == 1


def test_headers_are_asked_for_once_for_each_schema(brokers, monkeypatch):
    asked = []
    monkeypatch.setattr(_kafka_registry, "refuse_header_id", lambda *given: asked.append(given))
    with _registry.registry() as registry:
        monkeypatch.setenv("SCHEMA_REGISTRY_REST_ENDPOINT", registry.url)
        for schema_id in (3, 4):
            registry.holds(schema_id, _avro("long"))
        sent = [(0, _registry.framed(3 + at % 2, bytes([2 * at]))) for at in range(20)]
        topics.send(brokers, "gym.visits", sent)
        assert _ids(f"0:0-20,{EMPTY}") == list(range(20))
    assert len(asked) == 2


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
        return (each for each in real(self, topic, asked) if each.offset() != 5)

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
