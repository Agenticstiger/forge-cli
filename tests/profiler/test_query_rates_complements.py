# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A small group of a grouped consumer query is withheld with one group, not with every group.

A group too small to publish leaves its records in no group the query lays out, and a reader who
subtracts the published groups' sizes from the table's would read that small cell. Withholding
one more group's size merges the small cell with that group's records; the group chosen is the first
in the column's level order that touches the cell, so that no count decides it and a reader learns
nothing of the sizes from the choice. Parts of other kinds
(facts, ungrouped queries) that touch the cell are withheld as before. These tests run a gym's
visits through two queries and audit what the document publishes as a reader who knows every
published count would, with the cell-level audit's own integer programs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fluid_build.profiler import _stats, cell_suppression, disclosure
from fluid_build.profiler.runner import ExposeSource, profile_exposes
from tests.profiler._fake_backend import FakeBackend

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")
pytest.importorskip("sqlglot")
pytest.importorskip("duckdb")
pytest.importorskip("highspy")

RULE = disclosure.ACRO_DEFAULT
LANES = ("FREE", "KIDS", "LAPS", "SLOW")
CONTRACT: Dict[str, Any] = {
    "exposes": [
        {
            "exposeId": "visit",
            "contract": {
                "schema": [
                    {"name": "visit_id", "type": "string"},
                    {"name": "lane", "type": "enum('FREE','KIDS','LAPS','SLOW')"},
                    {"name": "member", "type": "boolean"},
                    {"name": "minutes", "type": "long"},
                ]
            },
        }
    ]
}
# Visits that last at least 90 minutes: no visit of the kids' lane does.
LONG = "SELECT visit_id FROM visit WHERE minutes >= 90"
MEMBERS_BY_LANE = "SELECT visit_id, lane FROM visit WHERE member"


def _visits(sizes: Dict[str, int]) -> List[Dict[str, Any]]:
    """Visits lane by lane; in each lane membership and length alternate independently."""
    rows: List[Dict[str, Any]] = []
    for lane in LANES:
        for n in range(sizes[lane]):
            long = lane != "KIDS" and (n // 2) % 2 == 0
            rows.append(
                {
                    "visit_id": f"{lane[0]}{n:03d}",
                    "lane": lane,
                    "member": n % 2 == 0,
                    "minutes": 120 if long else 20,
                }
            )
    return rows


def _query(name: str, sql: str, group_by: Optional[str] = None) -> _stats.RequestQuery:
    return _stats.RequestQuery(name, sql, table="visit", group_by=group_by)


def _profile(tmp_path: Path, rows: Sequence[Dict[str, Any]], *queries, histogram: bool = False):
    path = tmp_path / "visit.ndjson"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    lane = _stats.RequestColumn("lane", "category", (), ("levelHistogram/1",) if histogram else ())
    request = _stats.Request(
        None, 16, (_stats.RequestTable("visit", False, (lane,)),), (), (), tuple(queries)
    )
    return profile_exposes(
        CONTRACT, [ExposeSource("visit", str(path))], backend=FakeBackend(), request=request
    )


def _entry(result, name: str) -> Dict[str, Any]:
    (found,) = [each for each in result.document["queries"] if each["name"] == name]
    (statistic,) = found["statistics"]
    return statistic


def _status(result, name: str) -> Dict[str, str]:
    return {each["group"]: each["status"] for each in _entry(result, name)["groups"]}


# -- the audit: every combination of the published parts, from the published counts ----------


def _band(cells: Sequence[int], published: int) -> cell_suppression.Fact:
    """What a reader knows of a published, rounded count: the counts that round to it."""
    low, high = disclosure._rounding_interval(published, RULE.rounding_base)
    return cell_suppression.Fact(cell_suppression.Sum(tuple(cells)), low, high)


def _audit(result, grouped: str, ungrouped: str, histogram: bool = False) -> int:
    """Fail when a reader who knows every published count can bound a small cell; the groups shown.

    The parts are the ungrouped query's outcome, the lane of a visit and, for each lane whose
    group is published, whether the grouped query returns the visit. Every combination of their
    states the queries' texts allow is a cell; each published count (rounded) is a fact about the
    cells it counts, known to the band of counts that round to it, and so is each published cell
    of the lane's own histogram. No cell is then pinned to a count the rule protects, and none has
    its largest value below the threshold.
    """
    shown = {
        each["group"]: each
        for each in _entry(result, grouped)["groups"]
        if each["status"] == disclosure.FREE
    }
    assert shown, "the audit needs a published group"
    combos = [
        (outcome, lane, returned)
        for outcome in (0, 1)
        for lane in LANES
        for returned in ((0, 1) if lane in shown else (0,))
    ]
    at = {combo: number for number, combo in enumerate(combos)}
    facts: List[cell_suppression.Fact] = []
    for level, count in enumerate(_entry(result, ungrouped)["groups"][0]["levelCounts"]):
        facts.append(_band([at[each] for each in combos if each[0] == level], count))
    for lane, group in shown.items():
        inside = [each for each in combos if each[1] == lane]
        facts.append(_band([at[each] for each in inside], group["k"]))
        for returned, count in enumerate(group["levelCounts"]):
            facts.append(_band([at[each] for each in inside if each[2] == returned], count))
    if histogram:
        (counted,) = result.document["tables"]["visit"]["columns"]["lane"]["statistics"]
        (cells,) = counted["groups"]
        for lane, count in zip(counted["levels"], cells["levelCounts"], strict=True):
            if count is not None:
                facts.append(_band([at[each] for each in combos if each[1] == lane], count))
    model = cell_suppression.Model(len(combos), tuple(facts))
    targets = [cell_suppression.Sum((number,)) for number in range(len(combos))]
    assert cell_suppression.pinned(model, targets, RULE) == frozenset()
    assert cell_suppression.watched(model, targets, frozenset(), RULE) == tuple(range(len(combos)))
    return len(shown)


# -- the tests ---------------------------------------------------------------------------------

SIZES = {"FREE": 100, "KIDS": 4, "LAPS": 100, "SLOW": 96}


def test_a_small_lane_is_withheld_with_the_first_lane_in_level_order(tmp_path):
    result = _profile(
        tmp_path,
        _visits(SIZES),
        _query("long", LONG),
        _query("members", MEMBERS_BY_LANE, "lane"),
    )
    # the kids' lane is small; the slow lane holds the fewest visits of the others, and the choice
    # is the first lane in order all the same
    assert _status(result, "members") == {
        "FREE": disclosure.WITHHELD,
        "KIDS": disclosure.WITHHELD,
        "LAPS": disclosure.FREE,
        "SLOW": disclosure.FREE,
    }
    assert _status(result, "long") == {"": disclosure.FREE}
    assert [(each.name, each.published) for each in result.queries] == [
        ("long", True),
        ("members", True),
    ]
    assert _audit(result, "members", "long") == 2


def test_the_lane_withheld_does_not_depend_on_how_many_visits_each_lane_holds(tmp_path):
    for sizes in (
        {"FREE": 100, "KIDS": 4, "LAPS": 100, "SLOW": 100},
        {"FREE": 140, "KIDS": 4, "LAPS": 60, "SLOW": 100},
    ):
        folder = tmp_path / str(sizes["FREE"])
        folder.mkdir()
        result = _profile(
            folder,
            _visits(sizes),
            _query("long", LONG),
            _query("members", MEMBERS_BY_LANE, "lane"),
        )
        assert _status(result, "members")["FREE"] == disclosure.WITHHELD
        assert _audit(result, "members", "long") == 2


def test_an_ungrouped_query_that_touches_the_small_cell_is_withheld_as_before(tmp_path):
    # members of the kids' lane split between the two outcomes of the ungrouped query, so it
    # reaches the small cell of the lane's visits as well as the sizes of the other lanes do
    result = _profile(
        tmp_path,
        _visits(SIZES),
        _query("members", "SELECT visit_id FROM visit WHERE member"),
        _query("by_lane", MEMBERS_BY_LANE, "lane"),
    )
    assert _status(result, "members") == {"": disclosure.WITHHELD}
    # the small group still gives up one group beside it, never more than it must
    assert _status(result, "by_lane") == {
        "FREE": disclosure.WITHHELD,
        "KIDS": disclosure.WITHHELD,
        "LAPS": disclosure.FREE,
        "SLOW": disclosure.FREE,
    }


def test_the_group_withheld_beside_the_small_one_is_the_one_the_lanes_histogram_withholds(
    tmp_path,
):
    result = _profile(
        tmp_path,
        _visits(SIZES),
        _query("long", LONG),
        _query("members", MEMBERS_BY_LANE, "lane"),
        histogram=True,
    )
    (counted,) = result.document["tables"]["visit"]["columns"]["lane"]["statistics"]
    (cells,) = counted["groups"]
    # the histogram withholds the small lane and the lane after it: the groups follow it, so
    # the published cells and the published groups cover the same lanes and no more are lost
    assert cells["cellStatus"] == ["F", "C", "C", "F"]
    assert _status(result, "members") == {
        "FREE": disclosure.FREE,
        "KIDS": disclosure.WITHHELD,
        "LAPS": disclosure.WITHHELD,
        "SLOW": disclosure.FREE,
    }
    assert _audit(result, "members", "long", histogram=True) == 2


def test_a_set_with_no_grouped_query_reads_the_small_cell_as_it_did(tmp_path):
    # two ungrouped queries that differ by one visit: both are withheld, whatever the lanes hold
    near = "SELECT visit_id FROM visit WHERE minutes >= 90 OR visit_id = 'K001'"
    result = _profile(tmp_path, _visits(SIZES), _query("long", LONG), _query("near", near))
    assert _status(result, "long") == {"": disclosure.WITHHELD}
    assert _status(result, "near") == {"": disclosure.WITHHELD}
