# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --offsets``: the range of each Kafka topic a ``--source`` names.

Every rule here is checked before anything is read or contacted: a topic needs its offsets, no
other source takes any, and a release under differential privacy reads no topic. No message repeats
a source that is not a topic's name, since such a text can hold an address or a password.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Mapping, NoReturn, Optional, Sequence

__all__ = ["refuse_topics", "report", "report_gaps", "resolved", "with_offsets"]

_UNREAD = "nothing: no record was read"


def _refuse(event: str, message: str, following: str) -> NoReturn:
    from fluid_build.profiler.runner import ProfileError

    raise ProfileError(event, message, {"read": _UNREAD, "next": following})


def with_offsets(
    contract: Mapping[str, Any], exposes: Sequence[Any], given: Optional[Sequence[str]]
) -> List[Any]:
    """*exposes*, each topic with the ranges ``--offsets`` gives it, written in partition order."""
    from fluid_build.profiler import _kafka_range as kafka
    from fluid_build.profiler.runner import expose_ids

    offsets = _by_expose(contract, exposes, given or ())
    found: List[Any] = []
    for each in exposes:
        ranges = offsets.get(each.expose_id)
        if kafka.is_topic_source(each.source):
            found.append(_with_range(each, ranges))
            continue
        if _names_a_topic(each.source, kafka.is_topic_source):
            _refuse(
                "profile_topic_unpaired",
                "a --source gives a Kafka topic to a name that is no expose of the contract",
                "write --source <exposeId>=kafka:<topic>; the exposes are "
                + ", ".join(expose_ids(contract)),
            )
        if ranges is not None:
            _refuse(
                "profile_offsets_unused",
                f"--offsets gives exposes[{each.expose_id}] a range, and its --source is no "
                "Kafka topic",
                "leave --offsets out for a file or a database",
            )
        found.append(each)
    return found


def _with_range(topic: Any, ranges: Optional[str]) -> Any:
    """The expose *topic*, read from a Kafka topic, with its *ranges* checked and in order."""
    from fluid_build.profiler import _kafka_range as kafka

    try:
        name = kafka.topic_name(topic.source)
    except kafka.RangeError as exc:
        _refuse("profile_topic_invalid", str(exc), "write --source kafka:<topic>")
    if topic.table is not None:
        _refuse(
            "profile_table_unused",
            f"--table names a table for exposes[{topic.expose_id}], and a Kafka topic has none",
            "leave --table out",
        )
    if ranges is None:
        _refuse(
            "profile_offsets_missing",
            f"exposes[{topic.expose_id}] is read from a Kafka topic, and --offsets does not say "
            "which of its records",
            "give --offsets <partition>:<start>-<end> for each partition, separated by commas",
        )
    try:
        parsed = kafka.parse_offsets(ranges)
    except kafka.RangeError as exc:
        _refuse("profile_offsets_invalid", str(exc), "correct --offsets")
    # one spelling for one topic, whatever the case of its prefix
    source = f"{kafka.PREFIX}{name}"
    return replace(topic, source=source, offsets=kafka.describe_ranges(parsed))


def resolved(exposes: Sequence[Any]) -> List[Any]:
    """*exposes*, each topic's ranges checked against the brokers and written as numbers.

    Asks the brokers about the topics and reads no record. Does nothing for other sources.
    """
    topics = [each for each in exposes if each.offsets is not None]
    if not topics:
        return list(exposes)
    from fluid_build.profiler import _kafka_source

    ranges = _kafka_source.resolve([(each.source, each.offsets) for each in topics])
    numbers = {each.expose_id: found for each, found in zip(topics, ranges, strict=True)}
    return [
        replace(each, offsets=numbers[each.expose_id]) if each.expose_id in numbers else each
        for each in exposes
    ]


def report(say: Any, exposes: Sequence[Any]) -> None:
    """Say which offsets are read, so that the same records can be read again."""
    topics = [each for each in exposes if each.offsets is not None]
    for each in topics:
        say(f"Reading {each.source} at --offsets {each.offsets}", soft_wrap=True)
    if topics:
        say(
            "The offsets tell how many records there are, which the profile rounds or withholds: "
            "they are for you, not for whoever gets the profile.",
            soft_wrap=True,
        )


def report_gaps(say: Any, exposes: Sequence[Any], tables: Sequence[Any]) -> None:
    """Say when a range holds fewer records than offsets: the profile is of the records there."""
    from fluid_build.profiler import _kafka_range as kafka

    records = {table.plan.expose_id: table.records for table in tables}
    for each in exposes:
        if each.offsets is None:
            continue
        if records[each.expose_id] < kafka.count(kafka.parse_offsets(each.offsets)):
            say(
                f"Some offsets of {each.source} hold no committed record (a transaction's marker, "
                "an aborted transaction, or a record compaction removed): the profile is of the "
                "records that are there.",
                soft_wrap=True,
            )


def _by_expose(
    contract: Mapping[str, Any], exposes: Sequence[Any], given: Sequence[str]
) -> Dict[str, str]:
    """Each ``--offsets`` by the expose it names; a bare one only for a profile of one expose."""
    from fluid_build.cli.profile_cmd import _paired
    from fluid_build.profiler.runner import expose_ids

    ids = expose_ids(contract)
    read = [each.expose_id for each in exposes]
    found: Dict[str, str] = {}
    for value in given:
        expose_id, ranges = _paired(ids, value)
        if expose_id is None:
            if len(read) != 1 or len(given) != 1:
                _refuse(
                    "profile_offsets_unpaired",
                    "--offsets names no expose, and several exposes or ranges are given",
                    "write each as --offsets <exposeId>=<ranges>",
                )
            expose_id = read[0]
        if expose_id not in read:
            _refuse(
                "profile_offsets_unused",
                f"--offsets names exposes[{expose_id}], which this profile does not read",
                "name an expose that is profiled",
            )
        if expose_id in found:
            _refuse(
                "profile_offsets_repeated",
                f"exposes[{expose_id}] is given more than one --offsets",
                "list every partition in one --offsets, separated by commas",
            )
        found[expose_id] = ranges
    return found


def refuse_topics(sources: Sequence[str], given: Optional[Sequence[str]]) -> None:
    """Refuse a Kafka topic, or any ``--offsets``, for a release under differential privacy.

    The offsets a read prints tell how many records there are, which such a release never shows.
    """
    from fluid_build.profiler import _kafka_range as kafka

    named = [source for source in sources if _names_a_topic(source, kafka.is_topic_source)]
    if named or given:
        _refuse(
            "profile_release_topic",
            "a private release does not read a Kafka topic yet: the offsets it would print tell "
            "how many records there are",
            "write the records to a Parquet file and release that",
        )


def _names_a_topic(source: str, is_topic: Any) -> bool:
    head, sep, rest = source.partition("=")
    return bool(is_topic(source) or (sep and "://" not in head and is_topic(rest)))
