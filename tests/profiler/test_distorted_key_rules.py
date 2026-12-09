# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A scale or shift rule on a declared contributor key column is refused before any read.

Scaling or shifting a key column would regroup the contributors after the distortion. A permute
is a bijection on the declared levels, so it keeps the groups and is accepted.
"""

from __future__ import annotations

import pytest

from fluid_build.profiler import confidentiality
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract, rows, secret  # noqa: F401

pytestmark = pytest.mark.unit

DISTORTED = confidentiality.Release(("distorted",))


def _with_key(column):
    built = contract(contributor=True)
    built["exposes"][0]["policy"]["privacy"].update(contributorKey=[column])
    return built


@pytest.mark.parametrize("column", ["amount", "paid_on"])
def test_a_scale_or_shift_rule_on_the_key_is_refused_before_reading(tmp_path, reads, column):
    from fluid_build.profiler.runner import ProfileError

    with pytest.raises((ProfileError, ValueError)) as caught:
        _gym.profile(_with_key(column), _gym.write(tmp_path, rows()), release=DISTORTED)
    text = str(caught.value)
    assert column in text and "contributor key" in text, text
    assert reads == []


@pytest.mark.parametrize("secret_value", [None, "", "short", "x" * 64])
def test_the_refusal_of_a_moved_key_does_not_depend_on_the_secret(
    tmp_path, reads, monkeypatch, secret_value
):
    """The contract alone refuses a moved key: the refusal says nothing of whether the secret
    is set, empty, short or usable."""
    from fluid_build.profiler.runner import ProfileError

    if secret_value is None:
        monkeypatch.delenv("FLUID_DISTORTION_SECRET")
    else:
        monkeypatch.setenv("FLUID_DISTORTION_SECRET", secret_value)
    with pytest.raises(ProfileError) as caught:
        _gym.profile(_with_key("amount"), _gym.write(tmp_path, rows()), release=DISTORTED)
    assert caught.value.event == "profile_distorted_key_moved"
    assert reads == []


def test_a_permute_rule_on_the_key_is_accepted(tmp_path):
    result = _gym.profile(_with_key("club"), _gym.write(tmp_path, rows()), release=DISTORTED)
    assert result.document["confidentiality"]["tier"] == ["distorted"]
