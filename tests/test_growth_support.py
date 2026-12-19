# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The growth check tells a linear cost from a quadratic one, and does not read a time."""

from __future__ import annotations

import pytest

from tests._growth_support import assert_linear_growth, growth_ratio

pytestmark = pytest.mark.unit


def _numbers(size: int) -> list:
    return list(range(size))


def _linear(items: list) -> int:
    total = 0
    for item in items:
        total += item
    return total


def _quadratic(items: list) -> int:
    total = 0
    for first in items:
        for second in items:
            total += first & second
    return total


def test_a_linear_cost_passes():
    assert_linear_growth(_numbers, _linear, small=20_000)


def test_a_quadratic_cost_fails():
    with pytest.raises(AssertionError, match="64x"):
        assert_linear_growth(_numbers, _quadratic, small=250)


def test_a_cost_that_does_not_grow_passes_and_reads_near_one():
    assert growth_ratio(_numbers, lambda items: sum(range(50_000)), small=1_000) < 3


def test_the_first_call_is_not_read_as_cost():
    calls = []

    def run(items: list) -> None:
        if not calls:
            _quadratic(items[:1_500])  # a slow first call, as an import or a compile would be
        calls.append(1)
        _linear(items)

    # One timed run per size, so nothing but the dropped first call hides the slow one: were it
    # read as cost, the small size would cost far more than the large one and the ratio would
    # read near zero.
    ratio = growth_ratio(_numbers, run, small=20_000, rounds=1)
    assert 3 < ratio < 24, ratio


def test_a_linear_cost_that_is_too_large_fails_the_ceiling():
    with pytest.raises(AssertionError, match="CPU seconds"):
        assert_linear_growth(_numbers, _linear, small=20_000, ceiling=0.0)
