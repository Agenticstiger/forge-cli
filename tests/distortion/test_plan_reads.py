# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The columns a distortion plan reads, so a caller can load the records it needs."""

from __future__ import annotations

import pytest

from fluid_build.distortion import _apply, _keys
from tests.distortion import _world

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}


def _plan():
    plan = _apply.DistortionPlan.build(_world.contract(), environ=ENV)
    assert plan is not None
    return plan


def test_a_plan_reads_the_columns_it_moves_recomputes_and_keys_by_contributor():
    reads = _plan().reads("dues")
    assert {"amount", "paid_on", "period_start", "total", "months", "club_id"} <= reads
    assert "dues_id" not in reads


def test_a_plan_reads_the_keys_a_summary_joins_on_both_sides():
    plan = _plan()
    assert {"club_id", "dues_total"} <= plan.reads("club")
    assert {"club_id", "amount"} <= plan.reads("dues")


def test_an_expose_the_plan_does_not_touch_reads_nothing():
    assert _plan().reads("no_such_expose") == set()
