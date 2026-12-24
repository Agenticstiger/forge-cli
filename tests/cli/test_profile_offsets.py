# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --offsets``: which topic a range belongs to, checked before any read."""

from __future__ import annotations

import pytest

from fluid_build.cli._profile_offsets import refuse_topics, with_offsets
from fluid_build.profiler.runner import ExposeSource, ProfileError

pytestmark = pytest.mark.unit

CONTRACT = {"exposes": [{"exposeId": "visits"}, {"exposeId": "members"}, {"exposeId": "classes"}]}
VISITS = ExposeSource("visits", "kafka:gym.visits")
MEMBERS = ExposeSource("members", "./members.parquet")


def _refusal(*args):
    with pytest.raises(ProfileError) as refused:
        with_offsets(CONTRACT, *args)
    return refused.value


def test_one_topic_takes_a_bare_range():
    (read,) = with_offsets(CONTRACT, [VISITS], ["1:0-5,0:0-9"])
    assert read.offsets == "0:0-9,1:0-5" and read.source == "kafka:gym.visits"


def test_a_topic_beside_a_file_takes_a_range_with_its_expose():
    read = with_offsets(CONTRACT, [VISITS, MEMBERS], ["visits=0:0-9"])
    assert [each.offsets for each in read] == ["0:0-9", None]


def test_a_file_alone_is_left_as_it_was():
    assert with_offsets(CONTRACT, [MEMBERS], None) == [MEMBERS]


@pytest.mark.parametrize(
    "exposes, given, event",
    [
        ([VISITS], None, "profile_offsets_missing"),
        ([VISITS, MEMBERS], ["0:0-9"], "profile_offsets_unpaired"),
        ([VISITS], ["0:0-9", "1:0-9"], "profile_offsets_unpaired"),
        ([VISITS], ["visits=0:0-9", "visits=1:0-9"], "profile_offsets_repeated"),
        ([VISITS], ["classes=0:0-9"], "profile_offsets_unused"),
        ([MEMBERS], ["0:0-9"], "profile_offsets_unused"),
        ([VISITS], ["0:9-0"], "profile_offsets_invalid"),
        ([VISITS], ["visit=0:0-9"], "profile_offsets_invalid"),
        ([ExposeSource("visits", "kafka:gym.visits", "loans")], ["0:0-9"], "profile_table_unused"),
        ([ExposeSource("visits", "visit=kafka:gym.visits")], ["0:0-9"], "profile_topic_unpaired"),
        ([ExposeSource("visits", "visit=kafka:gym.visits")], None, "profile_topic_unpaired"),
        ([ExposeSource("visits", "kafka://b.example.com/v")], ["0:0-9"], "profile_topic_invalid"),
    ],
)
def test_a_range_that_fits_no_topic_is_refused(exposes, given, event):
    refused = _refusal(exposes, given)
    assert refused.event == event
    assert "b.example.com" not in f"{refused}{refused.context}"


@pytest.mark.parametrize(
    "sources, given",
    [
        (["kafka:gym.visits"], None),
        (["members=./members.parquet", "visits=kafka:gym.visits"], None),
        (["./members.parquet"], ["0:0-9"]),
    ],
)
def test_a_private_release_reads_no_topic(sources, given):
    with pytest.raises(ProfileError) as refused:
        refuse_topics(sources, given)
    assert refused.value.event == "profile_release_topic"


def test_a_private_release_of_files_and_databases_goes_on():
    refuse_topics(["./members.parquet", "visits=postgresql://db/gym?options=kafka:x"], None)
