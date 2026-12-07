# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The exact-match and nearest-record shares, on small tables made by hand."""

from __future__ import annotations

import random
import re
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


def test_a_fraction_in_a_category_column_is_refused_as_a_profile_refuses_it():
    from decimal import Decimal

    read = SimpleNamespace(row_count=2, values={"bed": ["north", Decimal("12.50")]})
    with pytest.raises(AuditRefused) as raised:
        checks.prepare_table("source", read, [BED])
    assert "bed" in str(raised.value) and "row 2" in str(raised.value)
    assert "12.50" not in str(raised.value)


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
    ws = workspace([BED], training=[("a",), ("b",)], synthetic=[("a",)], holdout=[("c",), ("d",)])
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


# ---- the sample bound is a public figure ------------------------------------------------------


def test_the_sample_bound_is_twenty_thousand_rows():
    assert checks.SAMPLE_ROWS == 20_000


def test_the_synthetic_minimum_is_a_thousand_rows():
    from tests.profiler.audit.conftest import REAL_MIN_SYNTHETIC_ROWS

    assert REAL_MIN_SYNTHETIC_ROWS == 1_000


# ---- the nearest-record excess over what independent rows would give --------------------------


def _numbers(count):
    return [AuditColumn(f"c{i}", "number", 0.0, 100.0) for i in range(count)]


def _points(rnd, count, width):
    return [tuple(str(round(rnd.uniform(0, 100), 2)) for _ in range(width)) for _ in range(count)]


def _jittered(rnd, rows, spread):
    return [
        tuple(str(round(min(100, max(0, float(x) + rnd.gauss(0, spread))), 2)) for x in row)
        for row in rows
    ]


def _excess(training_rows, holdout_rows, copies, seed=3, width=8, synthetic_rows=400):
    rnd = random.Random(seed)
    columns = _numbers(width)
    training = _points(rnd, training_rows, width)
    holdout = _points(rnd, holdout_rows, width)
    if copies:
        synthetic = _jittered(rnd, rnd.choices(training, k=synthetic_rows), 5)
    else:
        synthetic = _points(rnd, synthetic_rows, width)
    ws = workspace(columns, training, synthetic, holdout)
    try:
        ws.require_holdout_large_enough()
        return float(ws.closer_to_training_excess())
    finally:
        ws.close()


@pytest.mark.parametrize("training_rows, holdout_rows", [(100, 800), (400, 100), (100, 100)])
def test_near_copies_exceed_the_default_threshold_at_any_split(training_rows, holdout_rows):
    assert _excess(training_rows, holdout_rows, copies=True) > 0.5


@pytest.mark.parametrize("training_rows, holdout_rows", [(400, 100), (100, 100), (100, 400)])
def test_independent_rows_stay_under_the_default_threshold_at_any_split(
    training_rows, holdout_rows
):
    assert _excess(training_rows, holdout_rows, copies=False) < 0.2


def test_a_holdout_under_a_quarter_of_the_training_rows_is_refused_with_no_count():
    with pytest.raises(AuditRefused) as raised:
        _excess(800, 100, copies=True)
    assert raised.value.event == "privacy_audit_holdout_too_small"
    assert "at least a fifth of the records" in raised.value.context["next"]
    for text in (str(raised.value), *raised.value.context.values()):
        assert not re.search(r"\d{2,}", text)


def test_a_holdout_of_exactly_a_quarter_of_the_training_rows_is_read():
    ws = workspace([BED], [("a",)] * 4, [("a",)], [("b",)])
    try:
        ws.require_holdout_large_enough()
    finally:
        ws.close()


@pytest.mark.parametrize(
    "share, baseline, expected",
    [
        (Fraction(1, 2), Fraction(1, 2), Fraction(0)),
        (Fraction(1), Fraction(1, 2), Fraction(1)),
        (Fraction(3, 4), Fraction(1, 2), Fraction(1, 2)),
        (Fraction(4, 5), Fraction(4, 5), Fraction(0)),
        (Fraction(9, 10), Fraction(4, 5), Fraction(1, 2)),
        (Fraction(7, 10), Fraction(4, 5), Fraction(-1, 2)),
    ],
)
def test_the_excess_is_the_share_over_the_baseline_scaled_to_one(share, baseline, expected):
    assert checks.training_excess(share, baseline) == expected


def test_a_tie_is_credited_with_the_baseline_so_ties_alone_state_nothing(monkeypatch):
    monkeypatch.setattr(checks, "SAMPLE_ROWS", 50)
    ws = workspace([BED], [("a",)] * 40, [("c",)] * 4, [("b",)] * 20)
    try:
        # Every synthetic row ties. A tie is credited with the baseline, 40 / 60, so the figure
        # is 0 whatever the sizes and they cannot be read back from it.
        assert ws.nearest_record_share() == Fraction(2, 3)
        assert ws.closer_to_training_excess() == 0
    finally:
        ws.close()


def test_independent_rows_of_a_few_categories_do_not_fail_when_the_holdout_is_larger(
    monkeypatch,
):
    monkeypatch.setattr(checks, "SAMPLE_ROWS", 5_000)
    import random

    rng = random.Random(11)
    levels = ["rose", "fern", "lily"]
    rows = lambda n: [(rng.choice(levels),) for _ in range(n)]  # noqa: E731
    ws = workspace([BED], rows(1_000), rows(1_000), rows(2_000))
    try:
        # Every distance is 0 or 1 and almost every row ties; credited at one half the figure
        # was 0.25 here, past the default 0.2, for rows independent of both tables.
        assert ws.closer_to_training_excess() <= Fraction(1, 20)
    finally:
        ws.close()


def test_the_samples_are_each_capped_on_their_own(monkeypatch):
    monkeypatch.setattr(checks, "SAMPLE_ROWS", 50)
    columns = [BED, HEIGHT]
    rows = lambda n, k: [(f"b{i % 4}", str(i * k % 17)) for i in range(n)]  # noqa: E731
    ws = workspace(columns, rows(80, 3), rows(30, 7), rows(30, 5))
    try:
        frames = ws.sampled_frames()
        assert len(frames["training"]["bed"]) == 50
        assert len(frames["holdout"]["bed"]) == 30
        assert len(frames["synthetic"]["bed"]) == 30
    finally:
        ws.close()


# ---- a holdout that is the training table -----------------------------------------------------


def test_the_overlap_limit_is_a_quarter():
    assert checks.OVERLAP_EXCESS_LIMIT == Fraction(1, 4)


def _distinct(count, prefix):
    return [(f"{prefix}{i}",) for i in range(count)]


def _overlap(training, holdout):
    ws = workspace([BED], training, [("x",)], holdout)
    try:
        ws.require_distinct_holdout()
    finally:
        ws.close()


def test_a_holdout_that_is_the_training_table_is_refused():
    rows = _distinct(40, "t")
    with pytest.raises(AuditRefused) as raised:
        _overlap(rows, rows)
    assert raised.value.event == "privacy_audit_holdout_overlaps"


def test_a_holdout_of_three_in_four_training_rows_on_a_distinct_table_is_refused():
    training = _distinct(40, "t")
    with pytest.raises(AuditRefused):
        _overlap(training, training[:30] + _distinct(10, "h"))


def test_a_holdout_sharing_a_fifth_of_its_rows_is_read():
    training = _distinct(40, "t")
    _overlap(training, training[:4] + _distinct(16, "h"))


def test_a_table_with_few_distinct_rows_overlaps_itself_and_is_read():
    rnd = random.Random(1)
    combos = [(a, b, c) for a in "xy" for b in "pqr" for c in "stuv"]
    columns = [AuditColumn(name, "category") for name in ("a", "b", "c")]
    training = [rnd.choice(combos) for _ in range(2000)]
    holdout = [rnd.choice(combos) for _ in range(1000)]
    ws = workspace(columns, training, [("x", "p", "s")], holdout)
    try:
        ws.require_distinct_holdout()
    finally:
        ws.close()


def test_one_training_row_leaves_nothing_to_compare_and_the_overlap_check_is_skipped():
    ws = workspace([BED], [("a",)], [("x",)], [("a",)])
    try:
        ws.require_distinct_holdout()
    finally:
        ws.close()


# ---- what cannot be stored or measured --------------------------------------------------------


def test_a_text_that_cannot_be_stored_is_refused_naming_column_row_and_role():
    read = SimpleNamespace(row_count=2, values={"bed": ["rose", "\ud800lone"]})
    with pytest.raises(AuditRefused) as raised:
        checks.prepare_table("holdout", read, [BED])
    message = str(raised.value)
    assert "bed" in message and "row 2" in message and "holdout" in message
    assert "lone" not in message


def test_a_declared_range_too_wide_to_measure_is_refused_before_any_table_is_built():
    wide = AuditColumn("height", "number", -1e308, 1e308)
    with pytest.raises(AuditRefused) as raised:
        workspace([wide], [("1",)], [("2",)])
    assert "height" in str(raised.value)


# ---- how a value is spelled -------------------------------------------------------------------


def _flag():
    return AuditColumn("flag", "category", boolean=True)


def _exact(columns, training, synthetic):
    ws = workspace(columns, training, synthetic)
    try:
        return ws.exact_match_share()
    finally:
        ws.close()


@pytest.mark.parametrize(
    "first, second",
    [("true", "TRUE"), ("True", "1"), ("false", "0"), ("FALSE", "False"), (True, "true")],
)
def test_a_boolean_reads_the_same_in_every_spelling(first, second):
    assert _exact([_flag()], [(first,)], [(second,)]) == Fraction(1)


def test_a_boolean_true_is_not_a_boolean_false():
    assert _exact([_flag()], [("true",)], [("0",)]) == Fraction(0)


def test_a_boolean_spelled_any_other_way_is_refused_naming_column_row_and_role():
    read = SimpleNamespace(row_count=2, values={"flag": ["true", "maybe-91"]})
    with pytest.raises(AuditRefused) as raised:
        checks.prepare_table("synthetic", read, [_flag()])
    message = str(raised.value)
    assert "flag" in message and "row 2" in message and "synthetic" in message
    assert "maybe-91" not in message


def test_a_category_is_equal_to_itself_composed_or_decomposed():
    composed, decomposed = "café", "café"
    assert _exact([BED], [(composed,)], [(decomposed,)]) == Fraction(1)


def test_two_numbers_that_differ_past_the_twenty_eighth_digit_stay_different():
    a = "123456789012345678901234567890"
    b = "123456789012345678901234567891"
    assert _exact([HEIGHT], [(a,)], [(b,)]) == Fraction(0)
    assert _exact([HEIGHT], [(a,)], [(a + ".0",)]) == Fraction(1)


@pytest.mark.parametrize("text", ["1_0", "١٠", "1,5", "0x10", "１"])
def test_a_number_that_is_not_ascii_number_text_is_refused_naming_column_and_row(text):
    read = SimpleNamespace(row_count=1, values={"height": [text]})
    with pytest.raises(AuditRefused) as raised:
        checks.prepare_table("source", read, [HEIGHT])
    assert "height" in str(raised.value) and "row 1" in str(raised.value)


@pytest.mark.parametrize("text", ["0E-1000", "1e-400", "-0", "+.5e1", "5."])
def test_a_zero_or_tiny_number_with_a_large_exponent_is_read(text):
    read = SimpleNamespace(row_count=1, values={"height": [text]})
    assert checks.prepare_table("source", read, [HEIGHT]).rows == 1


def test_zero_is_zero_in_every_spelling():
    assert _exact([HEIGHT], [("0E-1000",)], [("-0.0",)]) == Fraction(1)
