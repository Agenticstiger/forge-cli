# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How ``DATE(ts)`` moves when the timestamp it reads is distorted.

A shift moves a timestamp by whole days and keeps its time, so the date of the shifted
timestamp is the shifted date: the call passes a shift through. A scale moves numbers only,
and a timestamp it moved is not one a plain call can state, so that one is refused.
"""

from __future__ import annotations

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.profiler import distorted

pytestmark = pytest.mark.unit

MOVED = {("events", "ts"): ("shift", "family-a")}


def _motion(text: str, moved=MOVED):  # type: ignore[no-untyped-def]
    return distorted._motion_of(fs.parse(text), "events", moved)


def test_the_date_of_a_shifted_timestamp_moves_by_the_same_shift() -> None:
    assert _motion("DATE(ts)") == ("shift", "family-a")
    assert _motion("ADD_DAYS(DATE(ts), 1)") == ("shift", "family-a")


def test_the_date_of_an_unmoved_timestamp_does_not_move() -> None:
    assert _motion("DATE(ts)", {}) is None


def test_the_date_of_a_column_a_scale_moved_is_not_plain() -> None:
    with pytest.raises(distorted._NotPlain):
        _motion("DATE(ts)", {("events", "ts"): ("scale", "family-a")})
