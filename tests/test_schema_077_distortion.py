# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The 0.7.7 schema accepts the type-keeping masking strategies and the contributor key."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import fluid_build
from fluid_build.schema_manager import FluidSchemaManager
from tests.distortion import _gym

pytestmark = pytest.mark.unit

SCHEMA_FILE = "fluid-schema-0.7.7.json"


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


@pytest.mark.parametrize(
    "key, name",
    [("secretKeyring", "distortion.gym-entry"), ("secretEnv", "FLUID_DISTORTION_GYM")],
)
def test_a_secret_source_in_its_namespace_is_accepted(manager, key, name):
    rule = {"column": "amount", "strategy": "scale", "params": {key: name}}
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


_PASTED = "pasted real secret 7f3a9c1e"  # pragma: allowlist secret
#: A name outside the distortion namespace is reported at the field, never repeated.
_OTHER = "AWS_SECRET_ACCESS_KEY"  # pragma: allowlist secret (a variable name)


@pytest.mark.parametrize(
    ("strategy", "key", "pasted"),
    [
        ("scale", "secretEnv", _PASTED),
        ("scale", "secretEnv", _OTHER),
        ("shift", "secretKeyring", _PASTED),
        ("hash", "saltEnv", _PASTED),
        ("encrypt", "keyEnv", _PASTED),
    ],
)
def test_a_secret_pasted_into_a_variable_name_is_not_echoed(manager, strategy, key, pasted):
    rule = {"column": "amount", "strategy": strategy, "params": {key: pasted}}
    result = manager.validate_contract(_rule(_gym.contract(), rule), offline_only=True)
    assert not result.is_valid
    text = " ".join(str(e) for e in result.errors) + " " + repr(result.errors)
    assert key in text  # the error is reported at the field
    assert pasted not in text


def _privacy(doc):
    return _gym.expose(doc, "dues")["policy"]["privacy"]


@pytest.mark.parametrize(
    "members",
    [
        {"sensitiveSums": "suppress"},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["region"]}},
        {
            "sensitiveSums": "perturb",
            "perturbation": {"groupBy": ["a", "b", "c", "d", "e", "f", "g", "h"]},
        },
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["region"], "basePercent": 10}},
        {
            "sensitiveSums": "perturb",
            "perturbation": {
                "groupBy": ["region"],
                "basePercent": 12.5,
                "secretEnv": "FLUID_DISTORTION_GYM_KEY",  # pragma: allowlist secret
            },
        },
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["region"], "basePercent": 100}},
        {
            "sensitiveSums": "perturb",
            "perturbation": {
                "groupBy": ["region"],
                "secretKeyring": "distortion.gym-entry",  # pragma: allowlist secret
            },
        },
    ],
)
def test_cell_perturbation_shapes_are_accepted(manager, members):
    doc = _gym.contract()
    _privacy(doc).update(members)
    result = manager.validate_contract(doc, offline_only=True)
    assert result.is_valid, result.errors


@pytest.mark.parametrize(
    "members",
    [
        {"sensitiveSums": "noise"},
        {"sensitiveSums": True},
        {"sensitiveSums": "perturb"},
        {"sensitiveSums": "perturb", "perturbation": {}},
        {"sensitiveSums": "perturb", "perturbation": {"basePercent": 10}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": []}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["a", "a"]}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": list("abcdefghi")}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": "region"}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": [""]}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["r"], "basePercent": 5}},
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["r"], "basePercent": 101}},
        {
            "sensitiveSums": "perturb",
            "perturbation": {
                "groupBy": ["r"],
                "secretEnv": "FLUID_DISTORTION_K",  # pragma: allowlist secret
                "secretKeyring": "distortion.e",  # pragma: allowlist secret
            },
        },
        {
            "sensitiveSums": "perturb",
            "perturbation": {
                "groupBy": ["r"],
                "secretEnv": "lower",  # pragma: allowlist secret
            },
        },
        {"sensitiveSums": "perturb", "perturbation": {"groupBy": ["r"], "unknown": 1}},
        {"sensitiveSums": "perturb", "perturbation": "x"},
        {"perturbation": {"groupBy": ["r"], "basePercent": 10}},
        {"sensitiveSums": "suppress", "perturbation": {"groupBy": ["r"], "basePercent": 10}},
    ],
)
def test_bad_cell_perturbation_shapes_are_refused(manager, members):
    doc = _gym.contract()
    _privacy(doc).update(members)
    assert not _valid(manager, doc)


_OUTSIDE_THE_NAMESPACE = [
    ("secretEnv", "AWS_SECRET_ACCESS_KEY"),  # pragma: allowlist secret
    ("secretEnv", "GYM_SUMS_SECRET"),  # pragma: allowlist secret
    ("secretEnv", "OTHER_FLUID_DISTORTION_GYM"),  # pragma: allowlist secret
    ("secretEnv", "FLUID_DISTORTION_" + "A" * 101),  # pragma: allowlist secret
    ("secretKeyring", "snowflake.password"),  # pragma: allowlist secret
    ("secretKeyring", "gym-entry"),  # pragma: allowlist secret
    ("secretKeyring", "distortion."),  # pragma: allowlist secret
]


@pytest.mark.parametrize(("member", "name"), _OUTSIDE_THE_NAMESPACE)
def test_a_perturbation_secret_outside_the_distortion_namespace_is_refused(manager, member, name):
    doc = _gym.contract()
    _privacy(doc).update(
        sensitiveSums="perturb", perturbation={"groupBy": ["region"], member: name}
    )
    result = manager.validate_contract(doc, offline_only=True)
    assert not result.is_valid
    text = " ".join(str(e) for e in result.errors) + " " + repr(result.errors)
    assert member in text  # reported at the field
    assert name not in text  # and the name given is not repeated


def _patterns_of(node, member, found):
    """Every ``pattern`` the schema gives a property called *member*."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict) and isinstance(props.get(member), dict):
            found.append(props[member].get("pattern"))
        for each in node.values():
            _patterns_of(each, member, found)
    elif isinstance(node, list):
        for each in node:
            _patterns_of(each, member, found)
    return found


@pytest.mark.parametrize("member", ["secretEnv", "secretKeyring"])
def test_a_perturbation_secret_takes_the_pattern_a_distortion_rule_takes(member):
    schema = json.loads((Path(fluid_build.__file__).parent / "schemas" / SCHEMA_FILE).read_text())
    found = _patterns_of(schema, member, [])
    # the masking params, which name a source in the distortion namespace, and the perturbation
    assert len(found) >= 2 and None not in found
    assert len(set(found)) == 1, found
