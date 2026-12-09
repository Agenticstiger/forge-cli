# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A relationship's ``activeDays`` is checked by contributor when its parent table declares a key.

The parent table is a gym's members, each in one club. One club holds nearly all of them, so no
member's days dominate the sum and the club's days do.
"""

from __future__ import annotations

import copy

import pytest

from fluid_build.profiler import disclosure
from tests.profiler.test_date_pairs import (
    _customers,
    _profile_shop,
    _relationship,
    _shop_contract,
)

pytestmark = pytest.mark.unit

HELD = "acro-default-by-contributor"


def _keyed_contract(key=True):
    built = copy.deepcopy(_shop_contract())
    parent = built["exposes"][0]
    parent["contract"]["schema"].append({"name": "club", "type": "string"})
    if key:
        parent["policy"] = {"privacy": {"contributorKey": ["club"]}}
    return built


def _members(shared: bool):
    rows = copy.deepcopy(_customers())
    for number, row in enumerate(rows):
        if shared:
            row["club"] = "big" if number >= 20 else f"small{number:02d}"
        else:
            row["club"] = f"club{number:03d}"
    return rows


def _lifetime(result):
    (found,) = [
        each
        for each in _relationship(result)["exposure"]
        if (each["start"], each.get("end")) == ("signup", "left_on")
    ]
    return found


def test_the_days_a_club_holds_most_of_are_withheld_by_contributor(tmp_path):
    result = _profile_shop(tmp_path, _keyed_contract(), customers=_members(shared=True))
    days = _lifetime(result)["activeDays"]
    assert days["status"] in ("O", "T", "M")
    assert days["disclosure"] == HELD
    assert "value" not in days
    assert result.document["disclosureRules"][HELD] == disclosure.ACRO_DEFAULT.to_document()
    # the count of children is a count of records, and keeps the rule it had
    assert _lifetime(result)["children"]["disclosure"] == "acro-default"


def test_the_same_days_without_a_key_are_published(tmp_path):
    result = _profile_shop(tmp_path, _keyed_contract(key=False), customers=_members(shared=True))
    days = _lifetime(result)["activeDays"]
    assert days["status"] == "F"
    assert days["disclosure"] == "acro-default"
    assert HELD not in result.document["disclosureRules"]


def test_every_member_in_a_club_of_their_own_is_published_by_contributor(tmp_path):
    result = _profile_shop(tmp_path, _keyed_contract(), customers=_members(shared=False))
    days = _lifetime(result)["activeDays"]
    assert days["status"] == "F"
    assert days["disclosure"] == HELD


def test_the_days_of_a_few_clubs_are_a_small_cell_counted_in_contributors(tmp_path):
    rows = copy.deepcopy(_customers())
    for number, row in enumerate(rows):
        row["club"] = f"club{number % 4}"
    result = _profile_shop(tmp_path, _keyed_contract(), customers=rows)
    assert _lifetime(result)["activeDays"]["status"] == "A"
