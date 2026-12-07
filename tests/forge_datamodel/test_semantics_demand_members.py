# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schema 0.7.7 ``relationships[].minChildren`` and ``lifecycle.transitions``.

The JSON Schema checks their shape; ``validate_semantics_block`` checks the references a schema
cannot: the transition column is declared and has an enum, each level is one of its values, a
pair moves, a pair is listed once, and the lifecycle's marker columns are left out.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.forge_datamodel.semantics_builder import validate_semantics_block
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit


def _expose(expose_id: str, schema: List[Dict[str, Any]], semantics: Dict[str, Any]):
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "LIBRARY", "schema": "CDP", "table": expose_id.upper()},
        },
        "contract": {"schema": schema},
        "semantics": semantics,
    }


def _status_column() -> Dict[str, Any]:
    return {
        "name": "status",
        "type": "string",
        "validationRules": [{"type": "enum", "constraint": "ACTIVE,SUSPENDED,CLOSED"}],
    }


def _contract() -> Dict[str, Any]:
    """A library membership history with a status life cycle, and a gym with accounts."""
    membership_schema = [
        {"name": "member_id", "type": "bigint"},
        {"name": "valid_from", "type": "date"},
        {"name": "valid_to", "type": "date"},
        _status_column(),
        {
            "name": "tier",
            "type": "string",
            "validationRules": [{"type": "enum", "constraint": "BASIC,PLUS"}],
        },
        {"name": "level", "type": "int"},
        {"name": "is_current", "type": "boolean"},
    ]
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gold.library.memberships",
        "name": "Memberships",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "library-platform", "email": "library-platform@example.org"},
        },
        "exposes": [
            _expose(
                "membership_version",
                membership_schema,
                {
                    "name": "membership_version",
                    "entities": [
                        {
                            "name": "member",
                            "type": "natural",
                            "expr": "member_id",
                            "lifecycle": {
                                "endMarker": {"column": "status", "value": "CLOSED"},
                                "currentFlag": {"column": "is_current", "value": True},
                                "transitions": [
                                    {"column": "tier", "from": "BASIC", "to": "PLUS"},
                                    {"column": "tier", "from": "PLUS", "to": "BASIC"},
                                ],
                            },
                        }
                    ],
                    "dimensions": [
                        {
                            "name": "valid_from",
                            "type": "time",
                            "typeParams": {
                                "timeGranularity": "day",
                                "validityParams": {"isStart": True},
                            },
                        },
                        {
                            "name": "valid_to",
                            "type": "time",
                            "typeParams": {
                                "timeGranularity": "day",
                                "validityParams": {"isEnd": True},
                            },
                        },
                    ],
                },
            ),
            _expose(
                "accounts",
                [{"name": "account_id", "type": "bigint"}],
                {
                    "name": "accounts",
                    "entities": [{"name": "account", "type": "primary", "expr": "account_id"}],
                },
            ),
            _expose(
                "gym_plans",
                [
                    {"name": "plan_id", "type": "bigint"},
                    {"name": "account_id", "type": "bigint"},
                ],
                {
                    "name": "gym_plans",
                    "entities": [
                        {"name": "plan", "type": "primary", "expr": "plan_id"},
                        {"name": "account", "type": "foreign", "expr": "account_id"},
                    ],
                    "relationships": [
                        {
                            "name": "plans_to_accounts",
                            "to": "accounts",
                            "fromColumns": ["account_id"],
                            "toColumns": ["account_id"],
                            "cardinality": "many_to_one",
                            "minChildren": 1,
                        }
                    ],
                },
            ),
        ],
    }


def _lifecycle(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["exposes"][0]["semantics"]["entities"][0]["lifecycle"]


def _transitions(contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    return _lifecycle(contract)["transitions"]


def _relationship(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["exposes"][2]["semantics"]["relationships"][0]


def _status_transition(contract: Dict[str, Any]) -> None:
    _lifecycle(contract)["transitions"] = [
        {"column": "status", "from": "SUSPENDED", "to": "ACTIVE"}
    ]
    del _lifecycle(contract)["endMarker"]


def _errors(contract: Dict[str, Any]) -> List[str]:
    errors, _ = validate_semantics_block(contract)
    return errors


def _only(contract: Dict[str, Any], *needles: str) -> str:
    errors = _errors(contract)
    assert len(errors) == 1, errors
    for needle in needles:
        assert needle in errors[0], errors[0]
    return errors[0]


class TestBase:
    def test_the_base_contract_has_no_findings(self):
        assert validate_semantics_block(_contract()) == ([], [])


class TestTransitions:
    def test_a_column_that_is_not_declared(self):
        contract = _contract()
        _transitions(contract)[0]["column"] = "nope"
        _only(contract, "lifecycle.transitions[0].column", "'nope' is not a column")

    def test_a_column_with_no_enum(self):
        contract = _contract()
        _transitions(contract)[0]["column"] = "level"
        _transitions(contract)[0]["from"] = "A"
        _only(contract, "lifecycle.transitions[0].column", "'level'", "enum")

    @pytest.mark.parametrize("member", ["from", "to"])
    def test_a_level_the_enum_lacks(self, member):
        contract = _contract()
        _transitions(contract)[0][member] = "GOLD"
        _only(contract, f"lifecycle.transitions[0].{member}", "'GOLD'", "BASIC", "PLUS")

    @pytest.mark.parametrize("member", ["from", "to"])
    def test_a_level_of_another_type_is_not_a_value(self, member):
        contract = _contract()
        _transitions(contract)[0][member] = 1
        _only(contract, f"lifecycle.transitions[0].{member}", "1")

    def test_a_pair_that_stays(self):
        contract = _contract()
        _transitions(contract)[0]["to"] = "BASIC"
        _only(contract, "lifecycle.transitions[0]", "staying", "always allowed")

    def test_a_pair_listed_twice(self):
        contract = _contract()
        _transitions(contract).append(dict(_transitions(contract)[0]))
        _only(contract, "lifecycle.transitions[2]", "transitions[0]", "once")

    @pytest.mark.parametrize("member", ["endMarker", "currentFlag"])
    def test_a_marker_column_is_left_out(self, member):
        contract = _contract()
        _transitions(contract)[0]["column"] = _lifecycle(contract)[member]["column"]
        if member == "currentFlag":
            _transitions(contract)[0].update({"from": "x", "to": "y"})
        errors = _errors(contract)
        assert any("lifecycle.transitions[0].column" in e and member in e for e in errors), errors

    @pytest.mark.parametrize("value", [["BASIC"], {"level": "BASIC"}])
    @pytest.mark.parametrize("member", ["from", "to"])
    def test_a_level_that_is_a_list_or_a_map_is_reported(self, member, value):
        contract = _contract()
        _transitions(contract)[0][member] = value
        _only(contract, f"lifecycle.transitions[0].{member}", "not a value of the enum")

    def test_the_enum_of_a_column_is_read_once(self, monkeypatch):
        from fluid_build.data_rules import _model

        calls: List[Any] = []
        read = _model.enum_values

        def counted(column: Any) -> Any:
            calls.append(column)
            return read(column)

        monkeypatch.setattr(_model, "enum_values", counted)
        contract = _contract()
        assert len(_transitions(contract)) == 2
        assert _errors(contract) == []
        assert len(calls) == 1

    def test_the_first_of_two_columns_of_one_name_is_read(self):
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"].append({"name": "tier", "type": "string"})
        assert not [e for e in _errors(contract) if "transitions" in e]

    def test_a_level_error_names_the_enum_escaped_and_short(self):
        contract = _contract()
        values = ",".join(f"T{i}" for i in range(30))
        tier = contract["exposes"][0]["contract"]["schema"][4]
        assert tier["name"] == "tier"
        tier["validationRules"] = [{"type": "enum", "constraint": "BASIC,PLUS,A\nB," + values}]
        _transitions(contract)[0]["from"] = "GOLD"
        message = _only(contract, "transitions[0].from", "not a value of the enum")
        assert "\n" not in message
        assert "'A\\nB'" in message
        assert "T29" not in message
        assert "more" in message

    def test_the_status_column_moves_when_it_is_no_marker(self):
        contract = _contract()
        _status_transition(contract)
        assert _errors(contract) == []

    def test_the_rule_the_library_wants_is_clean(self):
        contract = _contract()
        _lifecycle(contract)["currentFlag"]["column"] = "is_current"
        _lifecycle(contract)["transitions"] = [
            {"column": "status", "from": "ACTIVE", "to": "SUSPENDED"},
            {"column": "status", "from": "SUSPENDED", "to": "ACTIVE"},
            {"column": "status", "from": "SUSPENDED", "to": "CLOSED"},
        ]
        del _lifecycle(contract)["endMarker"]
        assert _errors(contract) == []

    def test_a_malformed_list_adds_nothing(self):
        contract = _contract()
        _lifecycle(contract)["transitions"] = "not a list"
        assert _errors(contract) == []
        _lifecycle(contract)["transitions"] = [5, {"column": 3}]
        assert _errors(contract) == []


class TestMinChildren:
    @pytest.mark.parametrize("value", [0, 1, 0.0, 1.0])
    def test_zero_and_one_are_clean(self, value):
        contract = _contract()
        _relationship(contract)["minChildren"] = value
        assert _errors(contract) == []

    @pytest.mark.parametrize("value", [-1, 1.5, "1", True])
    def test_a_value_that_is_not_a_count(self, value):
        contract = _contract()
        _relationship(contract)["minChildren"] = value
        _only(contract, "relationships[0].minChildren", "whole number")

    def test_one_to_one_takes_at_most_one(self):
        contract = _contract()
        _relationship(contract)["cardinality"] = "one_to_one"
        assert _errors(contract) == []
        _relationship(contract)["minChildren"] = 2
        _only(contract, "relationships[0].minChildren", "one-to-one", "at most one")

    def test_a_null_value_is_a_value_the_schema_refuses(self):
        contract = _contract()
        _relationship(contract)["minChildren"] = None
        _only(contract, "relationships[0].minChildren")


class TestJsonSchema:
    @pytest.fixture(scope="class")
    def manager(self) -> FluidSchemaManager:
        return FluidSchemaManager()

    def _messages(self, manager: FluidSchemaManager, contract: Dict[str, Any]) -> List[str]:
        result = manager.validate_contract(contract, schema_version="0.7.7", offline_only=True)
        return [getattr(e, "message", str(e)) for e in result.errors]

    def test_a_contract_with_both_members_validates_whole(self, manager):
        contract = _contract()
        assert self._messages(manager, contract) == []
        assert validate_semantics_block(contract) == ([], [])

    @pytest.mark.parametrize("value", [1, 1.5, True])
    @pytest.mark.parametrize("member", ["from", "to"])
    def test_a_level_that_is_not_a_string_is_refused(self, manager, member, value):
        contract = _contract()
        _transitions(contract)[0][member] = value
        assert self._messages(manager, contract)

    @pytest.mark.parametrize("value", [-1, 1.5, "1", None])
    def test_a_min_children_that_is_not_a_count_is_refused(self, manager, value):
        contract = _contract()
        _relationship(contract)["minChildren"] = value
        assert self._messages(manager, contract)

    def test_a_transition_missing_to_is_refused(self, manager):
        contract = _contract()
        del _transitions(contract)[0]["to"]
        messages = self._messages(manager, contract)
        assert any("'to' is a required property" in m for m in messages), messages

    def test_a_transition_with_an_extra_key_is_refused(self, manager):
        contract = _contract()
        _transitions(contract)[0]["via"] = "x"
        messages = self._messages(manager, contract)
        assert any("via" in m for m in messages), messages

    @pytest.mark.parametrize("value", [None, {}, []])
    @pytest.mark.parametrize("member", ["from", "to"])
    def test_a_level_that_is_not_a_scalar_is_refused(self, manager, member, value):
        contract = _contract()
        _transitions(contract)[0][member] = value
        assert self._messages(manager, contract)

    def test_an_empty_column_is_refused(self, manager):
        contract = _contract()
        _transitions(contract)[0]["column"] = ""
        assert self._messages(manager, contract)

    def test_an_empty_list_is_refused(self, manager):
        contract = _contract()
        _lifecycle(contract)["transitions"] = []
        assert self._messages(manager, contract)

    def test_a_repeated_transition_is_left_to_the_semantic_check(self, manager):
        contract = _contract()
        _transitions(contract).append(dict(_transitions(contract)[0]))
        assert self._messages(manager, contract) == []
        assert any("List each move once" in e for e in _errors(contract))


class TestLongValuesAndDrift:
    def test_a_long_min_children_is_cut_in_its_message(self):
        contract = _contract()
        _relationship(contract)["minChildren"] = "x" * 100_000
        errors, _ = validate_semantics_block(contract)
        [error] = [e for e in errors if "minChildren" in e]
        assert len(error) < 300
        assert "... (100002 characters)" in error

    def test_a_long_level_is_cut_in_its_message(self):
        contract = _contract()
        _transitions(contract)[0]["to"] = "P" * 100_000
        errors, _ = validate_semantics_block(contract)
        [error] = [e for e in errors if ".to:" in e]
        assert len(error) < 400

    def test_a_short_value_is_echoed_whole(self):
        contract = _contract()
        _relationship(contract)["minChildren"] = -1
        errors, _ = validate_semantics_block(contract)
        assert any("minChildren: -1 is not a count" in e for e in errors), errors

    def test_a_wrong_count_keeps_the_entity_drift_warning(self):
        contract = _contract()
        contract["exposes"][2]["semantics"]["entities"][1]["name"] = "member"
        _relationship(contract)["minChildren"] = -1
        errors, warnings = validate_semantics_block(contract)
        assert any("minChildren: -1 is not a count" in e for e in errors), errors
        assert any("no entity pair matches this relationship" in w for w in warnings), warnings

    @pytest.mark.parametrize("value", [1.0, 0.0])
    def test_a_whole_number_written_with_a_point_is_a_count(self, value):
        contract = _contract()
        _relationship(contract)["minChildren"] = value
        assert validate_semantics_block(contract) == ([], [])


class TestEveryEchoIsCut:
    LONG = "q" * 100_000

    def _short(self, contract, needle):
        errors, warnings = validate_semantics_block(contract)
        found = [m for m in errors + warnings if needle in m]
        assert found, (errors, warnings)
        assert all(len(m) < 600 for m in found), [len(m) for m in found]

    def test_a_long_relationship_name_repeated(self):
        contract = _contract()
        rels = contract["exposes"][2]["semantics"]["relationships"]
        rels[0]["name"] = self.LONG
        rels.append({**rels[0]})
        self._short(contract, "the name")

    def test_a_long_target(self):
        contract = _contract()
        _relationship(contract)["to"] = self.LONG
        self._short(contract, "is not an exposeId")

    def test_a_long_from_column(self):
        contract = _contract()
        _relationship(contract)["fromColumns"] = [self.LONG]
        self._short(contract, "is not a column of")

    def _from_columns_of_an_expose_with_no_schema_columns(self, columns):
        contract = _contract()
        _relationship(contract)["fromColumns"] = columns
        contract["exposes"][2]["contract"]["schema"] = []
        self._short(contract, "declares no contract.schema columns")

    def test_a_long_from_column_of_an_expose_with_no_schema_columns(self):
        self._from_columns_of_an_expose_with_no_schema_columns(["q" * 1_000_000])

    def test_many_columns_of_an_expose_with_no_schema_columns_are_counted(self):
        self._from_columns_of_an_expose_with_no_schema_columns([f"c{n}" for n in range(500)])

    def test_a_long_column_in_a_transition(self):
        contract = _contract()
        _transitions(contract)[0]["column"] = self.LONG
        self._short(contract, "is not a column of")

    def test_a_long_level_that_stays(self):
        contract = _contract()
        tier = contract["exposes"][0]["contract"]["schema"][4]
        tier["validationRules"] = [{"type": "enum", "constraint": f"BASIC,{self.LONG}"}]
        _transitions(contract)[0].update({"from": self.LONG, "to": self.LONG})
        self._short(contract, "staying at its value")


@pytest.mark.parametrize(
    "value",
    ["a" * 78 + "‮", "a" * 78 + "\\" * 3, "a" * 79 + "\n", "a" * 77 + "\U0001f600" * 2],
)
def test_a_cut_never_splits_an_escape(value):
    from fluid_build.forge_datamodel.semantics_builder import echoed

    shown = echoed(value)
    head = shown.rsplit("... (", 1)[0]
    assert head.endswith("a") or head.endswith("\\\\") or head.endswith("\U0001f600")
    assert not head.endswith("\\u") and "‮" not in shown and "\n" not in shown


def test_a_long_list_of_exposes_is_cut():
    contract = _contract()
    contract["exposes"] += [
        {"exposeId": f"shelf_{i:02d}", "kind": "table", "contract": {"schema": []}}
        for i in range(20)
    ]
    _relationship(contract)["to"] = "nowhere"
    errors, _ = validate_semantics_block(contract)
    [error] = [e for e in errors if ".to:" in e]
    assert "and 13 more" in error
