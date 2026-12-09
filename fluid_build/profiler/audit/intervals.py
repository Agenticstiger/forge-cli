# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Confidence intervals for the audit's figures, and the verdict an interval gives.

Every interval is two-sided at :data:`LEVEL` (a public constant, stated in each entry).

``exact-match`` is a share of ``n`` synthetic rows, a binomial count: the exact
Clopper-Pearson interval (:func:`clopper_pearson`). The endpoints are quantiles of a beta
distribution, found here with the regularised incomplete beta function (a continued fraction,
after Numerical Recipes' ``betacf``) and bisection, so scipy stays out of the runtime
dependencies; the tests check it against ``scipy.stats.beta.ppf``. The pattern is that of
statsmodels' ``proportion_confint(method="beta")`` (BSD-3-Clause) and of the per-attack interval
in Anonymeter's framework (Giomi et al., PoPETs 2023), which also reports the difference
between an attack's success on the training and on the control records.

``nearest-record`` is an affine map of a share whose rows score 1 (nearer the training sample),
the baseline (a tie) or 0, so a resample of the rows is a multinomial draw from the three
counts: :func:`bootstrap_excess` is the percentile bootstrap of that, with a fixed public seed so
a rerun reads the same.

``membership-inference`` is the mean of the classifier's repeats: :func:`t_interval` is a
Student t interval on its standard error (four degrees of freedom, SynthEval's five repeats).

What an interval covers, and what it does not: the sampling of the synthetic rows (the first two)
or the classifier's own randomness (the third). It does not cover the sampling of the training
and holdout records, the 20,000-row cap on the distance checks, or a classifier that is simply
the wrong attack. A verdict that rests on it says so by being ``inconclusive`` when the interval
lies on both sides of the threshold.

Standard library only, except :func:`bootstrap_excess`, which imports numpy (a ``[profile]``
dependency) when it runs. A message here names no count.
"""

from __future__ import annotations

import math
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from fractions import Fraction
from typing import Optional, Tuple

__all__ = [
    "BOOTSTRAP_RESAMPLES",
    "BOOTSTRAP_SEED",
    "IntervalError",
    "LEVEL",
    "PLACES",
    "bootstrap_excess",
    "clopper_pearson",
    "excess_of",
    "stated",
    "t_interval",
    "verdict",
]

#: The coverage of every interval, stated in each entry.
LEVEL = "0.95"
_ALPHA = 1 - float(LEVEL)

#: Decimal places an interval's ends are stated to (the places a value is stated to).
PLACES = 3

#: Fixed and public: a rerun over the same counts reads the same interval.
BOOTSTRAP_SEED = 5_150_113
BOOTSTRAP_RESAMPLES = 2_000

#: Student t quantile at 0.975 with 4 degrees of freedom: SynthEval repeats its classifier 5 times.
_T_975_DF4 = 2.7764451051977987


#: The most terms of the continued fraction; past it the figure is refused, never guessed.
_MOST_STEPS = 10_000


class IntervalError(ArithmeticError):
    """The continued fraction did not converge: no figure is returned in its place."""


def _incomplete_beta(x: float, a: float, b: float) -> float:
    """The regularised incomplete beta function I_x(a, b).

    Evaluated with the continued fraction of the incomplete beta function, by the modified
    Lentz method (Press et al., Numerical Recipes, ``betacf``; the same algorithm as Cephes'
    ``incbet``), switching to the symmetric form where it converges faster.
    """
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _fraction(x, a, b) / a
    return 1.0 - front * _fraction(1.0 - x, b, a) / b


def _fraction(x: float, a: float, b: float) -> float:
    tiny = 1e-300
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1.0)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    result = d
    for m in range(1, _MOST_STEPS):
        numerator = m * (b - m) * x / ((a + 2.0 * m - 1.0) * (a + 2.0 * m))
        d = 1.0 + numerator * d
        c = 1.0 + numerator / c
        d = 1.0 / (d if abs(d) > tiny else tiny)
        result *= d * (c if abs(c) > tiny else tiny)
        numerator = -(a + m) * (a + b + m) * x / ((a + 2.0 * m) * (a + 2.0 * m + 1.0))
        d = 1.0 + numerator * d
        c = 1.0 + numerator / c
        d = 1.0 / (d if abs(d) > tiny else tiny)
        step = d * (c if abs(c) > tiny else tiny)
        result *= step
        if abs(step - 1.0) < 1e-15:
            return result
    raise IntervalError("the incomplete beta function did not converge")


def _beta_quantile(q: float, a: float, b: float) -> float:
    """The *q* quantile of Beta(a, b), by bisection on :func:`_incomplete_beta`."""
    low, high = 0.0, 1.0
    for _ in range(200):
        middle = (low + high) / 2.0
        if _incomplete_beta(middle, a, b) < q:
            low = middle
        else:
            high = middle
        if high - low < 1e-16:
            break
    return (low + high) / 2.0


def clopper_pearson(hits: int, rows: int, alpha: float = _ALPHA) -> Tuple[float, float]:
    """The exact two-sided interval of a share of *hits* in *rows*, at ``1 - alpha``
    (:data:`LEVEL` by default)."""
    if rows < 1 or not 0 <= hits <= rows:
        raise ValueError("a share needs at least one row and a count from 0 to the rows")
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha is a number from 0 to 1, exclusive")
    half = alpha / 2.0
    low = 0.0 if hits == 0 else _beta_quantile(half, hits, rows - hits + 1)
    high = 1.0 if hits == rows else _beta_quantile(1.0 - half, hits + 1, rows - hits)
    return low, high


def excess_of(nearer: Fraction, tied: Fraction, rows: Fraction, baseline: Fraction) -> Fraction:
    """The nearest-record excess of the counts: ``(share - b) / (1 - b)``, a tie counting *b*."""
    share = (nearer + tied * baseline) / rows
    return (share - baseline) / (1 - baseline)


def bootstrap_excess(nearer: int, tied: int, rows: int, baseline: Fraction) -> Tuple[float, float]:
    """The percentile bootstrap interval, at :data:`LEVEL`, of the nearest-record excess.

    Each synthetic row is nearer the training sample, tied, or neither; a resample of the rows
    is a multinomial draw of *rows* from those three shares. The seed is public.
    """
    import numpy as np

    if rows < 1 or nearer < 0 or tied < 0 or nearer + tied > rows:
        raise ValueError("the counts must be rows of one table")
    b = float(baseline)
    generator = np.random.default_rng(BOOTSTRAP_SEED)
    shares = [nearer / rows, tied / rows, (rows - nearer - tied) / rows]
    draws = generator.multinomial(rows, shares, size=BOOTSTRAP_RESAMPLES)
    excess = ((draws[:, 0] + draws[:, 1] * b) / rows - b) / (1.0 - b)
    half = _ALPHA / 2.0
    low, high = (float(each) for each in np.quantile(excess, [half, 1.0 - half]))
    point = float(excess_of(Fraction(nearer), Fraction(tied), Fraction(rows), baseline))
    return min(low, point), max(high, point)


def t_interval(mean: float, standard_error: float) -> Optional[Tuple[float, float]]:
    """``mean`` plus or minus the t quantile times *standard_error*, held to 0 to 1; ``None`` when
    the spread is not a finite non-negative number (a single repeat has none)."""
    if not (math.isfinite(standard_error) and standard_error >= 0.0):
        return None
    half = _T_975_DF4 * standard_error
    return max(0.0, mean - half), min(1.0, mean + half)


def stated(low: float, high: float) -> Tuple[Decimal, Decimal]:
    """The ends rounded outward to :data:`PLACES` places: down for the low end, up for the high."""
    unit = Decimal(1).scaleb(-PLACES)
    return (
        Decimal(repr(low)).quantize(unit, rounding=ROUND_FLOOR),
        Decimal(repr(high)).quantize(unit, rounding=ROUND_CEILING),
    )


def verdict(low: Decimal, high: Decimal, threshold: Decimal, passes_when: str) -> str:
    """``passed`` when the whole interval is on the passing side of *threshold*, ``failed`` when
    the whole interval is on the failing side, else ``inconclusive``."""
    if passes_when == "atMost":
        if high <= threshold:
            return "passed"
        return "failed" if low > threshold else "inconclusive"
    if low >= threshold:
        return "passed"
    return "failed" if high < threshold else "inconclusive"
