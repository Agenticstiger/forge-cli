# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The spec the simulation engine reads today refuses a consumer's audience and clearance."""

from __future__ import annotations

import copy
import json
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
    return validator_for(schema, default=Draft7Validator)(schema)


def _contract(version: str) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "gym.dues",
        "name": "Gym dues",
        "metadata": {"owner": {"team": "gym-team"}},
        "consumers": [{"name": "partner_portal", "type": "application"}],
        "exposes": [
            {
                "exposeId": "dues",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./out/dues.parquet"},
                },
                "contract": {"schema": [{"name": "amount", "type": "DECIMAL(14,2)"}]},
            }
        ],
    }


def _with(version: str, field: str, value: str) -> Dict[str, Any]:
    doc = copy.deepcopy(_contract(version))
    doc["consumers"][0][field] = value
    return doc


def _errors(version: str, doc):
    return list(_validator(version).iter_errors(doc))


def test_control_contract_is_valid_under_the_engine_pin():
    assert _errors(ENGINE_SPEC_PIN, _contract(ENGINE_SPEC_PIN)) == []


@pytest.mark.parametrize(("field", "value"), [("audience", "external"), ("clearance", "internal")])
def test_engine_pin_refuses_the_consumer_fields(field, value):
    errors = _errors(ENGINE_SPEC_PIN, _with(ENGINE_SPEC_PIN, field, value))
    assert errors, f"{ENGINE_SPEC_PIN} accepts {field}; the engine's spec pin has moved"
    assert any(e.validator == "additionalProperties" and field in e.message for e in errors)


@pytest.mark.parametrize(("field", "value"), [("audience", "external"), ("clearance", "internal")])
def test_preview_schema_accepts_the_consumer_fields(field, value):
    assert _errors(PREVIEW, _with(PREVIEW, field, value)) == []
