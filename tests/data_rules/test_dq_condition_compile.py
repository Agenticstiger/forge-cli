# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``compile_rules`` on the dq rule type ``condition``: each rule becomes the same ``Rule`` an
invariant ``check`` makes (kind ``condition``, the dq path), with the share as the equal band of
violating percent, so ``judge_rules``, the dbt bridge and the ODCS mapper take it unchanged."""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any, Dict

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.data_rules import _compile
from fluid_build.data_rules._compile import Band, Rule, compile_rules
from fluid_build.data_rules._condition import (
    BAND_OPERATORS,
    band_value,
    violating_percent,
)

from ._condition_support import BOOKINGS, REFUND, VERSIONS, library, rules_of

pytestmark = pytest.mark.unit


def _row_only(**changes: Any) -> Dict[str, Any]:
    rule = {**copy.deepcopy(REFUND), **changes}
    return library(rules={BOOKINGS: [rule]})


def _only(contract: Dict[str, Any], dialect: str = "duckdb") -> Rule:
    [rule] = [r for r in compile_rules(contract, dialect=dialect) if r.kind == "condition"]
    return rule


def test_a_row_condition_is_one_executable_rule_with_its_dq_path() -> None:
    rule = _only(_row_only())
    assert rule.status == _compile.EXECUTABLE
    assert (rule.id, rule.kind, rule.expose) == ("refund_within_booking", "condition", BOOKINGS)
    assert rule.path == ("exposes", 0, "contract", "dq", "rules", 0)
    assert rule.dialect == "duckdb" and rule.counts is not None
    assert rule.severity == "error"
    assert rule.dimension == _compile.CONSISTENCY


@pytest.mark.parametrize(
    ("written", "read"),
    [
        ("At most one version per key.", "At most one version per key, on rows where"),
        ("At most one version per key", "At most one version per key, on rows where"),
        ("At most one version per key. ", "At most one version per key, on rows where"),
        ("Per key; one version,", "Per key; one version, on rows where"),
        ("Is it one per key?!", "Is it one per key, on rows where"),
        ("Per key.\n", "Per key, on rows where"),
    ],
)
def test_a_description_that_ends_in_a_stop_is_joined_to_the_when_without_a_double_stop(
    written: str, read: str
) -> None:
    rule = _only(_row_only(description=written, when="status = 'ACTIVE'"))
    assert rule.description.startswith(read)
    assert rule.description.endswith("status = 'ACTIVE'")
    assert not any(pair in rule.description for pair in (".,", ",,", ";,", ":,", "..", " ,"))


def test_an_invariant_description_with_a_when_keeps_its_trailing_stop() -> None:
    """The stop is stripped for a condition only: an invariant's exported text is the text the
    base wrote, byte for byte."""
    contract = _row_only()
    contract["exposes"][0]["contract"]["invariants"] = [
        {
            "id": "non_negative_minutes",
            "description": "Applies to U.S.",
            "check": "booked_minutes >= 0",
            "when": "status = 'ACTIVE'",
        }
    ]
    [inv] = [r for r in compile_rules(contract, dialect="duckdb") if r.kind == "check"]
    assert inv.description == "Applies to U.S., on rows where status = 'ACTIVE'"
    rule = _only(_row_only(description="Applies to U.S.", when="status = 'ACTIVE'"))
    assert rule.description == "Applies to U.S, on rows where status = 'ACTIVE'"


def test_the_default_share_is_every_covered_row() -> None:
    rule = _only(_row_only())
    assert rule.band == Band("mustBeLessOrEqualTo", 0, "percent", True)


@pytest.mark.parametrize(
    ("threshold", "operator", "band"),
    [
        (0.995, ">=", ("mustBeLessOrEqualTo", Decimal("0.5"))),
        (1.0, ">=", ("mustBeLessOrEqualTo", 0)),
        (1, ">=", ("mustBeLessOrEqualTo", 0)),
        (0.9, ">", ("mustBeLessThan", 10)),
        (0.5, "<=", ("mustBeGreaterOrEqualTo", 50)),
        (0.75, "<", ("mustBeGreaterThan", 25)),
        (0.8, "==", ("mustBe", 20)),
        (0, ">=", ("mustBeLessOrEqualTo", 100)),
        (0.3, ">=", ("mustBeLessOrEqualTo", 70)),
        (0.1, "<", ("mustBeGreaterThan", 90)),
        (0.123456789012345, ">=", ("mustBeLessOrEqualTo", Decimal("87.6543210987655"))),
    ],
)
def test_the_share_is_the_equal_band_of_violating_percent(
    threshold: float, operator: str, band: Any
) -> None:
    rule = _only(_row_only(threshold=threshold, operator=operator))
    assert rule.band is not None and rule.band.unit == "percent" and rule.band.vacuous is True
    assert rule.band.operator == band[0]
    assert Decimal(repr(rule.band.value)) == Decimal(str(band[1]))


def test_every_share_operator_has_a_band_operator() -> None:
    assert set(BAND_OPERATORS) == {">=", ">", "<=", "<", "=="}


@pytest.mark.parametrize("threshold", [0.995, 0.5, 0.123456789012345, 0.7, 0.01, 1e-15])
def test_the_band_value_is_exact_through_a_float(threshold: float) -> None:
    percent = violating_percent(threshold)
    assert percent is not None
    assert Decimal(repr(band_value(percent))) == percent.normalize()


def test_a_threshold_that_is_not_a_share_has_no_band() -> None:
    assert violating_percent(1.5) is None and violating_percent(-1) is None
    assert violating_percent(True) is None and violating_percent("1") is None
    assert violating_percent(float("nan")) is None


def test_the_sql_counts_covered_and_violating_rows_of_the_expose() -> None:
    rule = _only(_row_only())
    sql = rule.counts(lambda name: fs.sql_name("duckdb", name))
    assert sql.startswith('SELECT COUNT(*) AS "covered", COUNT(CASE WHEN (NOT ')
    assert 'FROM "room_bookings" AS "t"' in sql
    assert '"t"."refunded_minutes"' in sql and '"t"."booked_minutes"' in sql


def test_a_when_narrows_the_covered_rows() -> None:
    rule = _only(_row_only(when="status = 'ACTIVE'"))
    sql = rule.counts(lambda name: fs.sql_name("duckdb", name))
    assert "COUNT(CASE WHEN" in sql and "'ACTIVE'" in sql
    assert sql.index("'ACTIVE'") < sql.index("(NOT ")


def test_the_description_is_the_declared_one_or_the_check() -> None:
    assert _only(_row_only(description="Refunds stay within the booking.")).description == (
        "Refunds stay within the booking."
    )
    described = _only(_row_only()).description
    assert "refunded_minutes <= booked_minutes" in described and "holds" in described


def test_each_dialect_renders_the_rule() -> None:
    for dialect in fs.DIALECTS:
        rule = _only(_row_only(), dialect)
        assert rule.status == _compile.EXECUTABLE and rule.dialect == dialect
        sql = rule.counts(lambda name, d=dialect: fs.sql_name(d, name))
        assert "COUNT" in sql and "refunded_minutes" in sql


@pytest.mark.parametrize("dialect", fs.DIALECTS)
@pytest.mark.parametrize(
    "check",
    [
        "attendee_ok",
        "CASE WHEN booked_minutes > 0 THEN attendee_ok END",
        "booked_minutes >= refunded_minutes",
    ],
)
def test_a_null_result_of_the_check_is_counted_as_a_violation_in_every_dialect(
    dialect: str, check: str
) -> None:
    sql = _only(_row_only(check=check), dialect).counts(lambda name: fs.sql_name(dialect, name))
    # the violating arm negates a check that is never NULL: COALESCE(<check>, FALSE)
    assert "COUNT(CASE WHEN (NOT COALESCE(" in sql
    assert ", FALSE)) THEN 1 END)" in sql


@pytest.mark.parametrize("dialect", fs.DIALECTS)
@pytest.mark.parametrize(
    ("operator", "threshold", "empty"),
    [
        (">=", 0.995, "0"),
        (">", 1.0, "-1"),
        (">", 0.9, "0"),
        ("<=", 0.995, "0.5"),
        ("<", 0.995, "1.5"),
        ("<", 0.5, "51"),
        ("==", 0.995, "0.5"),
        ("==", 0.8, "20"),
    ],
)
def test_the_measure_of_a_rule_that_covers_no_row_is_a_value_that_meets_its_band(
    dialect: str, operator: str, threshold: float, empty: str
) -> None:
    rule = _only(_row_only(operator=operator, threshold=threshold), dialect)
    sql = rule.measure(lambda name: fs.sql_name(dialect, name))
    literal = f"BIGNUMERIC '{empty}'" if dialect == "bigquery" and "." in empty else empty
    assert f"CASE WHEN {fs.sql_name(dialect, 'covered')} = 0 THEN {literal} ELSE CAST(" in sql


def test_a_percent_band_that_is_not_vacuous_still_measures_zero_for_no_row() -> None:
    assert Band("mustBe", 0, "percent").empty_measure() == 0
    assert Band("mustBeGreaterThan", 10, "percent").empty_measure() == 0
    assert Band("mustBeGreaterThan", 10, "percent", vacuous=True).empty_measure() == 11


def test_the_bare_boolean_check_prints_exactly_per_dialect() -> None:
    for dialect in fs.DIALECTS:
        q = lambda name, d=dialect: fs.sql_name(d, name)  # noqa: E731
        sql = _only(_row_only(check="attendee_ok"), dialect).counts(q)
        assert f"(NOT COALESCE({q('t')}.{q('attendee_ok')}, FALSE))" in sql, dialect


def test_without_a_dialect_the_rule_is_written_for_the_binding() -> None:
    for platform, expected in (
        ("local", "duckdb"),
        ("gcp", "bigquery"),
        ("databricks", "databricks"),
    ):
        contract = library(platform, rules={BOOKINGS: [copy.deepcopy(REFUND)]})
        [rule] = [r for r in compile_rules(contract) if r.kind == "condition"]
        assert rule.dialect == expected, platform


def test_a_binding_with_no_dialect_gives_an_unsupported_rule() -> None:
    contract = library("aws", rules={BOOKINGS: [copy.deepcopy(REFUND)]})
    contract["exposes"][0]["binding"]["format"] = "s3_object"
    [rule] = [r for r in compile_rules(contract) if r.kind == "condition"]
    assert rule.status == _compile.UNSUPPORTED and rule.code == _compile.CODE_NO_DIALECT


def test_a_link_in_a_row_condition_joins_the_target() -> None:
    rule = _only(_row_only(check="room.capacity >= 2"))
    assert rule.status == _compile.EXECUTABLE and rule.reads == ("rooms",)
    sql = rule.counts(lambda name: fs.sql_name("duckdb", name))
    assert "LEFT JOIN" in sql and '"rooms"' in sql


def test_a_refused_condition_is_an_unsupported_rule_naming_the_validator() -> None:
    rule = _only(_row_only(check="no_such_column > 1"))
    assert rule.status == _compile.UNSUPPORTED and rule.code == _compile.CODE_REFUSED
    assert "the validator refuses it" in rule.reason
    assert rule.counts is None


@pytest.mark.parametrize(
    "change",
    [{"operator": "!="}, {"threshold": 2}, {"threshold": 1e-16}, {"operator": "="}],
)
def test_a_share_with_no_band_is_unsupported(change: Dict[str, Any]) -> None:
    rule = _only(_row_only(**change))
    assert rule.status == _compile.UNSUPPORTED
    assert rule.counts is None


def test_a_condition_without_a_check_is_unsupported_not_a_crash() -> None:
    contract = _row_only()
    del rules_of(contract)[0]["check"]
    rule = _only(contract)
    assert rule.status == _compile.UNSUPPORTED


def test_a_malformed_rule_never_crashes_the_compiler() -> None:
    contract = _row_only()
    rules_of(contract)[0].update(check=5, when=[1], threshold="x", group=7)
    assert _only(contract).status == _compile.UNSUPPORTED
    contract = _row_only()
    contract["exposes"][0]["contract"]["dq"]["rules"].append("a string")
    contract["exposes"][0]["contract"]["dq"]["rules"].append({"type": "condition"})
    kinds = [r.kind for r in compile_rules(contract, dialect="duckdb")]
    assert kinds.count("condition") == 2


def test_rules_of_other_types_and_invariants_are_untouched() -> None:
    contract = _row_only()
    rules_of(contract).append(
        {"id": "ids_set", "type": "completeness", "severity": "warn", "selector": "booking_id"}
    )
    contract["exposes"][0]["contract"]["invariants"] = [
        {"id": "positive", "check": "booked_minutes > 0"}
    ]
    kinds = [(r.kind, r.id) for r in compile_rules(contract, dialect="duckdb")]
    assert ("check", "positive") in kinds
    assert [k for k, _ in kinds].count("condition") == 1
    assert not any(i == "ids_set" for _, i in kinds)


def test_the_severity_is_the_dq_word() -> None:
    for word in ("info", "warn", "error", "critical"):
        assert _only(_row_only(severity=word)).severity == word


def test_a_hostile_id_is_kept_as_text_never_as_sql() -> None:
    hostile = 'x"; DROP TABLE room_bookings; --'
    rule = _only(_row_only(id=hostile))
    assert rule.status == _compile.UNSUPPORTED and rule.code == _compile.CODE_REFUSED
    assert rule.counts is None


def test_below_0_7_7_nothing_compiles() -> None:
    contract = _row_only()
    contract["fluidVersion"] = "0.7.6"
    assert compile_rules(contract, dialect="duckdb") == []


def test_two_conditions_may_share_a_name_across_exposes_with_distinct_keys() -> None:
    contract = library()
    rules_of(contract, VERSIONS)[0]["id"] = "bookings_do_not_overlap"
    rules = [r for r in compile_rules(contract, dialect="duckdb") if r.kind == "condition"]
    ids = [r.id for r in rules]
    assert ids.count("bookings_do_not_overlap") == 2
