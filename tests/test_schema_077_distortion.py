# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The 0.7.7 schema accepts the type-keeping masking strategies and the contributor key."""

from __future__ import annotations

import pytest

from fluid_build.schema_manager import FluidSchemaManager
from tests.distortion import _gym

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _valid(manager, doc) -> bool:
    return manager.validate_contract(doc, offline_only=True).is_valid


def _rule(doc, rule):
    _gym.expose(doc, "dues")["policy"]["privacy"]["masking"] = [rule]
    return doc


def test_the_gym_contract_is_valid(manager):
    result = manager.validate_contract(_gym.contract(), offline_only=True)
    assert result.is_valid, result.errors


@pytest.mark.parametrize("strategy", ["scale", "shift", "permute"])
def test_each_strategy_takes_a_family_and_a_secret_variable(manager, strategy):
    params = {"family": "money_2", "secretEnv": "FLUID_DISTORTION_GYM"}  # pragma: allowlist secret
    rule = {"column": "amount", "strategy": strategy, "params": params}
    assert _valid(manager, _rule(_gym.contract(), rule))


def test_a_variable_in_the_distortion_namespace_is_accepted(manager):
    params = {"secretEnv": "FLUID_DISTORTION_GYM"}  # pragma: allowlist secret
    rule = {"column": "amount", "strategy": "scale", "params": params}
    assert _valid(manager, _rule(_gym.contract(), rule))


def test_a_keyring_entry_is_accepted(manager):
    params = {"secretKeyring": "distortion.gym-entry"}  # pragma: allowlist secret
    rule = {"column": "amount", "strategy": "scale", "params": params}
    assert _valid(manager, _rule(_gym.contract(), rule))


@pytest.mark.parametrize(
    "params",
    [
        {"family": "1money"},
        {"family": "a" * 64},
        {"secretEnv": "lower"},  # pragma: allowlist secret
        {"secretEnv": "AWS_SECRET_ACCESS_KEY"},  # pragma: allowlist secret
        {"secretEnv": "GYM_AMOUNT_SECRET"},  # pragma: allowlist secret
        {"secretEnv": "FLUID_DISTORTION_"},  # pragma: allowlist secret
        {"secretEnv": "FLUID_DISTORTION_" + "A" * 101},  # pragma: allowlist secret
        {"secretKeyring": "a b"},  # pragma: allowlist secret
        {"secretKeyring": "snowflake.password"},  # pragma: allowlist secret
        {"secretKeyring": "gym-entry"},  # pragma: allowlist secret
        {"secretKeyring": "Distortion.gym"},  # pragma: allowlist secret
        {"secretKeyring": "distortion."},  # pragma: allowlist secret
        {"secretKeyring": "distortion." + "a" * 118},  # pragma: allowlist secret
    ],
)
def test_bad_params_are_refused(manager, params):
    rule = {"column": "amount", "strategy": "scale", "params": params}
    assert not _valid(manager, _rule(_gym.contract(), rule))


def test_an_unknown_strategy_is_still_refused(manager):
    assert not _valid(manager, _rule(_gym.contract(), {"column": "amount", "strategy": "blur"}))


@pytest.mark.parametrize(
    "key",
    [[], ["a"] * 2, [f"c{i}" for i in range(9)], "club_id", [1]],
)
def test_a_bad_contributor_key_is_refused(manager, key):
    doc = _gym.contract()
    _gym.expose(doc, "dues")["policy"]["privacy"]["contributorKey"] = key
    assert not _valid(manager, doc)


def test_eight_contributor_columns_are_accepted(manager):
    doc = _gym.contract()
    _gym.expose(doc, "dues")["policy"]["privacy"]["contributorKey"] = [f"c{i}" for i in range(8)]
    assert _valid(manager, doc)


def test_a_variable_name_outside_the_namespace_is_reported_at_the_field_and_not_echoed(manager):
    name = "AWS_SECRET_ACCESS_KEY"  # pragma: allowlist secret (a variable name)
    rule = {"column": "amount", "strategy": "scale", "params": {"secretEnv": name}}
    result = manager.validate_contract(_rule(_gym.contract(), rule), offline_only=True)
    assert not result.is_valid
    text = " ".join(str(e) for e in result.errors) + " " + repr(result.errors)
    assert "secretEnv" in text and name not in text


@pytest.mark.parametrize(
    ("strategy", "key"),
    [
        ("scale", "secretEnv"),
        ("shift", "secretKeyring"),
        ("hash", "saltEnv"),
        ("encrypt", "keyEnv"),
    ],
)
def test_a_secret_pasted_into_a_variable_name_is_not_echoed(manager, strategy, key):
    pasted = "pasted real secret 7f3a9c1e"  # pragma: allowlist secret
    rule = {"column": "amount", "strategy": strategy, "params": {key: pasted}}
    result = manager.validate_contract(_rule(_gym.contract(), rule), offline_only=True)
    assert not result.is_valid
    text = " ".join(str(e) for e in result.errors) + " " + repr(result.errors)
    assert key in text  # the error is reported at the field
    assert pasted not in text
