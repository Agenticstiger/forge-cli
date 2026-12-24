# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Records gathered one by one come back exactly, held in DuckDB or not."""

from __future__ import annotations

import random
from decimal import Decimal

import pytest

pytest.importorskip("duckdb")

from fluid_build.profiler import _batches, sources  # noqa: E402

pytestmark = pytest.mark.unit

COLUMNS = ["visit_id", "price", "zone", "paid", "note"]
SCALES = {"visit_id": 0, "price": 2}


@pytest.fixture(autouse=True)
def small_batches(monkeypatch):
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", 20)
    monkeypatch.setattr(_batches, "BATCH_ROWS", 7)


def _records(size, seed=1):
    rng = random.Random(seed)
    return [
        [
            rng.choice([None, at, -(2**63), 2**63 - 1]),
            rng.choice([None, Decimal("0.00"), Decimal("-12.50"), Decimal("9" * 36 + ".99")]),
            rng.choice([None, "", "pool", "caf\u00e9", "2024-01-01"]),
            rng.choice([None, True, False]),
            None,
        ]
        for at in range(size)
    ]


def _gathered(records):
    batches = _batches.Batches(COLUMNS, SCALES, "a topic")
    for cells in records:
        batches.add(cells)
    return batches.finish()


def _same(read, records):
    assert read.row_count == len(records)
    for at, name in enumerate(COLUMNS):
        wanted = [cells[at] for cells in records]
        found = read.values[name]
        assert found == wanted
        assert [type(value) for value in found] == [type(value) for value in wanted]
        assert [str(value) for value in found] == [str(value) for value in wanted]


@pytest.mark.parametrize("size", [0, 1, 19, 20, 21, 26, 27, 28, 200])
def test_records_come_back_exactly_and_in_order(size):
    records = _records(size)
    read = _gathered(records)
    assert isinstance(read.values, sources.HeldColumns) == (size >= 20)
    _same(read, records)


def test_a_held_decimal_is_held_at_the_scale_its_type_states():
    held = _gathered(_records(40)).values
    assert held.types["price"] == "DECIMAL(38,2)" and held.types["visit_id"] == "BIGINT"


#: A cell that does not fit the type its column is held as, by the column it is in.
_MISFITS = [
    ("visit_id", 2**63),
    ("visit_id", "7"),
    ("price", Decimal("1.5")),
    ("price", Decimal("9" * 37 + ".99")),
    ("price", "12.50"),
    ("zone", 4),
    ("zone", "a\ud800b"),
    ("paid", 1),
    ("note", 3),
]


@pytest.mark.parametrize("at", [0, 19, 20, 30, 39])
def test_a_value_that_does_not_fit_brings_the_whole_read_back_into_python(at):
    for name, misfit in _MISFITS:
        records = _records(40, seed=at)
        records[at][COLUMNS.index(name)] = misfit
        read = _gathered(records)
        if at >= 20:
            assert not isinstance(read.values, sources.HeldColumns), name
        _same(read, records)


def test_no_read_is_held_when_holding_is_off(monkeypatch):
    monkeypatch.setattr(sources, "HOLD_FROM_ROWS", None)
    records = _records(60)
    read = _gathered(records)
    assert not isinstance(read.values, sources.HeldColumns)
    _same(read, records)


def test_a_read_that_stops_lets_go_of_what_it_held():
    batches = _batches.Batches(COLUMNS, SCALES, "a topic")
    for cells in _records(30):
        batches.add(cells)
    con = batches._con
    assert con is not None
    batches.close()
    batches.close()
    with pytest.raises(Exception, match="(?i)closed"):
        con.execute("SELECT 1")
