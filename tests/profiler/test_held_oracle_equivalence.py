# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The oracles' worlds write the same profile whether their records are held in DuckDB or not.

The profile oracles (tests/profiler/test_history_column_oracle.py and
tests/profiler/test_reference_follow_oracle.py) build every world's records as Python lists,
which the profile measures in Python. Here each world is profiled twice: from those lists, and
from the same records held in DuckDB, as a file's are, so the profile measures what it can where
they are held. The two documents must be equal. The default run takes the first worlds of each
universe; ``FLUID_PROFILE_ORACLE=full`` takes every world.
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, List

import pytest

pytest.importorskip("flux_stats")
pytest.importorskip("duckdb")

from fluid_build.profiler import sources  # noqa: E402
from tests.profiler import _held  # noqa: E402
from tests.profiler import test_history_column_oracle as history_oracle  # noqa: E402
from tests.profiler import test_reference_follow_oracle as follow_oracle  # noqa: E402

FULL = os.environ.get("FLUID_PROFILE_ORACLE") == "full"
FIRST_WORLDS = 40


def _sample(worlds: List[Any]) -> List[Any]:
    if FULL or len(worlds) <= FIRST_WORLDS:
        return worlds
    step = len(worlds) / FIRST_WORLDS  # spread over the universe, not only its first worlds
    return [worlds[int(at * step)] for at in range(FIRST_WORLDS)]


def _both_ways(monkeypatch, worlds: List[Any], profile: Callable[[Any], Any]) -> int:
    """Profile every world from lists and held; return how many documents were compared.

    Every world must have had a read held, or the comparison would prove nothing about holding.
    """
    read = sources.read_columns  # the oracle's own reader, already in place
    compared = 0
    for world in worlds:
        listed = profile(world)
        held_reads: List[sources.SourceColumns] = []

        def holding(*args: Any, **kwargs: Any) -> sources.SourceColumns:
            found = _held.as_held(read(*args, **kwargs))
            if isinstance(found.values, sources.HeldColumns):
                held_reads.append(found)
            return found

        with monkeypatch.context() as patched:
            patched.setattr(sources, "read_columns", holding)
            held = profile(world)
        assert held_reads, world
        assert held == listed, world
        compared += 1
    return compared


@pytest.mark.parametrize(
    "universe",
    [history_oracle.D1, history_oracle.F2, history_oracle.F4, history_oracle.M1],
    ids=lambda universe: universe.name,
)
def test_history_oracle_worlds_profile_alike_when_held(monkeypatch, universe):
    audit = history_oracle._Audit(monkeypatch, universe)
    worlds = _sample(history_oracle._worlds(universe))
    assert _both_ways(monkeypatch, worlds, audit.profile) == len(worlds) > 0


@pytest.mark.parametrize(
    "universe", follow_oracle.UNIVERSES[:4], ids=lambda universe: universe.name
)
def test_follow_oracle_worlds_profile_alike_when_held(monkeypatch, universe):
    keys = [chr(ord("A") + at) for at in range(universe.keys)]
    if universe.edges:
        monkeypatch.setattr(
            follow_oracle.runner,
            "CHILDREN_EDGES",
            (*universe.edges, follow_oracle.disclosure.MAX_COUNT),
        )
    rule = follow_oracle.disclosure.DisclosureRule(
        universe.name, universe.minimum_cell, universe.zeros, universe.rounding, 2, "0.90", "0.10"
    )
    audit = follow_oracle._Audit(monkeypatch, keys, rule)
    worlds = _sample(
        follow_oracle._worlds(keys, universe.chains, universe.rows, universe.only_rows)
    )

    def profile(world: Any) -> Any:
        return json.loads(audit.profile(world).canonical)

    assert _both_ways(monkeypatch, worlds, profile) == len(worlds) > 0
