# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The exact-match and nearest-record shares, on small tables made by hand."""

from __future__ import annotations

from fractions import Fraction
from types import SimpleNamespace

import pytest

from fluid_build.profiler.audit import checks
from fluid_build.profiler.audit.checks import AuditColumn, AuditRefused

pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

BED = AuditColumn("bed", "category")
HEIGHT = AuditColumn("height", "number")
PLANTED = AuditColumn("planted", "timestamp")


def table(role, columns, rows):
    """A table as ``sources.read_columns`` returns one: rows of values in column order."""
    read = SimpleNamespace(
        row_count=len(rows),
        values={col.name: [row[i] for row in rows] for i, col in enumerate(columns)},
    )
    return checks.prepare_table(role, read, columns)


def workspace(columns, training, synthetic, holdout=None):
    return checks.Workspace(
        columns,
        table("source", columns, training),
        table("synthetic", columns, synthetic),
        None if holdout is None else table("holdout", columns, holdout),
    )


# ---- exact match ----------------------------------------------------------------------------


def test_the_exact_match_share_counts_rows_equal_on_every_column():
    columns = [BED, HEIGHT]
    ws = workspace(
        columns,
        training=[("rose", "10"), ("fern", "20")],
        synthetic=[("rose", "10"), ("rose", "20"), ("fern", "20"), ("lily", "5")],
    )
    try:
        assert ws.exact_match_share() == Fraction(2, 4)
    finally:
        ws.close()


def test_numbers_are_equal_by_value_not_by_spelling():
    ws = workspace([HEIGHT], training=[("10.0",), ("0",)], synthetic=[("10",), ("-0.00",), ("1",)])
    try:
        assert ws.exact_match_share() == Fraction(2, 3)
    finally:
        ws.close()


def test_a_missing_value_equals_a_missing_value():
    columns = [BED, HEIGHT]
    ws = workspace(
        columns,
        training=[(None, "10"), ("fern", None)],
        synthetic=[(None, "10"), ("fern", None), ("fern", "10"), (None, None)],
    )
    try:
        assert ws.exact_match_share() == Fraction(2, 4)
    finally:
        ws.close()


def test_timestamps_are_equal_when_they_name_the_same_instant():
    ws = workspace(
        [PLANTED],
        training=[("2024-03-01T00:00:00Z",)],
        synthetic=[("2024-03-01",), ("2024-03-01 00:00:00+00:00",), ("2024-03-01T01:00:00+01:00",)],
    )
    try:
        assert ws.exact_match_share() == Fraction(1)
    finally:
        ws.close()


def test_a_value_that_is_no_number_is_refused_with_its_column_and_row_never_its_text():
    read = SimpleNamespace(row_count=3, values={"height": ["1", "2", "mulch-77"]})
    with pytest.raises(AuditRefused) as raised:
        checks.prepare_table("synthetic", read, [HEIGHT])
    message = str(raised.value)
    assert "height" in message and "row 3" in message and "synthetic" in message
    assert "mulch-77" not in message


def test_a_value_that_is_no_instant_is_refused():
    read = SimpleNamespace(row_count=1, values={"planted": ["not-a-day-4411"]})
    with pytest.raises(AuditRefused) as raised:
        checks.prepare_table("source", read, [PLANTED])
    assert "planted" in str(raised.value) and "4411" not in str(raised.value)


def test_an_empty_table_is_refused():
    with pytest.raises(AuditRefused) as raised:
        workspace([BED], training=[("rose",)], synthetic=[])
    assert raised.value.event == "privacy_audit_table_empty"


# ---- nearest record ---------------------------------------------------------------------------

DECLARED = AuditColumn("height", "number", 0.0, 10.0)


def test_a_synthetic_row_nearer_the_training_row_counts_one_nearer_the_holdout_row_nothing():
    ws = workspace(
        [DECLARED],
        training=[("0",)],
        synthetic=[("1",), ("9",)],
        holdout=[("10",)],
    )
    try:
        assert ws.nearest_record_share() == Fraction(1, 2)
    finally:
        ws.close()


def test_a_tie_counts_one_half():
    ws = workspace(
        [DECLARED],
        training=[("0",)],
        synthetic=[("5",)],
        holdout=[("10",)],
    )
    try:
        assert ws.nearest_record_share() == Fraction(1, 2)
    finally:
        ws.close()


def test_every_synthetic_row_a_copy_of_a_training_row_gives_one():
    ws = workspace(
        [BED, DECLARED],
        training=[("rose", "1"), ("fern", "2")],
        synthetic=[("rose", "1"), ("fern", "2")],
        holdout=[("lily", "9")],
    )
    try:
        assert ws.nearest_record_share() == Fraction(1)
    finally:
        ws.close()


def test_the_nearest_row_of_each_table_is_taken_not_the_average():
    ws = workspace(
        [DECLARED],
        training=[("0",), ("10",)],
        synthetic=[("9",)],
        holdout=[("5",), ("6",)],
    )
    try:
        # nearest training row is 10 (0.1 away); nearest holdout row is 6 (0.3 away).
        assert ws.nearest_record_share() == Fraction(1)
    finally:
        ws.close()


def test_a_missing_value_is_no_distance_against_a_missing_value_and_one_against_a_value():
    both_missing = workspace(
        [AuditColumn("height", "number")],
        training=[(None,), ("5",)],
        synthetic=[(None,)],
        holdout=[("5",), ("6",)],
    )
    try:
        assert both_missing.nearest_record_share() == Fraction(1)
    finally:
        both_missing.close()
    one_missing = workspace(
        [AuditColumn("height", "number")],
        training=[("5",), ("6",)],
        synthetic=[(None,)],
        holdout=[(None,), ("7",)],
    )
    try:
        assert one_missing.nearest_record_share() == Fraction(0)
    finally:
        one_missing.close()


def test_the_declared_range_scales_a_column_where_the_training_range_would_not():
    rows = {
        "training": [("30", "0"), ("0", "10")],
        "synthetic": [("10", "0")],
        "holdout": [("10", "4")],
    }

    def share(first):
        ws = workspace([first, AuditColumn("depth", "number")], **rows)
        try:
            return ws.nearest_record_share()
        finally:
            ws.close()

    # Over the declared range 0 to 100 the training row (30, 0) is 0.1 away, the holdout
    # row (10, 4) is 0.2 away. Over the training range of the first column, 30, it is 0.333.
    assert share(AuditColumn("height", "number", 0.0, 100.0)) == Fraction(1)
    assert share(AuditColumn("height", "number")) == Fraction(0)


def test_the_span_is_the_declared_range_else_the_training_range_else_zero():
    columns = [AuditColumn("a", "number", 0.0, 50.0), AuditColumn("b", "number"), BED]
    ws = workspace(
        columns,
        training=[("1", "2", "x"), ("9", "12", "y")],
        synthetic=[("1", "2", "x")],
    )
    try:
        assert ws._spans == [50.0, 10.0, 0.0]
    finally:
        ws.close()


def test_a_difference_is_capped_at_one():
    columns = [AuditColumn("height", "number", 0.0, 1.0)]
    ws = workspace(columns, training=[("100",)], synthetic=[("0",)], holdout=[("1",)])
    try:
        # Training is 100 away and holdout 1 away; both are capped at 1.0 / 1.0 and tie.
        assert ws.nearest_record_share() == Fraction(1, 2)
    finally:
        ws.close()


def test_nearest_record_needs_a_holdout():
    ws = workspace([BED], training=[("rose",)], synthetic=[("rose",)])
    try:
        with pytest.raises(AuditRefused):
            ws.nearest_record_share()
    finally:
        ws.close()


def test_the_fixed_sample_seed_gives_the_same_figure_and_the_same_rows_twice(monkeypatch):
    monkeypatch.setattr(checks, "SAMPLE_ROWS", 6)
    columns = [BED, HEIGHT]
    training = [(f"b{i % 4}", str(i * 3 % 17)) for i in range(40)]
    synthetic = [(f"b{i % 5}", str(i * 7 % 19)) for i in range(30)]
    holdout = [(f"b{i % 3}", str(i * 5 % 23)) for i in range(35)]

    def run():
        ws = workspace(columns, training, synthetic, holdout)
        try:
            return ws.nearest_record_share(), ws.sampled_frames()
        finally:
            ws.close()

    first, second = run(), run()
    assert first == second
    frames = first[1]
    assert {len(each["bed"]) for each in frames.values()} == {6}


def test_a_table_under_the_sample_size_is_used_whole():
    ws = workspace([BED], training=[("a",), ("b",)], synthetic=[("a",)], holdout=[("c",)])
    try:
        frames = ws.sampled_frames()
        assert sorted(frames["training"]["bed"]) == ["a", "b"]
    finally:
        ws.close()


# ---- the contract's columns -------------------------------------------------------------------


def test_the_audited_columns_come_from_the_contract_with_their_declared_ranges():
    contract = {
        "id": "garden.plots",
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "contract": {
                    "schema": [
                        {"name": "bed", "type": "string"},
                        {
                            "name": "height",
                            "type": "decimal(6,1)",
                            "validationRules": [{"type": "range", "constraint": ">= 0 and <= 50"}],
                        },
                        {"name": "ratio", "type": "decimal(6,1)"},
                        {"name": "weight", "type": "double"},
                    ]
                },
            }
        ],
    }
    columns, skipped = checks.audit_columns(contract, "plots")
    assert [(c.name, c.domain, c.low, c.high) for c in columns] == [
        ("bed", "category", None, None),
        ("height", "number", 0.0, 50.0),
        ("ratio", "number", None, None),
    ]
    assert [name for name, _ in skipped] == ["weight"]
