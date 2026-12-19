# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake policies fail closed: a declaration nothing applies on Snowflake is refused.

``policy.privacy.rowLevelPolicy`` and ``binding.governance`` used to be ignored on Snowflake, and
the grants on a view ``fluid apply`` does not create (one with no body, which its build makes)
were skipped with a log line while ``fluid verify`` expected them. Each is refused now, at
validate and at emit, with the fix.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_governance as sg
from fluid_build.iac.providers.snowflake import (
    SnowflakeIacPlugin,
    validate_snowflake_governance,
)

pytestmark = pytest.mark.unit

COLUMNS = [("BOOK_ID", "NUMBER(38,0)"), ("BRANCH", "VARCHAR")]


def _contract(binding_extra: Optional[Dict[str, Any]] = None, **policy: Any) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
        **(binding_extra or {}),
    }
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "binding": binding,
        "contract": {
            "schema": [
                {"name": "BOOK_ID", "type": "integer", "required": True},
                {"name": "BRANCH", "type": "string"},
            ]
        },
    }
    if policy:
        expose["policy"] = policy
    return {"id": "library.loans", "exposes": [expose]}


def _compile(contract: Dict[str, Any]) -> sg.ExposeGovernance:
    return sg.compile_governance(
        contract, contract["exposes"][0], 0, columns=COLUMNS, table="LOANS"
    )


ROW_LEVEL_POLICY = {"rowLevelPolicy": {"expression": "BRANCH = 'NORTH'"}}
LAKE_FORMATION = {"governance": {"lakeFormation": {"registerLocation": True}}}


class TestWhatNothingApplies:
    @pytest.mark.parametrize(
        ("contract", "field"),
        [
            (_contract(privacy=ROW_LEVEL_POLICY), "policy.privacy.rowLevelPolicy"),
            (_contract(LAKE_FORMATION), "binding.governance"),
        ],
        ids=["row-level-policy", "binding-governance"],
    )
    def test_it_is_refused_at_compile_validate_and_emit(
        self, contract: Dict[str, Any], field: str
    ) -> None:
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(contract)
        assert caught.value.kind == "snowflake-governance-unmapped"
        assert field in str(caught.value)
        errors, _ = validate_snowflake_governance(contract)
        assert any(field in error for error in errors), errors
        with pytest.raises(UnsupportedBindingError, match=field.replace(".", r"\.")):
            SnowflakeIacPlugin().emit(contract)

    def test_each_is_refused_on_its_own(self) -> None:
        errors, _ = validate_snowflake_governance(
            _contract(LAKE_FORMATION, privacy=ROW_LEVEL_POLICY)
        )
        unmapped = [e for e in errors if "the Snowflake emitter does not map" in e]
        assert len(unmapped) == 2
        assert "declares policy.privacy.rowLevelPolicy, which" in unmapped[0]
        assert "declares binding.governance, which" in unmapped[1]

    def test_the_row_level_policy_refusal_reads_as_on_the_other_clouds(self) -> None:
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(_contract(privacy=ROW_LEVEL_POLICY))
        assert str(caught.value) == (
            "exposes[loans] declares policy.privacy.rowLevelPolicy, which the Snowflake "
            "emitter does not map yet. Applied anyway, the table would be readable without "
            "the row-level restriction the contract promises."
        )

    def test_the_row_level_policy_refusal_points_at_row_filters(self) -> None:
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(_contract(privacy=ROW_LEVEL_POLICY))
        assert "policy.authz.rowFilters" in " ".join(caught.value.remediation)

    @pytest.mark.parametrize(
        "contract",
        [
            _contract(privacy={"rowLevelPolicy": {}}),
            _contract({"governance": {}}),
            _contract({"governance": None}),
        ],
        ids=["empty-row-level-policy", "empty-governance", "null-governance"],
    )
    def test_an_empty_block_declares_nothing(self, contract: Dict[str, Any]) -> None:
        assert validate_snowflake_governance(contract) == ([], [])
        SnowflakeIacPlugin().emit(contract)


def _view(query: Optional[str] = None, **policy: Any) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "view": "LOANS_V"}
    if query is not None:
        location["query"] = query
    contract = _contract(**policy)
    contract["exposes"][0]["binding"] = {
        "platform": "snowflake",
        "format": "snowflake_view",
        "location": location,
    }
    return contract


def _granted(contract: Dict[str, Any], **grant: Any) -> Dict[str, Any]:
    contract["accessPolicy"] = {
        "grants": [{"principal": "role:LIBRARIAN", "permissions": ["read"], **grant}]
    }
    return contract


class TestAViewFluidApplyDoesNotCreate:
    """A view with no body is its build's (a dbt model): ``fluid apply`` creates nothing to
    grant on, so a grant that covers it is refused instead of skipped."""

    def test_a_grant_on_it_is_refused_at_validate_and_emit(self) -> None:
        contract = _granted(_view())
        errors, _ = validate_snowflake_governance(contract)
        (error,) = errors
        assert "is a view with no body" in error and "LIBRARIAN" in error
        assert "Scope those grants with resources" in error
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(contract)
        assert caught.value.kind == "snowflake-relation-unprovisioned"

    def test_its_readers_are_refused_too(self) -> None:
        contract = _view(authz={"readers": ["role:CATALOGUER"]})
        errors, _ = validate_snowflake_governance(contract)
        assert len(errors) == 1 and "CATALOGUER" in errors[0]
        with pytest.raises(UnsupportedBindingError, match="is a view with no body"):
            SnowflakeIacPlugin().emit(contract)

    def test_a_view_with_its_query_is_granted(self) -> None:
        contract = _granted(_view(query="SELECT BOOK_ID FROM SHELF_DB.LENDING.LOANS"))
        assert validate_snowflake_governance(contract) == ([], [])
        resources = SnowflakeIacPlugin().emit(contract)
        grants = resources["snowflake_grant_privileges_to_account_role"].values()
        on_view = [g for g in grants if "on_schema_object" in g]
        assert [g["on_schema_object"]["object_type"] for g in on_view] == ["VIEW"]

    def test_a_grant_scoped_elsewhere_leaves_it_alone(self) -> None:
        contract = _granted(_view(), resources=["$.exposes[?(@.exposeId=='other')]"])
        contract["exposes"].append(
            {
                "exposeId": "other",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "OTHER"},
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
            }
        )
        assert validate_snowflake_governance(contract) == ([], [])
        SnowflakeIacPlugin().emit(contract)


def test_a_table_whose_location_names_nothing_creatable_is_refused_at_both() -> None:
    """A database written as a number (only ``fluid generate iac``, which reads no schema,
    gets this far): no table is written, and validate and emit say so alike, not as a view."""
    contract = _granted(_contract())
    contract["exposes"][0]["binding"]["location"]["database"] = 0
    errors, _ = validate_snowflake_governance(contract)
    assert any("names no relation fluid apply can create" in e for e in errors), errors
    with pytest.raises(UnsupportedBindingError, match="names no relation fluid apply can create"):
        SnowflakeIacPlugin().emit(contract)
