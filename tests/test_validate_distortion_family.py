# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` warns once per distortion rule that names no family."""

from __future__ import annotations

import copy

import pytest

from fluid_build.cli.validate import _distortion_family_check
from fluid_build.schema_manager import ValidationResult
from tests.distortion import _gym

pytestmark = pytest.mark.unit


def _warnings(doc):
    result = ValidationResult(True, [], [])
    _distortion_family_check(result, doc)
    return [w.message if hasattr(w, "message") else str(w) for w in result.warnings]


def test_one_warning_per_rule_without_a_family():
    doc = copy.deepcopy(_gym.CONTRACT)
    found = _warnings(doc)
    # dues.amount (scale), dues.paid_on (shift), account.plan_tier (permute)
    assert len(found) == 3
    assert all("params.family" in text for text in found)


def test_a_named_family_is_not_warned_about():
    doc = copy.deepcopy(_gym.CONTRACT)
    for expose in doc["exposes"]:
        for rule in expose.get("policy", {}).get("privacy", {}).get("masking", []):
            rule["params"] = {"family": "gym_family"}
    assert _warnings(doc) == []


def test_a_string_strategy_is_not_warned_about():
    doc = copy.deepcopy(_gym.CONTRACT)
    doc["exposes"][1]["policy"]["privacy"]["masking"] = [
        {"column": "plan_tier", "strategy": "hash"}
    ]
    found = _warnings(doc)
    assert len(found) == 2 and not any("plan_tier" in text for text in found)
