# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The growth check tells a linear cost from a quadratic one, and reads no time to do it.

Each test puts a clock it moves by hand in place of the CPU clock and has the work move that
clock by a cost it names, so the ratio the check reads is exact and every test fails by one
path only: the ratio, the ceiling, or neither. A test that timed real work would be a timing
test, which is what the check exists to replace.
"""

from __future__ import annotations

import gc
from typing import Callable, List

import pytest

from tests import _growth_support
from tests._growth_support import assert_linear_growth, costs, growth_ratio

pytestmark = pytest.mark.unit


class Clock:
    """A clock that moves only when the work says how long it took."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(_growth_support, "_clock", fake)
    return fake


def _sized(size: int) -> int:
    return size


def _costing(clock: Clock, cost: Callable[[int], float]) -> Callable[[int], None]:
    """Work that takes ``cost(size)`` seconds on an input of ``size``."""

    def run(size: int) -> None:
        clock.now += cost(size)

    return run


def test_a_linear_cost_reads_sixteen_and_passes(clock):
    run = _costing(clock, lambda n: n * 1e-6)
    assert growth_ratio(_sized, run, small=1_000) == pytest.approx(16)
    assert_linear_growth(_sized, run, small=1_000)


def test_a_quadratic_cost_reads_256_and_fails_the_ratio(clock):
    run = _costing(clock, lambda n: n * n * 1e-9)
    assert growth_ratio(_sized, run, small=1_000) == pytest.approx(256)
    with pytest.raises(AssertionError, match=r"cost 256\.0x as much"):
        assert_linear_growth(_sized, run, small=1_000)


def test_a_cost_that_does_not_grow_reads_one_and_passes(clock):
    run = _costing(clock, lambda n: 0.01)
    assert growth_ratio(_sized, run, small=1_000) == pytest.approx(1)
    assert_linear_growth(_sized, run, small=1_000)


def test_the_bound_is_the_factor_times_the_allowance(clock):
    run = _costing(clock, lambda n: n * 1e-6 if n < 4_000 else n * 2.5e-6)  # reads 20
    assert growth_ratio(_sized, run, small=500, factor=8) == pytest.approx(20)
    assert_linear_growth(_sized, run, small=500, factor=8)
    with pytest.raises(AssertionError, match=r"the bound is 16x"):
        assert_linear_growth(_sized, run, small=500, factor=8, allowance=2.0)


def test_a_cost_that_is_linear_but_too_large_fails_the_ceiling_alone(clock):
    run = _costing(clock, lambda n: n * 1e-3)  # reads 16, and 16 s at the large size
    assert_linear_growth(_sized, run, small=1_000, ceiling=30.0)
    with pytest.raises(AssertionError, match=r"took 16\.0 CPU seconds \(the ceiling is 5\)"):
        assert_linear_growth(_sized, run, small=1_000, ceiling=5.0)


def test_the_first_call_is_not_read_as_cost(clock):
    calls: List[int] = []

    def run(size: int) -> None:
        # A slow first call, as an import or a compile would be.
        clock.now += 0 if calls else 100.0
        calls.append(size)
        clock.now += size * 1e-6

    # One timed run per size, so only the dropped first call keeps the slow one out of the
    # small cost: were it read as cost, the ratio would read near zero.
    assert growth_ratio(_sized, run, small=1_000, rounds=1) == pytest.approx(16)


def test_each_cost_is_the_least_of_its_rounds(clock):
    calls: List[int] = []

    def run(size: int) -> None:
        calls.append(size)
        # The third run of each size is the cheap one; the others are as if paused.
        clock.now += size * 1e-6 * (1 if calls.count(size) % 3 == 0 else 5)

    at_small, at_large = costs(_sized, run, small=1_000, rounds=3)
    assert at_small == pytest.approx(1_000 * 1e-6)
    assert at_large == pytest.approx(16_000 * 1e-6)


def test_a_run_past_the_ceiling_is_not_repeated(clock):
    calls: List[int] = []

    def run(size: int) -> None:
        calls.append(size)
        clock.now += size * 1e-3

    with pytest.raises(AssertionError, match="CPU seconds"):
        assert_linear_growth(_sized, run, small=1_000, ceiling=5.0)
    # The warm-up and three rounds at the small size, then one run at the large size.
    assert calls == [1_000] * 4 + [16_000]


def test_the_garbage_collector_is_off_while_a_run_is_timed_and_back_on_after(clock):
    states: List[bool] = []

    def run(size: int) -> None:
        states.append(gc.isenabled())
        clock.now += size * 1e-6

    was = gc.isenabled()
    gc.enable()
    try:
        growth_ratio(_sized, run, small=1_000)
        assert gc.isenabled()
    finally:
        if not was:
            gc.disable()
    # The warm-up run is not timed; every timed run had the collector off.
    assert states[0] is True and set(states[1:]) == {False}


def test_the_garbage_collector_is_put_back_when_a_run_fails(clock):
    calls: List[int] = []

    def run(size: int) -> None:
        calls.append(size)
        if len(calls) > 1:  # the warm-up passes, the first timed run fails
            raise RuntimeError("the work failed")

    was = gc.isenabled()
    gc.enable()
    try:
        with pytest.raises(RuntimeError, match="the work failed"):
            costs(_sized, run, small=10)
        assert gc.isenabled()
    finally:
        if not was:
            gc.disable()
