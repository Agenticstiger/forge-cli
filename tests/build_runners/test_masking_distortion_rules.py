# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Parsing the type-keeping masking strategies: scale, shift and permute."""

from __future__ import annotations

import pytest

from fluid_build.build_runners import _masking as m
from fluid_build.distortion import _keys

pytestmark = pytest.mark.unit


def _expose(*rules):
    return {
        "exposeId": "dues",
        "contract": {"schema": [{"name": "amount", "type": "DECIMAL(10,2)"}]},
        "policy": {"privacy": {"masking": list(rules)}},
    }


def test_default_variable_names_agree_with_the_core():
    assert m.DEFAULT_DISTORTION_SECRET_ENV == _keys.DEFAULT_SECRET_ENV


@pytest.mark.parametrize("strategy", ["scale", "shift", "permute"])
def test_a_distortion_rule_parses_and_is_not_a_string_strategy(strategy):
    (rule,) = m.masking_rules(_expose({"column": "amount", "strategy": strategy}))
    assert rule.distorting and not rule.appliable
    assert rule.family is None and rule.secret_env is None and rule.secret_keyring is None
    assert strategy in m.DISTORTION_STRATEGIES and strategy in m.SCHEMA_STRATEGIES
    assert strategy not in m.LANDING_STRATEGIES


def test_family_and_secret_params_are_read():
    params = {"family": "money", "secretEnv": "GYM_SECRET"}
    (rule,) = m.masking_rules(_expose({"column": "amount", "strategy": "scale", "params": params}))
    assert (rule.family, rule.secret_env) == ("money", "GYM_SECRET")
    assert rule.describe() == {"strategy": "scale", "family": "money", "secretEnv": "GYM_SECRET"}


def test_a_keyring_entry_is_read():
    params = {"secretKeyring": "gym-entry"}
    (rule,) = m.masking_rules(_expose({"column": "amount", "strategy": "shift", "params": params}))
    assert rule.secret_keyring == "gym-entry" and rule.secret_env is None


@pytest.mark.parametrize(
    "params",
    [
        {"secretEnv": "A_B", "secretKeyring": "entry"},
        {"family": "1bad"},
        {"family": "x" * 64},
        {"secretEnv": "lower"},
        {"secretKeyring": "bad entry"},
        {"keepLast": 2},
        {"secret": "literal-secret-value"},
        {"key": "literal-secret-value"},
    ],
)
def test_bad_params_are_refused_without_echoing_a_value(params):
    with pytest.raises(m.MaskingPolicyError) as err:
        m.masking_rules(_expose({"column": "amount", "strategy": "scale", "params": params}))
    assert "literal-secret-value" not in str(err.value)
    assert "lower" not in str(err.value).replace("lower case", "")


def test_family_is_refused_on_a_string_strategy():
    with pytest.raises(m.MaskingPolicyError):
        m.masking_rules(
            _expose({"column": "amount", "strategy": "hash", "params": {"family": "a"}})
        )


def test_declared_types_are_checked_for_string_strategies_only():
    expose = _expose({"column": "amount", "strategy": "scale"})
    m.check_declared_types(expose, m.masking_rules(expose))
    with pytest.raises(m.MaskingTypeIncompatible):
        hashed = _expose({"column": "amount", "strategy": "hash"})
        m.check_declared_types(hashed, m.masking_rules(hashed))


def test_only_string_strategies_change_the_landed_type():
    expose = _expose(
        {"column": "amount", "strategy": "scale"}, {"column": "other", "strategy": "hash"}
    )
    assert m.masked_column_types(expose) == {"other": "VARCHAR"}
