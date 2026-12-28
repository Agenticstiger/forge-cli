# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What ``fluid preview create`` gives a reviewer when the source itself is not what the contract
says: a table that a build made again and that no apply has masked since, a copy that still has a
column the source lost, and a table whose expiry policy a clone does not carry."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.providers.snowflake import preview as sp

from .test_snowflake_preview import MASK, NOW, FakeSession, P, Rows, Snowflake, _contract, _grant

pytestmark = pytest.mark.unit

TABLE, COPY, VIEW = "LIBRARY.LENDING.LOANS", f"{P}.LENDING.LOANS", "LIBRARY.LENDING.LOANS_V"
EXPIRY = {
    **{**MASK, "ref_column_name": None, "policy_status": "ACTIVE"},
    **{"policy_kind": "STORAGE_LIFECYCLE_POLICY", "policy_name": "FLUID_EXPIRY_X"},
}


def _restricted(
    *columns: str, row_filter: bool = False, roles: Sequence[str] = ("READER",)
) -> Dict[str, Any]:
    contract = _contract()
    [expose] = contract["exposes"]
    expose["binding"]["principals"] = {"group:readers": list(roles)}
    expose["contract"]["schema"] = [
        {"name": "LOAN_ID", "type": "integer"},
        {"name": "MEMBER_EMAIL", "type": "string"},
        {"name": "phone", "type": "string"},
        {"name": "BRANCH", "type": "string"},
    ]
    authz: Dict[str, Any] = {}
    if columns:
        authz["columnRestrictions"] = [
            {"principal": "group:readers", "columns": [c], "access": "deny"} for c in columns
        ]
    if row_filter:
        authz["rowFilters"] = [{"principal": "group:readers", "where": "BRANCH = 'NORTH'"}]
    expose["policy"] = {"authz": authz}
    return contract


def _attached(contract: Dict[str, Any], *only: Optional[str]) -> Rows:
    """What POLICY_REFERENCES lists on LOANS once ``fluid apply`` attached the policies of
    ``contract``: all, or those on the columns ``only`` (``None``: the row access policy)."""
    module = SnowflakeIacPlugin().emit(contract)
    rows: Rows = []

    def add(kind: str, column: Optional[str], reference: str) -> None:
        resource, key, _name = reference.strip("${}").split(".")
        row = {"policy_kind": kind, "ref_column_name": column, "policy_status": "ACTIVE"}
        rows.append({**MASK, **row, "policy_name": module[resource][key]["name"]})

    for body in module.get("snowflake_table_column_masking_policy_application", {}).values():
        add("MASKING_POLICY", body["column"], body["masking_policy"])
    for body in module["snowflake_table"].values():
        for row in body.get("row_access_policy", []):
            add("ROW_ACCESS_POLICY", None, row["policy_name"])
    return [r for r in rows if not only or r["ref_column_name"] in only]


def _account(
    source: Rows, copy: Optional[Rows] = None, columns: Optional[Dict[str, List[str]]] = None
) -> Snowflake:
    """LOANS and a view over it, both of which REVIEW reads on the source."""
    account = Snowflake(
        objects=[
            {"table_schema": "LENDING", "table_name": "LOANS", "table_type": "BASE TABLE"},
            {"table_schema": "LENDING", "table_name": "LOANS_V", "table_type": "VIEW"},
        ]
    )
    account.source_grants = {
        "LIBRARY": [_grant("USAGE", "REVIEW")],
        "LIBRARY.LENDING": [_grant("USAGE", "REVIEW")],
        TABLE: [_grant("SELECT", "REVIEW")],
        VIEW: [_grant("SELECT", "REVIEW")],
    }
    account.policies = {TABLE: source, COPY: source if copy is None else copy}
    account.columns = columns or {}
    return account


def _create(
    account: Snowflake, contract: Optional[Dict[str, Any]] = None, **options: Any
) -> Tuple[FakeSession, sp.CreateResult]:
    contract = contract or _contract()
    session = account.session()
    asked = {"pr": 7, "ttl": timedelta(hours=72), "from_env": "prod", "reviewer_roles": ("REVIEW",)}
    made = sp.create(
        session,
        contract,
        sp.target_of(contract),
        sp.CreateOptions(**{**asked, **options}),  # type: ignore[arg-type]
        now=NOW,
    )
    return session, made


def _given(made: sp.CreateResult) -> List[str]:
    return [name for _role, name, _kind in made.record.reviewer_grants]


BOTH = [COPY, f"{P}.LENDING.LOANS_V"]


class TestARestrictionTheSourceLost:
    """A build made the table again: source and copy are both bare, and so equal."""

    @pytest.mark.parametrize(
        ("contract", "still", "lacks"),
        [
            (_restricted("MEMBER_EMAIL"), (), "the masking policy on MEMBER_EMAIL"),
            (_restricted("phone"), (), "the masking policy on PHONE"),
            (
                _restricted("MEMBER_EMAIL", "phone"),
                ("MEMBER_EMAIL",),
                "the masking policy on PHONE",
            ),
            (_restricted(row_filter=True), (), "the row access policy"),
            (
                _restricted("MEMBER_EMAIL", row_filter=True),
                ("MEMBER_EMAIL",),
                "the row access policy",
            ),
            (
                _restricted("MEMBER_EMAIL", "phone", row_filter=True),
                (),
                "the masking policy on MEMBER_EMAIL, PHONE and the row access policy",
            ),
        ],
    )
    def test_the_table_and_every_view_are_held_back(self, contract, still, lacks) -> None:
        source = _attached(contract, *still) if still else []
        session, made = _create(_account(source), contract)
        assert not [s for s in session.executed if s.startswith("GRANT SELECT")]
        [line] = [w for w in made.warnings if "Reviewers get no SELECT" in w]
        assert (
            f"{COPY} (its source lacks {lacks}, which the contract declares: when fluid apply has "
            "put that on the source, destroy and create the preview again)"
        ) in line
        assert "LOANS_V (a view, and another object of the preview is held back)" in line

    @pytest.mark.parametrize(
        "other",
        [
            {"policy_status": "MULTIPLE_MASKING_POLICY_ASSIGNED_TO_THE_COLUMN"},
            {"policy_status": None},
            {"policy_kind": "PROJECTION_POLICY"},
            {"policy_name": "MASK_SET_BY_HAND"},
        ],
        ids=["not-in-force", "no-status", "another-kind", "another-policy"],
    )
    def test_only_the_declared_policy_in_force_counts(self, other) -> None:
        contract = _restricted("MEMBER_EMAIL")
        [row] = _attached(contract)
        assert _given(_create(_account([{**row, **other}]), contract)[1]) == []

    @pytest.mark.parametrize(
        "contract",
        [
            _restricted("phone"),
            _restricted(row_filter=True),
            _restricted("MEMBER_EMAIL", row_filter=True),
            _restricted("MEMBER_EMAIL", row_filter=True, roles=()),  # apply attaches none
        ],
    )
    def test_with_what_apply_attaches_in_place_both_are_given(self, contract) -> None:
        assert _given(_create(_account(_attached(contract)), contract)[1]) == BOTH


class TestAColumnTheSourceLost:
    NOW, BEFORE = ["LOAN_ID", "BRANCH"], ["LOAN_ID", "BRANCH", "MEMBER_EMAIL", "NOTE"]

    @pytest.mark.parametrize("options", [{"reuse": True}, {"at": "2026-12-22T08:00:00Z"}])
    def test_a_copy_that_still_has_it_is_held_back(self, options) -> None:
        account = _account([], columns={TABLE: self.NOW, COPY: self.BEFORE})
        account.preview_made = "reuse" in options
        session, made = _create(account, **options)
        assert not [s for s in session.executed if s.startswith("GRANT SELECT")]
        [line] = [w for w in made.warnings if "Reviewers get no SELECT" in w]
        assert (
            f"{COPY} (its source no longer has the column MEMBER_EMAIL, NOTE: destroy and create "
            "the preview again)"
        ) in line

    def test_a_column_only_the_source_has_holds_nothing_back(self) -> None:
        account = _account([], columns={TABLE: self.BEFORE, COPY: self.NOW})
        assert _given(_create(account)[1]) == BOTH

    @pytest.mark.parametrize("unread", [TABLE, COPY])
    def test_columns_nobody_can_read_hold_the_copy_back(self, unread) -> None:
        assert _given(_create(_account([], columns={unread: []}))[1]) == []


class TestATableWithRowExpiry:
    """A clone carries no storage lifecycle policy, so the copy never has that of its source."""

    CONTRACT = _restricted("MEMBER_EMAIL")

    def test_it_is_given_with_a_word_on_the_rows_it_keeps(self) -> None:
        masked = _attached(self.CONTRACT)
        _session, made = _create(_account([*masked, EXPIRY], masked), self.CONTRACT)
        assert _given(made) == BOTH
        [line] = [w for w in made.warnings if "storage lifecycle policy" in w]
        assert line == (
            "These tables of the preview keep the rows that their source deletes when they "
            f"expire, because a clone carries no storage lifecycle policy: {COPY}"
        )
        assert sp.kept_rows_line(made.record) == [line]
        assert sp.held_back_line(made.record) == []

    def test_a_mask_the_copy_lacks_still_holds_it_back(self) -> None:
        source = [*_attached(self.CONTRACT), EXPIRY]
        assert _given(_create(_account(source, []), self.CONTRACT)[1]) == []

    def test_without_an_expiry_nothing_is_said(self) -> None:
        _session, made = _create(_account(_attached(self.CONTRACT)), self.CONTRACT)
        assert _given(made) == BOTH
        assert not [w for w in made.warnings if "lifecycle" in w]
        assert sp.kept_rows_line(made.record) == []


class TestWhatTheContractDeclares:
    def test_it_is_read_by_table_with_the_names_apply_gives(self) -> None:
        contract = _restricted("MEMBER_EMAIL", "phone", row_filter=True)
        declared = sp.target_of(contract).declared
        assert list(declared) == [("LIBRARY", "LENDING", "LOANS")]
        [policies] = declared.values()
        assert policies == {
            (r["policy_kind"], r["ref_column_name"] or "", r["policy_name"])
            for r in _attached(contract)
        }
        assert len(policies) == 3
        assert sp.target_of(_contract()).declared == {}

    def test_a_policy_of_a_table_nobody_finds_is_refused(self) -> None:
        module = SnowflakeIacPlugin().emit(_restricted("MEMBER_EMAIL"))
        with pytest.raises(sp.PreviewRefusal, match="is not found"):
            sp._declared_policies(module, {})
