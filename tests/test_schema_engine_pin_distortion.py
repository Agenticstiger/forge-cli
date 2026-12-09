# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The spec the simulation engine reads today refuses the distortion fields forge 0.7.7 adds."""

from __future__ import annotations

import copy
import json
from functools import partial
from pathlib import Path
from typing import Any, Dict

import pytest
from jsonschema import Draft7Validator
from jsonschema.validators import validator_for

pytestmark = pytest.mark.unit

# The FLUID version the simulation engine reads contracts against. When its spec pin moves to
# a version that carries these fields, change this and the expectation of this test flips.
ENGINE_SPEC_PIN = "0.7.6"
PREVIEW = "0.7.7"

SCHEMAS = Path(__file__).resolve().parent.parent / "fluid_build" / "schemas"


def _validator(version: str):
    schema = json.loads((SCHEMAS / f"fluid-schema-{version}.json").read_text(encoding="utf-8"))
    cls = validator_for(schema, default=Draft7Validator)
    return cls(schema)


def _contract(version: str) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "gym.dues",
        "name": "Gym dues",
        "metadata": {"owner": {"team": "gym-team"}},
        "exposes": [
            {
                "exposeId": "dues",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./out/dues.parquet"},
                },
                "policy": {"privacy": {}},
                "contract": {
                    "schema": [
                        {"name": "club", "type": "INT", "required": True},
                        {"name": "amount", "type": "DECIMAL(14,2)", "required": True},
                    ]
                },
            }
        ],
    }


def _with_contributor_key(doc):
    doc["exposes"][0]["policy"]["privacy"]["contributorKey"] = ["club"]
    return doc


def _with_scale_rule(doc):
    doc["exposes"][0]["policy"]["privacy"]["masking"] = [
        {"column": "amount", "strategy": "scale", "params": {"family": "money_2"}}
    ]
    return doc


def _with_perturbation(doc, **perturbation):
    """Opt the expose in to cell perturbation, with the *perturbation* members given."""
    privacy = doc["exposes"][0]["policy"]["privacy"]
    privacy.update(sensitiveSums="perturb", perturbation={"groupBy": ["club"], **perturbation})
    return doc


EXTENSIONS = {
    "contributorKey": (_with_contributor_key, "contributorKey"),
    "scale": (_with_scale_rule, "strategy"),
    "sensitiveSums": (_with_perturbation, "sensitiveSums"),
    "perturbation": (
        partial(
            _with_perturbation,
            basePercent=10,
            secretEnv="FLUID_DISTORTION_GYM_PERTURBATION",  # pragma: allowlist secret
        ),
        "perturbation",
    ),
    "perturbationKeyring": (
        partial(
            _with_perturbation,
            secretKeyring="distortion.gym-perturbation",  # pragma: allowlist secret
        ),
        "perturbation",
    ),
}


def _errors(version: str, doc):
    return list(_validator(version).iter_errors(doc))


def _mentions(errors, needle: str) -> bool:
    return any(
        needle in "/".join(str(p) for p in e.absolute_path) or needle in e.message for e in errors
    )


def test_control_contract_is_valid_under_the_engine_pin():
    assert _errors(ENGINE_SPEC_PIN, _contract(ENGINE_SPEC_PIN)) == []


@pytest.mark.parametrize("name", sorted(EXTENSIONS))
def test_engine_pin_refuses_the_distortion_fields(name):
    extend, needle = EXTENSIONS[name]
    errors = _errors(ENGINE_SPEC_PIN, extend(copy.deepcopy(_contract(ENGINE_SPEC_PIN))))
    assert errors, f"{ENGINE_SPEC_PIN} accepts {name}; the engine's spec pin has moved"
    if name in {"contributorKey", "sensitiveSums", "perturbation", "perturbationKeyring"}:
        assert any(e.validator == "additionalProperties" for e in errors)
    assert _mentions(errors, needle)


@pytest.mark.parametrize("name", sorted(EXTENSIONS))
def test_preview_schema_accepts_the_distortion_fields(name):
    extend, _ = EXTENSIONS[name]
    assert _errors(PREVIEW, extend(_contract(PREVIEW))) == []
