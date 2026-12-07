# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Cell perturbation: unit keys, the cell key, the noise table, the noise and the audit."""

from __future__ import annotations

import random
import re
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from fluid_build.distortion import _cells
from fluid_build.distortion._cells import (
    AUDIT_FAILED,
    DEFAULT_BASE,
    DEFAULT_TOLERANCE,
    NEGATIVE_UNIT,
    TABLE_ROWS,
    AuditCell,
    NoiseTable,
    audit,
    cell_key,
    perturb_cell,
    round_half_away,
    unit_key,
    validate_base,
    validate_tolerance,
)
from fluid_build.distortion._keys import DistortionKey
from fluid_build.profiler.disclosure import ACRO_DEFAULT

SECRET_A = b"club-secret-aaaaaaaaaaaaaaaaaaaaaaaaaaaa-01"
SECRET_B = b"club-secret-bbbbbbbbbbbbbbbbbbbbbbbbbbbb-02"
RULE = ACRO_DEFAULT
P = RULE.p


@pytest.fixture(scope="module")
def key_a() -> DistortionKey:
    return DistortionKey(SECRET_A)


@pytest.fixture(scope="module")
def key_b() -> DistortionKey:
    return DistortionKey(SECRET_B)


@pytest.fixture(scope="module")
def table_a(key_a: DistortionKey) -> NoiseTable:
    return NoiseTable(key_a)


@pytest.fixture(scope="module")
def table_b(key_b: DistortionKey) -> NoiseTable:
    return NoiseTable(key_b)


def _ck_with_sign(table: NoiseTable, positive: bool) -> int:
    for index in range(TABLE_ROWS):
        if (table.row(index << 52) > 0) == positive:
            return index << 52
    raise AssertionError("no row of that sign")


# 1. unit keys


def test_unit_key_is_stable_per_secret_and_unit(key_a: DistortionKey, key_b: DistortionKey) -> None:
    first = unit_key(key_a, "club", ("7",))
    assert first == unit_key(DistortionKey(SECRET_A), "club", ("7",))
    assert 0 <= first < 2**64
    assert first != unit_key(key_b, "club", ("7",))
    assert first != unit_key(key_a, "club", ("8",))
    assert first != unit_key(key_a, "account", ("7",))


# 2. cell key


def test_cell_key_ignores_order_and_sharding() -> None:
    rng = random.Random(5)
    keys = [rng.getrandbits(64) for _ in range(50)]
    whole = cell_key(keys)
    shuffled = keys[:]
    rng.shuffle(shuffled)
    assert cell_key(shuffled) == whole
    shards = [keys[:13], keys[13:30], keys[30:]]
    assert cell_key([cell_key(s) for s in shards]) == whole
    assert 0 <= whole < 2**64
    assert cell_key([2**64 - 1, 2]) == 1


# 3. the noise table


def test_table_has_exact_zero_sum_symmetry_and_a_hole(table_a: NoiseTable) -> None:
    rows = table_a.rows
    assert len(rows) == TABLE_ROWS == 4096
    assert sum(rows) == 0
    assert sorted(rows) == sorted(-v for v in rows)
    assert all(isinstance(v, Fraction) for v in rows)
    assert all(table_a.hole <= abs(v) <= 1 for v in rows)


def test_table_order_is_keyed(
    table_a: NoiseTable, table_b: NoiseTable, key_a: DistortionKey
) -> None:
    assert NoiseTable(key_a).rows == table_a.rows
    assert table_a.rows != table_b.rows
    assert sorted(table_a.rows) == sorted(table_b.rows)


def test_table_lookups_use_the_top_twelve_bits(table_a: NoiseTable) -> None:
    ck = (5 << 52) | 12345
    assert table_a.row(ck) == table_a.rows[5]
    assert table_a.extra(ck) in set(table_a.rows)


# 4. consistency


def test_same_units_get_the_same_noise_in_two_statistics(
    key_a: DistortionKey, table_a: NoiseTable
) -> None:
    units = [unit_key(key_a, "club", (str(i),)) for i in range(12)]
    totals = [100, 90, 80, 70, 60, 55, 50, 45, 40, 35, 30, 25]
    one = perturb_cell(totals, table_a, cell_key(units), RULE, DEFAULT_BASE, 0)
    two = perturb_cell(totals, table_a, cell_key(reversed(units)), RULE, DEFAULT_BASE, 0)
    assert one == two
    other = unit_key(key_a, "club", ("99",))
    assert cell_key([*units, other]) != cell_key(units)


# 5. non-dominated noise is bounded


def test_non_dominated_noise_is_within_the_base_share(table_a: NoiseTable) -> None:
    totals = [Fraction(100 + i) for i in range(15)]
    total = sum(totals)
    x1 = max(totals)
    seen = set()
    for index in range(0, TABLE_ROWS, 64):
        result = perturb_cell(totals, table_a, index << 52, RULE, DEFAULT_BASE, 6)
        assert not result.withheld
        noise = Fraction(result.value) - total
        assert abs(noise) <= Fraction(DEFAULT_BASE) * x1 + Fraction(1, 10**6)
        seen.add(noise > 0)
    assert seen == {True, False}


# 6. dominated cells


@pytest.mark.parametrize("positive", [True, False])
def test_dominated_cell_clears_the_direct_check_for_both_signs(
    table_a: NoiseTable, positive: bool
) -> None:
    totals = [950, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5]
    x1, x2 = 950, 14
    ck = _ck_with_sign(table_a, positive)
    result = perturb_cell(totals, table_a, ck, RULE, DEFAULT_BASE, 0)
    assert not result.withheld
    assert abs(Fraction(result.value) - x2 - x1) >= P * x1 - 1
    assert (result.value > sum(totals)) == positive
    for extra in range(0, TABLE_ROWS, 257):
        res = perturb_cell(totals, table_a, ck | extra, RULE, DEFAULT_BASE, 0)
        assert abs(Fraction(res.value) - x2 - x1) >= P * x1 - 1


# 7. empty, zero, negative, small, two-value


def test_empty_and_all_zero_cells_get_no_noise(table_a: NoiseTable) -> None:
    for totals in ([], [0, 0, 0]):
        result = perturb_cell(totals, table_a, 123 << 52, RULE, DEFAULT_BASE, 2)
        assert not result.withheld
        assert result.value == 0


def test_negative_unit_is_withheld_with_a_named_reason(table_a: NoiseTable) -> None:
    result = perturb_cell([10, 20, -1] + [30] * 10, table_a, 1 << 52, RULE, DEFAULT_BASE, 0)
    assert result.withheld
    assert result.value is None
    assert result.reason == NEGATIVE_UNIT


def test_small_and_two_value_cells_stay_withheld(table_a: NoiseTable) -> None:
    small = perturb_cell([10, 20, 30], table_a, 1 << 52, RULE, DEFAULT_BASE, 0)
    assert small.withheld and small.value is None
    two_valued = perturb_cell([5] * 6 + [9] * 6, table_a, 1 << 52, RULE, DEFAULT_BASE, 0)
    assert two_valued.withheld and two_valued.value is None


# 8. rounding


def test_rounding_is_half_away_from_zero_on_the_scale() -> None:
    assert round_half_away(Fraction(5, 2), 0) == 3
    assert round_half_away(Fraction(-5, 2), 0) == -3
    assert round_half_away(Fraction(125, 1000), 2) == Decimal("0.13")
    assert round_half_away(Fraction(-125, 1000), 2) == Decimal("-0.13")
    assert round_half_away(Fraction(7, 3), 2) == Decimal("2.33")
    assert isinstance(round_half_away(Fraction(7, 3), 0), int)


def test_result_is_an_int_on_scale_zero_and_a_decimal_otherwise(table_a: NoiseTable) -> None:
    totals = [Decimal("100.10") + i for i in range(14)]
    whole = perturb_cell(totals, table_a, 9 << 52, RULE, DEFAULT_BASE, 0)
    cents = perturb_cell(totals, table_a, 9 << 52, RULE, DEFAULT_BASE, 2)
    assert type(whole.value) is int
    assert isinstance(cents.value, Decimal)
    assert cents.value == cents.value.quantize(Decimal("0.01"))


# 9. the audit


def _cell(released: str, x1: int, x2: int, dominated: bool = True) -> AuditCell:
    return AuditCell(Fraction(released), Fraction(x1), Fraction(x2), dominated)


def test_audit_direct_check_passes_and_fails() -> None:
    cells = [_cell("1100", 950, 5), _cell("400", 40, 30, dominated=False)]
    total = AuditCell(Fraction(1500), Fraction(0), Fraction(0), False)
    assert audit(cells, total, RULE, DEFAULT_TOLERANCE) is None
    too_close = [_cell("960", 950, 5), cells[1]]
    total = AuditCell(Fraction(1360), Fraction(0), Fraction(0), False)
    assert audit(too_close, total, RULE, DEFAULT_TOLERANCE) == AUDIT_FAILED


def test_audit_differencing_failure_falls_back_with_the_reason() -> None:
    cells = [_cell("1100", 950, 5), _cell("400", 40, 30, dominated=False)]
    # The cell passes on its own, but the total minus the other cell sits on x1 + x2.
    total = AuditCell(Fraction(955 + 400), Fraction(0), Fraction(0), False)
    assert audit(cells, total, RULE, Fraction(1)) == AUDIT_FAILED
    assert AUDIT_FAILED == "perturbation did not clear the audit"


def test_audit_additivity_tolerance_boundary() -> None:
    cells = [_cell("1100", 500, 20), _cell("1100", 500, 20)]
    tolerance = Fraction(1, 20)
    on_edge = AuditCell(Fraction(2200) * 20 / 21, Fraction(0), Fraction(0), False)
    # |2200 - T| = 0.05 * T exactly at T = 2200 / 1.05.
    assert audit(cells, on_edge, RULE, tolerance) is None
    past = AuditCell(Fraction(2200) * 20 / 21 - 1, Fraction(0), Fraction(0), False)
    assert audit(cells, past, RULE, tolerance) == AUDIT_FAILED


# widen-only parameters


def test_parameters_may_widen_never_narrow() -> None:
    assert validate_base(DEFAULT_BASE) == Fraction(DEFAULT_BASE)
    assert validate_base("0.2") == Fraction(1, 5)
    with pytest.raises(ValueError):
        validate_base("0.05")
    with pytest.raises(ValueError):
        validate_base("1.5")
    assert validate_tolerance(DEFAULT_TOLERANCE) == Fraction(DEFAULT_TOLERANCE)
    with pytest.raises(ValueError):
        validate_tolerance("0.01")
    with pytest.raises(ValueError):
        validate_tolerance("1")


# nothing secret in text


def test_no_secret_or_table_value_in_repr_or_errors(
    key_a: DistortionKey, table_a: NoiseTable
) -> None:
    result = perturb_cell([10] * 11, table_a, 3 << 52, RULE, DEFAULT_BASE, 0)
    shown = " ".join([repr(table_a), str(table_a), repr(result), repr(AuditCell(1, 1, 1, True))])
    assert SECRET_A.decode() not in shown
    assert not re.search(r"\d\.\d{6,}", shown)
    for sample in (table_a.rows[0], table_a.rows[1]):
        assert str(sample) not in shown
    with pytest.raises(ValueError) as caught:
        validate_base("0.01")
    assert SECRET_A.decode() not in str(caught.value)


def test_module_text_avoids_the_banned_wording() -> None:
    text = Path(_cells.__file__).read_text(encoding="utf-8")
    lowered = text.lower()
    assert "differential" not in lowered
    assert "privacy budget" not in lowered
    assert not re.search(r"\bDP\b", text)
    assert "free" + "ze" not in lowered
    assert chr(0x2013) not in text and chr(0x2014) not in text


def test_audit_checks_a_dominated_total_directly() -> None:
    cells = [_cell("500", 40, 30, dominated=False), _cell("470", 45, 35, dominated=False)]
    # One club holds most of the whole: the total is dominated even when no region is.
    near = AuditCell(Fraction(975), Fraction(900), Fraction(70), True)
    assert audit(cells, near, RULE, Fraction(1)) == AUDIT_FAILED
    far = AuditCell(Fraction(1070), Fraction(900), Fraction(70), True)
    assert audit(cells, far, RULE, Fraction(1)) is None
