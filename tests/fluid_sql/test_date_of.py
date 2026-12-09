# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``DATE(x)``: the calendar date of a timestamp without a time zone (RFC-data-rules.md §2.6).

The vectors (``fluid-sql-vectors.json``, 1.4.0) hold the verdicts, trees and values and run
through the parser, the evaluator, six dialect renderings and DuckDB. This module holds what a
vector cannot: how the parser tells the call from the literal and from a column, the wording of
each refusal, the node's JSON form, and the version of the vectors file.
"""

from __future__ import annotations

import datetime
from typing import Dict, Optional

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.fluid_sql._vectors import load_vectors

pytestmark = pytest.mark.unit

COLUMNS = {
    "ts": "timestamp",
    "ntz": "timestamp_ntz",
    "instant": "timestamptz",
    "day": "date",
    "label": "string",
    "amount": "decimal(10,2)",
    "date": "date",
}


def _model(columns: Optional[Dict[str, str]] = None) -> fs.Model:
    model = fs.Model("e")
    for name, declared in (columns or COLUMNS).items():
        model.columns[name] = fs.Column(name, declared, fs.column_type(declared))
    return model


def _refusal(text: str, site: str = fs.VALUE) -> fs.FluidSqlError:
    with pytest.raises(fs.FluidSqlError) as caught:
        fs.check(fs.parse(text), _model(), site)
    return caught.value


def test_the_vectors_are_1_4_0_and_list_date_last() -> None:
    document = load_vectors()
    assert document["vectorsVersion"] == "1.4.0"
    assert document["functions"] == list(fs.FUNCTIONS)
    assert len(document["functions"]) == 9
    assert document["functions"][-1] == "DATE"
    assert "date_of" in document["nodes"]
    assert len(document["reasonCodes"]) == 17  # no new reason code


def test_date_followed_by_a_string_is_a_literal_and_by_a_parenthesis_a_call() -> None:
    assert isinstance(fs.parse("DATE '2026-01-01'"), n.Date)
    call = fs.parse("DATE(ts)")
    assert isinstance(call, n.DateOf) and isinstance(call.arg, n.Column)
    assert isinstance(fs.parse("date ( ts )"), n.DateOf)
    # A quoted name is a column named date, as before.
    assert isinstance(fs.parse('"date"'), n.Column)


def test_a_bare_date_keyword_names_both_readings() -> None:
    error = _refusal("DATE ts")
    assert error.reason == "syntax"
    assert "DATE '2026-11-16'" in error.detail and "DATE(ts)" in error.detail
    assert '"date"' in error.detail


def test_canonical_text_json_form_and_round_trip() -> None:
    tree = fs.parse("date( COALESCE(ts,ntz) )")
    assert fs.canonical(tree) == "DATE(COALESCE(ts, ntz))"
    data = fs.to_json(tree)
    assert data == {
        "node": "date_of",
        "arg": {
            "node": "coalesce",
            "args": [{"node": "column", "name": "ts"}, {"node": "column", "name": "ntz"}],
        },
    }
    assert n.from_json(data) == tree
    assert [type(c).__name__ for c in tree.children()] == ["Coalesce"]


def test_the_result_is_a_date_for_a_timestamp_with_no_zone_whatever_its_spelling() -> None:
    for column in ("ts", "ntz"):
        checked = fs.check(fs.parse(f"DATE({column})"), _model(), fs.VALUE)
        assert checked.type.kind == "date"


def test_a_timestamp_with_a_time_zone_is_refused_under_type_mismatch() -> None:
    error = _refusal("DATE(instant)")
    assert error.reason == "type-mismatch"
    assert "without a time zone" in error.detail and "FLUID SQL/2" in error.detail
    assert "contract.quality[]" in error.detail


@pytest.mark.parametrize("column", ["day", "label", "amount"])
def test_any_other_type_is_a_type_mismatch(column: str) -> None:
    error = _refusal(f"DATE({column})")
    assert error.reason == "type-mismatch"
    assert "DATE takes a timestamp" in error.detail


def test_the_null_literal_is_refused() -> None:
    assert _refusal("DATE(NULL)").reason == "null-literal"


@pytest.mark.parametrize("text", ["DATE()", "DATE(ts, ntz)", "DATE(ts, 'UTC')", "DATE(ts"])
def test_only_one_argument_is_taken(text: str) -> None:
    assert _refusal(text).reason == "syntax"


@pytest.mark.parametrize("text", ["DATE(ts ts)", "DATE(ts = ntz)", "DATE(ts"])
def test_the_zone_hint_belongs_to_a_second_argument_only(text: str) -> None:
    assert "zone" not in _refusal(text).detail
    assert "a zone argument is FLUID SQL/2" in _refusal("DATE(ts, ntz)").detail


def test_an_in_list_still_holds_literals_only() -> None:
    error = _refusal("day IN (DATE(ts))", fs.PREDICATE)
    assert error.reason == "syntax" and "IN list holds literals only" in error.detail
    assert "the call DATE(...)" in error.detail


def test_date_trunc_and_cast_stay_refused_with_the_way_forward() -> None:
    trunc = _refusal("DATE_TRUNC('day', ts)")
    assert trunc.reason == "syntax"
    assert "FLUID SQL/2" in trunc.detail and "DATE(x)" in trunc.detail
    cast = _refusal("CAST(ts AS DATE)")
    assert cast.reason == "syntax" and "DATE(x)" in cast.detail


def test_nesting_counts_the_call_as_a_level() -> None:
    deep = "DATE(" * fs.MAX_DEPTH + "ts" + ")" * fs.MAX_DEPTH
    assert _refusal(deep).reason == "too-deep"


@pytest.mark.parametrize(
    "moment,want",
    [
        (datetime.datetime(2026, 3, 1, 23, 59, 59, 999999), datetime.date(2026, 3, 1)),
        (datetime.datetime(1969, 12, 31, 23, 59, 59, 500000), datetime.date(1969, 12, 31)),
        (datetime.datetime(1, 1, 1, 0, 0, 0), datetime.date(1, 1, 1)),
        (datetime.datetime(9999, 12, 31, 23, 59, 59, 999999), datetime.date(9999, 12, 31)),
        (None, None),
    ],
)
def test_the_value_is_the_stored_wall_clock_date(moment, want) -> None:  # type: ignore[no-untyped-def]
    assert fs.evaluate(fs.parse("DATE(ts)"), {"ts": moment}) == want
