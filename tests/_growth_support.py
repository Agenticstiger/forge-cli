# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Assert that work grows linearly with its input, without asserting a time.

A bound such as ``elapsed < 1.0`` measures the machine as much as the code: a shared runner
that is busy for a few seconds fails a loop that takes milliseconds when it has the core to
itself. What a "linear time" test means to say is that the cost does not grow faster than the
input. So this runs the same work on an input of ``small`` and of ``small * factor``, takes
each cost as the least CPU time of a few runs, and bounds the ratio. CPU time of this process
is what another process on the machine does not add to; the least of several runs is what a
pause in one of them does not raise; and the garbage collector is off while a run is timed, as
``timeit`` does it, so a collection that falls in one run and not another is not read as cost.
A linear cost reads about ``factor``, a quadratic one about ``factor ** 2``, so a bound of
``factor * allowance`` tells them apart with room for noise.
"""

from __future__ import annotations

import gc
import time
from typing import Callable, Tuple, TypeVar

T = TypeVar("T")

#: The clock a cost is read from: this process's CPU time. A name of its own so the tests of this
#: module can put a clock they move by hand in its place and read no time at all.
_clock = time.process_time


def cost_of(
    build: Callable[[int], T],
    run: Callable[[T], object],
    size: int,
    rounds: int,
    stop_above: float = float("inf"),
) -> float:
    """The least CPU seconds of ``rounds`` runs of ``run`` on the input ``build(size)``.

    No more runs once one has cost more than ``stop_above``: the cost is already past the
    bound it is read against, and a cost that grows too fast should fail in one run, not in
    ``rounds`` of them.
    """
    material = build(size)
    least = float("inf")
    collecting = gc.isenabled()
    gc.disable()
    try:
        for _ in range(rounds):
            started = _clock()
            run(material)
            least = min(least, _clock() - started)
            if least > stop_above:
                break
    finally:
        if collecting:
            gc.enable()
    return least


def costs(
    build: Callable[[int], T],
    run: Callable[[T], object],
    *,
    small: int,
    factor: int = 16,
    rounds: int = 3,
    stop_above: float = float("inf"),
) -> Tuple[float, float]:
    """The CPU seconds of ``run`` on ``small`` and on ``small * factor``.

    ``build`` makes an input of a given size and is not timed. One run on the small input
    comes first and is dropped, so a first call (an import, a compiled pattern) is not read as
    cost.
    """
    run(build(small))
    return (
        cost_of(build, run, small, rounds),
        cost_of(build, run, small * factor, rounds, stop_above),
    )


def growth_ratio(
    build: Callable[[int], T],
    run: Callable[[T], object],
    *,
    small: int,
    factor: int = 16,
    rounds: int = 3,
) -> float:
    """How many times longer ``run`` takes on ``small * factor`` than on ``small``."""
    at_small, at_large = costs(build, run, small=small, factor=factor, rounds=rounds)
    # A cost below the clock's step reads as zero: take one step as the floor, so a run that
    # is too short to measure is not read as an infinite ratio.
    return at_large / max(at_small, 1e-6)


def assert_linear_growth(
    build: Callable[[int], T],
    run: Callable[[T], object],
    *,
    small: int,
    factor: int = 16,
    allowance: float = 4.0,
    rounds: int = 3,
    ceiling: float = 30.0,
) -> None:
    """Fail when ``run`` costs more than ``allowance`` times as much per step of growth as a
    linear cost would: the ratio of the cost at ``small * factor`` to the cost at ``small``
    must stay under ``factor * allowance``.

    With the defaults a linear cost reads about 16 and passes below 64, and a quadratic one
    reads about 256: each is four times from the bound, so a run that is slowed by a factor of
    several, or a constant-factor quadratic term, still lands on its own side. A ratio cannot see a linear cost that is simply large, so the cost at the
    large size is also held under ``ceiling`` CPU seconds: a backstop a free core meets in a
    fraction of a second, and a busy one cannot make a pass miss, because it counts CPU time.
    """
    at_small, at_large = costs(
        build, run, small=small, factor=factor, rounds=rounds, stop_above=ceiling
    )
    assert (
        at_large < ceiling
    ), f"{factor}x the input took {at_large:.1f} CPU seconds (the ceiling is {ceiling:.0f})"
    ratio = at_large / max(at_small, 1e-6)
    bound = factor * allowance
    assert ratio < bound, (
        f"{factor}x the input cost {ratio:.1f}x as much (linear is about {factor}x, "
        f"quadratic about {factor * factor}x; the bound is {bound:.0f}x)"
    )
