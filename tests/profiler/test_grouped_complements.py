# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A grouped mean or support withholds a failing group and a few complements, not every group.

The groups of a grouped ``mean/1`` or ``support/1`` partition the column the profile also
publishes ungrouped, so the withheld groups together are what a reader works out by differencing.
The profile withholds the groups that fail their own checks and, in the groupBy column's level
order, as many passing groups as it takes for the withheld groups (with the rows a null key
leaves out of every group) to number at least two and to pass the statistic's checks as one group.
These tests run the whole path, from a bundle and an NDJSON slice to the document, over a garden.
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

pytest.importorskip("flux_stats.fidelity")

from fluid_build.profiler import _stats, bundle, disclosure  # noqa: E402
from fluid_build.profiler.runner import profile_expose  # noqa: E402
from tests.profiler.test_flux_stats_backend import _slice  # noqa: E402

pytestmark = pytest.mark.unit

EXPOSE = "bed"
PLOTS = ["beans", "herbs", "roses", "squash", "tomatoes"]
VARIETIES = ["bush", "pole"]
CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "garden.bed",
    "name": "Bed",
    "exposes": [
        {
            "exposeId": EXPOSE,
            "kind": "table",
            "binding": {"platform": "local", "format": "csv", "location": {"path": "b.csv"}},
            "contract": {
                "schema": [
                    {"name": "yield_kg", "type": "decimal(10,2)"},
                    {"name": "plot", "type": "string"},
                    {"name": "variety", "type": "string"},
                ]
            },
        }
    ],
}
_ABSOLUTE = {"type": "absolute", "value": "5"}
MEAN_BY_PLOT = {"property": "mean", "column": "yield_kg", "groupBy": "plot", "tolerance": _ABSOLUTE}
MEAN = {"property": "mean", "column": "yield_kg", "tolerance": _ABSOLUTE}
SUPPORT_BY_PLOT = {
    "property": "support",
    "column": "variety",
    "groupBy": "plot",
    "tolerance": {"type": "count", "max": 0},
}
SUPPORT = {"property": "support", "column": "variety", "tolerance": {"type": "count", "max": 0}}


def _bundle(tmp_path: Path, properties: List[Dict[str, Any]], plot_null: str) -> Path:
    block = {
        "records": {"min": 4, "max": 100000},
        "columns": {
            "yield_kg": {"range": {"min": "0", "max": "100"}, "null": "exclude"},
            "plot": {
                "support": {"values": list(PLOTS)},
                "maxCardinality": 8,
                "null": plot_null,
            },
            "variety": {
                "support": {"values": list(VARIETIES)},
                "maxCardinality": 4,
                "null": "fail",
            },
        },
        "properties": properties,
        "budget": {"maxChecksPerState": 20},
    }
    directory = tmp_path / "bed-bundle"
    directory.mkdir()
    simulation = {
        "fluxVersion": "0.5.0",
        "kind": "Simulation",
        "id": "sim-bed",
        "extensions": {"com.agentics.flux/1": {"emits": {EXPOSE: {"fidelity": block}}}},
    }
    (directory / "simulation.flux.yml").write_text(yaml.safe_dump(simulation), encoding="utf-8")
    (directory / "bed.fluid.yml").write_text(yaml.safe_dump(CONTRACT), encoding="utf-8")
    return directory


def _rows(sizes: Dict[str, int], nulls: int = 0) -> List[Dict[str, Any]]:
    """Beds, plot by plot: yields from 1 to 9 kg and the two varieties side by side."""
    rows: List[Dict[str, Any]] = []
    for plot in PLOTS:
        for n in range(sizes[plot]):
            rows.append(
                {"yield_kg": str(1 + (n * 7) % 9), "plot": plot, "variety": VARIETIES[n % 2]}
            )
    rows.extend({"yield_kg": str(1 + n % 9), "plot": None, "variety": "bush"} for n in range(nulls))
    return rows


def _profile(
    tmp_path: Path, rows: List[Dict[str, Any]], properties: List[Dict[str, Any]], plot_null="fail"
):
    directory = _bundle(tmp_path, properties, plot_null)
    block = bundle.read_bundle_block(directory, EXPOSE, _stats.load_backend())
    return profile_expose(
        CONTRACT,
        EXPOSE,
        source=_slice(tmp_path, rows),
        backend=_stats.load_backend(),
        cwd=tmp_path,
        bundle=block,
    )


def _entry(result, column: str, definition: str, group_by: Optional[str] = None) -> Dict[str, Any]:
    (found,) = [
        entry
        for entry in result.document["tables"][EXPOSE]["columns"][column]["statistics"]
        if entry["definition"] == definition and entry.get("groupBy") == group_by
    ]
    return found


def _statuses(entry: Dict[str, Any]) -> List[Any]:
    return [(group["group"], group["status"]) for group in entry["groups"]]


RULE = disclosure.ACRO_DEFAULT


def test_a_small_plot_of_a_grouped_mean_is_withheld_with_one_complement(tmp_path):
    sizes = {"beans": 20, "herbs": 20, "roses": 3, "squash": 20, "tomatoes": 20}
    rows = _rows(sizes)
    result = _profile(tmp_path, rows, [MEAN, MEAN_BY_PLOT])

    by_plot = _entry(result, "yield_kg", "mean/1", "plot")
    # the small plot keeps its own code; the first plot in level order that passes joins it
    assert _statuses(by_plot) == [
        ("beans", "D"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "F"),
        ("tomatoes", "F"),
    ]
    assert result.withheld["A"] >= 1 and result.withheld["D"] >= 1

    # What a reader works out by differencing: the ungrouped figures less the published groups.
    total = _entry(result, "yield_kg", "mean/1")["groups"][0]
    published = [group for group in by_plot["groups"] if group["status"] == "F"]
    left_over = int(total["Sx"]) - sum(int(group["Sx"]) for group in published)
    hidden = [row for row in rows if row["plot"] in ("roses", "beans")]
    values = [Fraction(row["yield_kg"]) for row in hidden]
    encoded = [int(value * 2**result.fractional_bits) for value in values]
    assert left_over == sum(encoded)
    assert len(hidden) >= 2 * RULE.minimum_cell
    assert disclosure.check_mean(values, encoded, result.fractional_bits, RULE).published


def test_a_small_plot_of_a_grouped_support_is_withheld_with_one_complement(tmp_path):
    sizes = {"beans": 20, "herbs": 20, "roses": 3, "squash": 20, "tomatoes": 20}
    rows = _rows(sizes)
    result = _profile(tmp_path, rows, [SUPPORT, SUPPORT_BY_PLOT])

    by_plot = _entry(result, "variety", "support/1", "plot")
    assert _statuses(by_plot) == [
        ("beans", "D"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "F"),
        ("tomatoes", "F"),
    ]
    # The two withheld plots together, as one group: their size and each member's holders.
    hidden = [row for row in rows if row["plot"] in ("roses", "beans")]
    holders = [sum(1 for row in hidden if row["variety"] == each) for each in VARIETIES]
    assert disclosure.check_group_count(len(hidden), RULE).published
    assert disclosure.check_support(holders, RULE).published


def test_a_plot_left_with_no_complement_that_passes_withholds_every_plot(tmp_path):
    # Every plot is small, so no union of plots is publishable until all of them are withheld.
    sizes = {"beans": 6, "herbs": 6, "roses": 3, "squash": 6, "tomatoes": 6}
    result = _profile(tmp_path, _rows(sizes), [MEAN, MEAN_BY_PLOT])
    by_plot = _entry(result, "yield_kg", "mean/1", "plot")
    assert {group["status"] for group in by_plot["groups"]} <= {"A", "D"}
    assert not [group for group in by_plot["groups"] if group["status"] == "F"]


def test_rows_with_no_plot_count_as_a_withheld_group(tmp_path):
    # The three rows with no plot form the group a reader reaches by differencing; with the small
    # plot they make at least two groups, and the plot needs no complement when the two together
    # are publishable.
    sizes = {"beans": 20, "herbs": 20, "roses": 3, "squash": 20, "tomatoes": 20}
    result = _profile(tmp_path, _rows(sizes, nulls=12), [MEAN, MEAN_BY_PLOT], plot_null="exclude")
    by_plot = _entry(result, "yield_kg", "mean/1", "plot")
    assert _statuses(by_plot) == [
        ("beans", "F"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "F"),
        ("tomatoes", "F"),
    ]


def test_rows_with_no_plot_that_are_too_few_alone_need_a_complement(tmp_path):
    # Three rows with no plot and three beds of the small plot: six records together are still
    # too few, so a complement joins them.
    sizes = {"beans": 20, "herbs": 20, "roses": 3, "squash": 20, "tomatoes": 20}
    result = _profile(tmp_path, _rows(sizes, nulls=3), [MEAN, MEAN_BY_PLOT], plot_null="exclude")
    by_plot = _entry(result, "yield_kg", "mean/1", "plot")
    assert _statuses(by_plot) == [
        ("beans", "D"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "F"),
        ("tomatoes", "F"),
    ]


# The rule itself, over verdicts and a union that is checked as the groups' sizes add up.


def _verdicts(sizes: List[int]) -> List[disclosure.Verdict]:
    return [disclosure.check_group_count(size, RULE) for size in sizes]


def _by_size(sizes: List[int], hidden: int = 0):
    def union(positions):
        return disclosure.check_group_count(sum(sizes[at] for at in positions) + hidden, RULE)

    return union


def _codes(verdicts) -> List[str]:
    return [verdict.status for verdict in verdicts]


def test_a_failing_group_takes_the_first_passing_group_in_order_as_its_complement():
    sizes = [30, 3, 30, 30]
    got = disclosure.suppress_complements(_verdicts(sizes), _by_size(sizes))
    assert _codes(got) == ["D", "A", "F", "F"]


def test_complements_are_added_until_the_withheld_groups_together_pass():
    sizes = [2, 3, 4, 30, 30]
    got = disclosure.suppress_complements(_verdicts(sizes), _by_size(sizes))
    # 2 + 3 + 4 = 9 is still below the threshold, so the next group joins them
    assert _codes(got) == ["A", "A", "A", "D", "F"]


def test_two_failing_groups_that_pass_together_need_no_complement():
    sizes = [30, 6, 6, 30]
    got = disclosure.suppress_complements(_verdicts(sizes), _by_size(sizes))
    assert _codes(got) == ["F", "A", "A", "F"]


def test_a_lone_failing_group_is_withheld_with_one_group_even_when_it_passes_alone():
    # a union of one group would give it back exactly, so it is never the only one withheld
    sizes = [30, 12, 30]
    always = lambda positions: disclosure.PUBLISHED  # noqa: E731
    got = disclosure.suppress_complements(
        [disclosure.Verdict("A", "small"), *_verdicts(sizes)[1:]], always
    )
    assert _codes(got) == ["A", "D", "F"]


def test_the_hidden_group_counts_as_one_of_the_two_withheld_groups():
    sizes = [30, 3, 30]
    got = disclosure.suppress_complements(
        _verdicts(sizes), _by_size(sizes, hidden=12), disclosure.check_group_count(12, RULE)
    )
    assert _codes(got) == ["F", "A", "F"]


def test_a_hidden_group_that_fails_alone_is_withheld_with_a_complement():
    sizes = [30, 30, 30]
    got = disclosure.suppress_complements(
        _verdicts(sizes), _by_size(sizes, hidden=3), disclosure.check_group_count(3, RULE)
    )
    assert _codes(got) == ["D", "F", "F"]


def test_no_union_that_passes_withholds_every_group():
    sizes = [30, 3, 30]
    never = lambda positions: disclosure.Verdict("A", "small")  # noqa: E731
    got = disclosure.suppress_complements(_verdicts(sizes), never)
    assert _codes(got) == ["D", "A", "D"]


def test_groups_that_all_pass_or_all_fail_are_unchanged():
    for sizes in ([30, 30], [3, 4]):
        verdicts = _verdicts(sizes)
        assert disclosure.suppress_complements(verdicts, _by_size(sizes)) == tuple(verdicts)


def test_a_support_is_merged_member_by_member(tmp_path):
    from fluid_build.profiler import runner

    class _State:
        def __init__(self, support):
            self.support = support

    def group(members, holders):
        return _stats.MeasuredGroup(
            key="",
            document={},
            k=sum(holders),
            statistic=_State(members),
            member_holders=tuple(holders),
        )

    declared = _stats.DeclaredStatistic(
        identifier="support/1",
        kind="support",
        column="variety",
        group_by="plot",
        shape={},
        columns=("variety", "plot"),
        read_as={},
    )
    merged = runner._merged_group(
        declared, [group(("bush", "pole"), [4, 6]), group(("bush",), [7]), group(("pole",), [3])]
    )
    # bush: 4 + 7, pole: 6 + 3, whatever order the members were listed in
    assert merged is not None and merged.member_holders == (11, 9) and merged.k == 20
    assert (
        runner._merged_group(declared, [_stats.MeasuredGroup("", {}, 3, member_holders=(3,))])
        is None
    )
