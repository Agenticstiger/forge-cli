# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The intervals of the audit's figures: exact for a share, bootstrapped for the excess, a
t interval for the classifier's repeats, and the verdict an interval gives against a threshold."""

from __future__ import annotations

import math
from decimal import Decimal
from fractions import Fraction

import pytest

from fluid_build.profiler.audit import intervals

pytestmark = pytest.mark.unit

_GRID = [
    (0, 1),
    (1, 1),
    (0, 10),
    (3, 10),
    (10, 10),
    (1, 1000),
    (7, 1000),
    (500, 1000),
    (999, 1000),
    (0, 10**6),
    (1, 10**6),
    (370, 10**6),
    (500_000, 10**6),
    (10**6, 10**6),
    (10**6 - 1, 10**6),
]


@pytest.mark.parametrize("alpha", [0.05, 0.01])
@pytest.mark.parametrize(("hits", "rows"), _GRID)
def test_the_exact_interval_agrees_with_the_beta_quantiles(hits, rows, alpha):
    stats = pytest.importorskip("scipy.stats")
    low, high = intervals.clopper_pearson(hits, rows, alpha)
    half = alpha / 2
    want_low = 0.0 if hits == 0 else float(stats.beta.ppf(half, hits, rows - hits + 1))
    want_high = 1.0 if hits == rows else float(stats.beta.ppf(1 - half, hits + 1, rows - hits))
    assert low == pytest.approx(want_low, abs=1e-9)
    assert high == pytest.approx(want_high, abs=1e-9)


@pytest.mark.parametrize(("hits", "rows"), _GRID)
def test_the_exact_interval_holds_the_share_and_stays_in_0_to_1(hits, rows):
    low, high = intervals.clopper_pearson(hits, rows)
    assert 0.0 <= low <= hits / rows <= high <= 1.0


def test_no_hit_in_n_rows_gives_the_closed_form_upper_bound():
    _, high = intervals.clopper_pearson(0, 100)
    assert high == pytest.approx(1 - 0.025 ** (1 / 100), abs=1e-9)


def test_an_exact_interval_with_no_rows_is_refused():
    with pytest.raises(ValueError):
        intervals.clopper_pearson(0, 0)


def test_the_bootstrap_is_the_same_on_every_run_and_holds_the_point():
    point = intervals.excess_of(Fraction(300), Fraction(100), Fraction(2000), Fraction(1, 2))
    first = intervals.bootstrap_excess(300, 100, 2000, Fraction(1, 2))
    second = intervals.bootstrap_excess(300, 100, 2000, Fraction(1, 2))
    assert first == second
    assert first[0] <= float(point) <= first[1]


def test_the_bootstrap_narrows_as_the_rows_grow():
    small = intervals.bootstrap_excess(300, 100, 2000, Fraction(1, 2))
    large = intervals.bootstrap_excess(3000, 1000, 20000, Fraction(1, 2))
    assert (large[1] - large[0]) < (small[1] - small[0])


def test_copies_of_every_training_row_give_a_degenerate_interval_at_1():
    assert intervals.bootstrap_excess(1000, 0, 1000, Fraction(1, 2)) == (1.0, 1.0)


def test_the_bootstrap_agrees_with_the_exact_interval_when_there_are_no_ties():
    # no ties, baseline 0: the excess is the share, a binomial one
    low, high = intervals.bootstrap_excess(100, 0, 1000, Fraction(0))
    exact_low, exact_high = intervals.clopper_pearson(100, 1000)
    assert low == pytest.approx(exact_low, abs=0.012)
    assert high == pytest.approx(exact_high, abs=0.012)


def test_the_t_interval_uses_four_degrees_of_freedom():
    low, high = intervals.t_interval(0.5, 0.01)
    assert low == pytest.approx(0.5 - 2.776445 * 0.01, abs=1e-6)
    assert high == pytest.approx(0.5 + 2.776445 * 0.01, abs=1e-6)


@pytest.mark.parametrize("se", [float("nan"), float("inf"), -0.1])
def test_an_unusable_spread_gives_no_interval(se):
    assert intervals.t_interval(0.5, se) is None


def test_the_t_interval_stays_in_0_to_1():
    assert intervals.t_interval(0.99, 0.05) == (pytest.approx(0.99 - 2.776445 * 0.05), 1.0)


@pytest.mark.parametrize(
    ("low", "high", "threshold", "passes_when", "verdict"),
    [
        ("0.01", "0.05", "0.2", "atMost", "passed"),
        ("0.01", "0.2", "0.2", "atMost", "passed"),
        ("0.1", "0.3", "0.2", "atMost", "inconclusive"),
        ("0.21", "0.3", "0.2", "atMost", "failed"),
        ("0.7", "0.9", "0.6", "atLeast", "passed"),
        ("0.5", "0.9", "0.6", "atLeast", "inconclusive"),
        ("0.1", "0.5", "0.6", "atLeast", "failed"),
    ],
)
def test_a_verdict_is_decided_by_which_side_of_the_threshold_the_interval_lies(
    low, high, threshold, passes_when, verdict
):
    assert (
        intervals.verdict(Decimal(low), Decimal(high), Decimal(threshold), passes_when) == verdict
    )


def test_an_interval_is_stated_rounded_outward_to_the_value_places():
    low, high = intervals.stated(0.123456, 0.2000001)
    assert (low, high) == (Decimal("0.123"), Decimal("0.201"))
    assert intervals.stated(0.0, 1.0) == (Decimal("0"), Decimal("1"))
    assert intervals.stated(-0.5, 0.5) == (Decimal("-0.5"), Decimal("0.5"))


def test_the_level_is_public_and_stated():
    assert intervals.LEVEL == "0.95"
    assert math.isclose(float(intervals.LEVEL), 0.95)


def test_a_continued_fraction_that_does_not_converge_raises_and_returns_nothing(monkeypatch):
    monkeypatch.setattr(intervals, "_MOST_STEPS", 1)
    with pytest.raises(intervals.IntervalError):
        intervals._fraction(0.5, 2.0, 3.0)


@pytest.mark.parametrize("alpha", [0.0, 1.0, -0.1, 2.0])
def test_an_alpha_outside_0_to_1_is_refused(alpha):
    with pytest.raises(ValueError):
        intervals.clopper_pearson(1, 10, alpha)
