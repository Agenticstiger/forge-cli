# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contributor key never publishes a grouped mean that the same records withhold without one.

Each release is sound alone, but a reader holding a keyed and an unkeyed profile of the same
records differences them; so a group withheld without a key stays withheld with one, and every
group published in both says the same value.
"""

from __future__ import annotations

import copy
import random
from fractions import Fraction
from typing import Any, Dict, List

import pytest

from fluid_build.profiler import disclosure
from tests.profiler import test_contributor_holding as base

pytestmark = pytest.mark.unit

_BLOCK: Dict[str, Any] = copy.deepcopy(base.BLOCK)
_BLOCK["columns"]["region"]["support"]["values"] = ["north", "south", "west", "east"]
_BLOCK["properties"] = [
    *_BLOCK["properties"],
    {
        "property": "levelHistogram",
        "column": "region",
        "tolerance": {"type": "distance", "measure": "totalVariation", "max": "0.1"},
    },
]


def _four_regions() -> List[Dict[str, Any]]:
    """North is small, south holds one large payment, east is even, west is a few clubs' only.

    Without a key north and south fail on their records and east is the first complement; with
    one west fails too, by contributor, so the complement could move.
    """
    rows = [{"amount": str(10 + n * 3), "region": "north", "club": f"n{n}"} for n in range(4)]
    rows += [{"amount": str(5 + n % 7), "region": "south", "club": f"s{n:02d}"} for n in range(6)]
    rows.append({"amount": "1000", "region": "south", "club": "sbig"})
    rows += [
        {"amount": str(5 + (n * 7) % 9), "region": "east", "club": f"e{n % 12:02d}"}
        for n in range(72)
    ]
    rows += [
        {"amount": str(5 + (n * 7) % 9), "region": "west", "club": f"w{n % 5}"} for n in range(72)
    ]
    return rows


def _profile(tmp_path, name, rows, key):
    folder = tmp_path / name
    folder.mkdir()
    return base._profile(folder, rows, key=key, block=_BLOCK)


def _statuses(result) -> Dict[str, str]:
    return {each["group"]: each["status"] for each in base._entry(result)["groups"]}


def test_a_group_the_records_withhold_as_a_complement_stays_withheld_with_a_key(tmp_path):
    without = _profile(tmp_path, "a", _four_regions(), None)
    keyed = _profile(tmp_path, "b", _four_regions(), ("club",))
    assert _statuses(without)["east"] == disclosure.SECONDARY
    assert _statuses(keyed)["east"] == disclosure.SECONDARY
    assert _statuses(keyed)["west"] == disclosure.SMALL_COUNT
    base._checked(keyed)


def _random_rows(rng: random.Random) -> List[Dict[str, Any]]:
    rows = []
    for region in ("north", "south", "west", "east"):
        clubs = rng.randint(1, 8)
        for n in range(rng.randint(2, 40)):
            rows.append(
                {
                    "amount": str(rng.choice([1, 2, 3, 5, 8, 13, 40, 200])),
                    "region": region,
                    "club": f"{region[0]}{rng.randrange(clubs)}",
                }
            )
    return rows


@pytest.mark.parametrize("seed", range(60))
def test_a_key_only_withholds_more_and_never_changes_a_published_value(tmp_path, seed):
    rows = _random_rows(random.Random(seed))
    without = base._entry(_profile(tmp_path, "a", rows, None))
    keyed = base._entry(_profile(tmp_path, "b", rows, ("club",)))
    plain = {each["group"]: each for each in without["groups"]}
    for group in keyed["groups"]:
        before = plain[group["group"]]
        if before["status"] != disclosure.FREE:
            assert group["status"] != disclosure.FREE
        elif group["status"] == disclosure.FREE:
            assert group == before


def _regions_of_shared_clubs() -> List[Dict[str, Any]]:
    """Clubs that span regions: the withheld regions together can fail where each part passes.

    North's clubs pay 5 or 7 and fail on their records. West's twelve clubs pay two records that
    sum to 20, so west fails by contributor only. East holds north's clubs again (each totals 20
    across both) and six clubs of its own at 20. South is ordinary. Without a key north and east
    are withheld; with one, north and west pass together, but east joined to them has one value
    per club, so the whole set must grow until it passes or no group is published.
    """
    rows: List[Dict[str, Any]] = []
    for n in range(10):
        rows.append({"amount": str(5 if n % 2 else 7), "region": "north", "club": f"n{n}"})
        rows.append({"amount": str(15 if n % 2 else 13), "region": "east", "club": f"n{n}"})
    for n in range(6):
        rows.append({"amount": str(6 + n), "region": "east", "club": f"e{n}"})
        rows.append({"amount": str(14 - n), "region": "east", "club": f"e{n}"})
    for n in range(12):
        rows.append({"amount": str(3 + n), "region": "west", "club": f"w{n}"})
        rows.append({"amount": str(17 - n), "region": "west", "club": f"w{n}"})
    for n in range(36):
        rows.append({"amount": str(5 + (n * 7) % 9), "region": "south", "club": f"s{n % 12:02d}"})
    return rows


def _withheld_set_passes_with_owners(rows, keyed_statuses) -> bool:
    """Whether the keyed withheld groups, merged, pass the keyed check a reader's difference meets."""
    withheld = {region for region, status in keyed_statuses.items() if status != disclosure.FREE}
    chosen = [row for row in rows if row["region"] in withheld]
    values = [Fraction(int(row["amount"])) for row in chosen]
    owners = [(row["club"],) for row in chosen]
    encoded = [int(value) << 8 for value in values]
    verdict = disclosure.check_mean(values, encoded, 8, disclosure.ACRO_DEFAULT, owners)
    return verdict.published


def test_the_regions_a_key_withholds_together_pass_the_key_while_another_is_published(tmp_path):
    rows = _regions_of_shared_clubs()
    without = _statuses(_profile(tmp_path, "a", rows, None))
    keyed_result = _profile(tmp_path, "b", rows, ("club",))
    keyed = _statuses(keyed_result)
    assert without == {
        "east": disclosure.SECONDARY,
        "north": disclosure.WITHHELD,
        "south": disclosure.FREE,
        "west": disclosure.FREE,
    }
    assert all(status != disclosure.FREE for status in keyed.values())
    base._checked(keyed_result)


def _shared_club_rows(rng: random.Random) -> List[Dict[str, Any]]:
    """Rows whose clubs are drawn from one pool shared by every region, with netting amounts."""
    pool = rng.randint(2, 14)
    rows = []
    for region in ("north", "south", "west", "east"):
        for _ in range(rng.randint(2, 40)):
            club = rng.randrange(pool)
            amount = rng.choice([5, 7, 13, 15, 20])
            rows.append({"amount": str(amount), "region": region, "club": f"c{club}"})
            if rng.random() < 0.4:
                rows.append({"amount": str(20 - amount), "region": region, "club": f"c{club}"})
    return rows


@pytest.mark.parametrize("seed", range(200))
def test_clubs_that_span_regions_never_let_the_withheld_groups_be_read_back(tmp_path, seed):
    rows = _shared_club_rows(random.Random(seed))
    without = base._entry(_profile(tmp_path, "a", rows, None))
    keyed_result = _profile(tmp_path, "b", rows, ("club",))
    keyed = base._entry(keyed_result)
    plain = {each["group"]: each for each in without["groups"]}
    for group in keyed["groups"]:
        before = plain[group["group"]]
        if before["status"] != disclosure.FREE:
            assert group["status"] != disclosure.FREE
        elif group["status"] == disclosure.FREE:
            assert group == before
    statuses = {each["group"]: each["status"] for each in keyed["groups"]}
    if len(set(status == disclosure.FREE for status in statuses.values())) == 2:
        assert _withheld_set_passes_with_owners(rows, statuses)
