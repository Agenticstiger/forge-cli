# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""SodaCL export of ``valid_values`` rules from the column's own declarations, and of
multi-column selectors."""

from __future__ import annotations

import pytest
import yaml

from fluid_build.exporters.sodacl import _convert_dq_rule, render_sodacl_document

COLUMNS = [
    {"name": "status", "validationRules": [{"type": "enum", "constraint": "A | B"}]},
    {"name": "code", "validationRules": [{"type": "regex", "constraint": "^x$"}]},
    {"name": "pct", "validationRules": [{"type": "range", "constraint": ">= 0 and <= 100"}]},
    {"name": "pos", "validationRules": [{"type": "range", "constraint": "> 0"}]},
    {"name": "site", "labels": {"references": "acme.sites.site_id"}},
    {"name": "tier", "validationRules": [{"type": "enum", "constraint": "P | Q"}]},
]


def render(rules):
    contract = {
        "exposes": [
            {
                "id": "e1",
                "binding": {
                    "platform": "databricks",
                    "location": {"database": "c", "schema": "s", "table": "t"},
                },
                "contract": {"schema": COLUMNS, "dq": {"rules": rules}},
            }
        ]
    }
    result = render_sodacl_document(contract)
    checks = (yaml.safe_load(result.text) or {}).get("checks for t", [])
    return result, checks


def valid_values(rule_id, selector, **extra):
    return {"id": rule_id, "type": "valid_values", "selector": selector, **extra}


def test_enum_becomes_valid_values():
    result, checks = render([valid_values("r", "status")])
    assert checks == [{"invalid_count(status) = 0": {"valid values": ["A", "B"]}}]
    assert result.mapped == ["e1.r"]


def test_regex_becomes_valid_regex():
    _, checks = render([valid_values("r", "code")])
    assert checks == [{"invalid_count(code) = 0": {"valid regex": "^x$"}}]


def test_inclusive_range_becomes_valid_min_and_max():
    _, checks = render([valid_values("r", "pct")])
    assert checks == [{"invalid_count(pct) = 0": {"valid min": 0, "valid max": 100}}]


def test_strict_bound_is_unmapped_naming_the_bound():
    result, checks = render([valid_values("r", "pos")])
    assert checks == [] and result.mapped == []
    (rule,) = result.unmapped
    assert rule.rule_id == "r" and "> 0" in rule.reason


def test_reference_column_is_unmapped_naming_the_product():
    result, checks = render([valid_values("r", "site")])
    assert checks == []
    (rule,) = result.unmapped
    assert "acme.sites" in rule.reason


def test_rule_description_list_wins_over_the_column_enum():
    _, checks = render([valid_values("r", "tier", description="tier valid values: X, Y.")])
    assert checks == [{"invalid_count(tier) = 0": {"valid values": ["X", "Y"]}}]


def test_multi_column_completeness_is_one_check_per_column_and_mapped():
    result, checks = render([{"id": "c", "type": "completeness", "selector": "a,b"}])
    assert checks == ["missing_count(a) = 0", "missing_count(b) = 0"]
    assert result.mapped == ["e1.c"] and result.unmapped == []


def test_multi_column_uniqueness_with_an_undeclared_column_is_unmapped():
    # A list is one key now (``duplicate_count(a, b)``); columns the schema lacks are refused.
    result, checks = render([{"id": "u", "type": "uniqueness", "selector": "a,b"}])
    assert checks == [] and result.mapped == []
    (rule,) = result.unmapped
    assert "does not declare" in rule.reason


BOUND_COLUMNS = [
    {"name": "a", "type": "INTEGER"},
    {"name": "b", "type": "DECIMAL(10,2)"},
    {"name": "zone", "type": "STRING"},
]


@pytest.mark.parametrize("selector", ["a,b", "a,"])
def test_a_multi_column_anomaly_rule_is_unmapped_as_a_column_list(selector):
    checks, reason = _convert_dq_rule(
        {"selector": selector, "threshold": 1}, "anomaly_detection", BOUND_COLUMNS
    )
    assert checks == []
    assert "column list" in reason


def test_a_multi_column_accuracy_rule_lowers_one_bound_per_numeric_column():
    checks, reason = _convert_dq_rule(
        {"selector": "a,b", "threshold": 1, "operator": ">="}, "accuracy", BOUND_COLUMNS
    )
    assert reason == ""
    assert len(checks) == 2
    assert "min(a) >= 1" in str(checks[0])
    assert "min(b) >= 1" in str(checks[1])


@pytest.mark.parametrize("selector", ["zone", "a,zone"])
def test_an_accuracy_rule_over_a_text_column_is_unmapped_naming_it(selector):
    checks, reason = _convert_dq_rule(
        {"selector": selector, "threshold": 1}, "accuracy", BOUND_COLUMNS
    )
    assert checks == []
    assert "zone" in reason and "text" in reason


def test_a_single_numeric_anomaly_column_still_lowers_to_a_bound():
    checks, reason = _convert_dq_rule(
        {"selector": "a", "threshold": 1, "operator": ">="}, "anomaly_detection", BOUND_COLUMNS
    )
    assert reason == ""
    assert len(checks) == 1
    assert "min(a) >= 1" in str(checks[0])


def test_an_accuracy_list_with_a_hostile_part_is_unmapped():
    checks, reason = _convert_dq_rule(
        {"selector": "a b,c", "threshold": 1}, "accuracy", BOUND_COLUMNS
    )
    assert checks == []
    assert reason


def test_an_accuracy_rule_over_an_undeclared_column_still_lowers():
    checks, reason = _convert_dq_rule(
        {"selector": "ghost", "threshold": 1, "operator": ">="}, "accuracy", BOUND_COLUMNS
    )
    assert reason == ""
    assert len(checks) == 1
    assert "min(ghost) >= 1" in str(checks[0])
