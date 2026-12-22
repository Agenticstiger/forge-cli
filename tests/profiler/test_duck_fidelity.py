# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The statistics a profile measures across related tables, where the records are held.

Every world of :mod:`tests.profiler._duck_world` is profiled twice, every read held in DuckDB and
none, and the two documents must be byte-identical: whatever DuckDB counts is what the registry
forms from the values in Python, and whatever it cannot count exactly is formed in Python as
before. The tests also check that the held profile did count in DuckDB where it can, so the
equality says something about the counting.
"""

from __future__ import annotations

import itertools
import random
from collections import Counter
from typing import Any, List

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("flux_stats.rank_correlation")

from flux_stats.rank_correlation import kendall_s, spearman_a4  # noqa: E402

from fluid_build.profiler import _duck_ranks  # noqa: E402
from tests.profiler import _duck_world as world  # noqa: E402

pytestmark = pytest.mark.unit


def _cells(pairs):
    return [(x, y, count) for (x, y), count in Counter(pairs).items()]


def test_s_and_a4_from_cells_equal_the_registrys_over_every_small_data_set():
    for size in range(0, 5):
        for pairs in itertools.product(itertools.product(range(3), repeat=2), repeat=size):
            pairs = list(pairs)
            assert _duck_ranks.kendall_s_cells(_cells(pairs)) == kendall_s(pairs)
            assert _duck_ranks.spearman_a4_cells(_cells(pairs)) == spearman_a4(pairs)


def test_s_and_a4_from_cells_equal_the_registrys_over_random_data_sets():
    rng = random.Random(7)
    for _ in range(400):
        spread = rng.choice((1, 2, 5, 40, 10**6))
        pairs = [
            (rng.randint(-spread, spread), rng.randint(-spread, spread))
            for _ in range(rng.randint(0, 120))
        ]
        assert _duck_ranks.kendall_s_cells(_cells(pairs)) == kendall_s(pairs)
        assert _duck_ranks.spearman_a4_cells(_cells(pairs)) == spearman_a4(pairs)


class _Spy:
    """Which column pairs the held profile counted in DuckDB, and which it read in Python."""

    def __init__(self, monkeypatch: Any) -> None:
        self.counted: List[tuple] = []
        self.read: List[tuple] = []
        real = _duck_ranks.pair_cells

        def spying(held, first, second, *args, **kwargs):
            found = real(held, first, second, *args, **kwargs)
            (self.read if found is None else self.counted).append((first, second))
            return found

        monkeypatch.setattr(_duck_ranks, "pair_cells", spying)


@pytest.mark.parametrize("shape", world.SHAPES)
def test_a_held_profile_writes_the_bytes_of_one_read_in_python(tmp_path, monkeypatch, shape):
    world.write_tables(tmp_path, members=240, seed=3, shape=shape)
    world.write_contract(tmp_path)
    listed = world.profile(monkeypatch, tmp_path, held=False)
    spy = _Spy(monkeypatch)
    held = world.profile(monkeypatch, tmp_path, held=True)
    assert not listed.startswith("exit"), listed
    assert held == listed
    assert spy.counted, "the held profile counted no pair in DuckDB"
    if shape == "huge":
        # grid points past 128-bit integers: read in Python, with the same bytes
        assert all("big" in pair for pair in spy.read) and spy.read
    else:
        assert not spy.read


def test_the_pair_counts_leave_nothing_in_the_working_directory(tmp_path, monkeypatch):
    work = tmp_path / "w"
    world.write_tables(work, members=40, seed=1)
    world.write_contract(work)
    before = sorted(path.name for path in work.iterdir())
    world.profile(monkeypatch, work, held=True)
    assert sorted(path.name for path in work.iterdir()) == before
