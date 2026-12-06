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
from typing import Any, Dict, List, Optional, Sequence

import pytest
import yaml

pytest.importorskip("flux_stats.fidelity")
pytest.importorskip("highspy")

from fluid_build.profiler import (  # noqa: E402
    _stats,
    bundle,
    cell_suppression,
    disclosure,
    runner,  # noqa: E402
)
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
                    {"name": "weight_kg", "type": "decimal(10,2)"},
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
WEIGHT_BY_PLOT = {
    "property": "mean",
    "column": "weight_kg",
    "groupBy": "plot",
    "tolerance": _ABSOLUTE,
}
WEIGHT = {"property": "mean", "column": "weight_kg", "tolerance": _ABSOLUTE}
SUPPORT_BY_PLOT = {
    "property": "support",
    "column": "variety",
    "groupBy": "plot",
    "tolerance": {"type": "count", "max": 0},
}
PLOTS_BY_LEVEL = {
    "property": "levelHistogram",
    "column": "plot",
    "tolerance": {"type": "distance", "measure": "totalVariation", "max": "0.1"},
}
SUPPORT = {"property": "support", "column": "variety", "tolerance": {"type": "count", "max": 0}}


def _bundle(tmp_path: Path, properties: List[Dict[str, Any]], plot_null: str) -> Path:
    block = {
        "records": {"min": 4, "max": 100000},
        "columns": {
            "yield_kg": {"range": {"min": "0", "max": "100"}, "null": "exclude"},
            "weight_kg": {"range": {"min": "0", "max": "100"}, "null": "exclude"},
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


def _rows(
    sizes: Dict[str, int],
    nulls: int = 0,
    flat: Optional[Dict[str, str]] = None,
    missing: Sequence[str] = (),
) -> List[Dict[str, Any]]:
    """Beds, plot by plot: yields and weights from 1 to 9 kg, the two varieties side by side.

    ``flat`` gives a column one value in the plot it names (a group whose sum fails its own
    check), and ``missing`` the plots whose first bed has no yield recorded.
    """
    flat = flat or {}
    rows: List[Dict[str, Any]] = []
    for plot in PLOTS:
        for n in range(sizes[plot]):
            rows.append(
                {
                    "yield_kg": "5" if flat.get("yield_kg") == plot else str(1 + (n * 7) % 9),
                    "weight_kg": "3" if flat.get("weight_kg") == plot else str(1 + (n * 5) % 9),
                    "plot": plot,
                    "variety": VARIETIES[n % 2],
                }
            )
            if n == 0 and plot in missing:
                rows[-1]["yield_kg"] = None
    rows.extend(
        {"yield_kg": str(1 + n % 9), "weight_kg": str(1 + n % 7), "plot": None, "variety": "bush"}
        for n in range(nulls)
    )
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
SMALL_PLOT = {"beans": 20, "herbs": 20, "roses": 3, "squash": 20, "tomatoes": 20}


def _band(cells: Sequence[int], published: int) -> cell_suppression.Fact:
    """What a reader knows of a published, rounded count: the counts that round to it."""
    low, high = disclosure._rounding_interval(published, RULE.rounding_base)
    return cell_suppression.Fact(cell_suppression.Sum(tuple(cells)), low, high)


def _audit(result, rows: Sequence[Dict[str, Any]], grouped: Sequence[Dict[str, Any]]) -> None:
    """Fail when a reader who knows every published count can bound or pin a small plot.

    The cells are the plots and the beds with no plot. A reader knows each published cell of the
    plots' histogram and its total, the records of every published group of every grouped statistic
    listed in *grouped*, and the records each ungrouped figure counts, each to the band of counts
    that round to it. No plot of fewer than ``minimumCell`` beds is then pinned to a count the rule
    protects, and none has its largest value below the threshold.
    """
    cells = [*PLOTS, None]
    at = {plot: number for number, plot in enumerate(cells)}
    facts: List[cell_suppression.Fact] = []
    (counted,) = [
        each
        for each in result.document["tables"][EXPOSE]["columns"]["plot"]["statistics"]
        if each["definition"] == "levelHistogram/1"
    ]
    (group,) = counted["groups"]
    for plot, count in zip(counted["levels"], group["levelCounts"], strict=True):
        if count is not None:
            facts.append(_band([at[plot]], count))
    facts.append(_band([at[plot] for plot in counted["levels"]], group["k"]))
    for column, definition in grouped:
        for each in _entry(result, column, definition, "plot")["groups"]:
            if each["status"] == disclosure.FREE:
                facts.append(_band([at[each["group"]]], each["k"]))
        (total,) = _entry(result, column, "mean/1")["groups"] if definition == "mean/1" else (None,)
        if total is not None:
            facts.append(_band(list(range(len(cells))), total["k"]))
    model = cell_suppression.Model(len(cells), tuple(facts))
    held = {plot: sum(1 for row in rows if row["plot"] == plot) for plot in PLOTS}
    small = [plot for plot in PLOTS if 0 < held[plot] < RULE.minimum_cell]
    assert small, "the audit needs a small plot"
    targets = [cell_suppression.Sum((at[plot],)) for plot in small]
    assert cell_suppression.pinned(model, targets, RULE) == frozenset()
    assert cell_suppression.watched(model, targets, frozenset(), RULE) == tuple(range(len(small)))


def _unions_pass(result, rows, column: str, definition: str) -> None:
    """The plots a grouped statistic withholds, with the beds in no plot, pass as one group."""
    entry = _entry(result, column, definition, "plot")
    out = {each["group"] for each in entry["groups"] if each["status"] != disclosure.FREE}
    beds = [row for row in rows if row["plot"] is None or row["plot"] in out]
    assert len(out) + (1 if any(row["plot"] is None for row in rows) else 0) >= 2
    if definition == "mean/1":
        values = [Fraction(row[column]) for row in beds if row[column] is not None]
        encoded = [int(value * 2**result.fractional_bits) for value in values]
        assert disclosure.check_mean(values, encoded, result.fractional_bits, RULE).published
    else:
        holders = [sum(1 for row in beds if row[column] == each) for each in VARIETIES]
        assert disclosure.check_group_count(len(beds), RULE).published
        assert disclosure.check_support(holders, RULE).published


def test_a_small_plot_of_a_grouped_mean_is_withheld_with_its_histograms_complement(tmp_path):
    rows = _rows(SMALL_PLOT)
    result = _profile(tmp_path, rows, [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL])

    # the plots' histogram withholds the small plot and the plot after it: the mean follows it,
    # and publishes only groups whose beds the histogram publishes too
    (counted,) = [
        each
        for each in result.document["tables"][EXPOSE]["columns"]["plot"]["statistics"]
        if each["definition"] == "levelHistogram/1"
    ]
    assert counted["groups"][0]["cellStatus"] == ["F", "F", "C", "C", "F"]
    assert _statuses(_entry(result, "yield_kg", "mean/1", "plot")) == [
        ("beans", "F"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "D"),
        ("tomatoes", "F"),
    ]
    assert result.withheld["A"] >= 1 and result.withheld["D"] >= 1

    # What a reader works out by differencing: the ungrouped figures less the published groups.
    by_plot = _entry(result, "yield_kg", "mean/1", "plot")
    total = _entry(result, "yield_kg", "mean/1")["groups"][0]
    published = [group for group in by_plot["groups"] if group["status"] == "F"]
    left_over = int(total["Sx"]) - sum(int(group["Sx"]) for group in published)
    hidden = [row for row in rows if row["plot"] in ("roses", "squash")]
    values = [Fraction(row["yield_kg"]) for row in hidden]
    assert left_over == sum(int(value * 2**result.fractional_bits) for value in values)
    _unions_pass(result, rows, "yield_kg", "mean/1")
    _audit(result, rows, [("yield_kg", "mean/1")])


def test_a_small_plot_of_a_grouped_support_is_withheld_with_its_histograms_complement(tmp_path):
    rows = _rows(SMALL_PLOT)
    result = _profile(tmp_path, rows, [SUPPORT, SUPPORT_BY_PLOT, PLOTS_BY_LEVEL])
    assert _statuses(_entry(result, "variety", "support/1", "plot")) == [
        ("beans", "F"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "D"),
        ("tomatoes", "F"),
    ]
    _unions_pass(result, rows, "variety", "support/1")
    _audit(result, rows, [("variety", "support/1")])


def test_a_small_plot_beside_beds_with_no_plot_does_not_leak_through_the_mean(tmp_path):
    # One bed in the roses, three with no plot: the histogram withholds the roses and the squash,
    # and a mean that took its own complement (the first plot in order) would publish the squash's
    # size, so that the roses could be bounded below the threshold.
    sizes = {"beans": 30, "herbs": 15, "roses": 1, "squash": 30, "tomatoes": 30}
    rows = _rows(sizes, nulls=3)
    result = _profile(tmp_path, rows, [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL], plot_null="exclude")
    assert _statuses(_entry(result, "yield_kg", "mean/1", "plot")) == [
        ("beans", "F"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "D"),
        ("tomatoes", "F"),
    ]
    _unions_pass(result, rows, "yield_kg", "mean/1")
    _audit(result, rows, [("yield_kg", "mean/1")])


def test_two_grouped_means_of_one_column_whose_failing_groups_differ_withhold_what_it_does(
    tmp_path,
):
    # the yields are all alike in the herbs and the weights in the beans: each mean fails a plot
    # of its own, yet both withhold the plots the histogram withholds, so no pair of them isolates
    # the small plot
    rows = _rows(SMALL_PLOT, flat={"yield_kg": "herbs", "weight_kg": "beans"})
    result = _profile(
        tmp_path,
        rows,
        [MEAN, MEAN_BY_PLOT, WEIGHT, WEIGHT_BY_PLOT, PLOTS_BY_LEVEL],
    )
    by_yield = dict(_statuses(_entry(result, "yield_kg", "mean/1", "plot")))
    by_weight = dict(_statuses(_entry(result, "weight_kg", "mean/1", "plot")))
    assert by_yield["herbs"] == "C" and by_weight["beans"] == "C"
    assert by_yield["beans"] == "F" and by_weight["herbs"] == "F"
    for statuses in (by_yield, by_weight):
        assert statuses["roses"] == "A" and statuses["squash"] == "D"
    _unions_pass(result, rows, "yield_kg", "mean/1")
    _unions_pass(result, rows, "weight_kg", "mean/1")
    _audit(result, rows, [("yield_kg", "mean/1"), ("weight_kg", "mean/1")])


def test_a_grouped_mean_with_no_published_histogram_of_its_plots_withholds_every_plot(tmp_path):
    result = _profile(tmp_path, _rows(SMALL_PLOT), [MEAN, MEAN_BY_PLOT])
    assert _statuses(_entry(result, "yield_kg", "mean/1", "plot")) == [
        ("beans", "D"),
        ("herbs", "D"),
        ("roses", "A"),
        ("squash", "D"),
        ("tomatoes", "D"),
    ]


def test_a_grouped_mean_that_counts_other_beds_than_the_histogram_withholds_every_plot(tmp_path):
    # a bed of the beans has no yield, so the mean's group holds one bed fewer than the
    # histogram's cell: its k is not a count the histogram publishes
    result = _profile(
        tmp_path, _rows(SMALL_PLOT, missing=["beans"]), [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL]
    )
    statuses = dict(_statuses(_entry(result, "yield_kg", "mean/1", "plot")))
    assert set(statuses.values()) <= {"A", "D"} and statuses["roses"] == "A"


def test_a_plot_left_with_no_complement_that_passes_withholds_every_plot(tmp_path):
    # Every plot is small, so no union of plots is publishable until all of them are withheld.
    sizes = {"beans": 6, "herbs": 6, "roses": 3, "squash": 6, "tomatoes": 6}
    result = _profile(tmp_path, _rows(sizes), [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL])
    by_plot = _entry(result, "yield_kg", "mean/1", "plot")
    assert {group["status"] for group in by_plot["groups"]} <= {"A", "D"}
    assert not [group for group in by_plot["groups"] if group["status"] == "F"]


def test_beds_with_no_plot_that_are_too_few_alone_withhold_two_plots_beside_them(tmp_path):
    # Three beds with no plot are too few alone, no plot is small, and the histogram withholds
    # nothing: the beds are no cover for a lone plot (the column's count holds the plots alone),
    # so the first two plots in order are withheld.
    sizes = {"beans": 20, "herbs": 20, "roses": 20, "squash": 20, "tomatoes": 20}
    rows = _rows(sizes, nulls=3)
    result = _profile(tmp_path, rows, [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL], plot_null="exclude")
    assert _statuses(_entry(result, "yield_kg", "mean/1", "plot")) == [
        ("beans", "D"),
        ("herbs", "D"),
        ("roses", "F"),
        ("squash", "F"),
        ("tomatoes", "F"),
    ]
    _unions_pass(result, rows, "yield_kg", "mean/1")


def test_a_grouped_mean_beside_a_query_grouped_by_the_same_plots_withholds_every_plot(
    tmp_path, monkeypatch
):
    # a consumer query grouped by the plots chooses its own complements, so the mean's would not
    # be the same; the query is stood in for, since a request and a bundle are not given together
    real = runner._profile_table

    def queried(*args, **kwargs):
        return real(*args[:-1], frozenset({"plot"}))

    monkeypatch.setattr(runner, "_profile_table", queried)
    result = _profile(tmp_path, _rows(SMALL_PLOT), [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL])
    assert _statuses(_entry(result, "yield_kg", "mean/1", "plot")) == [
        ("beans", "D"),
        ("herbs", "D"),
        ("roses", "A"),
        ("squash", "D"),
        ("tomatoes", "D"),
    ]


def test_beds_with_no_plot_that_pass_alone_leave_the_plots_the_histogram_publishes(tmp_path):
    rows = _rows(SMALL_PLOT, nulls=12)
    result = _profile(tmp_path, rows, [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL], plot_null="exclude")
    assert _statuses(_entry(result, "yield_kg", "mean/1", "plot")) == [
        ("beans", "F"),
        ("herbs", "F"),
        ("roses", "A"),
        ("squash", "D"),
        ("tomatoes", "F"),
    ]


# The rule itself, over verdicts and a union that is checked as the groups' sizes add up.


def _verdicts(sizes: List[int]) -> List[disclosure.Verdict]:
    return [disclosure.check_group_count(size, RULE) for size in sizes]


def _complements(sizes: List[int], hidden: Optional[int] = None, held=None, union=None, size=None):
    """The rule over groups of *sizes* beds (and *hidden* beds in no group): the codes written."""

    def beds(positions):
        return sum(sizes[at] for at in positions)

    def alone(positions):
        return disclosure.check_group_count(beds(positions), RULE)

    def with_hidden(positions):
        return disclosure.check_group_count(beds(positions) + (hidden or 0), RULE)

    return _codes(
        disclosure.suppress_complements(
            _verdicts(sizes),
            union or with_hidden,
            size or alone,
            None if hidden is None else disclosure.check_group_count(hidden, RULE),
            held,
        )
    )


def _codes(verdicts) -> List[str]:
    return [verdict.status for verdict in verdicts]


def test_a_failing_group_takes_the_first_passing_group_in_order_as_its_complement():
    assert _complements([30, 3, 30, 30]) == ["D", "A", "F", "F"]


def test_complements_are_added_until_the_withheld_groups_together_pass():
    # 2 + 3 + 4 = 9 is still below the threshold, so the next group joins them
    assert _complements([2, 3, 4, 30, 30]) == ["A", "A", "A", "D", "F"]


def test_two_failing_groups_that_pass_together_need_no_complement():
    assert _complements([30, 6, 6, 30]) == ["F", "A", "A", "F"]


def test_a_lone_failing_group_is_withheld_with_one_group_even_when_it_passes_alone():
    # a union of one group would give it back exactly, so it is never the only one withheld
    sizes = [30, 12, 30]
    always = lambda positions: disclosure.PUBLISHED  # noqa: E731
    got = disclosure.suppress_complements(
        [disclosure.Verdict("A", "small"), *_verdicts(sizes)[1:]], always, always
    )
    assert _codes(got) == ["A", "D", "F"]


def test_the_hidden_group_is_no_cover_for_a_lone_withheld_group():
    # the groups' column count holds the groups alone: a small group beside twelve beds in no
    # group would be read back as that count less the published groups
    assert _complements([30, 3, 30], hidden=12) == ["D", "A", "F"]


def test_a_hidden_group_that_fails_alone_needs_two_complements():
    assert _complements([30, 30, 30], hidden=3) == ["D", "D", "F"]


def test_the_hidden_group_joins_the_union_for_the_checks_of_the_statistic():
    sizes = [30, 3, 30]
    seen = []

    def union(positions):
        seen.append(tuple(positions))
        return disclosure.PUBLISHED

    got = _complements(sizes, hidden=12, union=union)
    assert got == ["D", "A", "F"] and seen[0] == (0, 1)


def test_no_union_that_passes_withholds_every_group():
    never = lambda positions: disclosure.Verdict("A", "small")  # noqa: E731
    assert _complements([30, 3, 30], union=never) == ["D", "A", "D"]
    assert _complements([30, 3, 30], size=never) == ["D", "A", "D"]


def test_groups_that_all_pass_or_all_fail_are_unchanged():
    assert _complements([30, 30]) == ["F", "F"]
    assert _complements([3, 4]) == ["A", "A"]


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


def test_groups_another_count_withholds_start_withheld_and_are_never_complements():
    # the fourth is a level the histogram withholds: with the small group it makes two groups
    assert _complements([30, 30, 3, 30], held=[False, False, False, True]) == [
        "F",
        "F",
        "A",
        "D",
    ]


def test_groups_another_count_withholds_are_withheld_while_every_group_passes():
    # the second is a level the histogram withholds: its size is never published by a group,
    # and the first, in order, joins it so that the withheld groups number two
    assert _complements([30, 30, 30], held=[False, True, False]) == ["D", "D", "F"]


def test_no_group_is_held_when_none_is_withheld_and_every_group_passes():
    assert _complements([30, 30, 30], held=[False, False, False]) == ["F", "F", "F"]


def test_a_level_the_histogram_withholds_is_withheld_from_the_mean_while_every_plot_passes(
    tmp_path,
):
    # no bed grows in the roses plot: the zero cell and the cell after it are withheld by the
    # plots' histogram, and so is the squash plot's group in the mean, though its own checks pass
    rows = _rows({"beans": 20, "herbs": 20, "roses": 0, "squash": 20, "tomatoes": 20})
    result = _profile(tmp_path, rows, [MEAN, MEAN_BY_PLOT, PLOTS_BY_LEVEL])
    (counted,) = [
        each
        for each in result.document["tables"][EXPOSE]["columns"]["plot"]["statistics"]
        if each["definition"] == "levelHistogram/1"
    ]
    (group,) = counted["groups"]
    published = {
        level
        for level, status in zip(counted["levels"], group["cellStatus"], strict=True)
        if status == "F"
    }
    shown = {
        each["group"]: each["k"]
        for each in _entry(result, "yield_kg", "mean/1", "plot")["groups"]
        if each["status"] == "F"
    }
    assert shown and set(shown) <= published
    assert "squash" not in shown
    assert all(count == 20 for count in shown.values())
