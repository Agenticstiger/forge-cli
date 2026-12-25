# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake grants fail closed: what a contract declares is granted as written, or refused.

A grant used to reach Snowflake wider than declared (a condition dropped, an unknown or
administrative verb read as SELECT, an insert that could also read) or not at all (readers
and writers of an expose, a grant with no permissions), with validate silent either way.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_governance as sg
from fluid_build.iac.providers.snowflake import (
    SnowflakeIacPlugin,
    validate_snowflake_governance,
)

COLUMNS = [("BOOK_ID", "NUMBER(38,0)"), ("BRANCH", "VARCHAR")]


def _contract(*grants: Dict[str, Any], **policy: Any) -> Dict[str, Any]:
    """A library's loan table on Snowflake, with the grants and ``policy`` given."""
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
            "principals": {
                "group:shelvers": "SHELVER",
                "role:LIBRARIAN": "LIBRARIAN",
                "role:ANALYST": "ANALYST",
            },
        },
        "contract": {
            "schema": [
                {"name": "BOOK_ID", "type": "integer", "required": True},
                {"name": "BRANCH", "type": "string"},
            ]
        },
    }
    if policy:
        expose["policy"] = policy
    contract: Dict[str, Any] = {"id": "library.loans", "exposes": [expose]}
    if grants:
        contract["accessPolicy"] = {"grants": list(grants)}
    return contract


def _grant(*permissions: str, principal: str = "role:LIBRARIAN", **extra: Any) -> Dict[str, Any]:
    return {"principal": principal, "permissions": list(permissions), **extra}


def _held(contract: Dict[str, Any]) -> Dict[str, tuple]:
    spec = sg.compile_governance(
        contract, contract["exposes"][0], 0, columns=COLUMNS, table="LOANS"
    )
    return {g.role: g.privileges for g in spec.grants}


def _refusal(contract: Dict[str, Any]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        sg.compile_governance(contract, contract["exposes"][0], 0, columns=COLUMNS, table="LOANS")
    return caught.value


def _validate_errors(contract: Dict[str, Any]) -> List[str]:
    errors, _warnings = validate_snowflake_governance(contract)
    return errors


class TestVerbs:
    """Each verb gives the table privileges Snowflake needs for it, and no more. Snowflake
    runs an INSERT without SELECT, but refuses an UPDATE or a DELETE by a role without it
    ("must have SELECT granted"), with or without a WHERE clause."""

    @pytest.mark.parametrize(
        ("permissions", "privileges"),
        [
            (["read"], ("SELECT",)),
            (["insert"], ("INSERT",)),
            (["update"], ("UPDATE", "SELECT")),
            (["delete"], ("DELETE", "SELECT")),
            (["write"], ("INSERT", "UPDATE", "DELETE", "SELECT")),
            (["insert", "read"], ("INSERT", "SELECT")),
        ],
    )
    def test_a_role_holds_what_its_verbs_need(self, permissions, privileges) -> None:
        assert _held(_contract(_grant(*permissions))) == {"LIBRARIAN": privileges}

    @pytest.mark.parametrize("verb", ["bogus", "admin", "manage", "create"])
    def test_a_verb_with_no_table_privilege_is_refused(self, verb: str) -> None:
        refusal = _refusal(_contract(_grant("read", verb)))
        assert refusal.kind == "snowflake-permission-unmapped"
        assert repr(verb) in str(refusal)
        assert "role:LIBRARIAN" in str(refusal)

    def test_validate_reports_the_verb(self) -> None:
        (error,) = _validate_errors(_contract(_grant("manage")))
        assert "'manage'" in error

    @pytest.mark.parametrize("grant", [{"principal": "role:LIBRARIAN"}, _grant()])
    def test_a_grant_that_names_no_permission_is_refused(self, grant: Dict[str, Any]) -> None:
        refusal = _refusal(_contract(grant))
        assert refusal.kind == "snowflake-permission-unmapped"
        assert "names no permission" in str(refusal)

    def test_a_grant_for_another_expose_is_not_judged_here(self) -> None:
        scoped = _grant("bogus", resources=["$.exposes[?(@.exposeId=='other')]"])
        other = copy.deepcopy(_contract()["exposes"][0])
        other["exposeId"] = "other"
        other["binding"] = {"platform": "gcp", "format": "bigquery_table"}
        contract = _contract(scoped, _grant("read"))
        contract["exposes"].append(other)
        assert _held(contract) == {"LIBRARIAN": ("SELECT",)}


class TestGrantShapes:
    def test_a_conditional_grant_is_refused(self) -> None:
        refusal = _refusal(_contract(_grant("read", conditions={"ipRanges": ["10.0.0.0/8"]})))
        assert refusal.kind == "snowflake-grant-conditions-unmapped"
        assert "unconditional" in str(refusal)

    def test_a_grant_scoped_to_an_expose_the_contract_lacks_is_refused(self) -> None:
        contract = _contract(_grant("read", resources=["$.exposes[?(@.exposeId=='loanz')]"]))
        (error,) = _validate_errors(contract)
        assert "'loanz'" in error
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(contract)
        assert caught.value.kind == "snowflake-grant-scope-unmapped"

    def test_a_contract_with_no_snowflake_expose_is_not_judged(self) -> None:
        contract = _contract(_grant("read", resources=["$.exposes[?(@.exposeId=='loanz')]"]))
        contract["exposes"][0]["binding"] = {"platform": "gcp", "format": "bigquery_table"}
        assert _validate_errors(contract) == []


class TestReadersAndWriters:
    """``policy.authz.readers`` and ``writers`` are grants on their expose, as on Databricks."""

    def test_readers_read_and_writers_change_and_read(self) -> None:
        contract = _contract(authz={"readers": ["role:ANALYST"], "writers": ["group:shelvers"]})
        assert _held(contract) == {
            "ANALYST": ("SELECT",),
            "SHELVER": ("INSERT", "UPDATE", "DELETE", "SELECT"),
        }

    def test_a_writer_with_a_grant_holds_both(self) -> None:
        contract = _contract(_grant("update"), authz={"writers": ["role:LIBRARIAN"]})
        assert _held(contract) == {"LIBRARIAN": ("INSERT", "UPDATE", "DELETE", "SELECT")}

    def test_a_reader_with_no_role_is_refused(self) -> None:
        refusal = _refusal(_contract(authz={"readers": ["group:visitors"]}))
        assert "group:visitors" in str(refusal)

    def test_the_module_grants_them_and_verify_expects_them(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import expected_grants

        contract = _contract(authz={"readers": ["role:ANALYST"]})
        grants = SnowflakeIacPlugin().emit(contract)["snowflake_grant_privileges_to_account_role"]
        on_table = [g for g in grants.values() if "on_schema_object" in g]
        assert [(g["account_role_name"], g["privileges"]) for g in on_table] == [
            ("ANALYST", ["SELECT"])
        ]
        expected = expected_grants(contract, contract["exposes"][0])
        assert {(role, privilege) for _p, role, privilege in expected} == {("ANALYST", "SELECT")}


class TestAView:
    def test_readers_and_writers_of_a_view_read_it(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import expected_grants

        contract = _contract(authz={"readers": ["role:ANALYST"], "writers": ["group:shelvers"]})
        binding = contract["exposes"][0]["binding"]
        binding["format"] = "snowflake_view"
        binding["location"] = {"database": "SHELF_DB", "schema": "LENDING", "view": "LOANS_V"}
        spec = sg.compile_governance(
            contract, contract["exposes"][0], 0, columns=COLUMNS, table="LOANS_V", is_table=False
        )
        assert {g.role: g.privileges for g in spec.grants} == {
            "ANALYST": ("SELECT",),
            "SHELVER": ("SELECT",),
        }
        expected = expected_grants(contract, contract["exposes"][0])
        assert {(role, privilege) for _p, role, privilege in expected} == {
            ("ANALYST", "SELECT"),
            ("SHELVER", "SELECT"),
        }


class TestARelationThatTakesSelectOnly:
    """A view, or an Iceberg table, is granted SELECT only; a grant that names only changes on
    one would grant nothing there, so it is refused rather than written empty."""

    def _view(self, *permissions: str) -> Dict[str, Any]:
        contract = _contract(_grant(*permissions))
        binding = contract["exposes"][0]["binding"]
        binding["format"] = "snowflake_view"
        binding["location"] = {
            "database": "SHELF_DB",
            "schema": "LENDING",
            "view": "LOANS_V",
            "query": "SELECT 1 AS BOOK_ID",
        }
        return contract

    def test_only_changes_on_a_view_are_refused(self) -> None:
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(self._view("insert"))
        assert caught.value.kind == "snowflake-grant-select-only"

    def test_write_on_a_view_reads_it(self) -> None:
        grants = SnowflakeIacPlugin().emit(self._view("write"))[
            "snowflake_grant_privileges_to_account_role"
        ]
        on_view = [g["privileges"] for g in grants.values() if "on_schema_object" in g]
        assert on_view == [["SELECT"]]

    def test_verify_expects_what_apply_grants_on_an_iceberg_table(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import expected_grants

        contract = _contract(_grant("write"), authz={"writers": ["group:shelvers"]})
        contract["exposes"][0]["binding"]["format"] = "iceberg"
        expected = expected_grants(contract, contract["exposes"][0])
        assert {(role, privilege) for _p, role, privilege in expected} == {
            ("LIBRARIAN", "SELECT"),
            ("SHELVER", "SELECT"),
        }


class TestPermissionsAsText:
    def test_text_is_refused_by_name_not_letter_by_letter(self) -> None:
        refusal = _refusal(_contract({"principal": "role:LIBRARIAN", "permissions": "write"}))
        assert refusal.kind == "snowflake-permission-unmapped"
        assert "as text" in str(refusal)


class TestVerifyFindsTheRoleApplyFound:
    def test_an_unprefixed_principal_is_looked_up_by_its_type(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import expected_grants

        contract = _contract({"principal": "shelvers", "permissions": ["read"]})
        contract["exposes"][0]["binding"]["principals"] = {"group:shelvers": "SHELVER"}
        applied = {(role, p) for role, privileges in _held(contract).items() for p in privileges}
        expected = expected_grants(contract, contract["exposes"][0])
        assert {(role, privilege) for _p, role, privilege in expected} == applied
        assert applied == {("SHELVER", "SELECT")}


class TestReadersOfAnExternalCatalogIceberg:
    """An Iceberg expose in a Glue or REST catalog gets no table from the module, which grants
    its ``accessPolicy`` nothing and refuses it: its readers and writers are refused as well,
    not left ungranted for ``fluid verify`` to find missing."""

    def _iceberg(self, catalog: str, key: str) -> Dict[str, Any]:
        contract = _contract(**{"authz": {key: ["group:shelvers"]}})
        binding = contract["exposes"][0]["binding"]
        binding["format"] = "iceberg"
        binding["location"].update(
            catalog=catalog,
            warehouse="s3://shelf-archive/loans/",
            iam_role_arn="arn:aws:iam::123456789012:role/shelf-reader",
            account="123456789012",
        )
        return contract

    @pytest.mark.parametrize("catalog", ["glue", "rest"])
    @pytest.mark.parametrize("key", ["readers", "writers"])
    def test_they_are_refused_at_emit_and_validate(self, catalog: str, key: str) -> None:
        contract = self._iceberg(catalog, key)
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(contract)
        assert caught.value.kind == "snowflake-iceberg-external-catalog-access"
        assert f"policy.authz.{key}" in str(caught.value)
        errors = _validate_errors(contract)
        assert any(f"policy.authz.{key} cannot be granted" in e for e in errors), errors

    def test_a_snowflake_cataloged_iceberg_table_grants_them(self) -> None:
        contract = self._iceberg("snowflake", "readers")
        assert not [e for e in _validate_errors(contract) if "external" in e.lower()]
        resources = SnowflakeIacPlugin().emit(contract)
        grants = resources["snowflake_grant_privileges_to_account_role"].values()
        on_table = [g for g in grants if "on_schema_object" in g]
        assert [g["privileges"] for g in on_table] == [["SELECT"]]
        assert on_table[0]["on_schema_object"]["object_type"] == "ICEBERG TABLE"
