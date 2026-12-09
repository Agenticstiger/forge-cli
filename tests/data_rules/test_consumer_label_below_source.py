# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` warns when a column's stated label sits below a column it derives from."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli.validate import _consumer_check, _consumer_findings
from fluid_build.data_rules import Finding
from fluid_build.schema_manager import ValidationResult
from tests.policy import _consumers

pytestmark = pytest.mark.unit


def _gym(
    source: str,
    stated: Optional[str],
    consumers: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The totals gym: ``club.dues_total`` sums ``dues.total``, which is twelve times
    ``dues.amount``. Both of those are labelled *source*; ``dues_total`` states *stated*, or
    nothing."""
    built = _consumers.with_dues_totals()
    built["consumers"] = (
        copy.deepcopy(_consumers.READERS) if consumers is None else copy.deepcopy(consumers)
    )
    for each in built["exposes"]:
        for column in each["contract"]["schema"]:
            if each["exposeId"] == "dues" and column["name"] in ("amount", "total"):
                column["sensitivity"] = source
            if each["exposeId"] == "club" and column["name"] == "dues_total":
                if stated is None:
                    column.pop("sensitivity", None)
                else:
                    column["sensitivity"] = stated
    return built


def _below(built: Dict[str, Any]) -> List[Finding]:
    return [each for each in _consumer_findings(built) if "derives from" in each.message]


def test_a_label_below_the_restricted_column_it_derives_from_draws_a_warning():
    found = _below(_gym("restricted", "internal"))
    assert [(each.severity, each.label) for each in found] == [("warning", "exposes[club]")]
    message = found[0].message
    assert "dues_total" in message and "'internal'" in message and "restricted" in message
    assert found[0].pointer.endswith("/sensitivity")


def test_the_warning_is_drawn_for_a_label_below_a_confidential_source_too():
    found = _below(_gym("confidential", "none"))
    assert [each.severity for each in found] == ["warning"]
    assert "'none'" in found[0].message and "confidential" in found[0].message


def test_a_label_equal_to_the_level_it_derives_from_draws_no_warning():
    assert _below(_gym("restricted", "restricted")) == []
    assert _below(_gym("confidential", "confidential")) == []


def test_a_label_above_the_level_it_derives_from_draws_no_warning():
    assert _below(_gym("confidential", "restricted")) == []


def test_a_column_that_states_no_label_is_not_named_here():
    assert _below(_gym("restricted", None)) == []


def test_the_warning_reaches_the_validation_result_as_a_warning_not_an_error():
    result = ValidationResult(True, [], [])
    _consumer_check(result, _gym("restricted", "internal"))
    assert any(
        "dues_total" in str(each) and "derives from" in str(each) for each in result.warnings
    )
    assert not any("derives from" in str(each) for each in result.errors)


def test_a_contract_whose_consumers_state_no_audience_or_clearance_draws_none():
    built = _gym("restricted", "internal", [{"name": "front_desk", "type": "application"}])
    assert _below(built) == []


def test_a_contract_below_0_7_7_draws_none():
    built = _gym("restricted", "internal")
    built["fluidVersion"] = "0.7.6"
    assert _below(built) == []


@pytest.mark.parametrize("stated", ["pii", "phi", "cleartext", "encrypted"])
def test_a_label_that_states_no_level_is_taken_as_none_and_draws_the_warning(stated):
    found = _below(_gym("restricted", stated))
    assert [each.severity for each in found] == ["warning"]
    assert "dues_total" in found[0].message and "restricted" in found[0].message


def test_a_consumer_cleared_below_the_source_is_refused_for_a_label_that_states_no_level():
    built = _gym(
        "restricted",
        "pii",
        [
            {
                "name": "partner",
                "type": "application",
                "audience": "external",
                "clearance": "internal",
                "exposeIds": ["club"],
            }
        ],
    )
    errors = [each for each in _consumer_findings(built) if each.severity == "error"]
    assert [each.label for each in errors] == ["consumers[partner]"]
    assert "no tier of it leaves the organisation" in errors[0].message
