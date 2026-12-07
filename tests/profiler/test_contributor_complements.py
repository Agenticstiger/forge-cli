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
