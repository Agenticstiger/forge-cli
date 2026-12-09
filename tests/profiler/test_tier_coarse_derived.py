# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column derived from a sensitive one, under ``--tier coarse``.

The distorted tier refuses an unlabelled column derived from a moved one; a coarse profile holds
the sensitive columns to its limits and so refuses an unlabelled column derived from one before it
reads a record, unless the contract says what the column is.
"""

from __future__ import annotations

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract, rows

pytestmark = pytest.mark.unit

COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)


def test_an_unlabelled_column_derived_from_a_sensitive_one_is_refused_before_reading(
    tmp_path, no_reading
):
    built = contract(rules=(), total=True, total_sensitivity=None)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=COARSE)
    assert refused.value.event == "profile_coarse_derived_not_sensitive"
    assert "dues.total" in str(refused.value)
    assert "sensitivity" in refused.value.context["next"]
    assert refused.value.context["read"] == "nothing: no record was read"


@pytest.mark.parametrize("label", ["confidential", "none", "internal"])
def test_a_derived_column_with_a_label_is_accepted_whatever_the_label(tmp_path, label):
    built = contract(rules=(), total=True, total_sensitivity=label)
    result = _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=COARSE)
    assert result.document["confidentiality"]["tier"] == ["coarse"]


def test_a_derived_column_of_a_table_that_is_sensitive_whole_is_accepted(tmp_path):
    built = contract(rules=(), total=True, total_sensitivity=None)
    built["exposes"][0]["policy"]["classification"] = "Confidential"
    result = _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=COARSE)
    assert result.document["confidentiality"]["tier"] == ["coarse"]


def test_a_derived_column_of_no_sensitive_column_is_not_asked_to_be_labelled(tmp_path):
    built = contract(rules=(), total=True, total_sensitivity=None, total_expr="ROUND(months, 2)")
    for column in built["exposes"][0]["contract"]["schema"]:
        if column["name"] == "months":
            column.pop("sensitivity")
    result = _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=COARSE)
    assert result.document["confidentiality"]["tier"] == ["coarse"]


def test_the_refusal_names_the_non_sensitive_values_it_accepts(tmp_path, no_reading):
    built = contract(rules=(), total=True, total_sensitivity=None)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=COARSE)
    hint = refused.value.context["next"]
    assert "internal" in hint and "cleartext" in hint
    assert "public" not in hint


def test_a_contract_whose_model_cannot_be_built_is_refused_not_passed(
    tmp_path, no_reading, monkeypatch
):
    from fluid_build.data_rules import _model

    def broken(_contract):
        raise ValueError("no model")

    monkeypatch.setattr(_model, "build", broken)
    built = contract(rules=(), total=True, total_sensitivity=None)
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, rows(total=True)), release=COARSE)
    assert refused.value.event == "profile_coarse_derived_unreadable"
    assert refused.value.context["read"] == "nothing: no record was read"
