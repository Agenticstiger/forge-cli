# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` reads the data metric functions a Snowflake table's quality rules ask for.

``snowflake_execute`` never reads back, so verify is the drift check: a missing, suspended or
different association fails the ``data_metric_functions`` dimension, and an expectation the data
violates now is a warning.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fluid_build.cli import _verify_snowflake_platform as platform

pytestmark = [pytest.mark.unit]

RELATION = '"SHELF_DB"."LENDING"."LOANS"'


def _expose(*rules: Dict[str, Any], fmt: str = "snowflake_table") -> Dict[str, Any]:
    return {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": fmt,
            "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
        },
        "contract": {
            "schema": [
                {"name": "MEMBER_ID", "type": "integer"},
                {"name": "STATUS", "type": "string"},
            ],
            "dq": {"rules": list(rules)},
        },
    }


COMPLETE = {
    "id": "member_known",
    "type": "completeness",
    "selector": "MEMBER_ID",
    "severity": "error",
}
UNIQUE = {"id": "one_card", "type": "uniqueness", "selector": "MEMBER_ID", "severity": "error"}
STATUS = {
    "id": "known_status",
    "type": "valid_values",
    "selector": "STATUS",
    "severity": "error",
    "description": "STATUS valid values: OUT, BACK.",
}
STATUS_LAMBDA = "\"STATUS\" IS NULL OR \"STATUS\" IN ('OUT', 'BACK')"


def _args(*columns: str, values: str = "") -> str:
    arguments: List[Dict[str, str]] = [{"domain": "COLUMN", "id": "1", "name": c} for c in columns]
    if values:
        arguments.append({"domain": "VALUES", "name": values})
    return json.dumps(arguments)


def _reference(metric: str, *columns: str, status: str = "STARTED", values: str = "") -> Tuple:
    return metric, _args(*columns, values=values), status


def _evaluated(
    metric: str, name: str, condition: str, *columns: str, violated: str = "FALSE", values: str = ""
) -> Tuple:
    return metric, name, condition, _args(*columns, values=values), violated


#: What a table holds when every rule of ``_expose(COMPLETE, UNIQUE)`` is attached.
ATTACHED = [_reference("NULL_COUNT", "MEMBER_ID"), _reference("DUPLICATE_PERCENT", "MEMBER_ID")]
EVALUATED = [
    _evaluated("NULL_COUNT", "MEMBER_KNOWN", "VALUE = 0", "MEMBER_ID"),
    _evaluated("DUPLICATE_PERCENT", "ONE_CARD", "VALUE = 0", "MEMBER_ID"),
]


class _Query:
    def __init__(
        self, references: List[Tuple], evaluated: Optional[List[Tuple]] = None, fail: bool = False
    ) -> None:
        self.references = references
        self.evaluated = evaluated or []
        self.fail = fail
        self.calls: List[Tuple[str, Any]] = []

    def __call__(self, sql: str, params: Any = None) -> Any:
        self.calls.append((sql, params))
        if self.fail:
            error = RuntimeError("secret text from the server")
            error.errno = 2003  # type: ignore[attr-defined]
            raise error
        if "DATA_METRIC_FUNCTION_REFERENCES" in sql:
            return self.references
        if "SYSTEM$EVALUATE_DATA_QUALITY_EXPECTATIONS" in sql:
            return self.evaluated
        raise AssertionError(sql)


def _dimension(query: _Query, expose: Dict[str, Any], contract: Any = None) -> Dict[str, Any]:
    found = platform.quality_dimension(query, expose, "SHELF_DB", "LENDING", "LOANS", contract)
    assert found is not None
    return found


def test_every_association_attached_as_the_contract_asks_passes() -> None:
    query = _Query(ATTACHED, EVALUATED)
    dimension = _dimension(query, _expose(COMPLETE, UNIQUE))
    assert dimension["status"] == "pass"
    assert dimension["expected"] == dimension["attached"] == 2
    sql, params = query.calls[0]
    assert sql.startswith(
        'SELECT METRIC_NAME, REF_ARGUMENTS, SCHEDULE_STATUS FROM TABLE("SHELF_DB".'
    )
    assert params == [RELATION]


def test_an_association_a_rebuild_dropped_fails() -> None:
    dimension = _dimension(_Query(ATTACHED[:1], EVALUATED[:1]), _expose(COMPLETE, UNIQUE))
    assert dimension["status"] == "fail"
    assert dimension["message"] == (
        "1 of 2 data metric function(s) the quality rules ask for are not attached: "
        "DUPLICATE_PERCENT on MEMBER_ID"
    )
    assert "fluid apply after the build" in dimension["fix"]


def test_a_suspended_association_fails() -> None:
    """Snowflake keeps an association it cannot run, and suspends it: attached, checking nothing."""
    status = "SUSPENDED_INSUFFICIENT_PRIVILEGE_TO_EXECUTE_DATA_METRIC_FUNCTION"
    query = _Query([_reference("NULL_COUNT", "MEMBER_ID", status=status)], EVALUATED[:1])
    dimension = _dimension(query, _expose(COMPLETE))
    assert dimension["status"] == "fail"
    assert dimension["message"] == (
        f"1 data metric function(s) are attached but suspended: NULL_COUNT on MEMBER_ID ({status})"
    )
    assert "EXECUTE DATA METRIC FUNCTION" in dimension["fix"]


def test_a_condition_the_contract_no_longer_asks_for_fails() -> None:
    """A threshold changed in the contract and not applied yet: the old bound is still there."""
    rule = {**COMPLETE, "threshold": 0.5}
    query = _Query(
        [_reference("NULL_PERCENT", "MEMBER_ID")],
        [_evaluated("NULL_PERCENT", "MEMBER_KNOWN", "VALUE <= 40", "MEMBER_ID")],
    )
    dimension = _dimension(query, _expose(rule))
    assert dimension["status"] == "fail"
    assert dimension["message"] == (
        "1 data metric function check(s) differ from the contract: NULL_PERCENT on MEMBER_ID "
        "holds expectation MEMBER_KNOWN with another condition than VALUE <= 50"
    )
    assert "VALUE <= 40" not in dimension["message"]
    assert "fluid apply" in dimension["fix"]


def test_a_missing_expectation_fails() -> None:
    dimension = _dimension(_Query(ATTACHED[:1], []), _expose(COMPLETE))
    assert dimension["status"] == "fail"
    assert "has no expectation MEMBER_KNOWN" in dimension["message"]


def test_another_value_list_fails() -> None:
    other = '"STATUS" IS NULL OR "STATUS" IN (\'OUT\')'
    query = _Query(
        [_reference("ACCEPTED_VALUES", "STATUS", values=other)],
        [_evaluated("ACCEPTED_VALUES", "KNOWN_STATUS", "VALUE = 0", "STATUS", values=other)],
    )
    dimension = _dimension(query, _expose(STATUS))
    assert dimension["status"] == "fail"
    assert "ACCEPTED_VALUES on STATUS checks other values" in dimension["message"]


def test_the_value_list_as_written_passes() -> None:
    query = _Query(
        [_reference("ACCEPTED_VALUES", "STATUS", values=STATUS_LAMBDA)],
        [
            _evaluated(
                "ACCEPTED_VALUES", "KNOWN_STATUS", "VALUE = 0", "STATUS", values=STATUS_LAMBDA
            )
        ],
    )
    assert _dimension(query, _expose(STATUS))["status"] == "pass"


def test_two_exposes_of_one_table_are_judged_as_attached() -> None:
    """The second expose's other list for the column is not attached (the plan says so), so it
    is not expected either; the first expose's list is."""
    first = _expose(STATUS)
    second = copy.deepcopy(first)
    second["exposeId"] = "loans_again"
    second["contract"]["dq"]["rules"] = [
        {**STATUS, "id": "other_status", "description": "STATUS valid values: LOST."}
    ]
    contract = {"exposes": [first, second]}
    query = _Query(
        [_reference("ACCEPTED_VALUES", "STATUS", values=STATUS_LAMBDA)],
        [
            _evaluated(
                "ACCEPTED_VALUES", "KNOWN_STATUS", "VALUE = 0", "STATUS", values=STATUS_LAMBDA
            )
        ],
    )
    assert _dimension(query, second, contract)["status"] == "pass"
    assert _dimension(query, first, contract)["status"] == "pass"


def test_a_rule_naming_an_unset_variable_is_not_checked_and_fails_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify may run without a variable apply had: the rule is skipped with a warning naming
    the variable, and the association apply attached for it fails nothing."""
    monkeypatch.delenv("LIBRARY_STATUS_COLUMN", raising=False)
    rule = {**STATUS, "selector": "{{ env.LIBRARY_STATUS_COLUMN }}"}
    query = _Query(
        ATTACHED[:1] + [_reference("ACCEPTED_VALUES", "STATUS", values=STATUS_LAMBDA)],
        EVALUATED[:1]
        + [
            _evaluated(
                "ACCEPTED_VALUES", "KNOWN_STATUS", "VALUE = 0", "STATUS", values=STATUS_LAMBDA
            )
        ],
    )
    dimension = _dimension(query, _expose(COMPLETE, rule))
    assert dimension["status"] == "warn"
    assert dimension["warnings"] == [
        "rule known_status was not checked: {{ env.LIBRARY_STATUS_COLUMN }} is not filled in here"
    ]
    assert dimension["not_checked"] == ["known_status"]


def test_a_value_list_after_a_rule_left_out_is_checked_for_presence_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The rule left out may have been the list apply attached first."""
    monkeypatch.delenv("LIBRARY_STATUS_LIST", raising=False)
    first = {
        **STATUS,
        "id": "first",
        "description": "STATUS valid values: {{ env.LIBRARY_STATUS_LIST }}.",
    }
    second = {**STATUS, "id": "second", "description": "STATUS valid values: LOST."}
    attached_list = "\"STATUS\" IS NULL OR \"STATUS\" IN ('OUT', 'BACK')"
    query = _Query(
        [_reference("ACCEPTED_VALUES", "STATUS", values=attached_list)],
        [_evaluated("ACCEPTED_VALUES", "FIRST", "VALUE = 0", "STATUS", values=attached_list)],
    )
    dimension = _dimension(query, _expose(first, second))
    assert dimension["status"] == "warn", dimension
    assert "rule first was not checked" in dimension["warnings"][0]


def test_rules_that_all_name_unset_variables_are_not_checked_without_a_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LIBRARY_MEMBER_COLUMN", raising=False)
    query = _Query([])
    rule = {**COMPLETE, "selector": "{{ env.LIBRARY_MEMBER_COLUMN }}"}
    dimension = _dimension(query, _expose(rule))
    assert dimension["status"] == "warn" and not query.calls
    assert "{{ env.LIBRARY_MEMBER_COLUMN }} is not filled in here" in dimension["warnings"][0]


def test_a_violated_expectation_warns() -> None:
    evaluated = [
        _evaluated("NULL_COUNT", "MEMBER_KNOWN", "VALUE = 0", "MEMBER_ID", violated="TRUE")
    ]
    dimension = _dimension(_Query(ATTACHED[:1], evaluated), _expose(COMPLETE))
    assert dimension["status"] == "warn"
    assert dimension["violated"] == ["MEMBER_KNOWN (NULL_COUNT)"]


def test_a_read_that_fails_is_not_checked_and_hides_nothing_else() -> None:
    """A warning, so what verify found of the table's own columns still shows."""
    dimension = _dimension(_Query([], fail=True), _expose(COMPLETE))
    assert dimension["status"] == "warn"
    assert dimension["message"] == (
        "could not read the data metric functions on LOANS (Snowflake error 2003), so they are "
        "not checked"
    )
    assert "secret text" not in str(dimension)
    result: Dict[str, Any] = {"status": "match", "severity": {"level": "INFO"}, "dimensions": {}}
    platform.merge_into(result, {platform.QUALITY_DIMENSION: dimension})
    assert result["status"] == "match" and "error" not in result


def test_a_rule_filled_in_from_the_environment_is_expected_as_apply_attaches_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify reads the contract as written; apply fills in ``{{ env.NAME }}`` first."""
    monkeypatch.setenv("LIBRARY_MEMBER_COLUMN", "MEMBER_ID")
    rule = {**COMPLETE, "selector": "{{ env.LIBRARY_MEMBER_COLUMN }}"}
    dimension = _dimension(_Query(ATTACHED[:1], EVALUATED[:1]), _expose(rule))
    assert dimension["status"] == "pass"


@pytest.mark.parametrize("fmt", ["snowflake_view", "iceberg"])
def test_a_relation_that_gets_none_has_no_dimension(fmt: str) -> None:
    query = _Query([])
    assert platform.quality_dimension(query, _expose(COMPLETE, fmt=fmt), "D", "S", "T") is None
    assert not query.calls


def test_a_table_with_no_mapped_rule_has_no_dimension() -> None:
    accuracy = {"id": "a", "type": "accuracy", "selector": "MEMBER_ID", "severity": "error"}
    assert platform.quality_dimension(_Query([]), _expose(accuracy), "D", "S", "T") is None


def test_for_expose_adds_the_dimension_and_a_failure_makes_a_mismatch() -> None:
    query = _Query([])
    found = platform.for_expose(query, _expose(COMPLETE), {}, "SHELF_DB", "LENDING", "LOANS")
    assert set(found) == {platform.QUALITY_DIMENSION}
    result: Dict[str, Any] = {"status": "match", "severity": {"level": "INFO"}, "dimensions": {}}
    platform.merge_into(result, found)
    assert result["status"] == "mismatch"
