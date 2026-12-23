# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Kafka topic as a ``--source``, and the offset range ``--offsets`` reads of it.

``kafka:<topic>`` names a topic and nothing else. The brokers and the credentials come from the
operator's environment, never from the command line's text or a contract, so a source that holds
a host, a user or a password is refused and never repeated in a message.

A range is written per partition, ``<partition>:<start>-<end>``, separated by commas: the record
at ``start`` is the first one read and the one at ``end`` is not read, as Spark's Kafka batch
source and Ray's Kafka reader (both Apache-2.0) count them. ``earliest`` may stand for a start
and ``latest`` for an end.

This module reads text only: it imports no Kafka client and opens nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Union

__all__ = [
    "EARLIEST",
    "LATEST",
    "MAX_OFFSET",
    "MAX_PARTITION",
    "MAX_TOPIC_LENGTH",
    "PREFIX",
    "PartitionRange",
    "RangeError",
    "count",
    "describe_ranges",
    "is_topic_source",
    "masked",
    "parse_offsets",
    "topic_name",
    "topic_of",
]

EARLIEST = "earliest"
LATEST = "latest"

#: The longest topic name a broker takes, and the characters of one (Kafka's own rule).
MAX_TOPIC_LENGTH = 249
_TOPIC = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)

#: A partition is a 32-bit number to a broker, and an offset a 64-bit one.
MAX_PARTITION = 2**31 - 1
MAX_OFFSET = 2**63 - 1

PREFIX = "kafka:"
_RANGE = re.compile(r"([0-9]{1,10}):([0-9]{1,19}|earliest)-([0-9]{1,19}|latest)", re.ASCII)


class RangeError(ValueError):
    """A topic or an offset range that cannot be read; the message repeats no address."""


@dataclass(frozen=True)
class PartitionRange:
    """The records of one partition from *start* up to, and without, *end*."""

    partition: int
    start: Union[int, str]
    end: Union[int, str]

    def __str__(self) -> str:
        return f"{self.partition}:{self.start}-{self.end}"


def is_topic_source(source: str) -> bool:
    """Whether *source* names a Kafka topic, rightly spelled or not.

    A file whose name starts with ``kafka:`` is read as ``./kafka:...``.
    """
    return source[: len(PREFIX)].lower() == PREFIX


def topic_name(source: str) -> str:
    """The topic ``kafka:<topic>`` names. Refuses an address, without repeating it."""
    if not is_topic_source(source):
        raise RangeError("not a kafka:<topic> source")
    name = source[len(PREFIX) :]
    if name in ("", ".", "..") or len(name) > MAX_TOPIC_LENGTH or not _TOPIC.fullmatch(name):
        raise RangeError(
            "a Kafka source is kafka:<topic>, the topic's name alone (letters, digits, '.', '_' "
            f"and '-', at most {MAX_TOPIC_LENGTH}): the brokers come from KAFKA_BOOTSTRAP_SERVERS"
        )
    return name


def parse_offsets(text: str) -> List[PartitionRange]:
    """The ranges *text* holds, in partition order; each partition once, no start past its end."""
    found: Dict[int, PartitionRange] = {}
    for part in text.split(","):
        read = _RANGE.fullmatch(part.strip())
        if read is None:
            raise RangeError(
                "--offsets is <partition>:<start>-<end> for each partition, separated by commas, "
                "as in 0:0-1200,1:0-1180; a start may be 'earliest' and an end 'latest'"
            )
        partition = int(read[1])
        if partition > MAX_PARTITION:
            raise RangeError(f"--offsets names partition {partition}, past the largest there is")
        start = _bound(read[2], partition)
        end = _bound(read[3], partition)
        if isinstance(start, int) and isinstance(end, int) and start > end:
            raise RangeError(
                f"--offsets starts partition {partition} at {start}, past its end {end}"
            )
        if partition in found:
            raise RangeError(f"--offsets names partition {partition} twice")
        found[partition] = PartitionRange(partition, start, end)
    return [found[partition] for partition in sorted(found)]


def _bound(text: str, partition: int) -> Union[int, str]:
    if text in (EARLIEST, LATEST):
        return text
    offset = int(text)
    if offset > MAX_OFFSET:
        raise RangeError(
            f"--offsets gives partition {partition} an offset past the largest there is"
        )
    return offset


def describe_ranges(ranges: List[PartitionRange]) -> str:
    """*ranges* as ``--offsets`` takes them."""
    return ",".join(str(each) for each in ranges)


def count(ranges: List[PartitionRange]) -> int:
    """How many offsets *ranges* span, each bound a number."""
    return sum(int(each.end) - int(each.start) for each in ranges)


def topic_of(source: str) -> Optional[str]:
    """The topic *source* names, or ``None`` when it is no ``kafka:<topic>`` source."""
    try:
        return topic_name(source)
    except RangeError:
        return None


def masked(source: str) -> Optional[str]:
    """*source* as it may be shown when it is a Kafka source, else ``None``.

    Only a well-formed topic is repeated: anything else may hold an address or a password.
    """
    if not is_topic_source(source):
        return None
    return PREFIX + (topic_of(source) or "<not a topic name>")
