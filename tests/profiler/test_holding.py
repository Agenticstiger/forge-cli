# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The holding step's pure helpers: totals per contributor, in any order, merged across cells."""

from __future__ import annotations

import random
from fractions import Fraction

import pytest

from fluid_build.profiler import holding

pytestmark = pytest.mark.unit


def _records():
    owners = [("north", "a"), ("north", "a"), ("north", "b"), None, None, ("south", "a")]
    values = [Fraction(1, 2), 3, 4, 5, 6, 7]
    return owners, values


def test_totals_add_each_contributors_records():
    owners, values = _records()
    totals = holding.totals_by_contributor(owners, values)
    assert totals == {
        ("north", "a"): Fraction(7, 2),
        ("north", "b"): 4,
        ("south", "a"): 7,
        None: 11,
    }


def test_the_totals_the_checks_read_are_the_same_totals_without_the_listing_order():
    owners, values = _records()
    held = holding.held_totals(owners, values)
    assert held == holding.totals_by_contributor(owners, values)
    assert sorted(map(str, held)) == sorted(map(str, holding.totals_by_contributor(owners, values)))


def test_totals_come_out_in_key_order_whatever_order_the_records_arrive_in():
    owners, values = _records()
    expected = holding.contributor_totals(owners, values)
    assert expected == [Fraction(7, 2), 4, 7, 11]
    pairs = list(zip(owners, values, strict=True))
    for seed in range(10):
        random.Random(seed).shuffle(pairs)
        shuffled_owners, shuffled_values = zip(*pairs, strict=True)
        assert holding.contributor_totals(shuffled_owners, shuffled_values) == expected


def test_totals_are_the_same_when_the_records_are_read_in_shards():
    owners, values = _records()
    whole = holding.totals_by_contributor(owners, values)
    first = holding.totals_by_contributor(owners[:3], values[:3])
    second = holding.totals_by_contributor(owners[3:], values[3:])
    assert holding.merge_totals([first, second]) == whole


def test_a_record_with_a_null_key_part_belongs_to_the_one_null_contributor():
    assert holding.owner_of(("a", None)) is None
    assert holding.owner_of((None, None)) is None
    assert holding.owner_of(("a", "b")) == ("a", "b")
    assert holding.owners_of([["a", None, "a"], ["x", "y", None]]) == [("a", "x"), None, None]
    totals = holding.totals_by_contributor([None, None, None], [1, 2, 3])
    assert totals == {None: 6}


def test_totals_per_cell_merge_into_one_total_per_contributor():
    owners = ["a", "a", "b", "b", "c"]
    owners = [(each,) for each in owners]
    values = [1, 2, 3, 4, 5]
    cells = ["x", "y", "x", "y", "x"]
    by_cell = holding.totals_by_cell(owners, values, cells)
    assert by_cell == {"x": {("a",): 1, ("b",): 3, ("c",): 5}, "y": {("a",): 2, ("b",): 4}}
    assert holding.merge_totals(by_cell.values()) == {("a",): 3, ("b",): 7, ("c",): 5}
    assert holding.merge_totals([]) == {}


def test_a_cell_left_out_of_every_group_is_not_formed():
    owners = [("a",), ("b",)]
    assert holding.totals_by_cell(owners, [1, 2], [None, "x"]) == {"x": {("b",): 2}}


def test_values_and_owners_must_pair_up():
    with pytest.raises(ValueError):
        holding.totals_by_contributor([("a",)], [1, 2])


def test_the_rule_name_of_a_held_statistic_says_so():
    assert holding.rule_name("acro-default") == "acro-default-by-contributor"
