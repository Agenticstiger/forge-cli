# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column the privacy block withholds that is also sensitive keeps the privacy block's reason.

The contract's privacy block always wins over a coarse profile: an ask of a column both withhold is
named, and refused by ``--strict``, with the privacy block's reason, never the coarse one.
"""

from __future__ import annotations

import json

import pytest

from fluid_build.profiler import request as asked_for
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)


def test_a_privacy_block_reason_is_the_one_named_for_a_column_that_is_also_sensitive(tmp_path):
    built = _gym.contract(
        privacy={
            "formalDpRequired": False,
            "minimumCell": 300,
            "sensitiveColumns": [{"expose": "dues", "column": "amount"}],
        }
    )
    built_request = {
        "_schemaURL": URL,
        "tables": {
            "dues": {
                "rowCount": True,
                "columns": {
                    "amount": {"domain": "number", "metrics": ["quantiles"]},
                    "region": {"domain": "category", "statistics": ["levelHistogram/1"]},
                },
            }
        },
        "tier": "coarse",
    }
    asked = load_backend().read_request(json.dumps(built_request), name="dues.yml")
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path), request=asked, strict=True)
    named = {reason: what for reason, what in refused.value.context.items()}
    assert asked_for.COARSE_UNBINNED not in named
    assert any("quantiles of dues.amount" in what for what in named.values())
