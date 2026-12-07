# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Keyed draws: the scale factor's two-sided density, whole-day shifts and level permutations."""

from __future__ import annotations

from decimal import Decimal

import pytest

from fluid_build.distortion import _draws as d
from fluid_build.distortion._keys import DistortionKey

KEY = DistortionKey(b"gym-test-secret-0123456789abcdef-01")
OTHER = DistortionKey(b"gym-test-secret-0123456789abcdef-02")
BAND = d.DEFAULT_SCALE_BAND
LOW, HIGH = 1 + BAND.low, 1 + BAND.high


def _outside_hole(f: Decimal) -> bool:
    return LOW <= f <= HIGH or 2 - HIGH <= f <= 2 - LOW


class TestScaleDensity:
    def test_magnitude_inverse_cdf_end_points(self):
        assert d.factor_from_draws(True, 0.0, BAND) == LOW
        assert d.factor_from_draws(False, 0.0, BAND) == 2 - LOW
        assert abs(d.factor_from_draws(True, 1.0 - 2**-53, BAND) - HIGH) < Decimal("1e-6")

    def test_triangle_puts_three_quarters_of_a_side_below_its_midpoint(self):
        mid = (LOW + HIGH) / 2
        values = [d.factor_from_draws(True, (i + 0.5) / 4000, BAND) for i in range(4000)]
        share = sum(1 for v in values if v < mid) / len(values)
        assert abs(share - 0.75) < 0.01

    def test_every_family_factor_is_outside_the_hole_and_the_mean_is_one(self):
        factors = [d.scale_factor(KEY, f"family{i}") for i in range(4000)]
        assert all(_outside_hole(f) for f in factors)
        mean = sum(factors) / len(factors)
        assert abs(mean - 1) < Decimal("0.01")
        ups = sum(1 for f in factors if f > 1) / len(factors)
        assert 0.45 < ups < 0.55

    def test_factor_has_nine_places(self):
        f = d.scale_factor(KEY, "dues")
        assert f == f.quantize(Decimal("1e-9"))
        assert -f.as_tuple().exponent == d.FACTOR_PLACES

    def test_same_key_same_factor_two_keys_differ(self):
        assert d.scale_factor(KEY, "dues") == d.scale_factor(KEY, "dues")
        assert d.scale_factor(KEY, "dues") != d.scale_factor(OTHER, "dues")


class TestContributorFactors:
    def test_one_contributor_takes_one_tail_in_every_family(self):
        for club in [("club-1",), ("club-2",), ("club-3",), ("club-4",), ("club-5",)]:
            sides = {
                d.scale_factor(KEY, fam, contributor=club) > 1 for fam in ("dues", "fees", "x")
            }
            assert len(sides) == 1

    def test_contributors_differ_and_stay_fixed(self):
        clubs = [(f"club-{i}",) for i in range(300)]
        factors = [d.scale_factor(KEY, "dues", contributor=c) for c in clubs]
        assert len(set(factors)) == len(factors)
        assert factors == [d.scale_factor(KEY, "dues", contributor=c) for c in clubs]
        assert all(_outside_hole(f) for f in factors)
        ups = sum(1 for f in factors if f > 1) / len(factors)
        assert 0.4 < ups < 0.6

    def test_magnitude_differs_by_family_for_one_contributor(self):
        club = ("club-7",)
        assert d.scale_factor(KEY, "dues", contributor=club) != d.scale_factor(
            KEY, "fees", contributor=club
        )

    def test_composite_contributor_keys_do_not_collide(self):
        assert d.scale_factor(KEY, "dues", contributor=("a", "bc")) != d.scale_factor(
            KEY, "dues", contributor=("ab", "c")
        )

    def test_no_contributor_is_the_family_factor(self):
        assert d.scale_factor(KEY, "dues", contributor=None) == d.scale_factor(KEY, "dues")


class TestShift:
    def test_offsets_are_whole_days_outside_the_hole(self):
        band = d.DEFAULT_SHIFT_BAND
        days = [d.shift_days(KEY, f"dates{i}") for i in range(3000)]
        assert all(band.low <= abs(x) <= band.high for x in days)
        assert 0 not in days
        assert {x > 0 for x in days} == {True, False}
        assert len(set(days)) > 2 * (band.high - band.low)

    def test_stable_per_family_and_key(self):
        assert d.shift_days(KEY, "dates") == d.shift_days(KEY, "dates")
        assert [d.shift_days(KEY, f"f{i}") for i in range(20)] != [
            d.shift_days(OTHER, f"f{i}") for i in range(20)
        ]

    def test_band_must_be_ordered_and_positive(self):
        with pytest.raises(ValueError):
            d.ShiftBand(0, 10)
        with pytest.raises(ValueError):
            d.ShiftBand(10, 5)


class TestPermutation:
    LEVELS = ("basic", "plus", "premium", "family", "student", "senior", "day", "night")

    def test_is_a_bijection_on_the_levels(self):
        mapping = d.permutation(KEY, "tier", self.LEVELS)
        assert set(mapping) == set(self.LEVELS)
        assert sorted(mapping.values()) == sorted(self.LEVELS)

    def test_does_not_depend_on_the_order_levels_are_given(self):
        assert d.permutation(KEY, "tier", self.LEVELS) == d.permutation(
            KEY, "tier", tuple(reversed(self.LEVELS))
        )

    def test_two_keys_give_different_permutations(self):
        assert d.permutation(KEY, "tier", self.LEVELS) != d.permutation(OTHER, "tier", self.LEVELS)

    def test_a_draw_is_never_the_identity(self):
        # Two levels would draw the identity half the time: take the next draw instead.
        levels = ("fiction", "garden")
        for n in range(200):
            mapping = d.permutation(KEY, f"family_{n}", levels)
            assert mapping != {level: level for level in levels}, n
        for n in range(200):
            mapping = d.permutation(KEY, f"family_{n}", ("fiction", "garden", "travel"))
            assert any(k != v for k, v in mapping.items()), n

    def test_an_identity_draw_is_replaced_by_the_next_deterministic_draw(self):
        levels = ("fiction", "garden")
        first = [d.permutation(KEY, f"family_{n}", levels) for n in range(50)]
        assert first == [d.permutation(KEY, f"family_{n}", levels) for n in range(50)]
        assert all(sorted(m.values()) == sorted(levels) for m in first)

    def test_a_single_level_cannot_be_permuted(self):
        with pytest.raises(ValueError):
            d.permutation(KEY, "tier", ("only",))

    def test_duplicate_levels_are_refused(self):
        with pytest.raises(ValueError):
            d.permutation(KEY, "tier", ("a", "a", "b"))

    def test_levels_compare_in_nfc(self):
        mapping = d.permutation(KEY, "tier", ("café", "tea"))
        assert set(mapping) == {"café", "tea"}


class TestBand:
    def test_scale_band_must_keep_a_hole(self):
        with pytest.raises(ValueError):
            d.ScaleBand(Decimal("0"), Decimal("0.2"))
        with pytest.raises(ValueError):
            d.ScaleBand(Decimal("0.2"), Decimal("0.1"))
        with pytest.raises(ValueError):
            d.ScaleBand(Decimal("0.05"), Decimal("1"))


class TestBandDecimals:
    def test_a_band_bound_with_more_than_nine_decimals_is_refused(self):
        with pytest.raises(ValueError, match="decimal places"):
            d.ScaleBand(Decimal("0.123456789012"), Decimal("0.5"))
        with pytest.raises(ValueError, match="decimal places"):
            d.ScaleBand(Decimal("0.05"), Decimal("0.99999999999"))

    def test_the_widest_accepted_band_never_gives_a_factor_of_zero_or_leaves_the_band(self):
        band = d.ScaleBand(Decimal("0.123456789"), Decimal("0.999999999"))
        low, high = 1 + band.low, 1 + band.high
        for tail_up in (True, False):
            for v in [0.0, 1e-12, 0.25, 0.5, 0.75, 0.999999, 1.0 - 2**-53]:
                f = d.factor_from_draws(tail_up, v, band)
                assert f > 0
                assert low <= f <= high or 2 - high <= f <= 2 - low
