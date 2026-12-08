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
    params = {"family": "money", "secretEnv": "FLUID_DISTORTION_GYM"}  # pragma: allowlist secret
    (rule,) = m.masking_rules(_expose({"column": "amount", "strategy": "scale", "params": params}))
    assert (rule.family, rule.secret_env) == ("money", "FLUID_DISTORTION_GYM")
    assert rule.describe() == {
        "strategy": "scale",
        "family": "money",
        "secretEnv": "FLUID_DISTORTION_GYM",  # pragma: allowlist secret
    }  # pragma: allowlist secret


#: Each way a rule names its secret, with the namespace the name must start in.
_SOURCES = [("secretEnv", "FLUID_DISTORTION_"), ("secretKeyring", "distortion.")]


@pytest.mark.parametrize(
    "key, name",
    [
        ("secretEnv", "FLUID_DISTORTION_SECRET"),
        ("secretEnv", "FLUID_DISTORTION_GYM"),
        ("secretKeyring", "distortion.gym-entry"),
    ],
)
def test_a_secret_source_in_its_namespace_is_read(key, name):
    params = {key: name}  # pragma: allowlist secret
    (rule,) = m.masking_rules(_expose({"column": "amount", "strategy": "shift", "params": params}))
    other = "secretKeyring" if key == "secretEnv" else "secretEnv"
    assert getattr(rule, "secret_env" if key == "secretEnv" else "secret_keyring") == name
    assert getattr(rule, "secret_keyring" if key == "secretEnv" else "secret_env") is None
    assert other not in rule.describe()


@pytest.mark.parametrize(
    "key, name",
    [
        # A contract may not name the operator's other credentials.
        ("secretEnv", "AWS_SECRET_ACCESS_KEY"),  # pragma: allowlist secret (a variable name)
        ("secretEnv", "GYM_AMOUNT_SECRET"),  # pragma: allowlist secret (a variable name)
        ("secretEnv", "GITHUB_TOKEN"),
        ("secretEnv", "FLUID_DISTORTION_"),
        ("secretEnv", "FLUID_PII_HASH_SECRET"),
        ("secretEnv", "FLUID_DISTORTION_" + "A" * 101),
        # The keyring holds stored credentials too.
        ("secretKeyring", "snowflake.password"),
        ("secretKeyring", "gym-entry"),
        ("secretKeyring", "Distortion.gym"),
        ("secretKeyring", "distortion"),
        ("secretKeyring", "distortion."),
        ("secretKeyring", "x.distortion.a"),
    ],
)
def test_a_secret_source_outside_its_namespace_is_refused_by_field_only(key, name):
    """The refusal says which field and its namespace, and repeats neither the name nor a value."""
    stem = dict(_SOURCES)[key]
    params = {key: name}
    with pytest.raises(m.MaskingPolicyError) as err:
        m.masking_rules(_expose({"column": "amount", "strategy": "scale", "params": params}))
    text = str(err.value)
    assert f"params.{key}" in text and stem in text
    assert name not in text.replace(stem, "")
    assert "password" not in text and "snowflake" not in text


@pytest.mark.parametrize(
    "params",
    [
        {
            "secretEnv": "FLUID_DISTORTION_B",  # pragma: allowlist secret
            "secretKeyring": "distortion.entry",  # pragma: allowlist secret
        },
        {"family": "1bad"},
        {"family": "x" * 64},
        {"secretEnv": "lower"},  # pragma: allowlist secret
        {"secretKeyring": "bad entry"},  # pragma: allowlist secret
        {"keepLast": 2},
        {"secret": "literal-secret-value"},  # pragma: allowlist secret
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


def test_default_bands_agree_with_the_core():
    from fluid_build.distortion import _draws

    assert _draws.DEFAULT_SCALE_BAND.low == m.Decimal(m.DEFAULT_MIN_PERCENT) / 100
    assert _draws.DEFAULT_SCALE_BAND.high == m.Decimal(m.DEFAULT_MAX_PERCENT) / 100
    assert (_draws.DEFAULT_SHIFT_BAND.low, _draws.DEFAULT_SHIFT_BAND.high) == (3, 60)


def _one(strategy, params):
    (rule,) = m.masking_rules(_expose({"column": "amount", "strategy": strategy, "params": params}))
    return rule


def test_the_default_bands_are_five_to_fifteen_percent_and_three_to_sixty_days():
    assert _one("scale", {}).band == (5, 15)
    assert _one("shift", {}).band == (3, 60)


def test_a_band_may_widen():
    assert _one("scale", {"minPercent": 5, "maxPercent": 40.5}).band == (5, m.Decimal("40.5"))
    assert _one("shift", {"minDays": 3, "maxDays": 365}).band == (3, 365)
    assert _one("shift", {"maxDays": 3650}).band == (3, 3650)


@pytest.mark.parametrize(
    ("strategy", "params", "named"),
    [
        ("scale", {"minPercent": 4.9}, "minPercent"),
        ("scale", {"minPercent": 0}, "minPercent"),
        ("scale", {"maxPercent": 14.9}, "maxPercent"),
        ("scale", {"maxPercent": 100}, "maxPercent"),
        ("scale", {"minPercent": 20}, "maxPercent"),
        ("scale", {"minPercent": 20, "maxPercent": 20}, "maxPercent"),
        ("scale", {"minPercent": True}, "minPercent"),
        ("scale", {"maxPercent": "20"}, "maxPercent"),
        ("shift", {"minDays": 2}, "minDays"),
        ("shift", {"maxDays": 59}, "maxDays"),
        ("shift", {"maxDays": 3651}, "maxDays"),
        ("shift", {"minDays": 70}, "maxDays"),
        ("shift", {"minDays": 3.5}, "minDays"),
        ("shift", {"maxDays": True}, "maxDays"),
    ],
)
def test_a_band_that_narrows_or_breaks_is_refused_naming_the_param(strategy, params, named):
    with pytest.raises(m.MaskingPolicyError, match=named):
        _one(strategy, params)


def test_band_params_belong_to_their_strategy():
    with pytest.raises(m.MaskingPolicyError):
        _one("shift", {"minPercent": 6})
    with pytest.raises(m.MaskingPolicyError):
        _one("scale", {"minDays": 6})
    with pytest.raises(m.MaskingPolicyError):
        _one("permute", {"minDays": 6})
