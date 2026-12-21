# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every declared rule becomes exactly one dbt test: different rules stay, equal ones collapse.

The exporter (``exporters/dbt_tests.py``) and the engine's schema writer
(``engines/dbt/schema_yml.py``) route rules through one function
(``_test_mapping.partition_rules``) and merge them with a column's own constraints through another
(``merge_tests``), so both surfaces are checked here with the same rules.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.engines.dbt.schema_yml import _build_column_tests
from fluid_build.exporters.dbt_tests import render_dbt_tests

pytestmark = pytest.mark.unit

COLUMNS: List[Dict[str, Any]] = [
    {"name": "amount", "type": "INTEGER"},
    {"name": "ts", "type": "TIMESTAMP"},
    {"name": "ts2", "type": "TIMESTAMP"},
]


def _rule(rule_id: str, kind: str, selector: str, **fields: Any) -> Dict[str, Any]:
    return dict(fields, id=rule_id, type=kind, selector=selector)


def _bound(rule_id: str, operator: str, threshold: Any, column: str = "amount") -> Dict[str, Any]:
    return _rule(rule_id, "accuracy", column, operator=operator, threshold=threshold)


def _fresh(rule_id: str, selector: str, window: str = "PT6H") -> Dict[str, Any]:
    return _rule(rule_id, "freshness", selector, window=window)


def _rows(rule_id: str, threshold: Any) -> Dict[str, Any]:
    return _rule(rule_id, "anomaly_detection", "*", threshold=threshold)


def _args(tests: List[Any], name: str, key: str) -> List[Any]:
    """The ``key`` argument of each test called ``name``, in order."""
    return [t[name][key] for t in tests if isinstance(t, dict) and name in t]


EXPRESSION = "dbt_utils.expression_is_true"
RECENCY = "dbt_utils.recency"
ROW_COUNT = "dbt_expectations.expect_table_row_count_to_be_between"


def _exported(rules: List[Dict[str, Any]], columns: List[Dict[str, Any]] = COLUMNS) -> tuple:
    """``(tests by column, model tests)`` as the exporter writes them."""
    contract = {
        "fluidVersion": "0.7.1",
        "kind": "DataProduct",
        "id": "example.orders",
        "name": "orders",
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {"platform": "local", "format": "csv", "location": {"path": "o.csv"}},
                "contract": {"schema": columns, "dq": {"rules": rules}},
            }
        ],
    }
    body = "\n".join(line for line in render_dbt_tests(contract).splitlines() if line[:1] != "#")
    model = yaml.safe_load(body)["models"][0]
    by_column = {
        c["name"]: c.get("tests") or c.get("data_tests") or [] for c in model.get("columns", [])
    }
    return by_column, model.get("tests") or model.get("data_tests") or []


def _engine(rules: List[Dict[str, Any]], columns: List[Dict[str, Any]] = COLUMNS) -> tuple:
    """``(tests by column, model tests)`` as the engine's schema writer writes them."""
    written, model_tests = _build_column_tests([dict(c) for c in columns], rules)
    by_column = {c["name"]: c.get("tests") or c.get("data_tests") or [] for c in written}
    return by_column, model_tests


SURFACES = pytest.mark.parametrize("surface", [_exported, _engine], ids=["exporter", "engine"])


@SURFACES
def test_two_different_bounds_on_one_column_give_two_tests(surface: Any) -> None:
    by_column, _ = surface([_bound("lo", ">=", 0), _bound("hi", "<=", 100)])

    assert _args(by_column["amount"], EXPRESSION, "expression") == [">= 0", "<= 100"]


@SURFACES
def test_two_different_value_lists_on_one_column_give_two_tests(surface: Any) -> None:
    column = {"name": "status", "type": "STRING"}
    rules = [
        _rule("a", "valid_values", "status", values=["a", "b"]),
        _rule("b", "valid_values", "status", values=["b", "c"]),
    ]

    by_column, _ = surface(rules, [column])

    assert _args(by_column["status"], "accepted_values", "values") == [["a", "b"], ["b", "c"]]


@SURFACES
def test_two_equal_bounds_on_one_column_give_one_test(surface: Any) -> None:
    by_column, _ = surface([_bound("a", ">=", 0), _bound("b", ">=", 0)])

    assert _args(by_column["amount"], EXPRESSION, "expression") == [">= 0"]


@SURFACES
def test_two_equal_bounds_on_an_undeclared_column_give_one_test(surface: Any) -> None:
    by_column, _ = surface([_bound("a", ">=", 0, "ghost"), _bound("b", ">=", 0, "ghost")])

    assert _args(by_column["ghost"], EXPRESSION, "expression") == [">= 0"]


@SURFACES
def test_two_different_bounds_on_an_undeclared_column_give_two_tests(surface: Any) -> None:
    by_column, _ = surface([_bound("a", ">=", 0, "ghost"), _bound("b", "<=", 9, "ghost")])

    assert _args(by_column["ghost"], EXPRESSION, "expression") == [">= 0", "<= 9"]


@SURFACES
def test_two_equal_freshness_rules_give_one_recency_test(surface: Any) -> None:
    _, model_tests = surface([_fresh("a", "ts"), _fresh("b", "ts")])

    assert _args(model_tests, RECENCY, "field") == ["ts"]


@SURFACES
def test_two_freshness_rules_with_different_windows_give_two_tests(surface: Any) -> None:
    _, model_tests = surface([_fresh("a", "ts", "PT6H"), _fresh("b", "ts", "P1D")])

    assert _args(model_tests, RECENCY, "datepart") == ["hour", "day"]


@SURFACES
def test_two_freshness_rules_on_different_columns_give_two_tests(surface: Any) -> None:
    _, model_tests = surface([_fresh("a", "ts"), _fresh("b", "ts2")])

    assert _args(model_tests, RECENCY, "field") == ["ts", "ts2"]


@SURFACES
def test_a_freshness_rule_over_a_column_list_is_refused_with_a_named_test(surface: Any) -> None:
    _, model_tests = surface([_fresh("both", "ts,ts2")])

    assert not any(isinstance(t, dict) for t in model_tests)
    assert model_tests == ["fluid_freshness_columns_both"]


@SURFACES
def test_two_equal_row_count_rules_give_one_test(surface: Any) -> None:
    _, model_tests = surface([_rows("a", 100), _rows("b", 100)])

    assert _args(model_tests, ROW_COUNT, "min_value") == [100]


@SURFACES
def test_two_row_count_rules_with_different_floors_give_two_tests(surface: Any) -> None:
    _, model_tests = surface([_rows("a", 100), _rows("b", 200)])

    assert _args(model_tests, ROW_COUNT, "min_value") == [100, 200]


def test_no_rendered_test_list_holds_two_equal_entries() -> None:
    rules = [
        _bound("lo", ">=", 0),
        _bound("lo2", ">=", 0),
        _bound("hi", "<=", 100),
        _fresh("f1", "ts"),
        _fresh("f2", "ts"),
        _rows("r1", 5),
        _rows("r2", 5),
        _rule("c1", "completeness", "amount"),
        _rule("c2", "completeness", "amount"),
    ]
    for surface in (_exported, _engine):
        by_column, model_tests = surface(rules)
        for tests in (*by_column.values(), model_tests):
            assert len({repr(t) for t in tests}) == len(tests)


def test_a_rule_still_wins_over_the_column_constraint_that_names_the_same_test() -> None:
    column = {"name": "status", "type": "STRING", "enum": ["a", "b", "c"]}
    rule = _rule("v", "valid_values", "status", values=["a", "b"])

    for surface in (_exported, _engine):
        by_column, _ = surface([rule], [column])
        accepted = [t for t in by_column["status"] if isinstance(t, dict)]
        assert len(accepted) == 1
        assert accepted[0]["accepted_values"]["values"] == ["a", "b"]


def test_merge_tests_keeps_the_first_of_two_equal_rule_tests_and_a_key_clash_with_a_constraint() -> (
    None
):
    rule_tests = [{"t": {"x": 1}}, {"t": {"x": 1}}, {"t": {"x": 2}}]
    constraint_tests = [{"t": {"x": 3}}, {"other": {"y": 1}}]

    merged = tm.merge_tests(rule_tests, constraint_tests)

    assert merged == [{"t": {"x": 1}}, {"t": {"x": 2}}, {"other": {"y": 1}}]


def test_distinct_rules_render_as_each_does_alone() -> None:
    rules = [
        _bound("lo", ">=", 0),
        _fresh("f", "ts"),
        _rows("r", 5),
        _rule("c", "completeness", "amount"),
    ]
    together = _exported(rules)
    alone = [_exported([rule]) for rule in rules]

    assert together[0]["amount"] == [t for a in alone for t in a[0].get("amount", [])]
    assert together[1] == [t for a in alone for t in a[1]]
