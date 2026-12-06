# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The tests that run the history release's integer-program audits at their full size, and the
small table the audit's own tests read.

Each full-size test reads a whole budget of integer programs, so the default test run skips them;
the profiler's own CI job (``FLUID_PROFILE_AUDITS=1``) and the oracle's
(``FLUID_PROFILE_ORACLE=full``) run them.
"""

from __future__ import annotations

import os
from typing import List, Sequence, Tuple

import pytest

from fluid_build.profiler import cell_suppression

FULL_AUDITS = (
    os.environ.get("FLUID_PROFILE_AUDITS") == "1"
    or os.environ.get("FLUID_PROFILE_ORACLE") == "full"
)

needs_audits = pytest.mark.skipif(
    not FULL_AUDITS, reason="set FLUID_PROFILE_AUDITS=1 to run the release's full audits"
)


def square(
    cells: Sequence[int],
) -> Tuple[cell_suppression.Model, List[cell_suppression.Item], List[cell_suppression.Sum]]:
    """A 2 by 2 table ``a b / c d`` with its row and column sums known, its items and targets."""
    Fact, Sum, Item = cell_suppression.Fact, cell_suppression.Sum, cell_suppression.Item
    sums = [(0, 1), (2, 3), (0, 2), (1, 3)]
    model = cell_suppression.Model(
        4,
        tuple(
            Fact(Sum(each), sum(cells[at] for at in each), sum(cells[at] for at in each))
            for each in sums
        ),
    )
    items = [
        Item(Sum((at,)), cells[at], (Fact(Sum((at,)), cells[at], cells[at]),)) for at in range(4)
    ]
    return model, items, [Sum((at,)) for at in range(4)]
