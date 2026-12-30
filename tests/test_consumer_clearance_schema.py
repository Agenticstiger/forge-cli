# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The 0.7.7 preview schema lets a consumer state its audience and clearance."""

from __future__ import annotations

import copy

import pytest

from fluid_build._schema_versions import schema_label
from fluid_build.schema_manager import FluidSchemaManager
from tests.policy import _consumers

pytestmark = pytest.mark.unit


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _contract(version: str, **fields):
    built = copy.deepcopy(_consumers.contract([]))
    built["fluidVersion"] = version
    if version != "0.7.7":
        for expose in built["exposes"]:
            expose["policy"] = {"classification": "Internal"}
    built["consumers"] = [{"name": "partner_portal", "type": "application", **fields}]
    return built


def _result(manager, version, **fields):
    return manager.validate_contract(_contract(version, **fields), offline_only=True)


@pytest.mark.parametrize("audience", ["internal", "external"])
@pytest.mark.parametrize("clearance", ["public", "internal", "confidential", "restricted"])
def test_the_preview_accepts_both_fields(manager, audience, clearance):
    result = _result(manager, "0.7.7", audience=audience, clearance=clearance)
    assert result.is_valid, result.errors


def test_the_preview_accepts_a_consumer_that_states_neither(manager):
    assert _result(manager, "0.7.7").is_valid


@pytest.mark.parametrize(
    "fields",
    [
        {"audience": "partner"},
        {"audience": "External"},
        {"clearance": "Secret"},
        {"clearance": ["internal"]},
        {"audience": 1},
    ],
)
def test_the_preview_refuses_other_values(manager, fields):
    assert not _result(manager, "0.7.7", **fields).is_valid


@pytest.mark.parametrize("field", ["audience", "clearance"])
def test_an_older_schema_refuses_the_field_and_names_the_preview(manager, field):
    value = "external" if field == "audience" else "internal"
    result = _result(manager, "0.7.6", **{field: value})
    assert not result.is_valid
    text = " ".join(str(each) for each in result.errors)
    assert f"'{field}'" in text
    assert f"{schema_label('0.7.7')} schema" in text


def test_the_description_no_longer_says_the_block_is_unread():
    description = FluidSchemaManager()._bundled_schemas["0.7.7"]["properties"]["consumers"][
        "description"
    ]
    assert "RESERVED" not in description
    assert "audience" in description and "clearance" in description


def test_the_clearance_description_says_lower_case_and_claims_no_other_spelling():
    import json
    from pathlib import Path

    import fluid_build

    path = Path(fluid_build.__file__).parent / "schemas" / "fluid-schema-0.7.7.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    ref = schema["properties"]["consumers"]["items"]
    ref = schema["$defs"]["consumerRef"] if "$defs" in schema else ref
    text = ref["properties"]["clearance"]["description"]
    assert "lower case" in text
    assert "without regard to case" not in text
