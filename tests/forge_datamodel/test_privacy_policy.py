# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Schema 0.7.7 ``privacy``: the owner's rules for a release of a product's records.

The JSON Schema checks the block's shape; ``validate_privacy_block`` checks the references a
schema cannot: the unit's expose and key, and each sensitive column, are declared, and a
sensitive column is listed once. ``fluid validate`` reports both, and tells a 0.7.6 contract
that uses the block to declare 0.7.7.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

import fluid_build.cli as cli_mod
from fluid_build._schema_versions import schema_label
from fluid_build.cli.validate import run as validate_run
from fluid_build.forge_datamodel.privacy_policy import validate_privacy_block
from fluid_build.forge_datamodel.semantics_builder import declared_columns
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.privacy_policy")


def _expose(expose_id: str, columns: List[str]) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"data/{expose_id}.parquet"},
        },
        "contract": {"schema": [{"name": name, "type": "string"} for name in columns]},
    }


def _contract() -> Dict[str, Any]:
    """A library with members and their loans, and the owner's privacy rules."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gold.library.loans",
        "name": "Loans",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "library-platform", "email": "library-platform@example.org"},
        },
        "exposes": [
            _expose("members", ["member_id", "postcode", "birth_year"]),
            _expose("loans", ["loan_id", "member_id", "title", "branch"]),
        ],
        "privacy": {
            "unit": {"expose": "members", "key": "member_id"},
            "maxRho": 0.25,
            "formalDpRequired": True,
            "minimumCell": 20,
            "sensitiveColumns": [
                {"expose": "members", "column": "postcode"},
                {"expose": "loans", "column": "title"},
            ],
        },
    }


def _errors(contract: Dict[str, Any]) -> List[str]:
    errors, warnings = validate_privacy_block(contract)
    assert warnings == []
    return errors


class TestSemanticCheck:
    def test_the_library_rules_are_clean(self):
        assert validate_privacy_block(_contract()) == ([], [])

    def test_a_contract_without_the_block_is_clean(self):
        contract = _contract()
        del contract["privacy"]
        assert validate_privacy_block(contract) == ([], [])

    def test_the_unit_without_a_key_is_clean(self):
        contract = _contract()
        del contract["privacy"]["unit"]["key"]
        assert _errors(contract) == []

    def test_a_unit_expose_that_is_no_expose(self):
        contract = _contract()
        contract["privacy"]["unit"] = {"expose": "patrons"}
        [error] = _errors(contract)
        assert error.startswith("privacy.unit.expose: 'patrons' is not an exposeId")
        assert "'loans', 'members'" in error

    def test_a_unit_key_that_is_no_column(self):
        contract = _contract()
        contract["privacy"]["unit"]["key"] = "Member_ID"
        [error] = _errors(contract)
        assert error.startswith("privacy.unit.key: 'Member_ID' is not a column of exposes[members]")
        assert "did you mean 'member_id'?" in error

    def test_a_key_is_not_checked_when_its_expose_is_unknown(self):
        contract = _contract()
        contract["privacy"]["unit"] = {"expose": "patrons", "key": "patron_id"}
        [error] = _errors(contract)
        assert error.startswith("privacy.unit.expose:")

    def test_a_sensitive_column_of_an_unknown_expose(self):
        contract = _contract()
        contract["privacy"]["sensitiveColumns"][1]["expose"] = "fines"
        [error] = _errors(contract)
        assert error.startswith("privacy.sensitiveColumns[1].expose: 'fines' is not an exposeId")

    def test_a_sensitive_column_that_is_no_column(self):
        contract = _contract()
        contract["privacy"]["sensitiveColumns"][0]["column"] = "post_code"
        [error] = _errors(contract)
        assert error.startswith(
            "privacy.sensitiveColumns[0].column: 'post_code' is not a column of exposes[members]"
        )

    def test_a_sensitive_column_listed_twice(self):
        contract = _contract()
        contract["privacy"]["sensitiveColumns"].append({"expose": "members", "column": "postcode"})
        [error] = _errors(contract)
        assert error == (
            "privacy.sensitiveColumns[2]: members.postcode is listed already "
            "(sensitiveColumns[0]). List each column once."
        )

    def test_a_repeat_is_found_after_nfc(self):
        contract = _contract()
        contract["exposes"][0]["contract"]["schema"].append({"name": "café", "type": "string"})
        contract["privacy"]["sensitiveColumns"] = [
            {"expose": "members", "column": "café"},
            {"expose": "members", "column": "café"},
        ]
        errors = _errors(contract)
        assert any("is listed already (sensitiveColumns[0])" in e for e in errors), errors

    def test_an_expose_without_columns_is_named(self):
        contract = _contract()
        contract["exposes"][1]["contract"]["schema"] = []
        [error] = _errors(contract)
        assert "exposes[loans] declares no contract.schema columns" in error

    def test_an_error_names_no_more_than_ten_exposes(self):
        contract = _contract()
        contract["exposes"] = [_expose(f"shelf_{i:02d}", ["isbn"]) for i in range(14)]
        contract["privacy"] = {"unit": {"expose": "members"}}
        [error] = _errors(contract)
        assert "'shelf_09'" in error and "'shelf_10'" not in error
        assert "and 4 more" in error

    def test_a_name_is_escaped_in_an_error(self):
        contract = _contract()
        contract["privacy"]["unit"] = {"expose": "pat\nrons"}
        [error] = _errors(contract)
        assert "\n" not in error and "'pat\\nrons'" in error

    @pytest.mark.parametrize(
        "block",
        [
            None,
            [],
            "members",
            {"unit": "members"},
            {"unit": {"expose": 3, "key": ["member_id"]}},
            {"sensitiveColumns": "postcode"},
            {"sensitiveColumns": [None, "postcode", {"expose": ["members"], "column": {}}]},
            {"maxRho": "a lot", "minimumCell": "ten", "formalDpRequired": "yes"},
        ],
    )
    def test_a_block_the_schema_refuses_adds_nothing(self, block):
        contract = _contract()
        contract["privacy"] = block
        assert validate_privacy_block(contract) == ([], [])

    @pytest.mark.parametrize("exposes", ["members", 1, {}, []])
    def test_exposes_the_schema_refuses_add_nothing(self, exposes):
        contract = _contract()
        contract["exposes"] = exposes
        assert validate_privacy_block(contract) == ([], [])

    @pytest.mark.parametrize("value", [float("nan"), -float("nan")])
    def test_a_nan_max_rho_is_refused(self, value):
        contract = _contract()
        contract["privacy"]["maxRho"] = value
        assert _errors(contract) == [
            "privacy.maxRho: NaN caps nothing. Give a number above 0 and at most 1."
        ]

    def test_a_yaml_nan_reaches_the_check(self):
        contract = _contract()
        contract["privacy"]["maxRho"] = yaml.safe_load("v: .nan")["v"]
        assert _errors(contract)

    def test_the_errors_stop_at_ten(self):
        contract = _contract()
        entry = {"expose": "members", "column": "postcode"}
        contract["privacy"]["sensitiveColumns"] = [dict(entry) for _ in range(16)]
        errors = _errors(contract)
        assert len(errors) == 11
        assert errors[-1] == "privacy: 5 more errors of this block are not shown."

    def test_an_expose_id_in_a_path_is_escaped(self):
        contract = _contract()
        contract["exposes"][0]["exposeId"] = "mem\u202ebers\nok"
        contract["privacy"] = {"unit": {"expose": "mem\u202ebers\nok", "key": "nobody"}}
        [error] = _errors(contract)
        assert "\n" not in error and "\u202e" not in error
        assert "exposes['mem\\u202ebers\\nok']" in error

    def test_each_expose_columns_are_read_once(self, monkeypatch):
        calls = []

        def counting(expose):
            calls.append(expose["exposeId"])
            return declared_columns(expose)

        monkeypatch.setattr("fluid_build.forge_datamodel.privacy_policy.declared_columns", counting)
        contract = _contract()
        contract["privacy"]["sensitiveColumns"] = [
            {"expose": "members", "column": f"col_{i}"} for i in range(200)
        ]
        errors = _errors(contract)
        assert len(errors) == 11
        assert calls == ["members"]


class TestJsonSchema:
    @pytest.fixture(scope="class")
    def manager(self) -> FluidSchemaManager:
        return FluidSchemaManager()

    def _messages(self, manager, contract, version: str = "0.7.7") -> List[str]:
        result = manager.validate_contract(contract, schema_version=version, offline_only=True)
        return [getattr(e, "message", str(e)) for e in result.errors]

    def test_the_library_contract_validates_whole(self, manager):
        assert self._messages(manager, _contract()) == []

    def test_each_member_alone_validates(self, manager):
        for member, value in _contract()["privacy"].items():
            contract = _contract()
            contract["privacy"] = {member: value}
            assert self._messages(manager, contract) == [], member

    @pytest.mark.parametrize(
        "member, value",
        [
            *(("maxRho", v) for v in (0, -0.1, 1.01, 2, float("inf"), "0.25", True, None)),
            *(("minimumCell", v) for v in (9, 0, -10, 10.5, "10", True)),
            ("formalDpRequired", "true"),
            ("epsilon", 1),
            ("unit", {"key": "member_id"}),
            ("sensitiveColumns", []),
            ("sensitiveColumns", [{"expose": "members"}]),
            ("sensitiveColumns", [{"column": "postcode"}]),
            ("sensitiveColumns", [{"expose": "members", "column": ""}]),
        ],
    )
    def test_a_member_out_of_shape_is_refused(self, manager, member, value):
        contract = _contract()
        contract["privacy"][member] = value
        assert self._messages(manager, contract), (member, value)

    @pytest.mark.parametrize("value", [1, 0.5, 0.000001])
    def test_a_max_rho_in_range_is_accepted(self, manager, value):
        contract = _contract()
        contract["privacy"]["maxRho"] = value
        assert self._messages(manager, contract) == []

    def test_an_empty_block_is_refused(self, manager):
        contract = _contract()
        contract["privacy"] = {}
        assert self._messages(manager, contract)

    def test_the_schema_lets_nan_through_to_the_check(self, manager):
        contract = _contract()
        contract["privacy"]["maxRho"] = float("nan")
        assert self._messages(manager, contract) == []
        assert validate_privacy_block(contract)[0]

    def test_a_076_contract_is_told_to_declare_077(self, manager):
        contract = _contract()
        contract["fluidVersion"] = "0.7.6"
        messages = self._messages(manager, contract, "0.7.6")
        assert any(
            "'privacy' (the owner's privacy rules for releases) is a field of the "
            f"{schema_label('0.7.7')} schema: set the contract's fluidVersion to 0.7.7" in m
            for m in messages
        ), messages

    def test_a_typo_next_to_it_keeps_the_plain_message(self, manager):
        contract = _contract()
        contract["fluidVersion"] = "0.7.6"
        contract["lineagee"] = {}
        messages = self._messages(manager, contract, "0.7.6")
        assert not any(f"{schema_label('0.7.7')} schema" in m for m in messages), messages


@pytest.fixture()
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    return tmp_path


def _json(contract: Dict[str, Any], capsys) -> Dict[str, Any]:
    path = Path("contract.fluid.yaml")
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = cli_mod.build_parser().parse_args(
        ["validate", str(path), "--offline", "--format", "json"]
    )
    validate_run(args, LOG)
    return json.loads(capsys.readouterr().out)


class TestFluidValidate:
    def test_the_rules_validate(self, workspace, capsys):
        doc = _json(_contract(), capsys)
        assert doc["valid"] is True, doc["errors"]

    def test_a_broken_reference_fails_with_its_pointer_and_code(self, workspace, capsys):
        contract = copy.deepcopy(_contract())
        contract["privacy"]["sensitiveColumns"][0]["column"] = "post_code"
        doc = _json(contract, capsys)
        assert doc["valid"] is False
        [issue] = [i for i in doc["issues"] if i["code"] == "ERR_CONTRACT_PRIVACY"]
        assert issue["pointer"] == "/privacy/sensitiveColumns/0/column"
        assert "'post_code' is not a column of exposes[members]" in issue["message"]


class TestLongValues:
    def test_a_long_unit_key_is_cut_in_its_message(self):
        contract = _contract()
        contract["privacy"] = {"unit": {"expose": "members", "key": "k" * 100_000}}
        [error] = _errors(contract)
        assert len(error) < 400
        assert "... (100002 characters)" in error

    def test_a_long_unknown_expose_is_cut_in_its_message(self):
        contract = _contract()
        contract["privacy"] = {"unit": {"expose": "e" * 100_000}}
        [error] = _errors(contract)
        assert len(error) < 400

    def test_a_long_repeated_column_is_cut_in_its_message(self):
        contract = _contract()
        name = "c" * 100_000
        contract["exposes"][0]["contract"]["schema"].append({"name": name, "type": "string"})
        contract["privacy"] = {
            "sensitiveColumns": [{"expose": "members", "column": name}] * 2,
        }
        [error] = _errors(contract)
        assert len(error) < 400 and "is listed already" in error

    def test_long_expose_ids_in_a_list_are_cut(self):
        contract = _contract()
        contract["exposes"] = [_expose("s" * 50_000, ["isbn"])]
        contract["privacy"] = {"unit": {"expose": "members"}}
        [error] = _errors(contract)
        assert len(error) < 400


class TestWholeNumbersAndSmallLosses:
    """A count written with a point is a count, as minChildren takes it, and a small loss
    is stricter than a large one, so the schema and the check accept both."""

    @pytest.fixture(scope="class")
    def manager(self) -> FluidSchemaManager:
        return FluidSchemaManager()

    @pytest.mark.parametrize("member, value", [("minimumCell", 10.0), ("maxRho", 1e-320)])
    def test_accepted(self, manager, member, value):
        contract = _contract()
        contract["privacy"][member] = value
        result = manager.validate_contract(contract, schema_version="0.7.7", offline_only=True)
        assert result.errors == []
        assert validate_privacy_block(contract) == ([], [])
