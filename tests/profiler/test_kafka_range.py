# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Kafka topic as a ``--source``, and the grammar of ``--offsets``."""

from __future__ import annotations

import pytest

from fluid_build.profiler import _kafka_range as kafka
from fluid_build.profiler.sources import describe_source, local_file

pytestmark = pytest.mark.unit


def test_a_source_names_a_topic_and_nothing_else():
    assert kafka.topic_name("kafka:gym.visits_v1-eu") == "gym.visits_v1-eu"
    assert kafka.topic_name("KAFKA:visits") == "visits"
    assert not kafka.is_topic_source("./kafka:visits.parquet")
    assert not kafka.is_topic_source("visits.parquet")


def test_the_longest_topic_name_is_read_and_one_more_letter_is_not():
    longest = "v" * kafka.MAX_TOPIC_LENGTH
    assert kafka.topic_name(f"kafka:{longest}") == longest
    with pytest.raises(kafka.RangeError):
        kafka.topic_name(f"kafka:{longest}v")


@pytest.mark.parametrize(
    "source",
    [
        "kafka:",
        "kafka:.",
        "kafka:..",
        "kafka:^visits.*",
        "kafka:visits\n",
        "kafka:vis\u0131ts",
        "kafka://broker.example.com:9092/visits",
        "kafka://coach:s3cret-word@broker.example.com/visits",  # pragma: allowlist secret
    ],
)
def test_a_source_that_is_no_topic_is_refused_and_never_repeated(source):
    with pytest.raises(kafka.RangeError) as refused:
        kafka.topic_name(source)
    for text in (str(refused.value), describe_source(source), describe_source(f"visit={source}")):
        assert "broker.example.com" not in text and "s3cret-word" not in text


def test_a_topic_is_shown_by_its_name_and_is_no_local_file(tmp_path):
    assert describe_source("kafka:visits") == "kafka:visits"
    assert describe_source("visit=kafka:visits") == "visit=kafka:visits"
    assert local_file("kafka:visits", cwd=tmp_path) is None


@pytest.mark.parametrize(
    "source",
    ["a=b=kafka:coach:whistle@h", "visit= kafka:coach:whistle@h", "KAFKA :coach:whistle@h"],
)
def test_a_misspelled_topic_source_shows_no_login(source):
    assert "whistle" not in describe_source(source)
    # a file whose name only looks like one is shown as it is
    assert describe_source("./kafka/visits@2.parquet") == "./kafka/visits@2.parquet"


def test_ranges_are_read_in_partition_order_and_written_back_as_given():
    ranges = kafka.parse_offsets("2:earliest-40, 0:0-1200,1:7-latest")
    assert [(each.partition, each.start, each.end) for each in ranges] == [
        (0, 0, 1200),
        (1, 7, "latest"),
        (2, "earliest", 40),
    ]
    assert kafka.describe_ranges(ranges) == "0:0-1200,1:7-latest,2:earliest-40"
    assert kafka.parse_offsets(kafka.describe_ranges(ranges)) == ranges


def test_an_empty_range_leaves_a_partition_out():
    (left_out,) = kafka.parse_offsets("3:5-5")
    assert (left_out.start, left_out.end) == (5, 5)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "0",
        "0:5",
        "0:0-5,",
        "0:-1-5",
        "0:latest-5",
        "0:0-earliest",
        "0:0..5",
        "0:0-5;1:0-5",
        "0:\u0661-5",
        "a:0-5",
        "0:0x1-5",
    ],
)
def test_text_that_is_no_range_is_refused(text):
    with pytest.raises(kafka.RangeError, match="<partition>:<start>-<end>"):
        kafka.parse_offsets(text)


def test_a_partition_named_twice_or_read_backwards_is_refused():
    with pytest.raises(kafka.RangeError, match="partition 1 twice"):
        kafka.parse_offsets("1:0-5,1:5-9")
    with pytest.raises(kafka.RangeError, match="partition 0 at 6, past its end 5"):
        kafka.parse_offsets("0:6-5")


def test_the_largest_partition_and_offset_are_read_and_one_more_is_not():
    (largest,) = kafka.parse_offsets(f"{kafka.MAX_PARTITION}:0-{kafka.MAX_OFFSET}")
    assert (largest.partition, largest.end) == (kafka.MAX_PARTITION, kafka.MAX_OFFSET)
    with pytest.raises(kafka.RangeError, match="largest"):
        kafka.parse_offsets(f"{kafka.MAX_PARTITION + 1}:0-1")
    with pytest.raises(kafka.RangeError, match="largest"):
        kafka.parse_offsets(f"0:0-{kafka.MAX_OFFSET + 1}")
