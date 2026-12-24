# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Read a fixed range of a Kafka topic's records, for the profiler.

The client is confluent-kafka (Apache-2.0, over librdkafka, BSD-2-Clause), imported only when a
topic is read. It is given the offsets to read (``assign``), so it joins no consumer group,
commits nothing and creates no topic. (Its library asks for the coordinator of the group it is made
to state; on a cluster no consumer ever used, the brokers then make their own offsets topic.) It reads committed records only, and a range is refused
rather than cut to fit: every partition is named, a start the topic no longer holds and an end past
its committed records are errors, and a read that stops short of its end is one too.

One partition is read after another, in offset order, so the same range gives the records in the
same order each time. A record's value is one JSON object, read by the reader of a JSON-lines
file (:func:`sources._json_cells`), or an Avro record (:mod:`_avro`) written through a schema
registry (:mod:`_kafka_registry`). The key is not read, and the headers are looked at for a schema
id only.

No message holds a value, a key, a broker's address or a client's own text: a failure names the
topic, the partition, the offset and the client's error code.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from types import ModuleType
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    NoReturn,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.profiler import _avro, _batches, _kafka_range, _kafka_registry, sources
from fluid_build.profiler._kafka_client import client_settings
from fluid_build.profiler._kafka_range import EARLIEST, LATEST, PartitionRange
from fluid_build.profiler.sources import SourceError

__all__ = ["read_topic", "resolve"]

#: How long the brokers are given to answer a question about a topic, in seconds.
ANSWER_SECONDS = 30.0

#: How long one attempt at such a question waits before it is asked again.
ATTEMPT_SECONDS = 5.0

#: How long a read waits for its next record, or for the end of its partition, in seconds.
NO_PROGRESS_SECONDS = 60.0

#: How long one look for the next record waits, and the pause before a question is asked again.
POLL_SECONDS = 1.0
PAUSE_SECONDS = 0.2

#: The most partitions a message lists.
LISTED_PARTITIONS = 10

#: The largest value read, in bytes: sixteen times the largest record a broker takes by default.
MAX_VALUE_BYTES = 16 * 1024 * 1024

#: The name the client gives the brokers, and the group its library makes it state: with offsets
#: assigned by hand it never joins the group.
CLIENT_NAME = "fluid-profile"

#: Errors that waiting does not mend: a rejected credential and a certificate that does not hold.
_HOPELESS = ("_AUTHENTICATION", "_SSL")

#: The client's library looks up the group it is made to state, and reports that the account may
#: not use it. The records come all the same, since nothing here uses the group: it is passed
#: over while they do, and named when a read stops short.
_GROUP_DENIED = "GROUP_AUTHORIZATION_FAILED"

#: Errors a broker answers while it starts, moves a partition or is out of reach for a moment.
_PASSING = frozenset(
    {
        "_ALL_BROKERS_DOWN",
        "_RESOLVE",
        "_TIMED_OUT",
        "_TRANSPORT",
        # no record is left for now: the end is known to be committed, so the read goes on
        "_PARTITION_EOF",
        _GROUP_DENIED,
        "LEADER_NOT_AVAILABLE",
        "NOT_LEADER_FOR_PARTITION",
        "OFFSET_NOT_AVAILABLE",
        "REQUEST_TIMED_OUT",
    }
)


def resolve(named: Sequence[Tuple[str, str]]) -> List[str]:
    """The ranges of each ``(source, offsets)`` in *named* with every bound as a number.

    Every range is checked against its topic here, before any record is read. ``earliest`` and
    ``latest`` are looked up once for each partition, so two tables read from one topic take the
    same records.
    """
    asked = [
        (_kafka_range.topic_name(source), _kafka_range.parse_offsets(offsets))
        for source, offsets in named
    ]
    with _Client() as client:
        return [
            _kafka_range.describe_ranges(client.checked(topic, ranges)) for topic, ranges in asked
        ]


def read_topic(
    source: str, columns: Sequence[str], offsets: str, scales: Mapping[str, int]
) -> sources.SourceColumns:
    """Read *columns* of every record of the ranges *offsets* gives of the topic *source* names."""
    try:
        topic = _kafka_range.topic_name(source)
        ranges = _kafka_range.parse_offsets(offsets)
    except _kafka_range.RangeError as exc:
        raise SourceError(str(exc)) from None
    names = list(dict.fromkeys(columns))
    stated = {name: scales[name] for name in names if name in scales}
    held = _batches.Batches(names, stated, f"kafka:{topic}")
    try:
        with _Client() as client, _kafka_registry.Schemas() as schemas:
            values = _Values(names, stated, schemas)
            for each in client.checked(topic, ranges):
                for message in client.records(topic, each):
                    where = _where(topic, each.partition, message.offset())
                    held.add(values.cells(message, where))
        return held.finish()
    finally:
        held.close()


def _where(topic: str, partition: int, offset: Optional[int] = None) -> str:
    at = "" if offset is None else f" offset {offset}"
    return f"kafka:{topic} partition {partition}{at}"


def _listed(partitions: Sequence[int]) -> str:
    shown = ", ".join(str(each) for each in partitions[:LISTED_PARTITIONS])
    return shown + (", ..." if len(partitions) > LISTED_PARTITIONS else "")


@dataclass
class _Values:
    """Reads the cells of *columns* out of one record after another."""

    columns: Sequence[str]
    scales: Mapping[str, int]
    schemas: _kafka_registry.Schemas
    _readers: Dict[int, _avro.Reader] = field(default_factory=dict)

    def cells(self, message: Any, where: str) -> List[Any]:
        """The cells of one record; refuses a record a table's row cannot be read from."""
        value: Optional[bytes] = message.value()
        if value is None:
            raise SourceError(
                f"{where} has no value: it marks a deleted key, and a topic with deletes can't be "
                "profiled yet"
            )
        if len(value) > MAX_VALUE_BYTES:
            raise SourceError(f"{where} holds a value of more than {MAX_VALUE_BYTES} bytes")
        try:
            framed = _kafka_registry.split_frame(value, where)
        except SourceError:  # too short for a frame: a value without one may be
            _kafka_registry.refuse_header_id(message, where)
            raise
        if framed is not None:
            schema_id, value = framed
            if not self.schemas.has(schema_id):  # is it one? A value without a frame may start so
                _kafka_registry.refuse_header_id(message, where)
            if self.schemas.of(schema_id, where).data_format == "AVRO":
                return self._avro_cells(schema_id, value, where)
        try:
            return sources._json_cells(_text(value, where), self.columns, self.scales, where)
        except SourceError:
            # no JSON object: does a header say why? (a framed one's are asked for once at most, above)
            if framed is None and not value.lstrip().startswith(b"{"):
                _kafka_registry.refuse_header_id(message, where)
            raise

    def _avro_cells(self, schema_id: int, data: bytes, where: str) -> List[Any]:
        if schema_id not in self._readers:
            self._readers[schema_id] = self._reader(schema_id, where)
        try:
            held = self._readers[schema_id].read(data)
        except _avro.NoRecord:
            raise SourceError(f"{where} holds a null instead of a record") from None
        except _avro.Damaged:
            raise SourceError(
                f"{where} does not fit the Avro schema its frame names (id {schema_id}): its data "
                "is damaged, or a column holds a value its type does not allow (a date outside the "
                "years 1 to 9999, a decimal with too many digits, a text that is no UUID)"
            ) from None
        return [
            sources._held(sources._wire(item), self.scales.get(name), where, name)
            for name, item in zip(self.columns, held, strict=True)
        ]

    def _reader(self, schema_id: int, where: str) -> _avro.Reader:
        named = f"{where} was written with schema id {schema_id}, which"
        try:
            reader = _avro.Reader(self.schemas.of(schema_id, where).schema, self.columns)
        except _avro.Unreadable as exc:
            raise SourceError(f"{named} {exc}") from None
        for name in reader.absent:
            raise SourceError(f"{named} has no column {name!r}")
        for name, why in reader.refused.items():
            raise SourceError(f"{named} types column {name!r} as {why}: it can't be profiled")
        return reader


def _text(value: bytes, where: str) -> str:
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        raise SourceError(f"{where} is not UTF-8 text") from None


def _library() -> ModuleType:
    from fluid_build._optional import MissingOptionalDependency, require

    try:
        return require("confluent_kafka", "kafka", "Reading a Kafka topic")
    except MissingOptionalDependency as exc:
        raise SourceError(str(exc)) from None


def _silent_logger() -> logging.Logger:
    """A logger that drops what it is given: the client's own log names hosts and users."""
    logger = logging.Logger("fluid-profile-kafka")  # apart from the root logger's tree
    logger.addHandler(logging.NullHandler())
    return logger


@dataclass
class _Client:
    """One consumer, opened for the length of a ``with`` block."""

    _kafka: Any = None
    _consumer: Any = None
    #: The codes of the errors the client reported by itself since it was opened.
    _reported: Set[str] = field(default_factory=set)
    _any_came: bool = False
    _partitions: Dict[str, List[int]] = field(default_factory=dict)
    _held: Dict[Tuple[str, int], Tuple[int, int]] = field(default_factory=dict)

    def __enter__(self) -> "_Client":
        settings = client_settings(os.environ)
        self._kafka = _library()
        settings.update(
            {
                "client.id": CLIENT_NAME,
                "group.id": CLIENT_NAME,
                "enable.auto.commit": False,
                "enable.auto.offset.store": False,
                "allow.auto.create.topics": False,
                "auto.offset.reset": "error",
                "isolation.level": "read_committed",
                "enable.partition.eof": True,
                "check.crcs": True,
                "enable.metrics.push": False,
                "error_cb": lambda error: self._reported.add(error.name()),
                "logger": _silent_logger(),
            }
        )
        try:
            self._consumer = self._kafka.Consumer(settings)
        except Exception:  # noqa: BLE001 - its text can hold a setting: a certificate, a password
            raise SourceError(
                "the Kafka client did not take its settings: check the KAFKA_* variables, and that "
                "each certificate file can be read"
            ) from None
        return self

    def __exit__(self, *_exc: object) -> None:
        self._consumer.close()

    def checked(self, topic: str, ranges: Sequence[PartitionRange]) -> List[PartitionRange]:
        """*ranges* with every bound as a number, when they are ranges the topic holds."""
        there = self._partitions_of(topic)
        named = [each.partition for each in ranges]
        unknown = [each for each in named if each not in there]
        if unknown:
            raise SourceError(
                f"--offsets names partition {unknown[0]}, and kafka:{topic} has {len(there)} "
                f"({_listed(there)})"
            )
        missing = [each for each in there if each not in named]
        if missing:
            raise SourceError(
                f"--offsets leaves out partition {_listed(missing)} of kafka:{topic}: name every "
                f"partition, and give one that is not read an empty range ({missing[0]}:0-0)"
            )
        return [self._checked(topic, each) for each in ranges]

    def _checked(self, topic: str, asked: PartitionRange) -> PartitionRange:
        if asked.start == asked.end:
            return asked  # nothing is read of it: 0-0 leaves out a partition, whatever it holds
        first, last = self._bounds_of(topic, asked.partition)
        start = first if asked.start == EARLIEST else int(asked.start)
        end = last if asked.end == LATEST else int(asked.end)
        where = _where(topic, asked.partition)
        if start < first:
            raise SourceError(
                f"{where} starts at offset {first} now, and --offsets starts at {start}: the "
                "records before it are deleted"
            )
        if end > last:
            raise SourceError(
                f"{where} holds committed records up to offset {last} now, and --offsets ends at "
                f"{end}"
            )
        if start > end:
            raise SourceError(f"{where} would be read from offset {start}, past its end {end}")
        return PartitionRange(asked.partition, start, end)

    def _partitions_of(self, topic: str) -> List[int]:
        if topic not in self._partitions:
            found = self._answer(f"kafka:{topic}", lambda: self._described(topic))
            self._partitions[topic] = sorted(found)
        return self._partitions[topic]

    def _described(self, topic: str) -> Sequence[int]:
        found = self._consumer.list_topics(topic, timeout=ATTEMPT_SECONDS).topics[topic]
        if found.error is not None:
            raise self._kafka.KafkaException(found.error)
        return list(found.partitions)

    def _bounds_of(self, topic: str, partition: int) -> Tuple[int, int]:
        """The first offset the partition still holds, and the end of its committed records."""
        at = (topic, partition)
        if at not in self._held:
            asked = self._kafka.TopicPartition(topic, partition)
            first, last = self._answer(
                _where(topic, partition),
                lambda: self._consumer.get_watermark_offsets(asked, timeout=ATTEMPT_SECONDS),
            )
            self._held[at] = (first, last)
        return self._held[at]

    def _answer(self, where: str, ask: Callable[[], Any]) -> Any:
        """What *ask* gives, asked again while the brokers cannot answer for the moment."""
        until = time.monotonic() + ANSWER_SECONDS
        while True:
            try:
                found = ask()
                code = "_TIMED_OUT"
            except self._kafka.KafkaException as exc:
                found, code = None, exc.args[0].name()
            if found is not None:
                return found
            self._consumer.poll(0)  # hands over what the client reported by itself
            if self._is_final(code) or time.monotonic() >= until:
                self._refuse(where, code)
            time.sleep(PAUSE_SECONDS)

    def _is_final(self, code: str) -> bool:
        """Whether waiting longer cannot help, by *code* and by what the client reported."""
        return code not in _PASSING or not self._reported.isdisjoint(_HOPELESS)

    def _refuse(self, where: str, code: str) -> NoReturn:
        """Refuse with the code that says most: a rejected credential shows as a lost broker, and
        a read that only ran out of time may lack the one permission the client complained about.
        Any other code names its own cause."""
        says_more = (*_HOPELESS, _GROUP_DENIED) if code in _PASSING else _HOPELESS
        told = next((each for each in says_more if each in self._reported), code)
        raise SourceError(
            f"{where} could not be read: {_MEANING.get(told, 'Kafka error')} ({told})"
        )

    def records(self, topic: str, asked: PartitionRange) -> Iterator[Any]:
        """Each committed record of one checked range, in offset order.

        Offsets may be missing between them (transaction markers, records of an aborted
        transaction, records compaction removed). The range is done at its last offset, at the
        first record past it, or when the brokers say no committed record is left before it.
        """
        due, end = int(asked.start), int(asked.end)
        if due < end:
            self._consumer.assign([self._kafka.TopicPartition(topic, asked.partition, due)])
        while due < end:
            message = self._next(topic, asked)
            if message is None:
                return
            offset = message.offset()
            if message.partition() != asked.partition or offset < due:
                where = _where(topic, message.partition(), offset)
                raise SourceError(f"{where} came out of turn")
            if offset >= end:
                return
            due = offset + 1
            self._any_came = True
            self._reported.discard(_GROUP_DENIED)  # the records come without it
            yield message

    def _next(self, topic: str, asked: PartitionRange) -> Any:
        """The next record of the assigned partition; ``None`` when none is left in the range."""
        until = time.monotonic() + NO_PROGRESS_SECONDS
        while True:
            message = self._consumer.poll(POLL_SECONDS)
            error = None if message is None else message.error()
            if message is not None and error is None:
                return message
            code = "_TIMED_OUT" if error is None else error.name()
            if code == "_PARTITION_EOF" and message.partition() == asked.partition:
                if message.offset() >= int(asked.end):
                    return None
            if code == _GROUP_DENIED and not self._any_came:
                self._reported.add(code)
            if self._is_final(code) or time.monotonic() >= until:
                self._refuse(_where(topic, asked.partition), code)


#: What an error code means here; the code itself is always shown too.
_MEANING = {
    "_ALL_BROKERS_DOWN": "no broker in KAFKA_BOOTSTRAP_SERVERS answers",
    "_AUTHENTICATION": "the brokers do not accept the credential",
    "_AUTO_OFFSET_RESET": "its records were deleted while they were read",
    "_SSL": "the TLS connection failed; check KAFKA_CA_CERT",
    "_TIMED_OUT": "the brokers did not answer in time",
    "_TRANSPORT": "no broker in KAFKA_BOOTSTRAP_SERVERS answers",
    _GROUP_DENIED: f"no record came, and the account may not use the consumer group {CLIENT_NAME!r}",
    "TOPIC_AUTHORIZATION_FAILED": "the account may not read this topic",
    "UNKNOWN_TOPIC_OR_PART": "there is no such topic, or the account may not see it",
}
