# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The interval every realism target is decided on: Student's t, the expanded tails, the
bootstrap over seeds and the closure."""

from __future__ import annotations

import math
from statistics import NormalDist

import pytest

from benchmarks.realism import intervals

# Student's t quantiles to 12 digits (reference values, as SciPy's stats.t.ppf gives them)
T_QUANTILES = [
    (0.975, 1, 12.706204736174698),
    (0.975, 2, 4.302652729749464),
    (0.975, 4, 2.7764451051977987),
    (0.975, 9, 2.2621571627409915),
    (0.975, 29, 2.045229642132703),
    (0.995, 4, 4.604094871415897),
]


@pytest.mark.parametrize("p, df, expected", T_QUANTILES)
def test_student_t_quantile(p, df, expected):
    assert intervals.student_t_quantile(p, df) == pytest.approx(expected, rel=1e-10)
    assert intervals.student_t_quantile(1 - p, df) == pytest.approx(-expected, rel=1e-10)
    assert intervals.student_t_cdf(expected, df) == pytest.approx(p, abs=1e-10)


def test_the_expanded_tail_for_five_seeds():
    stretch = math.sqrt(5 / 4) * 2.7764451051977987
    assert intervals.tail(0.95, 5) == pytest.approx(NormalDist().cdf(-stretch), rel=1e-9)
    assert intervals.tail(0.95, 5, expanded=False) == pytest.approx(0.025)
    assert intervals.tail(0.95, 1) == pytest.approx(0.025)
    # the expansion shrinks toward the plain tail as the seeds grow
    assert intervals.tail(0.95, 5) < intervals.tail(0.95, 30) < 0.025


def test_quantile_interpolates_like_numpy():
    values = [1.0, 2.0, 4.0, 8.0]
    assert intervals.quantile(values, 0.0) == 1.0
    assert intervals.quantile(values, 1.0) == 8.0
    assert intervals.quantile(values, 0.5) == pytest.approx(3.0)


def test_the_bootstrap_is_the_same_for_the_same_seed_and_covers_the_mean():
    samples = {"m": [0.024, 0.025, 0.026, 0.0245, 0.0255]}
    first = intervals.bootstrap(samples, lambda v: intervals.mean(v["m"]), replicates=5000, seed=7)
    again = intervals.bootstrap(samples, lambda v: intervals.mean(v["m"]), replicates=5000, seed=7)
    assert first == again
    assert first["observed"] == pytest.approx(0.025)
    assert (
        min(samples["m"])
        <= first["lower"]
        < first["observed"]
        < first["upper"]
        <= max(samples["m"])
    )
    assert first["n"] == 5


def test_a_single_value_stays_fixed_in_every_replicate():
    samples = {"one": [3.0], "many": [1.0, 2.0, 3.0, 4.0, 5.0]}
    found = intervals.bootstrap(samples, lambda v: intervals.mean(v["one"]), replicates=200, seed=1)
    assert found["lower"] == found["upper"] == 3.0
    assert found["n"] == 5


def test_closure_is_the_share_of_the_gap_removed():
    values = {"m": [0.03], "low": [0.12], "floor": [0.01]}
    assert intervals.gap_closure("m", "low", "floor", values) == pytest.approx(0.09 / 0.11)
    vanished = {"m": [0.1], "low": [0.01], "floor": [0.02]}
    assert math.isnan(intervals.gap_closure("m", "low", "floor", vanished))


def test_a_replicate_with_no_finite_statistic_is_counted_not_sorted():
    samples = {"m": [0.05], "low": [0.05, 0.06, 0.04, 0.07, 0.05], "floor": [0.049]}
    found = intervals.bootstrap(
        samples,
        lambda v: intervals.gap_closure("m", "low", "floor", v),
        replicates=200,
        seed=1,
    )
    # A draw of "low" whose mean is not above the floor (0.049) has no gap: some replicates
    # vanish and are counted, and the rest still give a finite interval.
    assert 0 < found["invalid"] < 200
    assert math.isfinite(found["lower"]) and math.isfinite(found["upper"])
    flat = {"m": [1.0], "low": [1.0], "floor": [1.0]}
    gone = intervals.bootstrap(
        flat, lambda v: intervals.gap_closure("m", "low", "floor", v), replicates=100, seed=1
    )
    assert gone["invalid"] == 100 and math.isnan(gone["lower"]) and math.isnan(gone["observed"])


def test_met_reads_the_bound_on_the_side_of_the_claim():
    found = {"lower": 0.38, "upper": 0.45, "observed": 0.41}
    assert intervals.met(found, ">=", 0.40) == (False, 0.38)
    assert intervals.met(found, "<=", 0.45) == (True, 0.45)
    with pytest.raises(ValueError):
        intervals.met(found, "<", 0.4)


def test_too_few_replicates_are_refused():
    with pytest.raises(ValueError, match="at least 100"):
        intervals.bootstrap(
            {"m": [1.0, 2.0]}, lambda v: intervals.mean(v["m"]), replicates=10, seed=1
        )
