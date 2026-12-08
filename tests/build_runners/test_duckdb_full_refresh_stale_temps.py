# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A full-refresh local landing sweeps the stale temp file an interrupted run left.

A landing goes through a temp file beside its target (``.<file>.<run>.fluid-append``) and a
rename. A run killed part way through the write leaves that temp behind, with a run id no later
run reuses, so only a sweep removes it. The append path swept one a day old; the full-refresh
path wrote the same temp and never swept, so it stayed for good.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from tests.build_runners.test_duckdb_incremental_append_union import (  # noqa: E402
    _contract,
    _seqs,
    _source,
)

pytestmark = pytest.mark.unit

ROWS = [(1, "2024-01-01 12:00:00"), (2, "2024-01-01 12:01:00"), (3, "2024-01-01 12:02:00")]
DAY = 24 * 3600


def _land(tmp_path: Path, fmt: str) -> int:
    contract = _contract(tmp_path, fmt, mode="full_refresh")
    return execute_duckdb_build(contract["builds"][0], contract, tmp_path)


def _interrupted_write(lake: Path, fmt: str, run: str, age_seconds: float) -> Path:
    """What a killed COPY leaves: a partial file of the temp name, from a run id of its own."""
    temp = lake / f".events.{fmt}.{run}.fluid-append"
    temp.write_bytes(b"PAR1" + b"\x00" * 4096)  # the front of a file that never got its footer
    then = time.time() - age_seconds
    os.utime(temp, (then, then))
    return temp


@pytest.mark.parametrize("fmt", ["parquet", "csv"])
def test_a_full_refresh_removes_a_temp_from_an_interrupted_run_once_it_is_a_day_old(tmp_path, fmt):
    _source(tmp_path, ROWS)
    lake = tmp_path / "lake"
    lake.mkdir()
    stale = _interrupted_write(lake, fmt, "killedrun", 2 * DAY)

    assert _land(tmp_path, fmt) == 0

    assert not stale.exists()
    assert sorted(p.name for p in lake.iterdir()) == [f"events.{fmt}"]
    assert _seqs(lake / f"events.{fmt}", fmt) == [1, 2, 3]


@pytest.mark.parametrize("fmt", ["parquet", "csv"])
def test_a_full_refresh_keeps_a_temp_younger_than_a_day(tmp_path, fmt):
    """It may belong to a run still writing, so the append path's one-day rule applies."""
    _source(tmp_path, ROWS)
    lake = tmp_path / "lake"
    lake.mkdir()
    live = _interrupted_write(lake, fmt, "liverun", DAY / 2)

    assert _land(tmp_path, fmt) == 0

    assert live.exists()
    assert _seqs(lake / f"events.{fmt}", fmt) == [1, 2, 3]


def test_a_full_refresh_sweeps_only_its_own_targets_temps(tmp_path):
    _source(tmp_path, ROWS)
    lake = tmp_path / "lake"
    lake.mkdir()
    other = lake / ".other.parquet.killedrun.fluid-append"
    other.write_bytes(b"x")
    then = time.time() - 2 * DAY
    os.utime(other, (then, then))

    assert _land(tmp_path, "parquet") == 0

    assert other.exists()


def test_a_second_full_refresh_still_replaces_the_file(tmp_path):
    _source(tmp_path, ROWS)
    assert _land(tmp_path, "parquet") == 0
    _source(tmp_path, ROWS[:1])
    assert _land(tmp_path, "parquet") == 0
    names: List[str] = sorted(p.name for p in (tmp_path / "lake").iterdir())
    assert names == ["events.parquet"]
    assert _seqs(tmp_path / "lake" / "events.parquet", "parquet") == [1]
