# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Bootstrap intervals over seeds, the interval every target is decided on.

A target's statistic is a function of per-seed values of one or more methods: the mean over a
method's seeds, or the closure, which combines three means. One bootstrap replicate resamples
every method's seeds with replacement, each method on its own, and recomputes the statistic. The
interval is the percentile interval of the replicates, expanded for a small number of seeds as
Hesterberg gives it ("What Teachers Should Know About the Bootstrap", The American Statistician
69(4), 2015, section 4.1): both tails are read at

    alpha' / 2 = Phi(-sqrt(n / (n - 1)) * t[n - 1, 1 - alpha / 2])

which widens the plain percentile interval, known to be too narrow for few observations, to
about the width of a t interval. With five seeds it reaches close to the range of the seeds.

Seeds, not rows, are resampled: each seed is one independent run of the whole method (a new
release, a new model, a new draw), so the spread over seeds is the method's own. Resampling the
synthetic rows of one run was tried and rejected: Cramér's V is biased in a resample, which moved
the replicates' centre away from the observed value.

Everything here is the standard library: ``random.Random`` with a fixed seed, ``math.fsum`` and
sorted order statistics, so the same inputs give the same interval on any machine.
"""

from __future__ import annotations

import math
import random
from statistics import NormalDist
from typing import Callable, Dict, Mapping, Sequence, Tuple

Samples = Mapping[str, Sequence[float]]


def student_t_cdf(t: float, df: int) -> float:
    """P(T <= t) for Student's t with an integer ``df`` >= 1, in closed form (Abramowitz and
    Stegun 26.7.3 and 26.7.4)."""
    if df < 1:
        raise ValueError("degrees of freedom must be at least 1")
    theta = math.atan(abs(t) / math.sqrt(df))
    c2 = math.cos(theta) ** 2
    if df % 2 == 0:
        term, total = 1.0, 1.0
        for k in range(1, df // 2):
            term *= c2 * (2 * k - 1) / (2 * k)
            total += term
        two_sided = math.sin(theta) * total
    else:
        if df == 1:
            two_sided = 2.0 * theta / math.pi
        else:
            term = math.cos(theta)
            total = term
            for k in range(1, (df - 1) // 2):
                term *= c2 * (2 * k) / (2 * k + 1)
                total += term
            two_sided = 2.0 / math.pi * (theta + math.sin(theta) * total)
    upper = 0.5 + 0.5 * two_sided
    return upper if t >= 0 else 1.0 - upper


def student_t_quantile(p: float, df: int) -> float:
    """The ``p`` quantile of Student's t with integer ``df``, by bisection to 1e-12."""
    if not 0.0 < p < 1.0:
        raise ValueError("p must be inside (0, 1)")
    if p < 0.5:
        return -student_t_quantile(1.0 - p, df)
    low, high = 0.0, 1.0
    while student_t_cdf(high, df) < p:
        high *= 2.0
    for _ in range(200):
        middle = 0.5 * (low + high)
        if student_t_cdf(middle, df) < p:
            low = middle
        else:
            high = middle
        if high - low < 1e-12:
            break
    return 0.5 * (low + high)


def tail(level: float, n: int, expanded: bool = True) -> float:
    """The probability read in each tail of a two-sided interval at ``level`` (0.95)."""
    alpha = 1.0 - level
    if not expanded or n < 2:
        return alpha / 2.0
    stretch = math.sqrt(n / (n - 1)) * student_t_quantile(1.0 - alpha / 2.0, n - 1)
    return NormalDist().cdf(-stretch)


def quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear interpolation between order statistics at q * (count - 1) (NumPy's default)."""
    if not sorted_values:
        raise ValueError("no values")
    position = q * (len(sorted_values) - 1)
    below = math.floor(position)
    above = min(below + 1, len(sorted_values) - 1)
    fraction = position - below
    return sorted_values[below] + (sorted_values[above] - sorted_values[below]) * fraction


def mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def bootstrap(
    samples: Samples,
    statistic: Callable[[Mapping[str, Sequence[float]]], float],
    *,
    replicates: int,
    seed: int,
    level: float = 0.95,
    expanded: bool = True,
) -> Dict[str, float]:
    """The observed statistic and its interval over ``replicates`` resamples of the seeds.

    ``samples`` maps a method to its per-seed values. A method with one value (the held-out rows)
    stays as it is in every replicate. ``n`` for the expansion is the fewest seeds among the
    methods that have more than one. A replicate whose statistic is not finite is left out of the
    interval and counted in ``invalid``; a caller decides what that means."""
    if replicates < 100:
        raise ValueError("at least 100 replicates")
    names = sorted(samples)
    for name in names:
        if not samples[name]:
            raise ValueError(f"{name}: no values")
    rng = random.Random(seed)
    observed = statistic({name: list(samples[name]) for name in names})
    values = []
    for _ in range(replicates):
        drawn = {}
        for name in names:
            pool = samples[name]
            drawn[name] = [pool[rng.randrange(len(pool))] for _ in range(len(pool))]
        values.append(statistic(drawn))
    finite = sorted(value for value in values if math.isfinite(value))
    invalid = len(values) - len(finite)
    counts = [len(samples[name]) for name in names if len(samples[name]) > 1]
    n = min(counts) if counts else 1
    each_tail = tail(level, n, expanded)
    return {
        "observed": observed,
        "lower": quantile(finite, each_tail) if finite else math.nan,
        "upper": quantile(finite, 1.0 - each_tail) if finite else math.nan,
        "tail": each_tail,
        "n": n,
        "invalid": invalid,
    }


def gap_closure(method: str, low: str, floor: str, values: Mapping[str, Sequence[float]]) -> float:
    """The share of the gap between ``low`` (every column independent) and ``floor`` (held-out
    real rows) that ``method`` removes: (mean(low) - mean(method)) / (mean(low) - mean(floor)).
    ``nan`` when ``low`` scores no worse than ``floor``, where the share has no meaning."""
    gap = mean(values[low]) - mean(values[floor])
    if gap <= 0:
        return math.nan
    return (mean(values[low]) - mean(values[method])) / gap


def met(interval: Mapping[str, float], op: str, threshold: float) -> Tuple[bool, float]:
    """Whether the interval's bound meets ``op threshold``: the upper bound for "<=", the lower
    bound for ">="; returns the verdict and the bound it was read from."""
    if op == "<=":
        return interval["upper"] <= threshold, interval["upper"]
    if op == ">=":
        return interval["lower"] >= threshold, interval["lower"]
    raise ValueError(f"unknown comparison {op!r}")
