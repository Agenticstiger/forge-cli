# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dq condition with a ``group``: judged on DuckDB with rows that pass and rows that fail (NULL
keys and order columns, ties, a long range over several later ones, touching ranges, nothing
covered), every summary function against an oracle written in Python, one render snapshot per
dialect, and the injection rows: no text of the contract reaches the SQL but as a quoted,
validated identifier or a printed tree."""

from __future__ import annotations

import copy
import itertools
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from fluid_build import fluid_sql as fs  # noqa: E402
from fluid_build.data_rules import _compile  # noqa: E402
from fluid_build.data_rules._model import build  # noqa: E402

from ._condition_support import (  # noqa: E402
    BOOKINGS,
    ONE_CURRENT,
    OVERLAP,
    VERSIONS,
    duck,
    library,
    rules_of,
)

pytestmark = pytest.mark.unit


def at(hour: int, day: int = 1) -> datetime:
    return datetime(2026, 3, day, hour)


def booking(n: int, room: Optional[str], start: Any, end: Any, **more: Any) -> Dict[str, Any]:
    return {
        "booking_id": f"b{n}",
        "room_id": room,
        "booked_from": start,
        "booked_to": end,
        "status": "ACTIVE",
        **more,
    }


def version(key: Optional[str], status: str, current: Optional[bool], n: int = 1) -> Dict[str, Any]:
    return {"doc_key": key, "status": status, "is_current": current, "version_no": n}


def overlap_contract(**changes: Any) -> Dict[str, Any]:
    return library(rules={BOOKINGS: [{**copy.deepcopy(OVERLAP), **changes}]})


def judge(contract: Dict[str, Any], rule_id: str, **tables: Any) -> Dict[str, Any]:
    return fs.judge_rules(duck(**tables), contract, dialect="duckdb")[rule_id]


def counts(verdict: Dict[str, Any]) -> tuple:
    return (verdict["covered"], verdict["violating"], verdict["holds"])


# -- the overlap rule ----------------------------------------------------------------------


def test_bookings_that_follow_each_other_pass() -> None:
    rows = [booking(1, "r1", at(9), at(10)), booking(2, "r1", at(11), at(12))]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (2, 0, True)


def test_touching_ranges_pass() -> None:
    rows = [booking(1, "r1", at(9), at(10)), booking(2, "r1", at(10), at(11))]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (2, 0, True)


def test_ranges_that_overlap_fail_the_later_one() -> None:
    rows = [booking(1, "r1", at(9), at(11)), booking(2, "r1", at(10), at(12))]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (2, 1, False)


def test_a_range_that_covers_several_later_ranges_fails_each_of_them() -> None:
    rows = [
        booking(1, "r1", at(9), at(17)),
        booking(2, "r1", at(10), at(11)),
        booking(3, "r1", at(12), at(13)),
        booking(4, "r1", at(18), at(19)),
    ]
    # b2 and b3 both start before the running maximum end (17): not only the next row is seen
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (4, 2, False)


def test_rooms_do_not_see_each_other() -> None:
    rows = [booking(1, "r1", at(9), at(11)), booking(2, "r2", at(10), at(12))]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (2, 0, True)


def test_a_row_with_a_null_key_is_in_no_group_and_is_not_judged() -> None:
    rows = [
        booking(1, "r1", at(9), at(11)),
        booking(2, None, at(10), at(12)),
        booking(3, None, at(10), at(12)),
    ]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (1, 0, True)


@pytest.mark.parametrize("missing", ["booked_from", "booked_to"])
def test_a_row_with_a_null_order_column_is_in_no_group(missing: str) -> None:
    rows = [booking(1, "r1", at(9), at(11)), booking(2, "r1", at(10), at(12))]
    rows[1][missing] = None
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (1, 0, True)


def test_rows_tied_on_every_order_column_come_in_either_order_and_one_of_them_fails() -> None:
    rows = [booking(1, "r1", at(9), at(11)), booking(2, "r1", at(9), at(11))]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (2, 1, False)


def test_a_total_order_makes_the_verdict_repeatable() -> None:
    rows = [booking(i, "r1", at(9), at(9 + i)) for i in range(1, 6)]
    verdicts = {counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) for _ in range(5)}
    assert verdicts == {(5, 4, False)}


# -- the second order column decides ties of the first ----------------------------------------

#: Each booking must end no earlier than every booking that starts before it, or with it and
#: ends sooner: a verdict that reads the rows in order, where rows tied on ``booked_from`` are
#: put in order by ``booked_to``. Without that second order column the verdict follows the order
#: of the rows in the file.
NESTED_ENDS = {
    "id": "ends_follow_starts",
    "type": "condition",
    "severity": "error",
    "group": {
        "by": ["room_id"],
        "orderBy": ["booked_from", "booked_to"],
        "summaries": {"latest_end": {"function": "max", "column": "booked_to", "rows": "before"}},
    },
    "check": "latest_end IS NULL OR booked_to >= latest_end",
}


def nested_contract() -> Dict[str, Any]:
    return library(rules={BOOKINGS: [copy.deepcopy(NESTED_ENDS)]})


@pytest.mark.parametrize("ends", list(itertools.permutations([10, 11, 12])))
def test_rows_tied_on_the_first_order_column_are_ordered_by_the_second_in_any_file_order(
    ends: Any,
) -> None:
    """Three bookings start together and end at 10, 11 and 12: in (start, end) order each ends
    no earlier than the ones before it, whatever order the file lists them in. The permutations
    include the file order that is the reverse of that order."""
    rows = [booking(i, "ra", at(9), at(end)) for i, end in enumerate(ends, 1)]
    verdict = judge(nested_contract(), NESTED_ENDS["id"], bookings=rows)
    assert counts(verdict) == (3, 0, True)


def test_the_second_order_column_alone_makes_the_verdict_deterministic() -> None:
    # tied on booked_from; the longer booking is first in the file
    reversed_file = [booking(1, "ra", at(9), at(12)), booking(2, "ra", at(9), at(10))]
    in_order = list(reversed(reversed_file))
    for rows in (reversed_file, in_order):
        assert counts(judge(nested_contract(), NESTED_ENDS["id"], bookings=rows)) == (2, 0, True)


def test_a_booking_that_ends_before_an_earlier_starting_one_still_fails() -> None:
    rows = [booking(1, "ra", at(8), at(12)), booking(2, "ra", at(9), at(10))]
    assert counts(judge(nested_contract(), NESTED_ENDS["id"], bookings=rows)) == (2, 1, False)


COUNTED = {"by": ["room_id"], "summaries": {"n": {"function": "count"}}}


def _flags() -> List[Dict[str, Any]]:
    flags = [True, None, False]
    return [booking(i + 1, "ra", at(9 + i), at(10 + i), attendee_ok=f) for i, f in enumerate(flags)]


@pytest.mark.parametrize(
    "check",
    ["attendee_ok", "CASE WHEN n > 0 THEN attendee_ok END", "n >= 1 AND attendee_ok"],
)
def test_a_group_check_that_is_null_for_a_row_violates_it_like_false(check: str) -> None:
    contract = overlap_contract(group=COUNTED, check=check)
    assert counts(judge(contract, OVERLAP["id"], bookings=_flags())) == (3, 2, False)


def test_a_group_check_that_compares_a_null_summary_violates_the_row() -> None:
    # the first row of a room has no earlier row: its summary is NULL, the comparison is NULL
    contract = overlap_contract(check="booked_from >= earlier_end")
    rows = [booking(i, "ra", at(8 + i), at(9 + i)) for i in range(1, 4)]
    assert counts(judge(contract, OVERLAP["id"], bookings=rows)) == (3, 1, False)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
@pytest.mark.parametrize("check", ["attendee_ok", "booked_from >= earlier_end"])
def test_a_null_result_of_a_group_check_is_counted_as_a_violation_in_every_dialect(
    dialect: str, check: str
) -> None:
    contract = overlap_contract(check=check)
    [rule] = [r for r in fs.compile_rules(contract, dialect=dialect) if r.kind == "condition"]
    sql = rule.counts(lambda name: fs.sql_name(dialect, name))
    assert "COUNT(CASE WHEN (NOT COALESCE(" in sql
    assert ", FALSE)) THEN 1 END)" in sql


@pytest.mark.parametrize("undeclared", ["earlier_end", "EARLIER_END", "Earlier_End"])
def test_an_undeclared_column_named_like_a_summary_does_not_reach_the_rule(
    undeclared: str,
) -> None:
    rows = [booking(1, "ra", at(9), at(12)), booking(2, "ra", at(10), at(11))]
    for fill in ("NULL", "TIMESTAMP '2000-01-01'"):
        con = duck(bookings=rows)
        con.execute(f'ALTER TABLE "room_bookings" ADD COLUMN "{undeclared}" TIMESTAMP')
        con.execute(f'UPDATE "room_bookings" SET "{undeclared}" = {fill}')
        verdict = fs.judge_rules(con, overlap_contract(), dialect="duckdb")[OVERLAP["id"]]
        assert counts(verdict) == (2, 1, False), fill


def test_an_undeclared_column_named_like_another_summary_does_not_reach_the_rule() -> None:
    rows = [booking(1, "ra", at(9), at(12)), booking(2, "ra", at(10), at(11))]
    con = duck(bookings=rows)
    con.execute('ALTER TABLE "room_bookings" ADD COLUMN "extra_n" INTEGER')
    group = {"by": ["room_id"], "summaries": {"extra_n": {"function": "count"}}}
    contract = overlap_contract(group=group, check="extra_n = 2")
    assert counts(fs.judge_rules(con, contract, dialect="duckdb")[OVERLAP["id"]]) == (2, 0, True)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_no_condition_sql_selects_every_column(dialect: str) -> None:
    rules = [r for r in fs.compile_rules(library(), dialect=dialect) if r.kind == "condition"]
    assert len(rules) == 3
    for rule in rules:
        assert ".*" not in rule.counts(lambda name: fs.sql_name(dialect, name))


def test_the_derived_table_lists_the_declared_columns_the_rule_reads() -> None:
    [rule] = [
        r for r in fs.compile_rules(overlap_contract(), dialect="duckdb") if r.kind == "condition"
    ]
    sql = rule.counts(lambda name: fs.sql_name("duckdb", name))
    assert 'FROM (SELECT "t"."booked_from", MAX("t"."booked_to") OVER' in sql
    contract = overlap_contract(when="status = 'ACTIVE'", check="earlier_end IS NULL OR fee > 0")
    [rule] = [r for r in fs.compile_rules(contract, dialect="duckdb") if r.kind == "condition"]
    sql = rule.counts(lambda name: fs.sql_name("duckdb", name))
    assert 'FROM (SELECT "t"."status", "t"."fee", MAX(' in sql


def test_nothing_covered_holds() -> None:
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=[])) == (0, 0, True)
    rows = [booking(1, None, at(9), at(11))]
    assert counts(judge(overlap_contract(), OVERLAP["id"], bookings=rows)) == (0, 0, True)


def test_a_threshold_tolerates_a_share_of_overlaps() -> None:
    start = datetime(2026, 3, 1, 8)
    rows = [
        booking(i, "r1", start + timedelta(hours=2 * i), start + timedelta(hours=2 * i + 1))
        for i in range(1, 100)
    ]
    rows.append(booking(100, "r1", start + timedelta(hours=4), start + timedelta(hours=5)))
    # the last row repeats the range of the second: one overlap among a hundred rows
    assert counts(judge(overlap_contract(threshold=0.98), OVERLAP["id"], bookings=rows))[2]
    assert not judge(overlap_contract(threshold=1.0), OVERLAP["id"], bookings=rows)["holds"]


def test_a_when_leaves_cancelled_bookings_out_of_the_judged_rows_not_out_of_the_group() -> None:
    rows = [
        booking(1, "r1", at(9), at(11)),
        booking(2, "r1", at(10), at(12), status="CANCELLED"),
        booking(3, "r1", at(13), at(14)),
    ]
    contract = overlap_contract(when="status = 'ACTIVE'")
    # the cancelled booking still counts in the group: b3 (13-14) sees an earlier end of 12
    assert counts(judge(contract, OVERLAP["id"], bookings=rows)) == (2, 0, True)
    contract = overlap_contract(
        when="status = 'ACTIVE'",
        group={
            **copy.deepcopy(OVERLAP["group"]),
            "summaries": {
                "earlier_end": {
                    "function": "max",
                    "column": "booked_to",
                    "rows": "before",
                    "filter": "status = 'ACTIVE'",
                }
            },
        },
    )
    assert counts(judge(contract, OVERLAP["id"], bookings=rows)) == (2, 0, True)


# -- the one-current rule ---------------------------------------------------------------------


def test_one_approved_current_version_per_key_passes() -> None:
    rows = [
        version("d1", "APPROVED", True, 3),
        version("d1", "APPROVED", False, 2),
        version("d1", "DRAFT", True, 4),
        version("d2", "DRAFT", False, 1),
    ]
    verdict = judge(library(), ONE_CURRENT["id"], versions=rows)
    assert counts(verdict) == (1, 0, True)


def test_two_approved_current_versions_of_one_key_fail_both_rows() -> None:
    rows = [version("d1", "APPROVED", True, 1), version("d1", "APPROVED", True, 2)]
    assert counts(judge(library(), ONE_CURRENT["id"], versions=rows)) == (2, 2, False)


def test_a_null_key_and_a_null_flag_are_not_judged_as_approved_current() -> None:
    rows = [
        version(None, "APPROVED", True),
        version(None, "APPROVED", True),
        version("d1", "APPROVED", None),
    ]
    assert counts(judge(library(), ONE_CURRENT["id"], versions=rows)) == (0, 0, True)


def test_the_summary_counts_the_rows_where_the_filter_is_true_only() -> None:
    rows = [
        version("d1", "APPROVED", True, 1),
        version("d1", "APPROVED", None, 2),  # NULL is not TRUE: not counted
        version("d1", "APPROVED", False, 3),
    ]
    assert counts(judge(library(), ONE_CURRENT["id"], versions=rows)) == (1, 0, True)


# -- every summary function against an oracle ---------------------------------------------------


#: The declared columns a rule reads, as the compiler passes them to the derived table.
READ = ("booking_id", "room_id", "booked_from", "booked_to")


def _select(group: Dict[str, Any], dialect: str = "duckdb") -> Any:
    contract = library()
    expose = next(e for e in build(contract) if e.expose_id == BOOKINGS)
    select, model = _compile._group_select(dialect, expose, group)
    return select, model


def _run(group: Dict[str, Any], rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    select, _ = _select(group)
    con = duck(bookings=rows)
    cursor = con.execute(select('"room_bookings"', READ))
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, r, strict=True)) for r in cursor.fetchall()]


ROWS = [
    booking(1, "r1", at(9), at(10), booked_minutes=60, fee=Decimal("10.50"), day=date(2026, 3, 1)),
    booking(
        2, "r1", at(10), at(12), booked_minutes=120, fee=Decimal("20.00"), day=date(2026, 3, 2)
    ),
    booking(3, "r1", at(13), at(14), booked_minutes=None, fee=None, day=None),
    booking(4, "r2", at(9), at(10), booked_minutes=30, fee=Decimal("5.25"), day=date(2026, 3, 5)),
    booking(5, None, at(9), at(10), booked_minutes=999, fee=Decimal("1.00"), day=date(2026, 1, 1)),
]


def _by_id(result: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {r["booking_id"]: r for r in result}


def _group(**summaries: Any) -> Dict[str, Any]:
    return {"by": ["room_id"], "orderBy": ["booked_from", "booked_to"], "summaries": summaries}


def test_count_over_all_rows_counts_the_whole_group_including_the_row() -> None:
    out = _by_id(_run(_group(n={"function": "count"}), ROWS))
    assert {k: v["n"] for k, v in out.items()} == {"b1": 3, "b2": 3, "b3": 3, "b4": 1}
    assert "b5" not in out  # a NULL key is in no group


def test_count_before_counts_the_earlier_rows_and_not_the_row() -> None:
    out = _by_id(_run(_group(n={"function": "count", "rows": "before"}), ROWS))
    assert {k: v["n"] for k, v in out.items()} == {"b1": 0, "b2": 1, "b3": 2, "b4": 0}


def test_count_with_a_filter_counts_the_rows_where_it_is_true() -> None:
    group = _group(big={"function": "count", "filter": "booked_minutes >= 60"})
    out = _by_id(_run(group, ROWS))
    assert {k: v["big"] for k, v in out.items()} == {"b1": 2, "b2": 2, "b3": 2, "b4": 0}


def test_sum_over_all_and_before_with_null_values_skipped() -> None:
    group = _group(
        total={"function": "sum", "column": "fee"},
        earlier={"function": "sum", "column": "fee", "rows": "before"},
    )
    out = _by_id(_run(group, ROWS))
    assert out["b1"]["total"] == Decimal("30.50") and out["b1"]["earlier"] is None
    assert out["b2"]["earlier"] == Decimal("10.50")
    assert out["b3"]["earlier"] == Decimal("30.50") and out["b3"]["total"] == Decimal("30.50")
    assert out["b4"]["total"] == Decimal("5.25") and out["b4"]["earlier"] is None


def test_sum_with_a_filter_and_the_filter_matching_nothing_gives_null() -> None:
    group = _group(
        some={"function": "sum", "column": "booked_minutes", "filter": "booked_minutes > 100"},
        none={"function": "sum", "column": "booked_minutes", "filter": "booked_minutes > 1000"},
    )
    out = _by_id(_run(group, ROWS))
    assert out["b1"]["some"] == 120 and out["b1"]["none"] is None


def test_min_and_max_over_a_timestamp_a_date_and_a_number() -> None:
    group = _group(
        first_end={"function": "min", "column": "booked_to"},
        last_end={"function": "max", "column": "booked_to"},
        last_day={"function": "max", "column": "day"},
        min_minutes={"function": "min", "column": "booked_minutes", "rows": "before"},
    )
    out = _by_id(_run(group, ROWS))
    assert out["b1"]["first_end"] == at(10) and out["b1"]["last_end"] == at(14)
    assert out["b1"]["last_day"] == date(2026, 3, 2)  # the NULL day is skipped
    assert out["b1"]["min_minutes"] is None
    assert out["b3"]["min_minutes"] == 60
    assert out["b4"]["last_end"] == at(10)


def test_max_of_the_rows_before_is_a_running_maximum_not_the_previous_row() -> None:
    rows = [
        booking(1, "r1", at(9), at(20)),
        booking(2, "r1", at(10), at(11)),
        booking(3, "r1", at(12), at(13)),
    ]
    out = _by_id(
        _run(_group(earlier_end={"function": "max", "column": "booked_to", "rows": "before"}), rows)
    )
    assert out["b3"]["earlier_end"] == at(20)


def test_min_and_max_of_a_string_use_the_codepoint_order_on_duckdb() -> None:
    rows = [
        booking(1, "r1", at(9), at(10), refund_class="b"),
        booking(2, "r1", at(10), at(11), refund_class="B"),
    ]
    group = _group(lo={"function": "min", "column": "refund_class"})
    out = _by_id(_run(group, rows))
    assert out["b1"]["lo"] == "B"


def test_a_summary_may_read_a_filter_with_functions_of_the_subset() -> None:
    group = _group(
        n={
            "function": "count",
            "filter": "status IN ('ACTIVE', 'HOLD') AND booked_minutes IS NOT NULL",
        }
    )
    out = _by_id(_run(group, ROWS))
    assert out["b1"]["n"] == 2


def test_a_group_with_no_order_has_one_value_per_group() -> None:
    group = {"by": ["room_id"], "summaries": {"n": {"function": "count"}}}
    out = _by_id(_run(group, ROWS))
    assert {k: v["n"] for k, v in out.items()} == {"b1": 3, "b2": 3, "b3": 3, "b4": 1}


def test_a_group_by_two_columns() -> None:
    rows = [
        booking(1, "r1", at(9), at(10), status="ACTIVE"),
        booking(2, "r1", at(9), at(10), status="HOLD"),
        booking(3, "r1", at(9), at(10), status="ACTIVE"),
    ]
    group = {"by": ["room_id", "status"], "summaries": {"n": {"function": "count"}}}
    out = _by_id(_run(group, rows))
    assert {k: v["n"] for k, v in out.items()} == {"b1": 2, "b2": 1, "b3": 2}


# -- one render snapshot per dialect --------------------------------------------------------------

SNAPSHOT_GROUP = {
    "by": ["room_id"],
    "orderBy": ["booked_from", "booked_to"],
    "summaries": {
        "earlier_end": {"function": "max", "column": "booked_to", "rows": "before"},
        "active_n": {"function": "count", "filter": "status = 'ACTIVE'"},
        "fee_all": {"function": "sum", "column": "fee"},
    },
}


def _derived(dialect: str, group: Dict[str, Any]) -> str:
    select, _ = _select(group, dialect)
    return select(fs.sql_name(dialect, BOOKINGS), READ)


EXPECTED = {
    "duckdb": (
        'SELECT "t"."booking_id", "t"."room_id", "t"."booked_from", "t"."booked_to", '
        'MAX("t"."booked_to") OVER (PARTITION BY "t"."room_id" ORDER BY '
        '"t"."booked_from" ASC, "t"."booked_to" ASC ROWS BETWEEN UNBOUNDED PRECEDING AND 1 '
        'PRECEDING) AS "earlier_end", COUNT(CASE WHEN COALESCE(("t"."status" = \'ACTIVE\'), '
        'FALSE) THEN 1 END) OVER (PARTITION BY "t"."room_id") AS "active_n", '
        'SUM("t"."fee") OVER (PARTITION BY "t"."room_id") AS "fee_all" FROM "room_bookings" '
        'AS "t" WHERE "t"."room_id" IS NOT NULL AND "t"."booked_from" IS NOT NULL AND '
        '"t"."booked_to" IS NOT NULL'
    ),
}


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_every_dialect_prints_the_same_shape(dialect: str) -> None:
    sql = _derived(dialect, SNAPSHOT_GROUP)
    q = lambda name: fs.sql_name(dialect, name)  # noqa: E731
    t = q("t")
    read = ", ".join(f"{t}.{q(c)}" for c in READ)
    assert sql.startswith(f"SELECT {read}, MAX({t}.{q('booked_to')}) OVER (PARTITION BY ")
    assert ".*" not in sql
    assert (
        f"ORDER BY {t}.{q('booked_from')} ASC, {t}.{q('booked_to')} ASC "
        "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS " + q("earlier_end")
    ) in sql
    assert f"OVER (PARTITION BY {t}.{q('room_id')}) AS {q('active_n')}" in sql
    assert f"SUM({t}.{q('fee')}) OVER (PARTITION BY {t}.{q('room_id')}) AS {q('fee_all')}" in sql
    assert sql.endswith(
        f"FROM {q(BOOKINGS)} AS {t} WHERE {t}.{q('room_id')} IS NOT NULL AND "
        f"{t}.{q('booked_from')} IS NOT NULL AND {t}.{q('booked_to')} IS NOT NULL"
    )
    assert " FILTER " not in sql  # BigQuery has no FILTER clause on a window


def test_the_duckdb_snapshot_is_exact() -> None:
    assert _derived("duckdb", SNAPSHOT_GROUP) == EXPECTED["duckdb"]


QUOTING = {
    "duckdb": ('"', '"'),
    "snowflake": ('"', '"'),
    "postgres": ('"', '"'),
    "athena": ('"', '"'),
    "bigquery": ("`", "`"),
    "databricks": ("`", "`"),
}


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_each_dialect_quotes_every_name_with_its_own_quotes(dialect: str) -> None:
    sql = _derived(dialect, SNAPSHOT_GROUP)
    left, right = QUOTING[dialect]
    other = "`" if left == '"' else '"'
    assert other not in sql.replace("'ACTIVE'", "")  # no foreign quote reaches the text
    for name in ("room_id", "booked_from", "earlier_end", "active_n", "fee_all", BOOKINGS, "t"):
        assert f"{left}{name}{right}" in sql


def test_postgres_compares_strings_with_the_c_collation_in_a_summary() -> None:
    group = _group(lo={"function": "min", "column": "refund_class"})
    sql = _derived("postgres", group)
    assert 'MIN(("t"."refund_class" COLLATE "C")) OVER' in sql
    assert "COLLATE" not in _derived("duckdb", group)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_the_whole_counts_query_reads_the_derived_table_as_t(dialect: str) -> None:
    [rule] = [
        r for r in fs.compile_rules(overlap_contract(), dialect=dialect) if r.kind == "condition"
    ]
    sql = rule.counts(lambda name: fs.sql_name(dialect, name))
    q = lambda name: fs.sql_name(dialect, name)  # noqa: E731
    assert f"FROM (SELECT {q('t')}.{q('booked_from')}, MAX(" in sql
    assert ".*" not in sql
    assert re.search(r"\) AS " + re.escape(q("t")) + r"$", sql)
    assert f"{q('t')}.{q('earlier_end')}" in sql
    assert sql.count("OVER (") == 1


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_every_group_rule_compiles_in_every_dialect(dialect: str) -> None:
    rules = [r for r in fs.compile_rules(library(), dialect=dialect) if r.kind == "condition"]
    assert [r.status for r in rules] == [_compile.EXECUTABLE] * 3
    for rule in rules:
        assert rule.measure(lambda name, d=dialect: fs.sql_name(d, name)).startswith("SELECT")


# -- injection ------------------------------------------------------------------------------------

HOSTILE_TEXT = [
    "x'; DROP TABLE room_bookings; --",
    "x' OR '1'='1",
    "x\\' OR 1=1 --",
    "x\n; SELECT 1",
    "x /* c */ --",
    "x́‮",
    "x${env:HOME}",
]


@pytest.mark.parametrize("text", HOSTILE_TEXT)
@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_a_hostile_filter_literal_reaches_the_sql_only_as_a_quoted_literal(
    dialect: str, text: str
) -> None:
    quoted = text.replace("'", "''")
    group = _group(n={"function": "count", "filter": f"status = '{quoted}'"})
    try:
        sql = _derived(dialect, group)
    except (fs.FluidSqlError, _compile._Refused, ValueError):
        return  # refused is fine; what matters is the text never leaks out of its literal
    literal = fs.sql_literal(dialect, text)
    assert literal in sql
    assert sql.count(literal) == 1
    assert sql.replace(literal, "").count(";") == 0


@pytest.mark.parametrize(
    "bad",
    [
        'room_id"; DROP TABLE x; --',
        "ROOM_ID",
        "room_id ",
        "room id",
        "room_id\n",
        "nope",
        "notes",
        "Net Fee",
        "roöm_id",
        "",
        5,
        None,
    ],
)
@pytest.mark.parametrize("where", ["by", "orderBy", "column"])
def test_a_column_name_that_is_not_a_declared_plain_scalar_column_never_reaches_the_sql(
    bad: Any, where: str
) -> None:
    group = _group(first_end={"function": "max", "column": "booked_to", "rows": "before"})
    if where == "column":
        group["summaries"]["first_end"]["column"] = bad
    else:
        group[where] = [bad]
    with pytest.raises((_compile._Refused, ValueError, KeyError, TypeError)):
        _derived("duckdb", group)


def test_a_floating_point_order_column_is_refused() -> None:
    group = {
        "by": ["room_id"],
        "orderBy": ["ratio"],
        "summaries": {"n": {"function": "count", "rows": "before"}},
    }
    with pytest.raises(_compile._Refused, match="floating-point"):
        _derived("duckdb", group)


@pytest.mark.parametrize("function", ["min", "max", "sum"])
def test_a_summary_over_a_floating_point_column_is_refused(function: str) -> None:
    group = {"by": ["room_id"], "summaries": {"lo": {"function": function, "column": "ratio"}}}
    with pytest.raises(_compile._Refused):
        _derived("duckdb", group)


def test_a_floating_point_by_column_is_refused() -> None:
    group = {"by": ["ratio"], "summaries": {"n": {"function": "count"}}}
    with pytest.raises(_compile._Refused):
        _derived("duckdb", group)


@pytest.mark.parametrize(
    "name",
    [
        'a"; DROP TABLE x; --',
        "a b",
        "a-b",
        "1a",
        "ROOM_ID",
        "Room_Id",
        "x" * 65,
        "a`b",
        "a\nb",
        "",
    ],
)
def test_a_summary_name_that_is_not_its_own_plain_name_is_refused(name: str) -> None:
    group = _group(**{name: {"function": "count"}})
    with pytest.raises(_compile._Refused):
        _derived("duckdb", group)


def test_a_summary_name_is_compared_with_columns_after_nfc_and_case_folding() -> None:
    group = _group(**{"BOOKED_TO": {"function": "count"}})
    with pytest.raises(_compile._Refused):
        _derived("duckdb", group)


@pytest.mark.parametrize(
    "text",
    [
        "status = 'x'; DROP TABLE y",
        "status = 'a' -- x",
        "status IN (SELECT 1)",
        "pg_sleep(10) > 0",
        "STATUS = 'x'",
        "earlier_end IS NULL",
        "room.capacity > 1",
        5,
    ],
)
def test_a_filter_outside_fluid_sql_over_the_row_is_refused(text: Any) -> None:
    group = _group(n={"function": "count", "filter": text})
    with pytest.raises((fs.FluidSqlError, _compile._Refused)):
        _derived("duckdb", group)


def test_no_raw_text_of_a_filter_survives_into_the_sql() -> None:
    group = _group(
        n={"function": "count", "filter": "(((status))) = 'ACTIVE'   AND  booked_minutes>1"}
    )
    sql = _derived("duckdb", group)
    assert "(((status)))" not in sql and "booked_minutes>1" not in sql and "   AND  " not in sql


@pytest.mark.parametrize("function", ["avg", "COUNT", "count(*)", "sum; DROP", "", None, 3])
def test_a_function_outside_the_four_is_refused(function: Any) -> None:
    group = _group(n={"function": function, "column": "booked_minutes"})
    with pytest.raises(_compile._Refused):
        _derived("duckdb", group)


@pytest.mark.parametrize("rows", ["after", "BEFORE", "all; DROP", "", None, 1])
def test_a_row_set_outside_all_and_before_is_refused(rows: Any) -> None:
    group = _group(n={"function": "count", "rows": rows})
    with pytest.raises(_compile._Refused):
        _derived("duckdb", group)


def test_a_condition_with_a_hostile_group_is_an_unsupported_rule_not_sql() -> None:
    contract = overlap_contract(
        group={
            "by": ['room_id" OR 1=1 --'],
            "summaries": {"n": {"function": "count"}},
        },
        check="n >= 0",
    )
    [rule] = [r for r in fs.compile_rules(contract, dialect="duckdb") if r.kind == "condition"]
    assert rule.status == _compile.UNSUPPORTED and rule.counts is None


def test_a_hostile_rule_is_never_run_by_the_judge() -> None:
    contract = overlap_contract(
        group={"by": ['room_id" OR 1=1 --'], "summaries": {"n": {"function": "count"}}},
        check="n >= 0",
    )
    con = duck(bookings=[booking(1, "r1", at(9), at(10))])
    verdict = fs.judge_rules(con, contract, dialect="duckdb")[OVERLAP["id"]]
    assert verdict["skipped"] == "refused-by-validator"


def test_a_group_rule_with_a_path_through_a_link_is_not_compiled() -> None:
    contract = overlap_contract(check="room.capacity > 1 OR earlier_end IS NULL")
    [rule] = [r for r in fs.compile_rules(contract, dialect="duckdb") if r.kind == "condition"]
    assert rule.status == _compile.UNSUPPORTED


def test_a_summary_name_is_a_column_of_check_only() -> None:
    contract = overlap_contract(when="earlier_end IS NULL")
    [rule] = [r for r in fs.compile_rules(contract, dialect="duckdb") if r.kind == "condition"]
    assert rule.status == _compile.UNSUPPORTED


def test_the_source_contract_is_not_changed_by_compiling_it() -> None:
    contract = overlap_contract()
    before = copy.deepcopy(contract)
    fs.compile_rules(contract, dialect="duckdb")
    assert contract == before


def test_the_other_exposes_rules_still_run_beside_a_group_rule() -> None:
    contract = library()
    result = fs.judge_rules(
        duck(
            bookings=[
                booking(
                    1,
                    "r1",
                    at(9),
                    at(10),
                    booked_minutes=60,
                    refunded_minutes=0,
                    refund_class="NONE",
                )
            ],
            versions=[version("d1", "APPROVED", True)],
        ),
        contract,
        dialect="duckdb",
    )
    assert set(result) == {OVERLAP["id"], "refund_within_booking", ONE_CURRENT["id"]}
    assert all(v["holds"] for v in result.values())


_ = (VERSIONS, rules_of)
