# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column's sensitivity counts toward what a consumer's clearance has to cover.

A table is served as its class only when the tier lowers what is served. At full, or at a
distorted tier that leaves a sensitive column unmoved, the consumer's clearance is compared with
the higher of the table's class and its most sensitive column's level.
"""

from __future__ import annotations

from typing import Optional, Tuple

import pytest

from fluid_build.policy import clearance
from tests.policy import _consumers

pytestmark = pytest.mark.unit

FULL = ("full",)
COARSE = ("coarse",)
DISTORTED = ("distorted",)
BOTH = ("coarse", "distorted")
TIERS = {"full": FULL, "coarse": COARSE, "distorted": DISTORTED, "both": BOTH}


def _decide(reader: str, table: str, tier: Optional[Tuple[str, ...]]):
    built = _consumers.with_column_sensitivity()
    return clearance.decide(built, clearance.consumer(built, reader), [table], tier)


@pytest.mark.parametrize(("reader", "table", "tier"), list(_consumers.COLUMN_CELLS))
def test_a_table_is_served_as_the_higher_of_its_class_and_its_columns(reader, table, tier):
    decision = _decide(reader, table, TIERS[tier])
    assert decision.allowed is _consumers.COLUMN_CELLS[(reader, table, tier)]
    if not decision.allowed:
        assert decision.event == _consumers.expected_event(reader, table)


def test_no_tier_is_full():
    assert _decide("desk", "lessons", None).allowed is False
    assert _decide("steward", "lessons", None).allowed is True


def test_a_refusal_names_the_tiers_that_serve_the_consumer():
    assert _decide("desk", "lessons", FULL).allowed_tiers == ("coarse", "coarse,distorted")
    assert _decide("desk", "tips", FULL).allowed_tiers == (
        "coarse",
        "distorted",
        "coarse,distorted",
    )
    assert _decide("reader", "tips", FULL).allowed_tiers == ()
    # no tier of a public table holding a restricted column serves a public reader
    assert _decide("reader", "notes", FULL).allowed_tiers == ()
    assert _decide("steward", "notes", FULL).allowed_tiers == ("coarse", "coarse,distorted")


def test_a_refusal_names_the_consumer_the_table_and_the_level_only():
    reason = _decide("desk", "lessons", FULL).reason
    assert "desk" in reason and "lessons" in reason and "confidential" in reason
    assert "internal" in reason


def test_the_most_sensitive_column_counts_not_the_first():
    built = _consumers.with_column_sensitivity()
    for each in built["exposes"]:
        if each["exposeId"] == "lessons":
            each["contract"]["schema"].append(
                {"name": "memo", "type": "string", "sensitivity": "restricted"}
            )
    steward = clearance.consumer(built, "steward")
    keeper = clearance.consumer(built, "keeper")
    assert not clearance.decide(built, steward, ["lessons"], FULL).allowed
    assert clearance.decide(built, keeper, ["lessons"], FULL).allowed


def test_a_column_that_is_not_sensitive_does_not_raise_the_class():
    built = _consumers.with_column_sensitivity()
    for each in built["exposes"]:
        if each["exposeId"] == "lessons":
            for column in each["contract"]["schema"]:
                column["sensitivity"] = "internal"
    assert clearance.decide(built, clearance.consumer(built, "desk"), ["lessons"], FULL).allowed


def test_a_tier_that_lowers_the_table_keeps_the_lowered_class():
    # dues is confidential and its columns are all moved or coarse: coarse serves it as internal
    built = _consumers.with_column_sensitivity()
    desk = clearance.consumer(built, "desk")
    assert clearance.decide(built, desk, ["dues"], COARSE).allowed
    assert not clearance.decide(built, desk, ["dues"], FULL).allowed


def test_a_table_asked_with_another_takes_the_most_sensitive_of_either():
    built = _consumers.with_column_sensitivity()
    steward = clearance.consumer(built, "steward")
    assert clearance.decide(built, steward, ["lessons", "tips"], FULL).allowed
    assert not clearance.decide(built, steward, ["lessons", "notes"], FULL).allowed


def test_a_tier_that_lowers_a_table_lowers_it_from_its_most_sensitive_column():
    # a restricted column of a public or internal table drops one level, not three
    assert _decide("reader", "pub", COARSE).allowed is False
    assert _decide("steward", "pub", COARSE).allowed is True
    # (the profiler itself has no distorted tier for a table with no masking rule)
    assert _decide("steward", "pub", BOTH).allowed is True
    assert _decide("desk", "pay", DISTORTED).allowed is False
    assert _decide("steward", "pay", DISTORTED).allowed is True
    assert _decide("reader", "tips", DISTORTED).allowed is False
    assert _decide("desk", "tips", DISTORTED).allowed is True


def test_no_tier_of_a_table_holding_a_restricted_column_leaves_the_organisation():
    for table in ("notes", "pub", "pay"):
        for reader in ("outsider", "desk_out", "auditor"):
            for tier in (FULL, COARSE, DISTORTED, BOTH):
                decision = _decide(reader, table, tier)
                assert decision.allowed is False
                assert decision.event == "consumer_restricted_never_leaves"
                assert decision.allowed_tiers == ()


def test_an_internal_reader_is_served_a_restricted_column_table_by_clearance_alone():
    for table in ("notes", "pub", "pay"):
        assert _decide("keeper", table, FULL).allowed is True


def _summary(reader: str, table: str, tier, *, labelled: bool = False, board: bool = False):
    built = _consumers.with_unlabelled_summary(board=board)
    if labelled:
        for each in built["exposes"]:
            for column in each["contract"]["schema"]:
                if column["name"] == "dues_total":
                    column["sensitivity"] = "confidential"
    return clearance.decide(built, clearance.consumer(built, reader), [table], tier)


@pytest.mark.parametrize("tier", [FULL, COARSE, DISTORTED, BOTH])
def test_a_summary_with_no_label_counts_the_sensitivity_of_the_column_it_sums(tier):
    decision = _summary("desk", "club", tier)
    assert decision.allowed is False
    assert decision.event == "consumer_above_clearance"
    assert "club" in decision.reason and "dues_total" in decision.reason
    assert decision.allowed_tiers == ()


def test_a_summary_with_no_label_is_served_to_a_reader_cleared_for_what_it_sums():
    assert _summary("steward", "club", FULL).allowed is True


def test_a_summary_that_states_its_own_label_is_read_as_before():
    assert _summary("desk", "club", FULL, labelled=True).allowed is False
    assert _summary("desk", "club", COARSE, labelled=True).allowed is True


def test_the_label_is_counted_down_a_chain_of_summaries():
    decision = _summary("desk", "region_board", FULL, board=True)
    assert decision.allowed is False and "total" in decision.reason


def test_the_table_that_holds_the_sensitive_column_is_unchanged():
    assert _summary("desk", "dues", COARSE).allowed is True


def _restricted_sum(stated: Optional[str]):
    """The totals gym, ``dues.amount`` and ``dues.total`` restricted, ``club.dues_total`` (a sum
    of them) stating *stated* or nothing, and an external reader cleared internal."""
    built = _consumers.with_unlabelled_summary()
    for each in built["exposes"]:
        for column in each["contract"]["schema"]:
            if each["exposeId"] == "dues" and column["name"] in ("amount", "total"):
                column["sensitivity"] = "restricted"
            if each["exposeId"] == "club" and column["name"] == "dues_total":
                if stated is None:
                    column.pop("sensitivity", None)
                else:
                    column["sensitivity"] = stated
    return built


@pytest.mark.parametrize("tier", [None, FULL, COARSE, DISTORTED, BOTH])
@pytest.mark.parametrize(
    "stated", [None, "pii", "phi", "cleartext", "encrypted", "tokenized", "anonymized"]
)
def test_a_label_that_states_no_level_does_not_stand_for_one(stated, tier):
    built = _restricted_sum(stated)
    who = clearance.consumer(built, "desk_out")
    decision = clearance.decide(built, who, ["club"], tier)
    assert decision.allowed is False
    assert decision.event == "consumer_restricted_never_leaves"


@pytest.mark.parametrize("stated", ["none", "internal"])
def test_a_label_that_states_a_level_is_still_the_contracts_own_word(stated):
    built = _restricted_sum(stated)
    who = clearance.consumer(built, "desk_out")
    assert clearance.decide(built, who, ["club"], FULL).allowed is True
