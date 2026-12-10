# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``judge_rules`` on a dq rule of type ``condition``, run on DuckDB with rows that pass and rows
that fail: the covered and violating counts, the exact share against the threshold, NULL, nothing
covered, severity words and duplicate ids."""

from __future__ import annotations

import copy
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build import fluid_sql as fs  # noqa: E402

from ._condition_support import BOOKINGS, REFUND, VERSIONS, duck, library, rules_of  # noqa: E402

pytestmark = pytest.mark.unit


def _booking(n: int, booked: int = 60, refunded: int = 0, klass: str = "NONE") -> Dict[str, Any]:
    return {
        "booking_id": f"b{n}",
        "room_id": "ra",
        "booked_minutes": booked,
        "refunded_minutes": refunded,
        "refund_class": klass,
    }


def _judge(contract: Dict[str, Any], **tables: Any) -> Dict[str, Dict[str, Any]]:
    return fs.judge_rules(duck(**tables), contract, dialect="duckdb")


def _refund(**changes: Any) -> Dict[str, Any]:
    return library(rules={BOOKINGS: [{**copy.deepcopy(REFUND), **changes}]})


def _rows(good: int, bad: int) -> List[Dict[str, Any]]:
    rows = [_booking(i) for i in range(good)]
    rows += [_booking(good + i, booked=30, refunded=45, klass="PARTIAL") for i in range(bad)]
    return rows


def test_a_passing_row_rule_counts_every_row_covered_and_none_violating() -> None:
    verdict = _judge(_refund(), bookings=_rows(5, 0))["refund_within_booking"]
    assert verdict == {"covered": 5, "violating": 0, "holds": True}


def test_a_failing_row_rule_counts_the_violating_rows() -> None:
    verdict = _judge(_refund(), bookings=_rows(998, 2))["refund_within_booking"]
    assert verdict == {"covered": 1000, "violating": 2, "holds": False}


def test_the_second_conjunct_is_judged_too() -> None:
    rows = [_booking(1, refunded=10, klass="NONE")]  # refunded with class NONE
    verdict = _judge(_refund(), bookings=rows)["refund_within_booking"]
    assert (verdict["covered"], verdict["violating"], verdict["holds"]) == (1, 1, False)


def test_a_threshold_of_0_995_tolerates_exactly_half_a_percent() -> None:
    rule = {"threshold": 0.995}
    assert _judge(_refund(**rule), bookings=_rows(995, 5))["refund_within_booking"]["holds"]
    assert not _judge(_refund(**rule), bookings=_rows(994, 6))["refund_within_booking"]["holds"]


def test_a_threshold_of_1_0_tolerates_no_violation() -> None:
    assert _judge(_refund(threshold=1.0), bookings=_rows(999, 0))["refund_within_booking"]["holds"]
    assert not _judge(_refund(threshold=1.0), bookings=_rows(999, 1))["refund_within_booking"][
        "holds"
    ]


@pytest.mark.parametrize(
    ("operator", "threshold", "good", "bad", "holds"),
    [
        (">=", 0.9, 9, 1, True),
        (">=", 0.9, 8, 2, False),
        (">", 0.9, 9, 1, False),
        (">", 0.9, 19, 1, True),
        ("<=", 0.5, 5, 5, True),
        ("<=", 0.5, 6, 4, False),
        ("<", 0.5, 5, 5, False),
        ("<", 0.5, 4, 6, True),
        ("==", 0.8, 8, 2, True),
        ("==", 0.8, 9, 1, False),
        ("==", 0.8, 7, 3, False),
        ("==", 1.0, 5, 0, True),
        ("==", 0, 0, 5, True),
        ("==", 0, 1, 4, False),
    ],
)
def test_each_share_operator_compares_the_satisfied_share_exactly(
    operator: str, threshold: float, good: int, bad: int, holds: bool
) -> None:
    verdict = _judge(_refund(operator=operator, threshold=threshold), bookings=_rows(good, bad))
    assert verdict["refund_within_booking"]["holds"] is holds


@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "=="])
@pytest.mark.parametrize("threshold", [0, 0.5, 0.995, 1.0])
def test_a_rule_that_covers_no_row_holds_whatever_its_share(
    operator: str, threshold: float
) -> None:
    contract = _refund(operator=operator, threshold=threshold, when="status = 'NO_SUCH_STATUS'")
    verdict = _judge(contract, bookings=_rows(3, 3))["refund_within_booking"]
    assert verdict == {"covered": 0, "violating": 0, "holds": True}


@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "=="])
def test_a_rule_over_an_empty_table_holds(operator: str) -> None:
    verdict = _judge(_refund(operator=operator, threshold=0.7), bookings=[])
    assert verdict["refund_within_booking"] == {"covered": 0, "violating": 0, "holds": True}


_BAND_HOLDS: Dict[str, Callable[[Decimal, Decimal], bool]] = {
    "mustBe": lambda value, bound: value == bound,
    "mustBeLessThan": lambda value, bound: value < bound,
    "mustBeLessOrEqualTo": lambda value, bound: value <= bound,
    "mustBeGreaterThan": lambda value, bound: value > bound,
    "mustBeGreaterOrEqualTo": lambda value, bound: value >= bound,
}


@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "=="])
@pytest.mark.parametrize("threshold", [0, 0.2, 0.5, 0.8, 1.0])
@pytest.mark.parametrize(("good", "bad"), [(0, 0), (5, 0), (4, 1), (1, 1), (0, 4)])
@pytest.mark.parametrize("when", [None, "status = 'NO_SUCH_STATUS'"])
def test_the_measure_meets_the_band_exactly_when_the_rule_holds(
    operator: str, threshold: float, good: int, bad: int, when: Optional[str]
) -> None:
    """What an ODCS consumer computes (the measure compared with the band) is the verdict,
    for a table with no row, a rule that covers no row, and a share on either side."""
    changes: Dict[str, Any] = {"operator": operator, "threshold": threshold}
    if when is not None:
        changes["when"] = when
    contract = _refund(**changes)
    rows = _rows(good, bad)
    verdict = _judge(contract, bookings=rows)["refund_within_booking"]
    [rule] = [r for r in fs.compile_rules(contract, dialect="duckdb") if r.kind == "condition"]
    assert rule.band is not None
    con = duck(bookings=rows)
    table = lambda n: fs.sql_name("duckdb", n)  # noqa: E731
    measured = Decimal(str(con.execute(rule.measure(table)).fetchone()[0]))
    bound = Decimal(repr(rule.band.value))
    assert _BAND_HOLDS[rule.band.operator](measured, bound) is verdict["holds"], (measured, bound)
    # the check the masking commands run on the source and on the distorted records
    from fluid_build.distortion._apply import measure_rule

    assert measure_rule(con, rule, table) is verdict["holds"]


def test_a_null_compared_value_is_covered_and_violates() -> None:
    rows = [_booking(1), {**_booking(2), "refunded_minutes": None}]
    verdict = _judge(_refund(), bookings=rows)["refund_within_booking"]
    assert (verdict["covered"], verdict["violating"], verdict["holds"]) == (2, 1, False)


def test_a_when_leaves_the_null_rows_out() -> None:
    rows = [_booking(1), {**_booking(2), "refunded_minutes": None}]
    contract = _refund(when="refunded_minutes IS NOT NULL")
    verdict = _judge(contract, bookings=rows)["refund_within_booking"]
    assert (verdict["covered"], verdict["violating"], verdict["holds"]) == (1, 0, True)


def test_a_check_that_is_null_for_every_row_violates_every_row() -> None:
    contract = _refund(check="booked_minutes > refunded_minutes", threshold=0.5)
    rows = [{**_booking(i), "refunded_minutes": None} for i in range(4)]
    verdict = _judge(contract, bookings=rows)["refund_within_booking"]
    assert (verdict["covered"], verdict["violating"], verdict["holds"]) == (4, 4, False)


def test_a_link_in_a_row_rule_reads_the_target_row() -> None:
    contract = _refund(check="room.capacity >= 4")
    rooms = [{"room_id": "ra", "capacity": 6}, {"room_id": "rb", "capacity": 2}]
    rows = [_booking(1), {**_booking(2), "room_id": "rb"}, {**_booking(3), "room_id": "rz"}]
    verdict = _judge(contract, bookings=rows, rooms=rooms)["refund_within_booking"]
    # room rb is too small; room rz has no room row (NULL violates)
    assert (verdict["covered"], verdict["violating"], verdict["holds"]) == (3, 2, False)


@pytest.mark.parametrize("word", ["info", "warn", "error", "critical"])
def test_the_rule_carries_the_severity_word_it_declares(word: str) -> None:
    from fluid_build.providers import quality_invariants as qi

    rules = qi.declared_rules(_refund(severity=word))
    assert [r.severity for r in rules if r.kind == "condition"] == [word]


def test_two_conditions_with_one_id_in_one_expose_are_not_judged() -> None:
    rule = copy.deepcopy(REFUND)
    contract = library(rules={BOOKINGS: [rule, copy.deepcopy(rule)]})
    verdict = _judge(contract, bookings=_rows(2, 0))
    key = f"{BOOKINGS}:refund_within_booking"
    assert verdict[key]["skipped"] == "duplicate-id" and verdict[key]["holds"] is None


def test_the_same_id_in_two_exposes_is_keyed_by_the_expose() -> None:
    first = copy.deepcopy(REFUND)
    second = {**copy.deepcopy(REFUND), "check": "version_no >= 0"}
    contract = library(rules={BOOKINGS: [first], VERSIONS: [second]})
    result = _judge(contract, bookings=_rows(1, 0), versions=[{"doc_key": "d", "version_no": 1}])
    assert set(result) == {f"{BOOKINGS}:refund_within_booking", f"{VERSIONS}:refund_within_booking"}


def test_a_refused_condition_is_skipped_never_judged() -> None:
    verdict = _judge(_refund(check="no_such_column > 1"), bookings=_rows(1, 0))
    assert verdict["refund_within_booking"]["skipped"] == "refused-by-validator"


def test_a_hostile_id_never_reaches_the_sql() -> None:
    hostile = 'x"; DROP TABLE room_bookings; --'
    con = duck(bookings=_rows(2, 0))
    verdict = fs.judge_rules(con, _refund(id=hostile), dialect="duckdb")
    assert verdict[hostile]["skipped"] == "refused-by-validator"
    assert con.execute('SELECT COUNT(*) FROM "room_bookings"').fetchone()[0] == 2


def test_a_timestamp_row_rule_runs_too() -> None:
    contract = _refund(check="booked_to > booked_from")
    rows = [
        {
            **_booking(1),
            "booked_from": datetime(2026, 1, 1, 9),
            "booked_to": datetime(2026, 1, 1, 10),
        },
        {
            **_booking(2),
            "booked_from": datetime(2026, 1, 1, 9),
            "booked_to": datetime(2026, 1, 1, 9),
        },
    ]
    verdict = _judge(contract, bookings=rows)["refund_within_booking"]
    assert (verdict["covered"], verdict["violating"]) == (2, 1)


def test_the_rule_in_every_dialect_returns_three_columns() -> None:
    for dialect in fs.DIALECTS:
        [rule] = [r for r in fs.compile_rules(_refund(), dialect=dialect) if r.kind == "condition"]
        sql = rule.measure(lambda name, d=dialect: fs.sql_name(d, name))
        assert sql.startswith("SELECT"), dialect


# -- a NULL result of the check is a violation ----------------------------------------------------

_NULLABLE_CHECKS = [
    "attendee_ok",
    "CASE WHEN booked_minutes > 0 THEN attendee_ok END",
    "booked_minutes >= refunded_minutes",
    "refunded_minutes <= booked_minutes AND attendee_ok",
]


def _true_null_false() -> List[Dict[str, Any]]:
    """Three covered rows: each check is TRUE for the first, NULL for the second and FALSE for
    the third (a boolean column, a CASE and comparisons of a nullable column all read them)."""
    return [
        {**_booking(1), "attendee_ok": True, "refunded_minutes": 10},
        {**_booking(2), "attendee_ok": None, "refunded_minutes": None},
        {**_booking(3), "attendee_ok": False, "refunded_minutes": 100},
    ]


@pytest.mark.parametrize("check", _NULLABLE_CHECKS)
def test_a_check_that_is_null_for_a_row_violates_it_like_false(check: str) -> None:
    verdict = _judge(_refund(check=check), bookings=_true_null_false())["refund_within_booking"]
    assert verdict == {"covered": 3, "violating": 2, "holds": False}


@pytest.mark.parametrize("check", _NULLABLE_CHECKS)
@pytest.mark.parametrize(
    ("operator", "threshold", "holds"),
    [(">=", 0.3, True), (">=", 0.5, False), (">", 0.34, False), ("==", 0.34, False)],
)
def test_the_satisfied_share_of_a_null_check_counts_only_the_true_rows(
    check: str, operator: str, threshold: float, holds: bool
) -> None:
    contract = _refund(check=check, operator=operator, threshold=threshold)
    verdict = _judge(contract, bookings=_true_null_false())["refund_within_booking"]
    assert verdict["holds"] is holds
