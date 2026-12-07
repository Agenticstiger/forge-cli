# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a distorted profile refuses before it reads a record, and by name afterwards.

The records are a gym's dues (``tests/profiler/_gym.py``).
"""

from __future__ import annotations

import pytest

from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import (
    DISTORTED,
    contract,
    no_reading,
    rows,
    secret,
)  # noqa: F401

pytestmark = pytest.mark.unit


def _with_a_loose_number():
    built = contract()
    built["exposes"][0]["contract"]["schema"].append({"name": "visits", "type": "number"})
    return built


def test_an_unmasked_number_without_precision_is_refused_before_any_record_is_read(
    tmp_path, no_reading
):
    data = rows(300)
    for each in data:
        each["visits"] = "12.5"
    with pytest.raises(ProfileError) as refused:
        _gym.profile(_with_a_loose_number(), _gym.write(tmp_path, data), release=DISTORTED)
    assert refused.value.event == "profile_distorted_type"
    assert "dues.visits" in str(refused.value)
    assert refused.value.context.get("read") == "nothing: no record was read"
