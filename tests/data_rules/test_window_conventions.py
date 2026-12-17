# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The conventions of a validity window as rules about valid data (``RFC-versioned-relationships.md``
section 1).

An expose that declares a validity window gets one rule over its versions, whatever it declares:
no two versions of an entity overlap, a closed version is valid on some date, and only the last
version may be open. A declared ``chain`` (``nextStart`` or ``dayBefore``), an ``openEnd`` literal
and each member of the natural entity's ``lifecycle`` (``activation``, ``endMarker``,
``currentFlag``) add one rule each. DuckDB counts each rule on a clean history and on histories
that break it, and every dialect's SQL parses.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.data_rules._compile import EXECUTABLE, UNSUPPORTED, Rule, compile_rules

pytestmark = pytest.mark.unit

LOCAL = {"platform": "local", "format": "parquet"}

WINDOW_IDS = ("validity.versions", "validity.chain")
LIFECYCLE_IDS = ("lifecycle.activation", "lifecycle.endMarker", "lifecycle.currentFlag")


def _contract(
    kind: str = "date",
    end: Optional[Dict[str, Any]] = None,
    lifecycle: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """A library's book editions: one row per edition of a title, opened on a shelf date."""
    entity: Dict[str, Any] = {"name": "title", "type": "natural", "expr": "title_id"}
    if lifecycle is not None:
        entity["lifecycle"] = lifecycle
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.titles",
        "name": "Library titles",
        "exposes": [
            {
                "exposeId": "edition",
                "binding": LOCAL,
                "contract": {
                    "schema": [
                        {"name": "title_id", "type": "bigint"},
                        {"name": "valid_from", "type": kind},
                        {"name": "valid_to", "type": kind},
                        {"name": "shelved_on", "type": kind},
                        {"name": "status", "type": "string"},
                        {"name": "is_current", "type": "boolean"},
                    ]
                },
                "semantics": {
                    "entities": [entity],
                    "dimensions": [
                        {
                            "name": "valid_from",
                            "type": "time",
                            "typeParams": {"validityParams": {"isStart": True}},
                        },
                        {
                            "name": "valid_to",
                            "type": "time",
                            "typeParams": {"validityParams": {"isEnd": True, **(end or {})}},
                        },
                    ],
                },
            }
        ],
    }


FULL_LIFECYCLE = {
    "activation": "shelved_on",
    "endMarker": {"column": "status", "value": "WITHDRAWN"},
    "currentFlag": {"column": "is_current", "value": True},
}


def _rules(contract: Dict[str, Any], dialect: Optional[str] = None) -> Dict[str, Rule]:
    return {
        r.id: r
        for r in compile_rules(contract, dialect=dialect)
        if r.kind in ("validityWindow", "lifecycle")
    }


# -- which rules ------------------------------------------------------------------------------


def test_a_window_that_declares_nothing_keeps_versions_apart_and_chains_on_the_next_start():
    rules = _rules(_contract())
    assert sorted(rules) == sorted(WINDOW_IDS)
    assert all(r.status == EXECUTABLE for r in rules.values()), [r.reason for r in rules.values()]
    assert "the next start" in rules["validity.chain"].description


def test_chain_none_adds_no_chain_rule():
    assert sorted(_rules(_contract(end={"chain": "none"}))) == ["validity.versions"]


def test_each_declared_member_adds_its_rule_at_its_path():
    contract = _contract(end={"openEnd": "9999-12-31"}, lifecycle=FULL_LIFECYCLE)
    rules = _rules(contract)
    assert sorted(rules) == sorted(WINDOW_IDS + ("validity.openEnd",) + LIFECYCLE_IDS)
    end = ("exposes", 0, "semantics", "dimensions", 1, "typeParams", "validityParams")
    lifecycle = ("exposes", 0, "semantics", "entities", 0, "lifecycle")
    assert rules["validity.versions"].path == end
    assert rules["validity.openEnd"].path == end + ("openEnd",)
    assert rules["lifecycle.endMarker"].path == lifecycle + ("endMarker",)
    assert rules["lifecycle.activation"].column == "shelved_on"
    assert rules["lifecycle.currentFlag"].column == "is_current"
    assert rules["validity.versions"].column is None


def test_an_expose_without_a_window_gets_no_window_rule():
    contract = _contract()
    del contract["exposes"][0]["semantics"]["dimensions"]
    assert _rules(contract) == {}


def test_a_contract_below_0_7_7_gets_no_window_rule():
    contract = _contract()
    contract["fluidVersion"] = "0.7.6"
    assert _rules(contract) == {}


def test_a_timestamp_open_end_literal_leaves_out_only_the_rules_that_read_which_version_is_open():
    contract = _contract(
        kind="timestamp", end={"openEnd": "9999-12-31T23:59:59"}, lifecycle=FULL_LIFECYCLE
    )
    rules = _rules(contract)
    unsupported = {i for i, r in rules.items() if r.status == UNSUPPORTED}
    assert unsupported == {"validity.versions", "validity.chain", "lifecycle.endMarker"}
    assert all("open end" in rules[i].reason for i in unsupported)
    for rule_id in ("validity.openEnd", "lifecycle.activation", "lifecycle.currentFlag"):
        assert rules[rule_id].status == EXECUTABLE, rules[rule_id].reason


def test_a_timestamp_window_with_a_null_open_end_is_executable():
    rules = _rules(_contract(kind="timestamp", lifecycle=FULL_LIFECYCLE))
    assert rules and all(r.status == EXECUTABLE for r in rules.values())


def test_a_lifecycle_column_the_validator_refuses_is_unsupported():
    lifecycle = {"activation": "opened_on"}
    rule = _rules(_contract(lifecycle=lifecycle))["lifecycle.activation"]
    assert rule.status == UNSUPPORTED
    assert rule.reason


@pytest.mark.parametrize(
    "lifecycle",
    [
        {"endMarker": {"column": "status", "value": True}},  # a boolean for a string column
        {"currentFlag": {"column": "is_current", "value": "yes"}},  # a string for a boolean
        {"endMarker": {"column": "status", "value": float("nan")}},  # not a finite number
        {"activation": "status"},  # not of the window's type
    ],
)
def test_a_lifecycle_value_or_column_of_another_type_is_unsupported(lifecycle):
    rules = _rules(_contract(lifecycle=lifecycle))
    member = next(r for i, r in rules.items() if i.startswith("lifecycle."))
    assert member.status == UNSUPPORTED
    assert member.reason


def test_a_column_named_like_a_helper_column_keeps_its_own_name():
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"].append(
        {"name": "fluid_next_start", "type": "date"}
    )
    sql = _rules(contract)["validity.versions"].counts(lambda e: fs.sql_name("duckdb", e))
    assert 'AS "fluid_next_start_"' in sql


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_every_dialect_writes_window_sql_sqlglot_parses(dialect: str) -> None:
    sqlglot = pytest.importorskip("sqlglot")
    read = {"postgres": "postgres", "athena": "athena"}.get(dialect, dialect)
    table = lambda e: fs.sql_name(dialect, e)  # noqa: E731
    for end in ({"openEnd": "9999-12-31"}, {"chain": "dayBefore"}, {"chain": "none"}):
        rules = _rules(_contract(end=end, lifecycle=FULL_LIFECYCLE), dialect=dialect)
        assert rules and all(r.status == EXECUTABLE for r in rules.values())
        for rule in rules.values():
            for sql in (rule.counts(table), rule.measure(table)):
                sqlglot.parse_one(sql, read=read)


# -- DuckDB -----------------------------------------------------------------------------------

duckdb = pytest.importorskip("duckdb")


def _edition(
    title: Optional[int],
    start: Optional[str],
    end: Optional[str],
    shelved: Optional[str] = None,
    status: str = "ON_LOAN",
    current: Optional[bool] = None,
) -> str:
    def date(text: Optional[str]) -> str:
        return f"DATE '{text}'" if text else "NULL"

    flag = "NULL" if current is None else str(current).upper()
    who = "NULL" if title is None else str(title)
    return f"({who},{date(start)},{date(end)},{date(shelved)},'{status}',{flag})"


def _db(rows: List[str]) -> Any:
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE edition (title_id BIGINT, valid_from DATE, valid_to DATE, "
        "shelved_on DATE, status VARCHAR, is_current BOOLEAN)"
    )
    if rows:
        db.execute("INSERT INTO edition VALUES " + ",".join(rows))
    return db


def _counts(rows: List[str], contract: Dict[str, Any]) -> Dict[str, tuple]:
    db = _db(rows)
    out = {}
    for rule_id, rule in _rules(contract).items():
        assert rule.status == EXECUTABLE, rule.reason
        out[rule_id] = db.execute(rule.counts(lambda e: fs.sql_name("duckdb", e))).fetchone()
    return out


#: Two titles with clean histories under nextStart and a NULL open end: title 1 still on the
#: shelf, title 2 withdrawn in a final marked version.
CLEAN = [
    _edition(1, "2025-01-01", "2025-03-01", "2025-01-01", current=False),
    _edition(1, "2025-03-01", "2025-06-01", "2025-01-01", current=False),
    _edition(1, "2025-06-01", None, "2025-01-01", current=True),
    _edition(2, "2025-02-01", "2025-05-01", "2025-02-01", current=False),
    _edition(2, "2025-05-01", None, "2025-02-01", "WITHDRAWN", current=True),
]


def _with(rows: List[str], index: int, row: str) -> List[str]:
    out = list(rows)
    out[index] = row
    return out


def test_a_clean_history_breaks_no_rule():
    counts = _counts(CLEAN, _contract(lifecycle=FULL_LIFECYCLE))
    assert counts == {
        "validity.versions": (5, 0),
        "validity.chain": (3, 0),
        "lifecycle.activation": (5, 0),
        "lifecycle.endMarker": (5, 0),
        "lifecycle.currentFlag": (5, 0),
    }


def test_rows_without_a_key_or_a_start_are_no_versions():
    rows = CLEAN + [_edition(None, "2025-01-01", None), _edition(3, None, "2025-01-01")]
    assert _counts(rows, _contract())["validity.versions"] == (5, 0)


@pytest.mark.parametrize(
    "rows, violating",
    [
        # the first version ends a day after the second starts
        (_with(CLEAN, 0, _edition(1, "2025-01-01", "2025-03-02", "2025-01-01")), 1),
        # two versions of title 1 start on one day: both count
        (_with(CLEAN, 1, _edition(1, "2025-01-01", "2025-06-01", "2025-01-01")), 2),
        # an open version that is not the last
        (_with(CLEAN, 1, _edition(1, "2025-03-01", None, "2025-01-01")), 1),
        # a closed version valid on no date
        (_with(CLEAN, 3, _edition(2, "2025-02-01", "2025-02-01", "2025-02-01")), 1),
    ],
)
def test_overlapping_open_or_empty_versions_break_the_versions_rule(rows, violating):
    assert _counts(rows, _contract())["validity.versions"][1] == violating


def test_a_gap_breaks_next_start_and_not_none_where_ends_are_inclusive():
    gap = _with(CLEAN, 0, _edition(1, "2025-01-01", "2025-02-15", "2025-01-01"))
    assert _counts(gap, _contract())["validity.chain"] == (3, 1)
    # under none an end is inclusive: a gap is fine, and an end on the next start overlaps it
    none = _contract(end={"chain": "none"})
    gaps = [_edition(1, "2025-01-01", "2025-02-15"), _edition(1, "2025-03-01", None)]
    assert _counts(gaps, none)["validity.versions"] == (2, 0)
    meets = [_edition(1, "2025-01-01", "2025-03-01"), _edition(1, "2025-03-01", None)]
    assert _counts(meets, none)["validity.versions"] == (2, 1)


def test_day_before_ends_on_the_day_before_the_next_start():
    day_before = [
        _edition(1, "2025-01-01", "2025-02-28"),
        _edition(1, "2025-03-01", "2025-05-31"),
        _edition(1, "2025-06-01", None),
        _edition(2, "2025-01-01", "2025-01-31"),
        _edition(2, "2025-02-02", None),  # a one-day gap
    ]
    counts = _counts(day_before, _contract(end={"chain": "dayBefore"}))
    assert counts["validity.chain"] == (3, 1)
    assert counts["validity.versions"] == (5, 0)
    # under dayBefore the end is inclusive: an end on the next start overlaps it
    meets = _with(day_before, 0, _edition(1, "2025-01-01", "2025-03-01"))
    assert _counts(meets, _contract(end={"chain": "dayBefore"}))["validity.versions"][1] == 1


def test_day_before_at_the_last_date_never_errors():
    rows = [_edition(1, "9999-12-30", "9999-12-31"), _edition(1, "9999-12-31", None)]
    assert _counts(rows, _contract(end={"chain": "dayBefore"}))["validity.chain"] == (1, 1)


def test_an_open_end_literal_is_open_and_a_null_end_breaks_it():
    rows = [
        _edition(1, "2025-01-01", "2025-03-01"),
        _edition(1, "2025-03-01", "9999-12-31"),
        _edition(2, "2025-01-01", None),
    ]
    counts = _counts(rows, _contract(end={"openEnd": "9999-12-31"}))
    assert counts["validity.openEnd"] == (3, 1)
    assert counts["validity.versions"] == (3, 0)
    assert counts["validity.chain"] == (1, 0)
    # the literal on a version with a next version is an open version that is not the last
    early = [_edition(1, "2025-01-01", "9999-12-31"), _edition(1, "2025-03-01", "9999-12-31")]
    assert _counts(early, _contract(end={"openEnd": "9999-12-31"}))["validity.versions"][1] == 1


@pytest.mark.parametrize(
    "rule_id, rows, violating",
    [
        # an activation that is not the first start
        (
            "lifecycle.activation",
            _with(CLEAN, 1, _edition(1, "2025-03-01", "2025-06-01", "2025-03-01", current=False)),
            1,
        ),
        # a NULL activation
        (
            "lifecycle.activation",
            _with(CLEAN, 2, _edition(1, "2025-06-01", None, None, current=True)),
            1,
        ),
        # the marker on a version that has a next version
        (
            "lifecycle.endMarker",
            _with(CLEAN, 3, _edition(2, "2025-02-01", "2025-05-01", "2025-02-01", "WITHDRAWN")),
            1,
        ),
        # a closed last version: with an end marker, an entity ends only with a marked version
        (
            "lifecycle.endMarker",
            _with(
                CLEAN,
                4,
                _edition(2, "2025-05-01", "2025-08-01", "2025-02-01", "WITHDRAWN", True),
            ),
            1,
        ),
        # the flag on a version that has a next version, and missing on the last one
        (
            "lifecycle.currentFlag",
            _with(
                _with(
                    CLEAN, 0, _edition(1, "2025-01-01", "2025-03-01", "2025-01-01", current=True)
                ),
                2,
                _edition(1, "2025-06-01", None, "2025-01-01", current=None),
            ),
            2,
        ),
    ],
)
def test_each_lifecycle_member_is_counted(rule_id, rows, violating):
    assert _counts(rows, _contract(lifecycle=FULL_LIFECYCLE))[rule_id][1] == violating


def test_a_numeric_end_marker_compares_as_a_number():
    lifecycle = {"endMarker": {"column": "code", "value": 9}}
    contract = _contract(lifecycle=lifecycle)
    contract["exposes"][0]["contract"]["schema"].append({"name": "code", "type": "int"})
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE edition (title_id BIGINT, valid_from DATE, valid_to DATE, "
        "shelved_on DATE, status VARCHAR, is_current BOOLEAN, code INTEGER)"
    )
    db.execute(
        "INSERT INTO edition VALUES (1, DATE '2025-01-01', DATE '2025-02-01', NULL, 'x', NULL, 9),"
        " (1, DATE '2025-02-01', NULL, NULL, 'x', NULL, 9)"
    )
    rule = _rules(contract)["lifecycle.endMarker"]
    assert db.execute(rule.counts(lambda e: fs.sql_name("duckdb", e))).fetchone() == (2, 1)


def test_the_rules_do_not_change_the_contract():
    contract = _contract(lifecycle=FULL_LIFECYCLE)
    before = copy.deepcopy(contract)
    compile_rules(contract)
    assert contract == before
