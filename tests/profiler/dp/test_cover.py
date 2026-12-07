# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The cover a private release states (format 1-6-0): what its noise leaves out.

The scan reads the finished document and names each part the release published from the records
without noise, as the engine's grade counts them. A references entry is fixed public data, and
needs no mention, unless the unit reaches it or it relates into a table the unit reaches.
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from fluid_build.profiler import document
from fluid_build.profiler.dp import cover
from tests.profiler.dp import _gym_data as gym
from tests.profiler.dp._gym_data import TABLE

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")

REACH = ("member", TABLE, "visit")


def _released() -> Dict[str, Any]:
    drawn, _ = gym.draw(gym.follow_plan(gym.request(history={}, with_visits=True)))
    return copy.deepcopy(drawn.document)


def test_a_document_whose_every_statistic_carries_noise_leaves_nothing_out():
    assert cover.leaves_out(_released(), REACH) == ()


def test_each_exact_part_is_named_once_by_a_short_text():
    found = _released()
    table = found["tables"][TABLE]
    table["rowCount"] = 11
    table["periods"] = [{"column": "valid_from"}]
    table["columns"]["tier"]["metrics"] = [{"definition": "count/1"}]
    del table["columns"]["tier"]["statistics"][0]["noise"]
    del table["history"]["chain"]["noise"]
    found["invariants"] = [{"name": "one"}]
    named = cover.leaves_out(found, REACH)
    assert named is not None
    assert set(named) == {
        f"the row count of table {TABLE}",
        f"the periods of table {TABLE}",
        f"the metrics of column tier of table {TABLE}",
        f"a statistic of column tier of table {TABLE} without noise",
        f"a member of the history of table {TABLE} without noise",
        "the invariants",
    }
    assert len(named) == len(set(named)) and all(1 <= len(each) <= 256 for each in named)


def test_a_statistic_of_a_relationship_or_a_query_without_noise_is_named():
    found = _released()
    found["relationships"][0]["statistics"] = [{"definition": "marginalHistogram/1"}]
    found["queries"] = [{"name": "reopened", "statistics": [{"definition": "levelHistogram/1"}]}]
    named = cover.leaves_out(found, REACH)
    assert named is not None and len(named) == 2
    assert any("relationship" in each for each in named)
    assert "a statistic of the query reopened without noise" in named


def _first_statistic(found: Dict[str, Any]) -> Dict[str, Any]:
    statistic: Dict[str, Any] = found["tables"][TABLE]["columns"]["tier"]["statistics"][0]
    return statistic


def test_a_noisy_statistic_grouped_by_a_column_that_is_not_a_category_is_named():
    found = _released()
    _first_statistic(found)["groupBy"] = "tier"
    assert cover.leaves_out(found, REACH) == ()
    _first_statistic(found)["groupBy"] = "valid_from"
    assert cover.leaves_out(found, REACH) == (
        f"a statistic grouped by a column that is not a category in table {TABLE}",
    )
    _first_statistic(found)["groupBy"] = "no_such_column"
    assert cover.leaves_out(found, REACH) is not None
    assert cover.leaves_out(found, REACH) != ()


def test_a_noisy_statistic_grouped_through_a_link_to_a_column_that_is_not_a_category_is_named():
    found = _released()
    link = {"parent": {"table": "member"}, "column": "branch"}
    _first_statistic(found)["groupByLink"] = link
    assert cover.leaves_out(found, REACH) == ()
    for spoiled in ({"table": "member"}, {"table": "no_such_table"}):
        for column in ("member_id", "branch"):
            link = {"parent": spoiled, "column": column}
            _first_statistic(found)["groupByLink"] = link
            named = cover.leaves_out(found, REACH)
            assert named is not None
            assert (named == ()) == (spoiled["table"] == "member" and column == "branch")
    _first_statistic(found)["groupByLink"] = {"parent": {"table": "member"}, "column": "member_id"}
    assert cover.leaves_out(found, REACH) == (
        f"a statistic grouped through a link to a column that is not a category in table {TABLE}",
    )


def test_a_noisy_statistic_whose_sample_size_band_is_one_value_is_named():
    found = _released()
    _first_statistic(found)["sampleSize"] = {"min": 4, "max": 5}
    assert cover.leaves_out(found, REACH) == ()
    _first_statistic(found)["sampleSize"] = {"min": 4, "max": 4}
    assert cover.leaves_out(found, REACH) == (
        f"a statistic with a sample size band of one exact value in table {TABLE}",
    )


def test_a_member_of_a_history_and_a_query_are_read_for_the_same_data_they_state():
    found = _released()
    found["tables"][TABLE]["history"]["chain"]["sampleSize"] = {"min": 2, "max": 2}
    named = cover.leaves_out(found, REACH)
    assert named == (
        f"a statistic with a sample size band of one exact value in the history of table {TABLE}",
    )
    found = _released()
    found["queries"] = [
        {
            "name": "reopened",
            "unit": {"table": TABLE},
            "statistics": [{"noise": {}, "groupBy": "valid_from"}],
        }
    ]
    assert cover.leaves_out(found, REACH) == (
        "a statistic grouped by a column that is not a category in the query reopened",
    )


def _with_references(*names: str, edge: Any = None) -> Dict[str, Any]:
    found = _released()
    found["references"] = {name: {"columns": {}, "rows": []} for name in names}
    if edge is not None:
        found["relationships"].append(
            {
                "parent": {"table": edge[0], "columns": ["id"]},
                "child": {"table": edge[1], "columns": ["id"]},
                "statistics": [],
            }
        )
    return found


def test_a_references_entry_the_unit_does_not_reach_or_relate_into_is_fixed_and_not_named():
    assert cover.leaves_out(_with_references("lane_catalogue"), REACH) == ()


def test_a_references_entry_that_is_a_reached_table_or_the_child_of_one_is_named():
    named = cover.leaves_out(_with_references("visit"), REACH)
    assert named == ("the rows of reference table visit",)
    assert cover.leaves_out(_with_references("visit"), ("member", TABLE)) == ()
    child = _with_references("lane_catalogue", edge=("member", "lane_catalogue"))
    assert cover.leaves_out(child, REACH) == ("the rows of reference table lane_catalogue",)
    # the child of a table that is itself the child of a reached table
    deeper = _with_references("lane_catalogue", edge=("visit", "lane_catalogue"))
    assert cover.leaves_out(deeper, REACH) == ("the rows of reference table lane_catalogue",)
    # a table that is the parent of a reached one is not tainted by it
    parent = _with_references("lane_catalogue", edge=("lane_catalogue", "visit"))
    assert cover.leaves_out(parent, REACH) == ()


def test_fixed_references_mirrors_the_grade():
    edges = [("member", "visit"), ("visit", "lane"), ("shelf", "member")]
    assert cover.fixed_references(("lane", "shelf", "rack", "visit"), {"member"}, edges) == (
        "rack",
        "shelf",
    )


@pytest.mark.parametrize(
    "spoil",
    [
        lambda found: found.update(surprise={}),
        lambda found: found["tables"][TABLE].update(surprise=1),
        lambda found: found["tables"][TABLE]["columns"]["tier"].update(surprise=1),
        lambda found: found["relationships"][0].update(surprise=1),
        lambda found: found["tables"][TABLE]["history"].update(surprise={}),
        lambda found: found["privacy"].update(surprise=1),
        lambda found: found["tables"].update(oddly=[]),
        lambda found: found.update(references=[]),
    ],
)
def test_a_document_the_scan_cannot_classify_gets_no_answer(spoil):
    found = _released()
    spoil(found)
    assert cover.leaves_out(found, REACH) is None


def test_a_name_that_cannot_be_stated_as_a_text_gets_no_answer():
    found = _released()
    found["tables"][TABLE]["rowCount"] = 3
    found["tables"]["bad\nname"] = found["tables"].pop(TABLE)
    assert cover.leaves_out(found, REACH) is None


def test_more_than_sixty_four_parts_get_no_answer():
    found = _released()
    for each in range(70):
        found["tables"][f"table_{each}"] = {"rowCount": 1, "columns": {}}
    assert cover.leaves_out(found, REACH) is None


def test_the_cover_is_stated_in_the_privacy_block_and_the_document_passes_the_guard():
    found = _released()
    cover.state(found, ())
    assert found["privacy"]["covers"] == "full" and "leavesOut" not in found["privacy"]
    cover.state(found, ("the invariants", "the row count of table a"))
    assert found["privacy"]["covers"] == "partial"
    assert found["privacy"]["leavesOut"] == ["the invariants", "the row count of table a"]
    found["_schemaURL"] = document.SCHEMA_URL_1_6_0
    document.canonical_bytes(found)
