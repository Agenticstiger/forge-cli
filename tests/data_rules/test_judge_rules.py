# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``judge_rules`` says what a contract's rules say of a library's data.

``fluid validate`` runs the data-rules lint (``lint_contract``): the rules it accepts are the
ones judged here. The verdicts are checked against what the data holds, worked out by hand.
DuckDB runs in this test only; nothing under ``fluid_build`` imports a database driver for it.
"""

from __future__ import annotations

import numbers
import subprocess
import sys
from decimal import Decimal
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build import fluid_sql
from fluid_build.data_rules import _judge as judge
from fluid_build.data_rules import lint_contract

LOCAL = {"platform": "local", "format": "parquet"}
BOOK_ID = {
    "name": "book_id",
    "type": "string",
    "required": True,
    "identifierFormat": [{"prefixes": ["b"], "mask": "9"}],
}


def _expose(expose_id: str, schema: list, invariants: list) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "binding": LOCAL,
        "contract": {"schema": schema, "invariants": invariants},
    }


def library_contract() -> Dict[str, Any]:
    """A 0.7.7 contract whose rules a small library's data meets in part."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library",
        "name": "library",
        "exposes": [
            _expose(
                "books",
                [
                    BOOK_ID,
                    {"name": "title", "type": "string"},
                    {"name": "copies", "type": "integer"},
                    {"name": "price", "type": "decimal(8,2)"},
                ],
                [
                    {"id": "copies_positive", "check": "copies > 0"},
                    {"id": "price_positive", "check": "price > 0"},
                ],
            ),
            _expose(
                "loans",
                [
                    {"name": "loan_id", "type": "string", "required": True},
                    dict(BOOK_ID, required=False),
                    {"name": "patron_id", "type": "string"},
                    {"name": "loaned", "type": "date"},
                    {"name": "due", "type": "date"},
                    {"name": "fine", "type": "decimal(8,2)"},
                ],
                [
                    {"id": "due_after_loan", "check": "loaned <= due"},
                    {
                        "id": "fine_is_small",
                        "check": "fine <= 5",
                        "mustBeLessOrEqualTo": 50,
                        "unit": "percent",
                        "severity": "warning",
                    },
                ],
            ),
            _expose(
                "patrons",
                [
                    {"name": "patron_id", "type": "string", "required": True},
                    {"name": "name", "type": "string"},
                ],
                [],
            ),
        ],
    }


LIBRARY_DDL = [
    "CREATE TABLE books (book_id VARCHAR, title VARCHAR, copies INTEGER, price DECIMAL(8,2))",
    (
        "INSERT INTO books VALUES ('b1','Emma',3,10.00),('b2','Persuasion',0,8.50),"
        "('b3','Dracula',2,12.00)"
    ),
    (
        "CREATE TABLE loans (loan_id VARCHAR, book_id VARCHAR, patron_id VARCHAR, loaned DATE, "
        "due DATE, fine DECIMAL(8,2))"
    ),
    (
        "INSERT INTO loans VALUES ('loan1','b1','p1','2026-01-02','2026-01-16',0),"
        "('loan2','b2','p1','2026-01-10','2026-01-05',2.50),"
        "('loan3','b3','p2','2026-02-01','2026-02-15',7.00),"
        "('loan4','bx','p2','2026-03-01','2026-03-15',0)"
    ),
    "CREATE TABLE patrons (patron_id VARCHAR, name VARCHAR)",
    "INSERT INTO patrons VALUES ('p1','Ada'),('p2','Grace')",
]

#: What the data above holds, worked out by hand: (covered, violating, holds) per rule, in the
#: compiler's order (each expose's invariants, then its column rules). The book id format sits
#: on two exposes, so its id is keyed by expose.
EXPECTED: Dict[str, Tuple[int, int, bool]] = {
    "copies_positive": (3, 1, False),  # b2 has no copies; the band is no violating row
    "price_positive": (3, 0, True),
    "books:book_id.identifierFormat": (3, 0, True),
    "due_after_loan": (4, 1, False),  # loan2 is due before it was loaned
    "fine_is_small": (4, 1, True),  # loan3's fine is 1 of 4 rows, 25 % of a 50 % allowance
    "loans:book_id.identifierFormat": (4, 1, False),  # bx is not b and one digit
}


def _library() -> Any:
    duckdb = pytest.importorskip("duckdb")
    db = duckdb.connect()
    for statement in LIBRARY_DDL:
        db.execute(statement)
    return db


def _verdicts(db: Any) -> Dict[str, Tuple[int, int, bool]]:
    return {
        rule: (v["covered"], v["violating"], v["holds"])
        for rule, v in fluid_sql.judge_rules(db, library_contract()).items()
    }


def test_the_validator_accepts_the_contract_whose_rules_are_judged() -> None:
    assert [f for f in lint_contract(library_contract()) if f.severity == "error"] == []


def test_judge_rules_gives_the_counts_and_the_verdict_of_each_rule() -> None:
    verdicts = _verdicts(_library())
    assert verdicts == EXPECTED
    assert list(verdicts) == list(EXPECTED)  # the compiler's order


def test_judge_rules_agrees_with_the_compiler_counts_run_directly() -> None:
    db = _library()
    contract = library_contract()
    verdicts = fluid_sql.judge_rules(db, contract)
    table = lambda expose_id: fluid_sql.sql_name("duckdb", expose_id)  # noqa: E731
    seen = 0
    for rule in fluid_sql.compile_rules(contract):
        key = rule.id if rule.id in verdicts else f"{rule.expose}:{rule.id}"
        if key not in verdicts:
            continue
        covered, violating = db.execute(rule.counts(table)).fetchone()
        assert (verdicts[key]["covered"], verdicts[key]["violating"]) == (covered, violating)
        seen += 1
    assert seen == len(EXPECTED)


def test_the_verdict_follows_the_data() -> None:
    db = _library()
    db.execute("UPDATE books SET copies = 1 WHERE copies = 0")
    db.execute("UPDATE loans SET due = '2026-02-01' WHERE loan_id = 'loan2'")
    db.execute("UPDATE loans SET book_id = 'b1' WHERE loan_id = 'loan4'")
    verdicts = _verdicts(db)
    assert verdicts["copies_positive"][2] is True
    assert verdicts["due_after_loan"][2] is True
    assert verdicts["loans:book_id.identifierFormat"] == (4, 0, True)


def test_one_dialect_renders_every_rule() -> None:
    rules = fluid_sql.compile_rules(library_contract(), dialect="duckdb")
    assert rules and {r.dialect for r in rules if r.dialect is not None} == {"duckdb"}
    with pytest.raises(ValueError):
        fluid_sql.compile_rules(library_contract(), dialect="no-such-engine")


class _Cursor:
    def __init__(self, seen: List[str], row: tuple) -> None:
        self.seen, self.row = seen, row

    def execute(self, sql: str) -> None:
        self.seen.append(sql)

    def fetchall(self) -> list:
        return [self.row]


def test_a_dbapi_connection_is_enough() -> None:
    """A cursor-bearing object is all the verdict needs (PEP 249: ``cursor``, ``execute``,
    ``fetchall``); it is handed the SQL and its single row back."""
    seen: List[str] = []

    class Connection:
        def cursor(self) -> _Cursor:
            return _Cursor(seen, (4, 1, 0))

    verdicts = fluid_sql.judge_rules(Connection(), library_contract())
    assert verdicts["due_after_loan"] == {"covered": 4, "violating": 1, "holds": False}
    assert len(seen) == len(verdicts) == len(EXPECTED)
    assert all(sql.startswith("SELECT") for sql in seen)


def test_a_connection_without_a_cursor_executes_itself() -> None:
    """An object that has ``execute`` and no ``cursor`` is used as it is."""
    seen: List[str] = []
    connection = _Cursor(seen, (3, 0, 1))
    verdicts = fluid_sql.judge_rules(connection, library_contract())
    assert verdicts["price_positive"] == {"covered": 3, "violating": 0, "holds": True}
    assert len(seen) == len(EXPECTED)


def test_counts_come_back_as_int_whatever_type_the_driver_returns() -> None:
    from decimal import Decimal

    seen: List[str] = []
    connection = _Cursor(seen, (Decimal(4), 1.0, True))
    verdict = fluid_sql.judge_rules(connection, library_contract())["due_after_loan"]
    assert verdict == {"covered": 4, "violating": 1, "holds": True}
    assert type(verdict["covered"]) is int and type(verdict["violating"]) is int


def test_a_contract_before_the_rules_has_nothing_to_judge() -> None:
    seen: List[str] = []
    old = dict(library_contract(), fluidVersion="0.7.1")
    assert fluid_sql.judge_rules(_Cursor(seen, (0, 0, 1)), old) == {}
    assert seen == []


def test_empty_tables_hold_every_rule() -> None:
    """No covered row is no violating row: each band holds, and the counts are 0, not NULL."""
    duckdb = pytest.importorskip("duckdb")
    db = duckdb.connect()
    for statement in LIBRARY_DDL:
        if statement.startswith("CREATE"):
            db.execute(statement)
    verdicts = _verdicts(db)
    assert list(verdicts) == list(EXPECTED)
    assert set(verdicts.values()) == {(0, 0, True)}


def _rule_world() -> Dict[str, Any]:
    """Ids that collide: a column rule on two exposes, an invariant that takes the column
    rule's id in the same expose, and one whose id is the qualified key of another."""
    code = {"name": "k", "type": "string", "identifierFormat": [{"mask": "9"}]}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "shelves",
        "name": "shelves",
        "exposes": [
            _expose("t", [code], [{"id": "k.identifierFormat", "check": "k <> 'x'"}]),
            _expose("u", [code], [{"id": "t:k.identifierFormat", "check": "k <> 'y'"}]),
        ],
    }


def _judged(contract: Dict[str, Any]) -> int:
    return sum(
        1
        for r in fluid_sql.compile_rules(contract)
        if r.status == "executable" and r.counts is not None and r.band is not None
    )


def test_every_rule_has_an_entry_when_ids_collide() -> None:
    seen: List[str] = []
    contract = _rule_world()
    verdicts = fluid_sql.judge_rules(_Cursor(seen, (1, 0, 1)), contract)
    assert _judged(contract) == 4
    # t's invariant and t's column rule share the id "k.identifierFormat" in one expose: their
    # key has one skipped entry and neither runs. u's invariant, whose id spells that key, is
    # keyed by its expose instead, and u's column rule keeps its own key: both are judged.
    assert verdicts == {
        "t:k.identifierFormat": _skipped(judge.DUPLICATE_ID),
        "u:k.identifierFormat": {"covered": 1, "violating": 0, "holds": True},
        "u:t:k.identifierFormat": {"covered": 1, "violating": 0, "holds": True},
    }
    assert len(seen) == 2


@pytest.mark.parametrize(
    "band",
    [
        {"mustBeLessThan": "five"},
        {"mustBeBetween": [1]},
        {"mustBe": float("nan")},
        {"mustBe": True},
    ],
)
def test_a_band_with_no_exact_sql_is_refused_before_any_query(band: Dict[str, Any]) -> None:
    contract = library_contract()
    contract["exposes"][0]["contract"]["invariants"][1].update(band)
    seen: List[str] = []
    with pytest.raises(ValueError, match="price_positive"):
        fluid_sql.judge_rules(_Cursor(seen, (0, 0, 1)), contract)
    assert seen == []  # refused while planning: no query ran


class _Closing(_Cursor):
    closed = 0

    def close(self) -> None:
        _Closing.closed += 1


def test_one_cursor_serves_every_rule_and_is_closed() -> None:
    seen: List[str] = []
    opened: List[_Closing] = []

    class Connection:
        def cursor(self) -> _Closing:
            opened.append(_Closing(seen, (1, 0, 1)))
            return opened[-1]

    _Closing.closed = 0
    fluid_sql.judge_rules(Connection(), library_contract())
    assert len(opened) == 1 and _Closing.closed == 1
    assert len(seen) == len(EXPECTED)


def test_the_cursor_is_closed_when_a_query_fails() -> None:
    class Failing(_Closing):
        def execute(self, sql: str) -> None:
            raise RuntimeError("no such table")

    class Connection:
        def cursor(self) -> Failing:
            return Failing([], ())

    _Closing.closed = 0
    with pytest.raises(RuntimeError, match="no such table"):
        fluid_sql.judge_rules(Connection(), library_contract())
    assert _Closing.closed == 1


def test_a_connection_that_executes_itself_is_not_closed() -> None:
    _Closing.closed = 0
    fluid_sql.judge_rules(_Closing([], (1, 0, 1)), library_contract())
    assert _Closing.closed == 0  # the caller's connection stays open


def test_a_failing_close_does_not_hide_the_query_error() -> None:
    class Failing(_Closing):
        def execute(self, sql: str) -> None:
            raise KeyError("the query failed")

        def close(self) -> None:
            raise RuntimeError("close failed too")

    class Connection:
        def cursor(self) -> Failing:
            return Failing([], ())

    with pytest.raises(KeyError, match="the query failed"):
        fluid_sql.judge_rules(Connection(), library_contract())


def test_an_expose_id_no_engine_can_name_is_refused_naming_the_rule() -> None:
    contract = library_contract()
    contract["exposes"][0]["exposeId"] = "books\nshelf"
    seen: List[str] = []
    with pytest.raises(ValueError, match="copies_positive"):
        fluid_sql.judge_rules(_Cursor(seen, (0, 0, 1)), contract)
    assert seen == []


def test_a_counts_query_that_returns_no_single_row_is_refused() -> None:
    class Empty(_Cursor):
        def fetchall(self) -> list:
            return []

    with pytest.raises(ValueError, match="returned 0 rows"):
        fluid_sql.judge_rules(Empty([], ()), library_contract())


# -- every rule gets an answer -------------------------------------------------------------


def _garden(expose: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden",
        "name": "garden",
        "exposes": [expose],
    }


def _skipped(code: str) -> Dict[str, Any]:
    return {"covered": None, "violating": None, "holds": None, "skipped": code}


def test_a_contract_with_no_dialect_skips_every_rule() -> None:
    expose = _expose(
        "plants",
        [{"name": "height", "type": "integer"}],
        [
            {"id": "height_positive", "check": "height > 0"},
            {"id": "height_small", "check": "height < 9"},
        ],
    )
    expose["binding"] = {"platform": "aws", "format": "s3_file"}
    seen: List[str] = []
    result = fluid_sql.judge_rules(_Cursor(seen, (1, 0, 1)), _garden(expose))
    assert result == {
        "height_positive": _skipped(judge.NO_DIALECT),
        "height_small": _skipped(judge.NO_DIALECT),
    }
    assert not all(v["holds"] for v in result.values())
    assert seen == []


def _mixed() -> Dict[str, Any]:
    return _garden(
        _expose(
            "plants",
            [
                {"name": "height", "type": "integer"},
                {"name": "tag", "type": "string", "placeholders": {"values": ["?"]}},
            ],
            [
                {"id": "height_positive", "check": "height > 0"},
                {"id": "no_such_column", "check": "missing_column > 0"},
            ],
        )
    )


def test_judged_and_skipped_rules_share_one_result() -> None:
    seen: List[str] = []
    result = fluid_sql.judge_rules(_Cursor(seen, (4, 1, 0)), _mixed())
    assert result == {
        "height_positive": {"covered": 4, "violating": 1, "holds": False},
        "no_such_column": _skipped(judge.REFUSED_BY_VALIDATOR),
        "tag.placeholders": _skipped(judge.INFORMATIONAL),
    }
    assert len(seen) == 1
    assert list(result) == [r.id for r in fluid_sql.compile_rules(_mixed())]


def test_a_rule_that_is_judged_has_no_skipped_key() -> None:
    result = fluid_sql.judge_rules(_Cursor([], (4, 1, 0)), _mixed())
    assert "skipped" not in result["height_positive"]


def test_a_link_across_platforms_is_skipped_as_unsupported() -> None:
    contract = library_contract()
    contract["exposes"][1]["binding"] = {"platform": "snowflake"}
    contract["exposes"][1]["contract"]["invariants"].append(
        {"id": "loan_books", "dependency": {"from": "loans.book_id", "to": "books.book_id"}}
    )
    result = fluid_sql.judge_rules(_Cursor([], (1, 0, 1)), contract)
    codes = {v.get("skipped") for v in result.values()}
    assert codes <= {None, judge.UNSUPPORTED, judge.NO_DIALECT, judge.REFUSED_BY_VALIDATOR}
    assert judge.UNSUPPORTED in codes


def test_the_reason_codes_are_a_small_documented_set() -> None:
    assert judge.SKIP_CODES == (
        "duplicate-id",
        "refused-by-validator",
        "no-dialect",
        "informational",
        "unsupported",
    )


def test_the_same_id_twice_in_one_expose_is_one_skipped_entry() -> None:
    expose = _expose(
        "plants",
        [{"name": "height", "type": "integer"}],
        [
            {"id": "same", "check": "height > 0"},
            {"id": "same", "check": "height < 9"},
            {"id": "other", "check": "height <> 5"},
        ],
    )
    seen: List[str] = []
    result = fluid_sql.judge_rules(_Cursor(seen, (2, 0, 1)), _garden(expose))
    assert result == {
        "plants:same": _skipped(judge.DUPLICATE_ID),
        "other": {"covered": 2, "violating": 0, "holds": True},
    }
    assert len(seen) == 1


def _beds_and_plants(extra: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A column rule that sits on two exposes, so its id repeats across them."""
    code = {"name": "k", "type": "string", "identifierFormat": [{"prefixes": ["p"], "mask": "9"}]}
    contract = _garden(_expose("plants", [code], extra))
    contract["exposes"].append(_expose("beds", [code], []))
    return contract


def test_the_same_id_across_exposes_is_keyed_by_expose() -> None:
    seen: List[str] = []
    result = fluid_sql.judge_rules(_Cursor(seen, (1, 0, 1)), _beds_and_plants([]))
    assert list(result) == ["plants:k.identifierFormat", "beds:k.identifierFormat"]
    assert all(v["holds"] for v in result.values()) and len(seen) == 2


def test_a_skipped_rule_does_not_change_a_judged_rules_key() -> None:
    plain = fluid_sql.judge_rules(_Cursor([], (1, 0, 1)), _beds_and_plants([]))
    extra = [{"id": "bad", "check": "nope > 0"}]
    result = fluid_sql.judge_rules(_Cursor([], (1, 0, 1)), _beds_and_plants(extra))
    assert [k for k in result if k in plain] == list(plain)
    assert result["bad"]["skipped"] == judge.REFUSED_BY_VALIDATOR


def test_an_old_contract_is_the_only_empty_result() -> None:
    assert fluid_sql.judge_rules(_Cursor([], (0, 0, 1)), {"fluidVersion": "0.7.1"}) == {}
    empty = _garden(_expose("plants", [{"name": "h", "type": "integer"}], []))
    assert fluid_sql.judge_rules(_Cursor([], (0, 0, 1)), empty) == {}


@pytest.mark.parametrize(
    "row, message",
    [
        ((None, 0, 1), "covered"),
        ((1, None, 1), "violating"),
        ((1, 0, None), "holds"),
        ({"covered": 1, "violating": 0, "holds": 1}, "price_positive"),
        ((1, 0), "2 values"),
        ((1, 0, 1, 1), "4 values"),
        ((1, 0, "maybe"), "holds"),
        ((1, 0, 2), "holds"),
    ],
)
def test_a_malformed_row_is_refused_naming_the_rule(row: Any, message: str) -> None:
    contract = _garden(
        _expose(
            "plants",
            [{"name": "price", "type": "integer"}],
            [{"id": "price_positive", "check": "price > 0"}],
        )
    )
    with pytest.raises(ValueError, match="price_positive") as caught:
        fluid_sql.judge_rules(_Cursor([], row), contract)
    assert message in str(caught.value)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("0", False),
        ("1", True),
        ("false", False),
        ("true", True),
        (" TRUE ", True),
        (0, False),
        (1, True),
    ],
)
def test_a_holds_value_is_read_by_its_meaning(value: Any, expected: bool) -> None:
    contract = _garden(
        _expose(
            "plants", [{"name": "price", "type": "integer"}], [{"id": "r", "check": "price > 0"}]
        )
    )
    result = fluid_sql.judge_rules(_Cursor([], (1, 0, value)), contract)
    assert result["r"]["holds"] is expected


def test_the_wrappers_have_annotations_that_resolve_without_the_compiler() -> None:
    code = (
        "import sys, typing\n"
        "import fluid_build.fluid_sql as fs\n"
        "typing.get_type_hints(fs.compile_rules)\n"
        "typing.get_type_hints(fs.judge_rules)\n"
        "print('fluid_build.data_rules' in sys.modules)\n"
    )
    run = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert run.stdout.split() == ["False"]


def test_an_id_that_spells_another_rules_key_keeps_both_rules() -> None:
    # The invariant's own id equals the key the plants column rule takes.
    contract = _beds_and_plants([])
    contract["exposes"].append(
        _expose(
            "paths",
            [{"name": "width", "type": "integer"}],
            [{"id": "plants:k.identifierFormat", "check": "width > 0"}],
        )
    )
    seen: List[str] = []
    result = fluid_sql.judge_rules(_Cursor(seen, (1, 0, 1)), contract)
    assert list(result) == [
        "plants:k.identifierFormat",
        "beds:k.identifierFormat",
        "paths:plants:k.identifierFormat",
    ]
    assert all(v["holds"] for v in result.values()) and len(seen) == 3


class _Int:
    """An integer type of a driver's own (as numpy's int64 is), not a Python int."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __index__(self) -> int:
        return self.value

    def __int__(self) -> int:
        return self.value

    def __str__(self) -> str:
        return str(self.value)


numbers.Integral.register(_Int)


def test_a_drivers_own_integer_is_read_as_a_verdict() -> None:
    result = fluid_sql.judge_rules(_Cursor([], (_Int(3), _Int(0), _Int(1))), _library_like())
    assert {v["holds"] for v in result.values()} == {True}


class _Rows:
    """A result that is a sequence of rows without being a list or a tuple."""

    def __init__(self, row: Any) -> None:
        self.row = row

    def __len__(self) -> int:
        return 1

    def __getitem__(self, index: int) -> Any:
        if index != 0:
            raise IndexError(index)
        return self.row


class _SequenceCursor:
    def __init__(self, row: Any) -> None:
        self.row = row

    def execute(self, sql: str) -> None:
        pass

    def fetchall(self) -> Any:
        return _Rows(self.row)


def test_a_result_that_is_any_sequence_of_rows_is_read() -> None:
    result = fluid_sql.judge_rules(_SequenceCursor((2, 0, 1)), _library_like())
    assert {v["holds"] for v in result.values()} == {True}


def test_a_signalling_nan_verdict_is_refused_naming_the_rule() -> None:
    with pytest.raises(ValueError, match="rule "):
        fluid_sql.judge_rules(_Cursor([], (1, 0, Decimal("sNaN"))), _library_like())


def _library_like() -> Dict[str, Any]:
    return _garden(
        _expose(
            "plants",
            [{"name": "height", "type": "integer"}],
            [{"id": "height_positive", "check": "height > 0"}],
        )
    )


def test_an_escalated_key_that_meets_another_id_keeps_every_rule() -> None:
    # paths' id spells the plants column rule's key, and walks' id spells the key paths
    # then takes: each distinct rule still gets its own entry.
    contract = _beds_and_plants([])
    contract["exposes"].append(
        _expose(
            "paths",
            [{"name": "width", "type": "integer"}],
            [{"id": "plants:k.identifierFormat", "check": "width > 0"}],
        )
    )
    contract["exposes"].append(
        _expose(
            "walks",
            [{"name": "width", "type": "integer"}],
            [{"id": "paths:plants:k.identifierFormat", "check": "width > 0"}],
        )
    )
    seen: List[str] = []
    result = fluid_sql.judge_rules(_Cursor(seen, (1, 0, 1)), contract)
    assert len(result) == 4 and len(seen) == 4
    assert all(v["holds"] for v in result.values())


class _CountedRows:
    """A result with a length and no index, as a set of rows has."""

    def __len__(self) -> int:
        return 1

    def __iter__(self) -> Any:
        return iter([(1, 0, 1)])


class _CountedCursor(_SequenceCursor):
    def fetchall(self) -> Any:
        return _CountedRows()


def test_a_result_with_no_index_is_refused_naming_the_rule() -> None:
    with pytest.raises(ValueError, match="rule 'height_positive'"):
        fluid_sql.judge_rules(_CountedCursor(None), _library_like())
