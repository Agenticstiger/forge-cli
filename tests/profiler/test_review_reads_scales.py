# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The reader that serves a review file holds a JSON-lines number to its column's scale.

A coarse profile (its review file is on by default) and a full profile with ``--review-out`` read
the table through the recorded reads. A number with a fraction digit past the scale its
``decimal(p,s)`` states is refused there as it is on every other read.
"""

from __future__ import annotations

import pytest

from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract, rows, secret  # noqa: F401

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    data = rows()
    data[0]["amount"] = 12.345  # a number, never text: three places in a column of two
    return _gym.workspace(tmp_path / "work", monkeypatch, contract(), data)


COARSE = ("--tier", "coarse", "--out", "p.json")
FULL = ("--tier", "full", "--out", "p.json", "--review-out", "r.inside-review.json")


@pytest.mark.parametrize("tier", [COARSE, FULL], ids=["coarse", "full-with-review-out"])
def test_a_number_past_the_scale_is_refused_under_a_review(workspace, capsys, tier):
    code = _gym.run_profile(*tier)
    seen = capsys.readouterr()
    words = (seen.out + seen.err).split()
    assert code == 1 and "profile_source_unreadable" in words
    assert "scale of 2" in " ".join(words) and "12.345" not in words
    assert not (workspace / "p.json").exists()
