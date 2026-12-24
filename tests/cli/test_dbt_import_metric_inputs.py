# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid import dbt`` imports no metric with another meaning than it has in dbt."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli.import_workflow.dbt import _attach_semantic_models
from fluid_build.cli.import_workflow.registry import ImportReport

pytestmark = pytest.mark.unit

MONTH = {"count": 1, "granularity": "month"}
WHERE = {"where_filters": [{"where_sql_template": "fee > 0"}]}
UNSET = {"offset_window": None, "offset_to_grain": None, "filter": None, "alias": None}


def _metric(name: str, kind: str, **params: Any) -> Dict[str, Any]:
    return {"name": name, "type": kind, "type_params": params}


def _derived(name: str, expr: str, *inputs: Dict[str, Any]) -> Dict[str, Any]:
    return _metric(name, "derived", expr=expr, metrics=list(inputs))


REV = _metric("rev", "simple", measure={"name": "fees", "filter": None, "alias": None})


def _import(*metrics: Dict[str, Any]) -> Any:
    """``(the metrics of the contract, the report)``."""
    manifest = {
        "semantic_models": {
            "semantic_model.library.loans": {
                "name": "loans",
                "depends_on": {"nodes": ["model.library.loans"]},
                "entities": [{"name": "loan_id", "type": "primary", "expr": "loan_id"}],
                "measures": [{"name": "fees", "agg": "sum", "expr": "fee"}],
            }
        },
        "metrics": {f"metric.library.{m['name']}": m for m in metrics},
    }
    expose: Dict[str, Any] = {"exposeId": "loans"}
    report = ImportReport()
    _attach_semantic_models(manifest, {"model.library.loans": expose}, report)
    return expose["semantics"].get("metrics"), report


def _left_out(name: str, *metrics: Dict[str, Any], said: str) -> Optional[List[str]]:
    found, report = _import(*metrics)
    names = [metric["name"] for metric in found or []]
    assert name not in names
    [line] = [line for line in report.unsupported if line.startswith(f"metric {name}: ")]
    assert said in line and "left out" in line
    assert not [line for line in report.mapped_one_to_one if line.startswith(f"metric.{name} ")]
    return names


@pytest.mark.parametrize(
    "setting, value",
    [
        ("offset_window", MONTH),
        ("offset_window", "1 month"),
        ("offset_to_grain", "month"),
        ("filter", WHERE),
        ("alias", "rev_prev"),
    ],
)
def test_a_derived_metric_with_a_changed_input_is_left_out(setting: str, value: Any) -> None:
    metric = _derived("last_month", "rev", {**UNSET, "name": "rev", setting: value})
    assert _left_out("last_month", REV, metric, said=f"'rev' with {setting}") == ["rev"]


def test_every_changed_input_is_named() -> None:
    growth = _derived(
        "growth",
        "rev - rev_prev",
        {"name": "rev", "filter": WHERE},
        {"name": "rev", "alias": "rev_prev", "offset_window": MONTH},
    )
    _left_out("growth", REV, growth, said="'rev' with filter; 'rev' with offset_window, alias")


@pytest.mark.parametrize(
    "changes", [{}, UNSET, {"alias": "rev"}, {"filter": {"where_filters": []}}]
)
def test_a_derived_metric_without_a_changed_input_is_imported_as_before(changes: Any) -> None:
    found, report = _import(REV, _derived("double", "rev * 2", {"name": "rev", **changes}))
    assert found[1] == {
        "name": "double",
        "type": "derived",
        "expr": "rev * 2",
        "inputMetrics": ["rev"],
    }
    assert not [line for line in report.unsupported if "double" in line]


def test_a_metric_that_reads_one_that_was_left_out_goes_too() -> None:
    found = _left_out(
        "report",
        REV,
        _derived("last_month", "rev", {"name": "rev", "offset_window": MONTH}),
        _derived("growth", "rev - last_month", {"name": "rev"}, {"name": "last_month"}),
        _derived("report", "rev + growth", {"name": "rev"}, {"name": "growth"}),
        said="its input 'growth' was not imported",
    )
    assert found == ["rev"]


@pytest.mark.parametrize("part", ["numerator", "denominator"])
def test_a_ratio_that_reads_a_metric_that_was_left_out_goes_too(part: str) -> None:
    """The measure of the same name would take the metric's place, without its filter."""
    fees = _metric("fees", "simple", measure={"name": "fees", "filter": WHERE})
    params = {"numerator": {"name": "rev"}, "denominator": {"name": "rev"}}
    params[part] = {"name": "fees"}
    share = _metric("share", "ratio", **params)
    double = _derived("double", "share * 2", {"name": "share"})
    assert _left_out("share", REV, fees, share, double, said="'fees' was not imported") == ["rev"]


def test_a_ratio_of_measures_is_imported_as_before() -> None:
    ratio = _metric("one", "ratio", numerator={"name": "fees"}, denominator={"name": "fees"})
    found, _ = _import(REV, ratio)
    assert [metric["name"] for metric in found] == ["rev", "one"]


def test_what_a_cumulative_metric_feeds_goes_with_it() -> None:
    total = _metric("running", "cumulative", measure={"name": "fees"})
    _left_out(
        "late",
        REV,
        total,
        _derived("late", "rev - running", {"name": "rev"}, {"name": "running"}),
        said="its input 'running' was not imported",
    )


@pytest.mark.parametrize("on_measure", [True, False])
def test_a_setting_for_days_without_rows_is_noted(on_measure: bool) -> None:
    settings = {"join_to_timespine": True, "fill_nulls_with": 0}
    measure = {"name": "fees", **(settings if on_measure else {})}
    metric = _metric("daily", "simple", measure=measure, **({} if on_measure else settings))
    found, report = _import(metric)
    assert [each["name"] for each in found] == ["daily"]
    [note] = [line for line in report.notes if line.startswith("metric daily: ")]
    assert "join_to_timespine, fill_nulls_with is not in the contract" in note


@pytest.mark.parametrize("setting, value", [("filter", WHERE), ("offset_window", MONTH)])
@pytest.mark.parametrize("part", ["numerator", "denominator"])
def test_a_ratio_with_a_changed_input_is_left_out(part: str, setting: str, value: Any) -> None:
    params = {"numerator": {"name": "fees"}, "denominator": {"name": "fees"}}
    params[part] = {"name": "fees", setting: value}
    _left_out("share", REV, _metric("share", "ratio", **params), said=f"'fees' with {setting}")


def test_a_simple_metric_with_a_filter_on_its_measure_is_left_out() -> None:
    metric = _metric("paid", "simple", measure={"name": "fees", "filter": WHERE})
    assert _left_out("paid", REV, metric, said="'fees' with filter") == ["rev"]


def test_a_contract_that_loses_its_only_metric_has_no_empty_list() -> None:
    found, _ = _import(_derived("alone", "rev", {"name": "rev", "offset_window": MONTH}))
    assert found is None
