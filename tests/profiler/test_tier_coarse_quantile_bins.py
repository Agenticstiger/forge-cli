# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The bin counts of a ``quantile/2`` of a sensitive column, under ``--tier coarse``.

A ``quantile/2`` group states how many records lie below its bin and through it, which are
differences of the counts of a histogram on the same bins. A coarse profile rounds a sensitive
histogram's cells to the share step, so it rounds these counts to the same base: finer counts
would let a reader difference the two into cells finer than the step. The group is withheld when
the coarser counts can no longer place the order statistic in its bin.

The records are a gym's dues with a confidential ``visits`` column on no declared range, which
gets quantiles on its type's ladder.
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler._stats import load_backend
from tests.profiler import _gym

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)
#: One value in each bin of the ladder -9.2e18, -1e11, -1000, 20000, 2e12, 9.2e18.
VALUES = [-2 * 10**11, -5000, 500, 30000, 3 * 10**12]


def _dues(counts: List[int], sensitivity: str = "confidential"):
    built = _gym.contract()
    built["exposes"][0]["contract"]["schema"].append(
        {"name": "visits", "type": "int", "sensitivity": sensitivity}
    )
    data: List[Dict[str, Any]] = []
    for value, count in zip(VALUES, counts, strict=True):
        data.extend({**row, "visits": value} for row in _gym.rows(count))
    return built, data


def _profile(tmp_path, counts, sensitivity="confidential", release=COARSE):
    built, data = _dues(counts, sensitivity)
    asked = {
        "_schemaURL": URL,
        "tables": {
            "dues": {
                "rowCount": True,
                "columns": {"visits": {"domain": "number", "statistics": ["quantile/2"]}},
            }
        },
    }
    request = load_backend().read_request(json.dumps(asked), name="dues.yml")
    return _gym.profile(built, _gym.write(tmp_path, data), request=request, release=release)


def _groups(result):
    found = {}
    for each in result.document["tables"]["dues"]["columns"]["visits"]["statistics"]:
        if each["definition"] == "quantile/2":
            (group,) = each["groups"]
            found[each["level"]] = group
    return found


def test_the_counts_of_a_sensitive_quantile_are_multiples_of_the_share_base(tmp_path):
    result = _profile(tmp_path, [97, 263, 301, 311, 228])
    groups = _groups(result)
    assert {g["status"] for g in groups.values()} == {"F"}
    for group in groups.values():
        base = max(5, math.ceil(0.05 * group["k"]))
        assert base == 60
        for field in ("k", "binBelow", "binThrough"):
            assert group[field] % base == 0, (field, group)
    assert groups["0.25"]["binBelow"] == 120  # 97 at the rounding base would be 95
    # the reader of the document accepts what was written (the profile run reads it back too)
    load_backend().check_document(result.canonical.decode("utf-8"))


def test_a_full_profile_keeps_the_counts_at_the_rounding_base(tmp_path):
    result = _profile(tmp_path, [97, 263, 301, 311, 228], release=conf.Release(("full",)))
    assert _groups(result)["0.25"]["binBelow"] == 95


def test_a_quantile_of_a_column_that_is_not_sensitive_keeps_the_rounding_base(tmp_path):
    result = _profile(tmp_path, [97, 263, 301, 311, 228], sensitivity="internal")
    assert _groups(result)["0.25"]["binBelow"] == 95


def test_a_group_the_share_step_leaves_unable_to_place_the_order_statistic_is_withheld(tmp_path):
    result = _profile(tmp_path, [590, 15, 300, 150, 145])
    groups = _groups(result)
    # the median's rank, 600, lies in a bin of 15 records between 590 and 605: at a base of 60
    # both counts become 600, which no longer places the rank in the bin
    assert groups["0.5"] == {"group": "", "status": "C"}
    assert groups["0.25"]["status"] == "F" or groups["0.25"] == {"group": "", "status": "C"}
    for group in groups.values():
        if group["status"] == "F":
            assert group["binThrough"] % 60 == 0 and group["binBelow"] % 60 == 0
    load_backend().check_document(result.canonical.decode("utf-8"))
