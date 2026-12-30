# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schema pins for the dq rule type ``condition`` of the 0.7.7 preview (RFC-data-rules.md 1.7).

``$defs.dqRule`` takes ``type: condition`` with ``check`` (required), ``when`` and ``group``
(``$defs.dqGroup`` and ``$defs.dqSummary``); an if/then pair says what a condition requires and
refuses and that every other type refuses the three new fields. Everything else about a dq rule
is unchanged, and every touched object keeps ``additionalProperties: false``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build._schema_versions import schema_label
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit


def _contract(version: str = "0.7.7") -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "library.rooms",
        "name": "Rooms",
        "metadata": {"layer": "Gold", "owner": {"team": "library-data"}},
        "exposes": [
            {
                "exposeId": "room_bookings",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./room_bookings.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "booking_id", "type": "string"},
                        {"name": "room_id", "type": "string"},
                        {"name": "booked_from", "type": "timestamp"},
                        {"name": "booked_to", "type": "timestamp"},
                        {"name": "status", "type": "string"},
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": "bookings_do_not_overlap",
                                "type": "condition",
                                "severity": "error",
                                "description": "Bookings of one room must not overlap in time.",
                                "group": {
                                    "by": ["room_id"],
                                    "orderBy": ["booked_from", "booked_to"],
                                    "summaries": {
                                        "earlier_end": {
                                            "function": "max",
                                            "column": "booked_to",
                                            "rows": "before",
                                        }
                                    },
                                },
                                "check": "earlier_end IS NULL OR booked_from >= earlier_end",
                            },
                            {
                                "id": "ends_after_start",
                                "type": "condition",
                                "severity": "warn",
                                "check": "booked_to > booked_from",
                                "when": "status = 'ACTIVE'",
                                "threshold": 0.995,
                                "operator": ">=",
                            },
                        ]
                    },
                },
            }
        ],
    }


@pytest.fixture(scope="module")
def manager() -> FluidSchemaManager:
    return FluidSchemaManager()


def _validate(manager: FluidSchemaManager, contract: Dict[str, Any], version: str = "0.7.7"):
    return manager.validate_contract(contract, schema_version=version, offline_only=True)


def _messages(result) -> str:
    return " | ".join(result.errors)


def _rule(contract: Dict[str, Any], index: int = 0) -> Dict[str, Any]:
    return contract["exposes"][0]["contract"]["dq"]["rules"][index]


def _group(contract: Dict[str, Any]) -> Dict[str, Any]:
    return _rule(contract)["group"]


def test_the_group_rule_and_the_row_rule_validate() -> None:
    result = _validate(FluidSchemaManager(), _contract())
    assert result.is_valid, _messages(result)


def test_a_summary_name_of_63_characters_validates(manager: FluidSchemaManager) -> None:
    contract = _contract()
    name = "x" * 63
    _group(contract)["summaries"] = {name: {"function": "count"}}
    _rule(contract)["check"] = f"{name} >= 0"
    result = _validate(manager, contract)
    assert result.is_valid, _messages(result)


@pytest.mark.parametrize(
    "rule_id",
    ["1st", "a b", "a-b", "a\nb", "a\x1b[31mb", "a\u202eb", "a.b", "é", "", "a\n"],
)
def test_a_condition_id_is_a_plain_name(manager: FluidSchemaManager, rule_id: str) -> None:
    contract = _contract()
    _rule(contract, 1)["id"] = rule_id
    result = _validate(manager, contract)
    assert not result.is_valid
    assert "does not match" in _messages(result) or "non-empty" in _messages(result)


@pytest.mark.parametrize("rule_id", ["a", "A1", "ends_after_start", "x" * 128])
def test_a_condition_id_that_is_a_plain_name_validates(
    manager: FluidSchemaManager, rule_id: str
) -> None:
    contract = _contract()
    _rule(contract, 1)["id"] = rule_id
    result = _validate(manager, contract)
    assert result.is_valid, _messages(result)


def test_a_condition_id_of_129_characters_is_refused(manager: FluidSchemaManager) -> None:
    contract = _contract()
    _rule(contract, 1)["id"] = "x" * 129
    result = _validate(manager, contract)
    assert not result.is_valid
    assert "too long" in _messages(result) or "maxLength" in _messages(result)


def test_the_id_of_another_type_of_rule_is_still_any_text(manager: FluidSchemaManager) -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["dq"]["rules"].append(
        {
            "id": "ids set (1st)",
            "type": "completeness",
            "severity": "warn",
            "selector": "booking_id",
        }
    )
    result = _validate(manager, contract)
    assert result.is_valid, _messages(result)


@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "=="])
@pytest.mark.parametrize("threshold", [0, 0.995, 1, 1.0])
def test_a_condition_takes_every_share_operator_and_a_threshold_from_0_to_1(
    manager: FluidSchemaManager, operator: str, threshold: float
) -> None:
    contract = _contract()
    _rule(contract, 1).update(operator=operator, threshold=threshold)
    result = _validate(manager, contract)
    assert result.is_valid, _messages(result)


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"threshold": 1.5}, "greater than the maximum"),
        ({"threshold": -0.1}, "less than the minimum"),
        ({"operator": "!="}, "is not one of"),
        ({"selector": "booked_to"}, "selector is not allowed on it"),
        ({"window": "P1D"}, "no time window"),
        ({"check": 5}, "is not of type 'string'"),
        ({"when": ""}, "should be non-empty"),
    ],
)
def test_a_condition_refuses_what_it_does_not_take(
    manager: FluidSchemaManager, change: Dict[str, Any], fragment: str
) -> None:
    contract = _contract()
    _rule(contract, 1).update(change)
    result = _validate(manager, contract)
    assert not result.is_valid
    assert fragment in _messages(result), _messages(result)


def test_a_condition_without_check_is_refused(manager: FluidSchemaManager) -> None:
    contract = _contract()
    del _rule(contract, 1)["check"]
    result = _validate(manager, contract)
    assert not result.is_valid
    assert "'check' is a required property" in _messages(result)


@pytest.mark.parametrize("field", ["check", "when", "group"])
@pytest.mark.parametrize(
    "rule_type",
    [
        "freshness",
        "completeness",
        "uniqueness",
        "valid_values",
        "accuracy",
        "schema",
        "anomaly_detection",
        "drift_detection",
    ],
)
def test_every_other_type_refuses_check_when_and_group(
    manager: FluidSchemaManager, rule_type: str, field: str
) -> None:
    contract = _contract()
    rule = {"id": "other", "type": rule_type, "severity": "error", "selector": "room_id"}
    rule[field] = copy.deepcopy(_group(contract)) if field == "group" else "room_id IS NOT NULL"
    contract["exposes"][0]["contract"]["dq"]["rules"] = [rule]
    result = _validate(manager, contract)
    assert not result.is_valid
    assert f"{field} is a field of type condition only" in _messages(result), _messages(result)


def test_an_existing_rule_type_validates_as_before(manager: FluidSchemaManager) -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["dq"]["rules"] = [
        {"id": "ids_set", "type": "completeness", "severity": "info", "selector": "room_id"},
        {"id": "fresh", "type": "freshness", "severity": "critical", "selector": "booked_to"},
    ]
    result = _validate(manager, contract)
    assert result.is_valid, _messages(result)


@pytest.mark.parametrize(
    ("where", "key"),
    [("group", "partitionBy"), ("summary", "alias"), ("rule", "scope")],
)
def test_every_touched_object_keeps_additional_properties_false(
    manager: FluidSchemaManager, where: str, key: str
) -> None:
    contract = _contract()
    target = {
        "group": _group(contract),
        "summary": _group(contract)["summaries"]["earlier_end"],
        "rule": _rule(contract),
    }[where]
    target[key] = "x"
    assert not _validate(manager, contract).is_valid


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"by": []}, "should be non-empty"),
        ({"by": ["a", "b", "c", "d", "e", "f", "g"]}, "is too long"),
        ({"by": ["room_id", "room_id"]}, "has non-unique elements"),
        ({"by": [""]}, "should be non-empty"),
        ({"by": "room_id"}, "is not of type 'array'"),
        ({"orderBy": ["a", "b", "c", "d", "e", "f", "g"]}, "is too long"),
        ({"orderBy": ["booked_from", "booked_from"]}, "has non-unique elements"),
        ({"summaries": {}}, "should be non-empty"),
        (
            {"summaries": {"s%d" % i: {"function": "count"} for i in range(9)}},
            "has too many properties",
        ),
        ({"summaries": {"1st": {"function": "count"}}}, "does not match"),
        ({"summaries": {"a b": {"function": "count"}}}, "does not match"),
        ({"summaries": {"x" * 64: {"function": "count"}}}, "does not match"),
    ],
)
def test_a_group_has_the_caps_and_shapes_of_the_design(
    manager: FluidSchemaManager, change: Dict[str, Any], fragment: str
) -> None:
    contract = _contract()
    _group(contract).update(change)
    result = _validate(manager, contract)
    assert not result.is_valid
    assert fragment in _messages(result), _messages(result)


def test_a_group_needs_by_and_summaries(manager: FluidSchemaManager) -> None:
    contract = _contract()
    del _group(contract)["by"]
    assert "'by' is a required property" in _messages(_validate(manager, contract))
    contract = _contract()
    del _group(contract)["summaries"]
    assert "'summaries' is a required property" in _messages(_validate(manager, contract))


def test_a_group_with_no_orderby_is_valid(manager: FluidSchemaManager) -> None:
    contract = _contract()
    group = _group(contract)
    del group["orderBy"]
    group["summaries"] = {"rows_in_group": {"function": "count"}}
    _rule(contract)["check"] = "rows_in_group <= 1"
    assert _validate(manager, contract).is_valid


@pytest.mark.parametrize(
    "summary",
    [
        {"function": "count"},
        {"function": "count", "filter": "status = 'ACTIVE'"},
        {"function": "sum", "column": "booked_to", "rows": "all"},
        {"function": "min", "column": "booked_from", "rows": "before"},
        {"function": "max", "column": "booked_to", "filter": "status = 'ACTIVE'", "rows": "before"},
    ],
)
def test_every_summary_function_validates(
    manager: FluidSchemaManager, summary: Dict[str, Any]
) -> None:
    contract = _contract()
    _group(contract)["summaries"] = {"one": summary}
    result = _validate(manager, contract)
    assert result.is_valid, _messages(result)


@pytest.mark.parametrize(
    "summary",
    [
        {"column": "booked_to"},
        {"function": "avg", "column": "booked_to"},
        {"function": "count", "rows": "after"},
        {"function": "count", "rows": "BEFORE"},
        {"function": "count", "filter": ""},
        {"function": "count", "column": ""},
        {"function": "count", "extra": 1},
    ],
)
def test_a_summary_refuses_what_it_does_not_take(
    manager: FluidSchemaManager, summary: Dict[str, Any]
) -> None:
    contract = _contract()
    _group(contract)["summaries"] = {"one": summary}
    assert not _validate(manager, contract).is_valid


def test_the_new_definitions_carry_the_preview_marker_and_the_tie_rule() -> None:
    defs = FluidSchemaManager()._bundled_schemas["0.7.7"]["$defs"]
    marker = "NEW in v0.7.7 (preview)"
    rule = defs["dqRule"]["properties"]
    for key in ("check", "when"):
        assert rule[key]["description"].startswith(marker), key
    assert marker in rule["type"]["description"]
    assert defs["dqGroup"]["description"].startswith(marker)
    assert defs["dqSummary"]["description"].startswith(marker)
    for key, node in {**defs["dqGroup"]["properties"], **defs["dqSummary"]["properties"]}.items():
        if "description" in node:
            assert node["description"].startswith(marker), key
    assert defs["dqRule"]["additionalProperties"] is False
    assert defs["dqGroup"]["additionalProperties"] is False
    assert defs["dqSummary"]["additionalProperties"] is False
    for text in (
        defs["dqGroup"]["properties"]["orderBy"]["description"],
        defs["dqSummary"]["properties"]["rows"]["description"],
    ):
        assert "tied" in text and "either order" in text and "total" in text, text


def test_a_0_7_6_contract_that_uses_the_fields_is_told_to_declare_0_7_7(
    manager: FluidSchemaManager,
) -> None:
    contract = _contract("0.7.6")
    result = _validate(manager, contract, "0.7.6")
    assert not result.is_valid
    joined = _messages(result)
    assert f"{schema_label('0.7.7')} schema" in joined, joined


def test_the_new_fields_are_listed_as_preview_fields_of_dq_rules() -> None:
    from fluid_build import schema_manager

    for key in ("check", "when", "group"):
        assert ("rules", key) in schema_manager._PREVIEW_FIELDS, key


def test_the_schema_examples_validate(manager: FluidSchemaManager) -> None:
    import jsonschema

    schema = manager._bundled_schemas["0.7.7"]
    defs = schema["$defs"]
    errors: List[Any] = []
    assert len(defs["dqRule"]["examples"]) == 3
    for example in defs["dqRule"]["examples"]:
        errors += list(
            jsonschema.Draft202012Validator({"$ref": "#/$defs/dqRule", "$defs": defs}).iter_errors(
                example
            )
        )
    assert not errors
