# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake access governance: grants, column masks, row filters and what is refused."""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.masking_gate import masking_notes
from fluid_build.iac.principals import resolve_principal, snowflake_role
from fluid_build.iac.providers import snowflake_governance as sg
from fluid_build.iac.providers.snowflake import (
    SnowflakeIacPlugin,
    validate_snowflake_governance,
)

DB = "LIBRARY_DB"


def _contract(**changes: Any) -> Dict[str, Any]:
    """A library's loan table with two readers, a masked column, a hidden one and a filter."""
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": DB, "schema": "CIRC", "table": "LOANS"},
            "principals": {
                "group:librarians": "LIBRARIAN",
                "group:auditors": ["role:AUDITOR", '"Mixed Case"'],
                "group:volunteers": "VOLUNTEER",
            },
        },
        "contract": {
            "schema": [
                {"name": "LOAN_ID", "type": "integer", "required": True},
                {"name": "MEMBER_EMAIL", "type": "string"},
                {"name": "BRANCH", "type": "string"},
                {"name": "CARD_NO", "type": "string"},
            ]
        },
        "policy": {
            "authz": {
                "columnRestrictions": [
                    {
                        "principal": "group:volunteers",
                        "columns": ["MEMBER_EMAIL"],
                        "access": "mask",
                        "mask": "last_four",
                    },
                    {"principal": "group:volunteers", "columns": ["CARD_NO"], "access": "deny"},
                ],
                "rowFilters": [{"principal": "group:volunteers", "where": "BRANCH = 'NORTH'"}],
            }
        },
    }
    contract: Dict[str, Any] = {
        "id": "library.loans",
        "accessPolicy": {
            "grants": [
                {"principal": "group:librarians", "permissions": ["read", "write"]},
                {"principal": "group:volunteers", "permissions": ["read"]},
            ]
        },
        "exposes": [expose],
    }
    contract.update(changes)
    return contract


def _expose(contract: Dict[str, Any]) -> Dict[str, Any]:
    return contract["exposes"][0]


COLUMNS = [
    ("LOAN_ID", "NUMBER(38,0)"),
    ("MEMBER_EMAIL", "VARCHAR"),
    ("BRANCH", "VARCHAR"),
    ("CARD_NO", "VARCHAR"),
]


def _compile(contract: Dict[str, Any], **kw: Any) -> sg.ExposeGovernance:
    return sg.compile_governance(
        contract, _expose(contract), 0, columns=COLUMNS, table="LOANS", **kw
    )


class TestRoles:
    @pytest.mark.parametrize(
        ("text", "role"),
        [
            ("ANALYST", "ANALYST"),
            ("analyst", "ANALYST"),
            ("role:analyst", "ANALYST"),
            ('"Mixed Case"', "Mixed Case"),
        ],
    )
    def test_names_a_role(self, text: str, role: str) -> None:
        assert snowflake_role(text) == role

    @pytest.mark.parametrize("text", ["", "a b", "1abc", '"a‮b"', '""', "a;b", "a'b"])
    def test_names_no_role(self, text: str) -> None:
        assert snowflake_role(text) is None

    def test_reads_roles_the_way_verify_does(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import UnresolvedPrincipal, role_name

        for text in ["ANALYST", "role:analyst", '"Mixed"', "a b", "", "1x", '"a‮b"']:
            try:
                expected = role_name(text)
            except UnresolvedPrincipal:
                expected = None
            assert snowflake_role(text) == expected, text

    def test_an_unmapped_principal_must_say_role(self) -> None:
        assert resolve_principal("role:reader", None, platform="snowflake", where="x") == (
            "READER",
        )
        with pytest.raises(UnsupportedBindingError, match="names no Snowflake role"):
            resolve_principal("group:readers", None, platform="snowflake", where="x")

    def test_a_mapped_principal_must_map_to_a_role(self) -> None:
        with pytest.raises(UnsupportedBindingError, match="not a Snowflake role name"):
            resolve_principal(
                "group:readers", {"group:readers": ("not a role",)}, platform="snowflake", where="x"
            )


class TestGrants:
    def test_each_role_holds_what_its_permissions_compile_to(self) -> None:
        governance = _compile(_contract())
        held = {g.role: g.privileges for g in governance.grants}
        assert held == {
            "LIBRARIAN": ("INSERT", "UPDATE", "DELETE", "SELECT"),
            "VOLUNTEER": ("SELECT",),
        }

    def test_agrees_with_what_verify_expects(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import expected_grants

        contract = _contract()
        expected = {
            (role, privilege)
            for _p, role, privilege in expected_grants(contract, _expose(contract))
        }
        applied = {(g.role, p) for g in _compile(contract).grants for p in g.privileges}
        assert applied == expected

    def test_a_principal_mapped_to_nothing_is_granted_nothing(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["principals"]["group:volunteers"] = []
        assert [g.role for g in _compile(contract).grants] == ["LIBRARIAN"]

    def test_an_unmapped_principal_is_refused(self) -> None:
        contract = _contract()
        del _expose(contract)["binding"]["principals"]["group:volunteers"]
        with pytest.raises(UnsupportedBindingError, match="does not map it"):
            _compile(contract)

    def test_a_grant_scoped_to_another_expose_is_not_written(self) -> None:
        contract = _contract()
        contract["accessPolicy"]["grants"][1]["resources"] = ["$.exposes[?(@.exposeId=='other')]"]
        assert [g.role for g in _compile(contract).grants] == ["LIBRARIAN"]

    def test_a_role_in_two_grants_holds_both_sets(self) -> None:
        contract = _contract()
        contract["accessPolicy"]["grants"].append(
            {"principal": "group:volunteers", "permissions": ["delete"]}
        )
        held = {g.role: g.privileges for g in _compile(contract).grants}
        assert held["VOLUNTEER"] == ("DELETE", "SELECT")


class TestColumnMasks:
    def _masks(self, contract: Dict[str, Any]) -> Dict[str, sg.MaskSpec]:
        return {m.column: m for m in _compile(contract).masks}

    def test_a_deny_shows_null_to_its_role_and_the_value_to_others(self) -> None:
        mask = self._masks(_contract())["CARD_NO"]
        assert mask.body == "CASE WHEN (IS_ROLE_IN_SESSION('\"VOLUNTEER\"')) THEN NULL ELSE VAL END"
        assert mask.column_type == "VARCHAR"

    def test_a_mask_shows_the_masked_value_to_its_role(self) -> None:
        mask = self._masks(_contract())["MEMBER_EMAIL"]
        assert "IS_ROLE_IN_SESSION('\"VOLUNTEER\"')" in mask.body
        assert "CONCAT('XXXXX', RIGHT(VAL, 4))" in mask.body
        assert mask.body.endswith("ELSE VAL END")

    def test_only_restricted_columns_get_a_policy(self) -> None:
        assert sorted(self._masks(_contract())) == ["CARD_NO", "MEMBER_EMAIL"]

    def test_the_strictest_rule_comes_first(self) -> None:
        contract = _contract()
        authz = _expose(contract)["policy"]["authz"]
        authz["columnRestrictions"] = [
            {"principal": "group:librarians", "columns": ["CARD_NO"], "access": "mask",
             "mask": "last_four"},
            {"principal": "group:auditors", "columns": ["CARD_NO"], "access": "mask",
             "mask": "first_four"},
            {"principal": "group:volunteers", "columns": ["CARD_NO"], "access": "deny"},
        ]  # fmt: skip
        body = self._masks(contract)["CARD_NO"].body
        order = [
            body.index("'\"VOLUNTEER\"'"),
            body.index("'\"Mixed Case\"'"),
            body.index("'\"LIBRARIAN\"'"),
        ]
        assert order == sorted(order)
        assert body.index("LEFT(VAL, 4)") < body.index("RIGHT(VAL, 4)")

    def test_an_allow_list_is_refused(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["columnRestrictions"] = [
            {"principal": "group:librarians", "columns": ["CARD_NO"], "access": "allow"}
        ]
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(contract)
        assert caught.value.kind == "snowflake-column-allow-unmapped"
        assert "columnRestrictions[0] is access: allow" in str(caught.value)

    def test_a_text_mask_on_a_number_is_refused_and_nullify_is_not(self) -> None:
        contract = _contract()
        authz = _expose(contract)["policy"]["authz"]
        authz["columnRestrictions"] = [
            {"principal": "group:volunteers", "columns": ["LOAN_ID"], "access": "mask",
             "mask": "last_four"}
        ]  # fmt: skip
        with pytest.raises(UnsupportedBindingError, match="masks text"):
            _compile(contract)
        authz["columnRestrictions"][0]["mask"] = "nullify"
        assert self._masks(contract)["LOAN_ID"].body.startswith("CASE WHEN")

    def test_a_column_the_schema_does_not_declare_is_refused(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["columnRestrictions"][1]["columns"] = ["NOPE"]
        with pytest.raises(UnsupportedBindingError, match="NOPE"):
            _compile(contract)

    def test_a_role_name_is_escaped_in_the_policy_text(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["principals"]["group:volunteers"] = ['"it\'s \\ odd"']
        body = self._masks(contract)["CARD_NO"].body
        assert "IS_ROLE_IN_SESSION('\"it''s \\\\ odd\"')" in body

    def test_a_role_is_quoted_so_it_keeps_its_case(self) -> None:
        # Unquoted, Snowflake looks up ``Mixed Case`` as ``MIXED CASE``, finds no such role, and
        # the policy covers nobody (checked against a live account).
        contract = _contract()
        _expose(contract)["binding"]["principals"]["group:volunteers"] = '"Mixed Case"'
        body = self._masks(contract)["CARD_NO"].body
        assert "IS_ROLE_IN_SESSION('\"Mixed Case\"')" in body

    def test_the_name_changes_with_the_column_type_only(self) -> None:
        first = self._masks(_contract())["CARD_NO"].policy
        assert first.startswith(sg.MASK_PREFIX)
        assert self._masks(_contract())["CARD_NO"].policy == first
        contract = _contract()
        _expose(contract)["policy"]["authz"]["columnRestrictions"][1][
            "principal"
        ] = "group:librarians"
        assert self._masks(contract)["CARD_NO"].policy == first
        retyped = [(n, "NUMBER(38,0)" if n == "CARD_NO" else t) for n, t in COLUMNS]
        mask = sg.compile_governance(
            _contract(), _expose(_contract()), 0, columns=retyped, table="LOANS"
        ).masks
        assert {m.column: m.policy for m in mask}["CARD_NO"] != first


class TestRowFilter:
    def test_one_policy_per_table_over_the_columns_it_reads(self) -> None:
        policy = _compile(_contract()).row_policy
        assert policy is not None
        assert policy.policy.startswith(sg.ROW_FILTER_PREFIX)
        assert policy.arguments == (("COL_1", "VARCHAR"),)
        assert policy.columns == ("BRANCH",)
        assert policy.body == (
            "NOT (IS_ROLE_IN_SESSION('\"VOLUNTEER\"')) OR "
            "((IS_ROLE_IN_SESSION('\"VOLUNTEER\"')) AND (COL_1 = 'NORTH'))"
        )

    def test_a_role_in_two_filtered_principals_reads_the_union(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["rowFilters"].append(
            {"principal": "group:librarians", "where": "BRANCH = 'SOUTH' OR LOAN_ID > 100"}
        )
        policy = _compile(contract).row_policy
        assert policy is not None
        assert policy.columns == ("LOAN_ID", "BRANCH")
        assert policy.body.count("IS_ROLE_IN_SESSION('\"LIBRARIAN\"')") == 2
        assert policy.body.startswith("NOT (")
        assert " OR ((IS_ROLE_IN_SESSION(" in policy.body

    def test_arguments_follow_the_providers_order_whatever_the_predicate_says(self) -> None:
        """The provider writes the table's ``on`` set in the order of ``provider_set_order_key``
        (``LOAN_ID`` before ``BRANCH``), so the arguments are numbered in it, not in the order
        the predicate names the columns."""
        contract = _contract()
        _expose(contract)["policy"]["authz"]["rowFilters"][0][
            "where"
        ] = "LOAN_ID > 1 AND BRANCH = 'NORTH'"
        policy = _compile(contract).row_policy
        assert policy is not None
        assert policy.columns == ("LOAN_ID", "BRANCH")
        assert policy.arguments == (("COL_1", "NUMBER(38,0)"), ("COL_2", "VARCHAR"))
        assert "(COL_1 > 1 AND COL_2 = 'NORTH')" in policy.body

    def test_a_filter_whose_principal_has_no_role_writes_no_policy(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["principals"]["group:volunteers"] = []
        assert _compile(contract).row_policy is None

    @pytest.mark.parametrize(
        "where",
        [
            "BRANCH IN (SELECT BRANCH FROM OTHER)",
            "current_role() = 'X'",
            "BRANCH = 'a'; DROP TABLE x",
            "BRANCH = 'a' -- comment",
            "NOPE = 1",
            "LOAN_ID",
        ],
    )
    def test_a_predicate_that_is_more_than_a_comparison_is_refused(self, where: str) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["rowFilters"][0]["where"] = where
        with pytest.raises(UnsupportedBindingError):
            _compile(contract)

    def test_a_filter_on_a_masked_column_is_refused(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["rowFilters"][0]["where"] = "CARD_NO = 'x'"
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(contract)
        text = str(caught.value)
        assert "rowFilters[0] reads CARD_NO" in text
        assert "columnRestrictions[1] restricts" in text

    def test_the_signature_names_the_policy(self) -> None:
        first = _compile(_contract()).row_policy
        contract = _contract()
        _expose(contract)["policy"]["authz"]["rowFilters"][0]["where"] = "LOAN_ID > 1"
        second = _compile(contract).row_policy
        assert first is not None and second is not None
        assert first.policy != second.policy
        again = _contract()
        _expose(again)["policy"]["authz"]["rowFilters"][0]["where"] = "BRANCH = 'SOUTH'"
        third = _compile(again).row_policy
        assert third is not None and third.policy == first.policy


class TestRefusals:
    @pytest.mark.parametrize(
        "block",
        [
            {"kms": "alias/library"},
            {"kms": "arn:aws:kms:eu-west-1:1:key/x"},
            {"kms": "product"},
            {},
        ],
    )
    def test_a_customer_managed_key_is_refused(self, block: Dict[str, Any]) -> None:
        contract = _contract()
        _expose(contract)["binding"]["encryption"] = block
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(contract)
        assert caught.value.kind == "snowflake-customer-key-unmapped"
        text = str(caught.value) + " ".join(caught.value.remediation)
        assert "Tri-Secret Secure" in text and "Business Critical" in text

    def test_no_key_and_kms_none_are_accepted(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["encryption"] = {"kms": "none"}
        _compile(contract)

    def test_declared_masking_is_refused(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["privacy"] = {
            "masking": [{"column": "MEMBER_EMAIL", "rule": "hash"}]
        }
        with pytest.raises(UnsupportedBindingError) as caught:
            _compile(contract)
        assert caught.value.kind == "snowflake-masking-unapplied"
        assert "MEMBER_EMAIL" in str(caught.value)
        assert "columnRestrictions" in " ".join(caught.value.remediation)

    def test_validate_reports_both_and_masking_notes_leave_snowflake_out(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["encryption"] = {"kms": "alias/x"}
        _expose(contract)["policy"]["privacy"] = {"masking": [{"column": "CARD_NO"}]}
        errors, warnings = validate_snowflake_governance(contract)
        assert warnings == [] and len(errors) == 2
        assert "customer-managed key" in errors[0] and "policy.privacy.masking" in errors[1]
        del _expose(contract)["binding"]["encryption"]
        errors, _ = validate_snowflake_governance(contract)
        assert len(errors) == 1 and "policy.privacy.masking" in errors[0]
        assert masking_notes(contract) == []

    def test_a_restriction_on_a_view_is_refused(self) -> None:
        contract = _contract()
        with pytest.raises(UnsupportedBindingError, match="view or an Iceberg table"):
            _compile(contract, is_table=False)

    def test_grants_on_a_view_are_written(self) -> None:
        contract = _contract()
        _expose(contract)["policy"] = {}
        assert [g.role for g in _compile(contract, is_table=False).grants] == [
            "LIBRARIAN",
            "VOLUNTEER",
        ]

    @pytest.mark.parametrize("fmt", ["iceberg", "ICEBERG", "iceberg_table"])
    def test_an_iceberg_expose_with_a_restriction_is_refused_by_validate_and_emit(
        self, fmt: str
    ) -> None:
        contract = _contract()
        _expose(contract)["binding"]["format"] = fmt
        # Storage named, so the refusal under test is the only one.
        _expose(contract)["binding"]["icebergConfig"] = {
            "properties": {"external_volume": "SNOWFLAKE_MANAGED"}
        }
        errors, _ = validate_snowflake_governance(contract)
        assert len(errors) == 1 and "view or an Iceberg table" in errors[0]
        with pytest.raises(UnsupportedBindingError, match="view or an Iceberg table"):
            SnowflakeIacPlugin().emit(contract)

    def test_an_expose_with_no_database_and_a_restriction_is_refused_once(self) -> None:
        """The binding-shape check names the missing database; governance adds no second
        refusal for the table that is therefore not provisioned."""
        from fluid_build.iac.governance_validation import validate_governance

        contract = _contract()
        del _expose(contract)["binding"]["location"]["database"]
        assert validate_snowflake_governance(contract) == ([], [])
        errors, _ = validate_governance(contract)
        named = [e for e in errors if "location.database" in e]
        assert len(named) == 1, errors
        with pytest.raises(UnsupportedBindingError, match=r"location\.database"):
            SnowflakeIacPlugin().emit(contract)

    def test_a_contract_that_declares_nothing_is_valid(self) -> None:
        contract = _contract()
        _expose(contract).pop("policy")
        contract.pop("accessPolicy")
        _expose(contract)["binding"].pop("principals")
        assert _compile(contract).empty
        assert validate_snowflake_governance(contract) == ([], [])


class TestEmit:
    def _resources(self, contract: Dict[str, Any]) -> Dict[str, Any]:
        return SnowflakeIacPlugin().emit(contract)

    def test_a_governed_table_emits_policies_applications_and_grants(self) -> None:
        resources = self._resources(_contract())
        masks = resources["snowflake_masking_policy"]
        applications = resources["snowflake_table_column_masking_policy_application"]
        assert len(masks) == 2 and len(applications) == 2
        for application in applications.values():
            assert application["table"].startswith("${snowflake_table.")
            assert application["masking_policy"].startswith("${snowflake_masking_policy.")
        for body in masks.values():
            assert body["argument"] == [{"name": "VAL", "type": "VARCHAR"}]
            assert body["return_data_type"] == "VARCHAR"
            assert body["lifecycle"] == {"create_before_destroy": True}
            assert "\n" not in body["body"]
        (row_policy,) = resources["snowflake_row_access_policy"].values()
        assert row_policy["argument"] == [{"name": "COL_1", "type": "VARCHAR"}]
        (table,) = resources["snowflake_table"].values()
        (attached,) = table["row_access_policy"]
        assert attached["on"] == ["BRANCH"]
        assert attached["policy_name"].startswith("${snowflake_row_access_policy.")
        # Applying a mask on a column the table later ignores must not fight the build:
        assert "column" in table["lifecycle"]["ignore_changes"]

    def test_grants_name_the_table_and_the_containers_the_module_owns(self) -> None:
        grants = self._resources(_contract())["snowflake_grant_privileges_to_account_role"]
        by_role: Dict[str, list] = {}
        for body in grants.values():
            by_role.setdefault(body["account_role_name"], []).append(body)
        assert sorted(by_role) == ["LIBRARIAN", "VOLUNTEER"]
        for role, bodies in by_role.items():
            kinds = sorted(
                next(k for k in ("on_schema_object", "on_account_object", "on_schema") if k in b)
                for b in bodies
            )
            assert kinds == ["on_account_object", "on_schema", "on_schema_object"], role
        table_grant = next(b for b in by_role["VOLUNTEER"] if "on_schema_object" in b)
        assert table_grant["privileges"] == ["SELECT"]
        assert table_grant["on_schema_object"]["object_type"] == "TABLE"

    def test_a_referenced_container_gets_no_usage_grant(self) -> None:
        contract = _contract(packaging={"mode": "shared", "pool": "library-pool"})
        resources = self._resources(contract)
        assert "snowflake_database" not in resources
        grants = resources["snowflake_grant_privileges_to_account_role"].values()
        assert grants and all("on_schema_object" in b for b in grants)

    def test_a_contract_with_no_governance_emits_none_of_it(self) -> None:
        contract = _contract()
        _expose(contract).pop("policy")
        contract.pop("accessPolicy")
        resources = self._resources(contract)
        for kind in (
            "snowflake_masking_policy",
            "snowflake_table_column_masking_policy_application",
            "snowflake_row_access_policy",
            "snowflake_grant_privileges_to_account_role",
        ):
            assert kind not in resources
        (table,) = resources["snowflake_table"].values()
        assert "row_access_policy" not in table

    def test_the_emit_is_stable(self) -> None:
        contract = _contract()
        assert self._resources(copy.deepcopy(contract)) == self._resources(contract)

    def test_a_refusal_stops_the_emit(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["encryption"] = {"kms": "alias/x"}
        with pytest.raises(UnsupportedBindingError):
            self._resources(contract)


class TestTwoExposesOneTable:
    """Each expose builds the table it names, so a second expose on the same table would replace
    the first one's policies and leave the data readable without them."""

    def _pair(self, second_governed: bool, first_governed: bool = True) -> Dict[str, Any]:
        contract = _contract()
        first = _expose(contract)
        second = copy.deepcopy(first)
        second["exposeId"] = "loans_again"
        if not first_governed:
            first["policy"] = {}
        if not second_governed:
            second["policy"] = {}
        contract["exposes"] = [first, second]
        contract["accessPolicy"] = {}
        return contract

    @pytest.mark.parametrize(("first", "second"), [(True, False), (False, True), (True, True)])
    def test_validate_and_emit_refuse_when_either_declares_access(
        self, first: bool, second: bool
    ) -> None:
        contract = self._pair(second_governed=second, first_governed=first)
        errors, _ = validate_snowflake_governance(contract)
        assert len(errors) == 1 and "write the same Snowflake table" in errors[0]
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(contract)
        assert caught.value.kind == "snowflake-shared-table-governance"
        assert "loans_again" in str(caught.value)

    def test_two_exposes_that_declare_nothing_still_share_a_table(self) -> None:
        contract = self._pair(second_governed=False, first_governed=False)
        assert validate_snowflake_governance(contract) == ([], [])
        SnowflakeIacPlugin().emit(contract)

    def test_a_colliding_policy_key_is_refused_not_overwritten(self) -> None:
        held: Dict[str, Any] = {"k": {"body": "a"}}
        sg._put(held, "k", {"body": "a"})
        with pytest.raises(UnsupportedBindingError) as caught:
            sg._put(held, "k", {"body": "b"})
        assert caught.value.kind == "snowflake-governance-key-clash"
        assert held == {"k": {"body": "a"}}


class TestAnotherEmitterCannotTakeAGovernedName:
    """``security.policies`` writes policies under names built from the contract id and the
    policy name; with the right id and name one would replace a mask or filter derived from
    ``policy.authz`` while the column still points at it."""

    @pytest.mark.parametrize(
        ("cid", "kind", "section", "field", "signature"),
        [
            (
                "masking",
                "snowflake_masking_policy",
                "masking",
                "body",
                "(VAL VARCHAR) RETURNS VARCHAR",
            ),
            (
                "rowaccess",
                "snowflake_row_access_policy",
                "row_access",
                "condition",
                "(COL_1 VARCHAR)",
            ),
        ],
    )
    def test_a_named_policy_with_the_same_resource_name_is_refused(
        self, cid: str, kind: str, section: str, field: str, signature: str
    ) -> None:
        contract = _contract(id=cid)
        honest = SnowflakeIacPlugin().emit(contract)
        (governed_key,) = [k for k in honest[kind] if "FLUID_" in k][:1]
        stem = f"{cid}_{'masking' if kind == 'snowflake_masking_policy' else 'rowaccess'}_"
        name = governed_key[len(stem + DB + "_CIRC_") :]
        assert governed_key.startswith(stem + DB + "_CIRC_"), governed_key
        contract["security"] = {
            "policies": {
                section: [
                    {
                        "name": name,
                        field: "VAL" if field == "body" else "TRUE",
                        "signature": signature,
                    }
                ]
            }
        }
        with pytest.raises(UnsupportedBindingError) as caught:
            SnowflakeIacPlugin().emit(contract)
        assert caught.value.kind == "snowflake-governance-key-clash"

    def test_a_policy_with_its_own_name_is_still_written(self) -> None:
        contract = _contract(id="masking")
        contract["security"] = {
            "policies": {
                "masking": [
                    {"name": "PLAIN", "body": "VAL", "signature": "(VAL VARCHAR) RETURNS VARCHAR"}
                ]
            }
        }
        written = SnowflakeIacPlugin().emit(contract)["snowflake_masking_policy"]
        assert any(v["name"] == "PLAIN" for v in written.values())


class TestTheDataLossGate:
    def test_dropping_governance_is_not_data_loss(self) -> None:
        from fluid_build.cli._apply_opentofu_engine import (
            ACCESS_ONLY_RESOURCE_TYPES,
            _data_bearing_changes,
        )

        governed = {
            "snowflake_masking_policy",
            "snowflake_table_column_masking_policy_application",
            "snowflake_row_access_policy",
            "snowflake_grant_privileges_to_account_role",
        }
        assert governed <= set(SnowflakeIacPlugin().emit(_contract()))
        assert governed <= ACCESS_ONLY_RESOURCE_TYPES
        removals = [
            ("snowflake_row_access_policy.old", "snowflake_row_access_policy"),
            (
                "snowflake_grant_privileges_to_account_role.x",
                "snowflake_grant_privileges_to_account_role",
            ),
        ]
        counted, revoked = _data_bearing_changes({"add": 1, "change": 1, "remove": 2}, removals)
        assert counted["remove"] == 0 and len(revoked) == 2
        removals.append(("snowflake_table.t", "snowflake_table"))
        counted, _ = _data_bearing_changes({"add": 0, "change": 0, "remove": 3}, removals)
        assert counted["remove"] == 1


class TestAuditedEdges:
    """Inputs an adversarial read found: each was a silent drop, a crash or a wrong column."""

    def _two_tables(self) -> Dict[str, Any]:
        contract = _contract()
        second = copy.deepcopy(_expose(contract))
        second["exposeId"] = "returns"
        second["binding"]["location"]["table"] = "RETURNS"
        contract["exposes"].append(second)
        return contract

    def test_columns_that_differ_only_by_case_refuse_a_restriction(self) -> None:
        contract = _contract()
        _expose(contract)["contract"]["schema"].append({"name": "Loan_Id", "type": "string"})
        with pytest.raises(UnsupportedBindingError, match="differ only by case"):
            sg.compile_governance(
                contract,
                _expose(contract),
                0,
                columns=COLUMNS + [("Loan_Id", "VARCHAR")],
                table="LOANS",
            )

    def test_keys_that_fold_to_one_name_stay_apart(self) -> None:
        contract = _contract()
        authz = _expose(contract)["policy"]["authz"]
        _expose(contract)["contract"]["schema"] += [
            {"name": "card-x", "type": "string"},
            {"name": "card_x", "type": "string"},
        ]
        authz["columnRestrictions"] = [
            {"principal": "group:volunteers", "columns": ["card-x", "card_x"], "access": "deny"}
        ]
        authz.pop("rowFilters")
        resources = SnowflakeIacPlugin().emit(contract)
        applications = resources["snowflake_table_column_masking_policy_application"]
        assert sorted(a["column"] for a in applications.values()) == ["card-x", "card_x"]
        assert len(resources["snowflake_masking_policy"]) == 2

    def test_roles_that_fold_to_one_name_keep_their_grants(self) -> None:
        contract = _contract()
        contract["accessPolicy"]["grants"] = [
            {"principal": "group:librarians", "permissions": ["read"]},
            {"principal": "group:volunteers", "permissions": ["read"]},
        ]
        principals = _expose(contract)["binding"]["principals"]
        principals["group:librarians"] = '"A-B"'
        principals["group:volunteers"] = '"A_B"'
        _expose(contract).pop("policy")
        grants = SnowflakeIacPlugin().emit(contract)["snowflake_grant_privileges_to_account_role"]
        roles = sorted(b["account_role_name"] for b in grants.values() if "on_schema" in b)
        assert roles == ["A-B", "A_B"]
        assert len(grants) == 6

    def test_a_view_is_granted_select_only(self) -> None:
        contract = _contract()
        _expose(contract).pop("policy")
        held = {g.role: g.privileges for g in _compile(contract, is_table=False).grants}
        assert held == {"LIBRARIAN": ("SELECT",), "VOLUNTEER": ("SELECT",)}

    def test_validate_does_not_crash_on_exposes_that_share_an_id(self) -> None:
        contract = self._two_tables()
        for expose in contract["exposes"]:
            expose.pop("exposeId")
        contract["exposes"][1]["binding"]["location"]["schema"] = "OTHER"
        assert validate_snowflake_governance(contract) == ([], [])

    def test_validate_and_emit_agree_on_an_expose_named_by_id(self) -> None:
        contract = _contract()
        expose = _expose(contract)
        expose["id"] = expose.pop("exposeId")
        contract["accessPolicy"]["grants"][0]["resources"] = ["$.exposes[*]"]
        assert validate_snowflake_governance(contract) == ([], [])
        SnowflakeIacPlugin().emit(contract)

    def test_a_role_principal_is_taken_as_written_without_a_map(self) -> None:
        from fluid_build.cli._verify_snowflake_governance import expected_grants

        contract = _contract()
        _expose(contract).pop("policy")
        _expose(contract)["binding"].pop("principals")
        contract["accessPolicy"]["grants"] = [{"principal": "role:ADMIN", "permissions": ["read"]}]
        assert [g.role for g in _compile(contract).grants] == ["ADMIN"]
        assert [r for _p, r, _priv in expected_grants(contract, _expose(contract))] == ["ADMIN"]

    def test_a_contract_that_names_no_principal_is_not_refused_for_the_field(self) -> None:
        contract = _contract()
        _expose(contract).pop("policy")
        contract.pop("accessPolicy")
        _expose(contract)["binding"]["principals"] = []
        assert _compile(contract).empty

    def test_a_filter_without_a_role_is_still_judged(self) -> None:
        contract = _contract()
        _expose(contract)["binding"]["principals"]["group:volunteers"] = []
        _expose(contract)["policy"]["authz"]["rowFilters"][0]["where"] = "CURRENT_ROLE() = 'X'"
        with pytest.raises(UnsupportedBindingError):
            _compile(contract)

    def test_a_lone_quote_inside_a_quoted_role_is_no_role(self) -> None:
        assert snowflake_role('"a"b"') is None
        assert snowflake_role('"a""b"') is None

    def test_validate_reports_a_compile_refusal_and_skips_other_clouds(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["columnRestrictions"] = [
            {"principal": "group:librarians", "columns": ["CARD_NO"], "access": "allow"}
        ]
        contract["exposes"].append(
            {"exposeId": "elsewhere", "binding": {"platform": "gcp", "format": "bigquery_table"}}
        )
        errors, warnings = validate_snowflake_governance(contract)
        assert warnings == [] and len(errors) == 1 and "access: allow" in errors[0]

    def test_a_mask_rule_the_schema_does_not_know_is_refused(self) -> None:
        contract = _contract()
        _expose(contract)["policy"]["authz"]["columnRestrictions"] = [
            {"principal": "group:volunteers", "columns": ["CARD_NO"], "access": "mask",
             "mask": "reverse"}
        ]  # fmt: skip
        with pytest.raises(UnsupportedBindingError):
            _compile(contract)
