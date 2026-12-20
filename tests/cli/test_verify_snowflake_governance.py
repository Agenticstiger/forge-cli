# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` checks a Snowflake table's grants, masking and row access policies and
attribution tags against the contract (``_verify_snowflake_governance.py``).

The stand-in answers the three reads the verifier makes, in the shapes a live account
returns them (``SHOW GRANTS ON TABLE``, ``INFORMATION_SCHEMA.POLICY_REFERENCES``,
``INFORMATION_SCHEMA.TAG_REFERENCES``).
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from fluid_build.cli import _verify_snowflake_governance as gov

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

QUALIFIED = '"LIBRARY"."LENDING"."LOANS"'
READER = "group:readers@library.example"

EXPOSE: Dict[str, Any] = {
    "exposeId": "loans",
    "kind": "table",
    "binding": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "LIBRARY", "schema": "LENDING", "table": "LOANS"},
        "principals": {READER: "LIBRARY_READER"},
    },
    "policy": {
        "authz": {
            "columnRestrictions": [
                {"principal": READER, "columns": ["email"], "access": "mask", "mask": "last_four"},
                {"principal": READER, "columns": ["card_number"], "access": "deny"},
            ],
            "rowFilters": [{"principal": READER, "where": "branch = 'north'"}],
        }
    },
    "contract": {
        "schema": [
            {"name": "loan_id", "type": "string"},
            {"name": "email", "type": "string"},
            {"name": "card_number", "type": "string"},
            {"name": "branch", "type": "string"},
        ]
    },
}

CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.7",
    "kind": "DataProduct",
    "id": "library.loans",
    "name": "Loans",
    "domain": "library",
    "metadata": {"owner": {"team": "circulation"}},
    "accessPolicy": {"grants": [{"principal": READER, "permissions": ["read"]}]},
    "exposes": [EXPOSE],
}


def _grant(privilege: str, grantee: str) -> tuple:
    return ("2026-12-14", privilege, "TABLE", "LIBRARY.LENDING.LOANS", "ROLE", grantee, "false")


def _tags(contract: Dict[str, Any]) -> List[tuple]:
    from fluid_build.providers.snowflake.util.metadata import extract_snowflake_tags

    tags = extract_snowflake_tags(contract, contract["exposes"][0])
    return [(name, value, "TABLE") for name, value in tags.items()]


class _Refused(Exception):
    """A refusal shaped like the connector's: a message that names things, and an errno."""

    def __init__(self, msg: str, errno: int) -> None:
        super().__init__(msg)
        self.errno = errno


class FakeSnowflake:
    """Answers the verifier's reads; records every statement and its parameters."""

    def __init__(
        self,
        grants: Optional[List[tuple]] = None,
        policies: Optional[List[tuple]] = None,
        tags: Optional[List[tuple]] = None,
        owner_in_session: bool = True,
        refuse: Optional[str] = None,
        session_roles: Optional[set] = None,
    ) -> None:
        self.grants = (
            grants
            if grants is not None
            else [
                _grant("OWNERSHIP", "LIBRARY_ADMIN"),
                _grant("SELECT", "LIBRARY_READER"),
            ]
        )
        self.policies = (
            policies
            if policies is not None
            else [
                ("MASKING_POLICY", "MASK_EMAIL", "EMAIL", "ACTIVE"),
                ("PROJECTION_POLICY", "HIDE_CARD", "CARD_NUMBER", "ACTIVE"),
                ("ROW_ACCESS_POLICY", "BY_BRANCH", None, "ACTIVE"),
            ]
        )
        self.tags = tags if tags is not None else _tags(CONTRACT)
        self.owner_in_session = owner_in_session
        self.session_roles = session_roles or set()
        self.refuse = refuse
        self.calls: List[tuple] = []

    def __call__(self, sql: str, params: Optional[List[Any]] = None) -> List[tuple]:
        self.calls.append((sql, params))
        if self.refuse and sql.startswith(self.refuse):
            raise _Refused("Object LIBRARY.LENDING.LOANS for GARDENER", errno=2003)
        if sql.startswith("SHOW GRANTS ON"):
            return self.grants
        if sql.startswith("SELECT POLICY_KIND"):
            return self.policies
        if sql.startswith("SELECT TAG_NAME"):
            return self.tags
        if sql.startswith("SELECT IS_ROLE_IN_SESSION"):
            role = str((params or [""])[0]).strip('"')
            owners = {g[5] for g in self.grants if len(g) > 5 and g[1] == "OWNERSHIP"}
            if role in self.session_roles:
                return [(True,)]
            return [(role in owners and self.owner_in_session,)]
        raise AssertionError(f"unexpected statement {sql}")


def _dims(fake: FakeSnowflake, contract: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    contract = contract or CONTRACT
    return gov.governance_dimensions(
        fake,
        expose=contract["exposes"][0],
        contract=contract,
        database="LIBRARY",
        qualified=QUALIFIED,
    )


def _with(**changes: Any) -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    for path, value in changes.items():
        target = contract
        keys = path.split("__")
        for key in keys[:-1]:
            target = target[int(key)] if key.isdigit() else target[key]
        target[keys[-1]] = value
    return contract


def test_a_table_that_carries_its_governance_passes_every_dimension() -> None:
    dims = _dims(FakeSnowflake())
    assert {name: d["status"] for name, d in dims.items()} == {
        "grants": "pass",
        "masking_policies": "pass",
        "row_access_policy": "pass",
        "tags": "pass",
        "covered_roles": "pass",
    }


def test_the_reads_bind_the_table_name_and_never_splice_it() -> None:
    fake = FakeSnowflake()
    _dims(fake)
    reads = {sql.split(" FROM ")[0]: params for sql, params in fake.calls}
    assert reads["SELECT POLICY_KIND, POLICY_NAME, REF_COLUMN_NAME, POLICY_STATUS"] == [
        QUALIFIED,
        "table",
    ]
    assert reads["SELECT TAG_NAME, TAG_VALUE, LEVEL"] == [QUALIFIED, "table"]
    assert ("SHOW GRANTS ON TABLE " + QUALIFIED, None) in fake.calls


def test_a_missing_grant_fails_with_the_grant_that_restores_it() -> None:
    fake = FakeSnowflake(grants=[_grant("OWNERSHIP", "LIBRARY_ADMIN")])
    grants = _dims(fake)["grants"]
    assert grants["status"] == "fail"
    assert grants["findings"] == [
        {
            "message": f"role LIBRARY_READER does not hold SELECT (granted to {READER})",
            "action": f'GRANT SELECT ON TABLE {QUALIFIED} TO ROLE "LIBRARY_READER"',
        }
    ]


def test_a_grant_outside_the_contract_is_listed_not_failed() -> None:
    fake = FakeSnowflake(
        grants=[
            _grant("OWNERSHIP", "LIBRARY_ADMIN"),
            _grant("SELECT", "LIBRARY_READER"),
            _grant("SELECT", "AUDITOR"),
        ]
    )
    grants = _dims(fake)["grants"]
    assert grants["status"] == "pass"
    # Counted, not named: the report lands in CI logs.
    assert grants["not_in_contract"] == 1
    assert "AUDITOR" not in str(grants)


def test_the_owner_role_holds_every_privilege() -> None:
    contract = _with(exposes__0__binding__principals={READER: "LIBRARY_ADMIN"})
    fake = FakeSnowflake(grants=[_grant("OWNERSHIP", "LIBRARY_ADMIN")])
    assert _dims(fake, contract)["grants"]["status"] == "pass"


def test_write_permissions_expect_what_policy_compile_compiles() -> None:
    contract = _with(accessPolicy={"grants": [{"principal": READER, "permissions": ["write"]}]})
    expected = gov.expected_grants(contract, contract["exposes"][0])
    from fluid_build.policy.compiler import SAFE_SNOWFLAKE_PERMS

    assert sorted(p for _principal, _role, p in expected) == sorted(SAFE_SNOWFLAKE_PERMS["manage"])


def test_an_unmapped_principal_is_an_error_not_a_pass() -> None:
    contract = _with(exposes__0__binding__principals={"group:other@library.example": "OTHER"})
    grants = _dims(FakeSnowflake(), contract)["grants"]
    assert grants["status"] == "error"
    assert "not mapped" in grants["message"]


def test_a_principal_written_as_a_role_needs_no_mapping() -> None:
    contract = _with(
        accessPolicy={"grants": [{"principal": "role:library_reader", "permissions": ["read"]}]}
    )
    del contract["exposes"][0]["binding"]["principals"]
    contract["exposes"][0]["policy"] = {}
    assert _dims(FakeSnowflake(), contract)["grants"]["status"] == "pass"


@pytest.mark.parametrize(
    "identity, role",
    [("ANALYST", "ANALYST"), ("role:analyst", "ANALYST"), ('"Mixed Case"', "Mixed Case")],
)
def test_role_names_read_as_snowflake_stores_them(identity: str, role: str) -> None:
    assert gov.role_name(identity) == role


@pytest.mark.parametrize("identity", ["analysts@library.example", "1ROLE", "", '"a\nb"'])
def test_a_value_that_is_no_role_name_is_refused(identity: str) -> None:
    with pytest.raises(gov.UnresolvedPrincipal):
        gov.role_name(identity)


def test_a_masked_column_needs_a_masking_policy_not_a_projection_policy() -> None:
    fake = FakeSnowflake(
        policies=[
            ("PROJECTION_POLICY", "HIDE_EMAIL", "EMAIL", "ACTIVE"),
            ("PROJECTION_POLICY", "HIDE_CARD", "CARD_NUMBER", "ACTIVE"),
            ("ROW_ACCESS_POLICY", "BY_BRANCH", None, "ACTIVE"),
        ]
    )
    masking = _dims(fake)["masking_policies"]
    assert masking["status"] == "fail"
    assert [f["message"] for f in masking["findings"]] == [
        "column email carries no masking policy (columnRestrictions: mask)"
    ]


def test_a_policy_that_is_not_in_force_fails() -> None:
    fake = FakeSnowflake(
        policies=[
            (
                "MASKING_POLICY",
                "MASK_EMAIL",
                "EMAIL",
                "MULTIPLE_MASKING_POLICY_ASSIGNED_TO_THE_COLUMN",
            ),
            ("MASKING_POLICY", "HIDE_CARD", "CARD_NUMBER", "ACTIVE"),
            ("ROW_ACCESS_POLICY", "BY_BRANCH", None, "ACTIVE"),
        ]
    )
    masking = _dims(fake)["masking_policies"]
    assert masking["status"] == "fail"
    assert "MULTIPLE_MASKING_POLICY_ASSIGNED_TO_THE_COLUMN" in masking["findings"][0]["message"]


def test_a_missing_row_access_policy_fails() -> None:
    fake = FakeSnowflake(
        policies=[
            ("MASKING_POLICY", "MASK_EMAIL", "EMAIL", "ACTIVE"),
            ("MASKING_POLICY", "MASK_CARD", "CARD_NUMBER", "ACTIVE"),
        ]
    )
    assert _dims(fake)["row_access_policy"]["status"] == "fail"


def test_no_policy_seen_by_the_owner_fails() -> None:
    dims = _dims(FakeSnowflake(policies=[], owner_in_session=True))
    assert dims["masking_policies"]["status"] == "fail"
    assert dims["row_access_policy"]["status"] == "fail"


def test_no_policy_seen_by_a_role_that_does_not_own_the_table_proves_nothing() -> None:
    dims = _dims(FakeSnowflake(policies=[], owner_in_session=False))
    assert dims["masking_policies"]["status"] == "error"
    assert dims["row_access_policy"]["status"] == "error"
    assert "owns it" in dims["masking_policies"]["message"]


def test_a_refused_read_names_the_error_number_never_the_message() -> None:
    dims = _dims(FakeSnowflake(refuse="SELECT POLICY_KIND"))
    assert dims["masking_policies"] == {
        "status": "error",
        "message": "masking_policies: could not read the table's policy references "
        "(Snowflake error 2003)",
    }
    assert "GARDENER" not in str(dims)


def test_a_tag_that_is_missing_or_different_fails() -> None:
    tags = _tags(CONTRACT)
    changed = [(tags[0][0], "another.product", "TABLE")] + tags[2:]
    dimension = _dims(FakeSnowflake(tags=changed))["tags"]
    assert dimension["status"] == "fail"
    messages = [f["message"] for f in dimension["findings"]]
    assert any("another.product" in m for m in messages)
    assert any("is not on the table" in m for m in messages)


def test_a_tag_inherited_from_the_schema_counts() -> None:
    inherited = [(name, value, "SCHEMA") for name, value, _level in _tags(CONTRACT)]
    assert _dims(FakeSnowflake(tags=inherited))["tags"]["status"] == "pass"


def test_no_tags_are_expected_when_the_product_owns_no_schema() -> None:
    with patch.object(gov, "_product_owns_a_schema", return_value=False):
        dims = _dims(FakeSnowflake(tags=[]))
    assert "tags" not in dims


def _declares_nothing(**binding: Any) -> Dict[str, Any]:
    """A product that declares no grant, masking rule or row filter, on a schema it owns."""
    contract = copy.deepcopy(CONTRACT)
    del contract["accessPolicy"]
    expose = contract["exposes"][0]
    del expose["policy"]
    del expose["binding"]["principals"]
    expose["binding"].update(binding)
    return contract


VIEW = {
    "format": "snowflake_view",
    "location": {"database": "LIBRARY", "schema": "LENDING", "view": "LOANS"},
}


@pytest.mark.parametrize("binding", [{}, VIEW], ids=["table", "view"])
def test_an_expose_that_declares_nothing_gets_no_dimension_and_no_read(
    binding: Dict[str, Any],
) -> None:
    """A product that declares no governance is verified as before governance rows existed:
    attribution tags are what apply sets, not something the contract declares."""
    fake = FakeSnowflake(grants=[], policies=[], tags=[])
    assert gov._product_owns_a_schema(_declares_nothing(**binding))
    assert _dims(fake, _declares_nothing(**binding)) == {}
    assert fake.calls == []


def test_an_unreadable_tag_read_is_not_checked_and_not_an_error() -> None:
    dimension = _dims(FakeSnowflake(refuse="SELECT TAG_NAME"))["tags"]
    assert dimension == {
        "status": "skip",
        "message": "not checked: could not read the table's tags (Snowflake error 2003)",
    }


def test_a_view_the_build_creates_has_its_tags_skipped() -> None:
    """``fluid apply`` creates no view without a body (a dbt model is the build's), so it sets
    no tag on one; a view whose binding carries its body is created and tagged."""
    built = _with(exposes__0__binding__format=VIEW["format"])
    built["exposes"][0]["binding"]["location"] = dict(VIEW["location"])
    fake = FakeSnowflake(tags=[])
    dimension = _dims(fake, built)["tags"]
    assert dimension["status"] == "skip"
    assert "fluid apply does not create this view" in dimension["message"]
    assert not [sql for sql, _ in fake.calls if sql.startswith("SELECT TAG_NAME")]
    built["exposes"][0]["binding"]["location"]["query"] = "SELECT 1 AS LOAN_ID"
    assert _dims(FakeSnowflake(tags=[]), built)["tags"]["status"] == "fail"


def test_a_failed_dimension_makes_the_result_critical() -> None:
    dims = _dims(FakeSnowflake(grants=[_grant("OWNERSHIP", "LIBRARY_ADMIN")]))
    severity = gov.with_governance_severity({"level": "SUCCESS", "reason": "ok"}, dims)
    assert severity["level"] == "CRITICAL"
    assert severity["actions"] == ["As the table's owner, run each GRANT below"]


# -- through verify_snowflake_table ---------------------------------------------------


class _Connection:
    """``SnowflakeConnection`` as the verifier uses it: the shape reads, then governance."""

    fake = FakeSnowflake()

    def __init__(self, **_kwargs: Any) -> None:
        pass

    def __enter__(self) -> "_Connection":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Optional[List[Any]] = None) -> List[tuple]:
        if "INFORMATION_SCHEMA.COLUMNS" in sql:
            return [
                ("LOAN_ID", "TEXT", "YES"),
                ("EMAIL", "TEXT", "YES"),
                ("CARD_NUMBER", "TEXT", "YES"),
                ("BRANCH", "TEXT", "YES"),
            ]
        if sql.startswith("SELECT COUNT(*)"):
            return [(3,)]
        return self.fake(sql, params)


def _verify(fake: FakeSnowflake) -> Dict[str, Any]:
    from fluid_build.cli.verify import verify_snowflake_table

    _Connection.fake = fake
    with (
        patch("fluid_build.providers.snowflake.util.config.get_connection_params", return_value={}),
        patch("fluid_build.providers.snowflake.connection.SnowflakeConnection", _Connection),
    ):
        return verify_snowflake_table(
            account="garden-shed",
            warehouse="WH",
            database="LIBRARY",
            schema="LENDING",
            table="LOANS",
            expected_schema=EXPOSE["contract"]["schema"],
            expose=EXPOSE,
            contract=CONTRACT,
        )


def test_verify_reports_the_governance_dimensions_with_the_shape() -> None:
    result = _verify(FakeSnowflake())
    assert result["status"] == "match"
    for name in gov.GOVERNANCE_DIMENSIONS:
        assert result["dimensions"][name]["status"] == "pass"


def test_verify_turns_a_governance_failure_into_a_critical_mismatch() -> None:
    result = _verify(FakeSnowflake(grants=[_grant("OWNERSHIP", "LIBRARY_ADMIN")]))
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"


def test_verify_turns_an_unreadable_dimension_into_an_error() -> None:
    result = _verify(FakeSnowflake(policies=[], owner_in_session=False))
    assert result["status"] == "error"
    assert "owns it" in result["error"]


def test_verify_without_the_expose_checks_the_shape_only() -> None:
    from fluid_build.cli.verify import verify_snowflake_table

    _Connection.fake = FakeSnowflake(refuse="SHOW")
    with (
        patch("fluid_build.providers.snowflake.util.config.get_connection_params", return_value={}),
        patch("fluid_build.providers.snowflake.connection.SnowflakeConnection", _Connection),
    ):
        result = verify_snowflake_table(
            account="garden-shed",
            warehouse="WH",
            database="LIBRARY",
            schema="LENDING",
            table="LOANS",
            expected_schema=EXPOSE["contract"]["schema"],
        )
    assert result["status"] == "match"
    assert not set(gov.GOVERNANCE_DIMENSIONS) & set(result["dimensions"])


def test_a_view_expose_has_its_grants_checked_on_the_view() -> None:
    contract = _with(
        exposes__0__binding__format="snowflake_view",
        exposes__0__binding__location={"database": "LIBRARY", "schema": "LENDING", "view": "LOANS"},
    )
    fake = FakeSnowflake()
    dims = gov.governance_dimensions(
        fake,
        expose=contract["exposes"][0],
        contract=contract,
        database="LIBRARY",
        qualified=QUALIFIED,
        relation="VIEW",
    )
    assert dims["grants"]["status"] == "pass"
    assert ("SHOW GRANTS ON VIEW " + QUALIFIED, None) in fake.calls


def test_the_owner_role_is_asked_about_as_a_quoted_name() -> None:
    fake = FakeSnowflake(policies=[], owner_in_session=True)
    _dims(fake)
    asked = [params for sql, params in fake.calls if sql.startswith("SELECT IS_ROLE_IN_SESSION")]
    # The owner, for the policy reads; then each role a mask or row filter covers.
    assert asked == [['"LIBRARY_ADMIN"'], ['"LIBRARY_READER"']]


@pytest.mark.parametrize(
    "policy",
    ["x", {"authz": ["a"]}, {"authz": {"columnRestrictions": {}, "rowFilters": 5}}],
)
def test_a_malformed_authz_block_declares_nothing_and_never_raises(policy: Any) -> None:
    contract = _with(exposes__0__policy=policy)
    dims = _dims(FakeSnowflake(), contract)
    assert "masking_policies" not in dims
    assert "row_access_policy" not in dims


def test_column_restrictions_that_cannot_be_read_fail_the_masking_check() -> None:
    """Restrictions declared but not as a list protect columns no one can name, so the masking
    check fails, never passes as if none were declared; it still raises nothing."""
    contract = _with(exposes__0__policy={"authz": {"columnRestrictions": 5, "rowFilters": 5}})
    dims = _dims(FakeSnowflake(), contract)
    assert dims["masking_policies"]["status"] == "fail"
    assert "columnRestrictions is not a list" in dims["masking_policies"]["message"]
    assert "row_access_policy" not in dims


@pytest.mark.parametrize("character", ["\u202e", "\u2066", "\u2028", "\u200b"])
def test_a_quoted_role_with_a_format_or_separator_character_is_refused(character: str) -> None:
    # A right-to-left override, an isolate, a line separator and a zero-width space.
    with pytest.raises(gov.UnresolvedPrincipal):
        gov.role_name(f'"LIB{character}READER"')


def test_the_console_shows_governance_read_before_an_unreadable_one(
    tmp_path: Any, capsys: Any
) -> None:
    import argparse
    import logging

    from fluid_build.cli.verify import run

    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text("id: library.loans\n")
    error_result = {
        "status": "error",
        "error": "masking_policies: could not read the table's policy references",
        "exists": True,
        "dimensions": {
            "grants": {
                "status": "fail",
                "message": "1 grant(s) the contract declares are not on the table",
                "findings": [{"message": "role LIBRARY_READER does not hold SELECT"}],
            },
            "masking_policies": {"status": "error", "message": "could not read"},
        },
    }
    args = argparse.Namespace(
        contract=str(contract_file),
        expose_id=None,
        strict=False,
        out=None,
        show_diffs=False,
        env=None,
    )
    with (
        patch("fluid_build.cli.verify.load_contract_with_overlay", return_value=CONTRACT),
        patch(
            "fluid_build.providers.snowflake.util.config.resolve_snowflake_settings",
            return_value={"account": "garden-shed", "warehouse": "WH", "user": "GARDENER"},
        ),
        patch("fluid_build.cli.verify.verify_snowflake_table", return_value=error_result),
    ):
        code = run(args, logger=logging.getLogger("test"))
    # An error result fails the run, with or without --strict.
    assert code == 1
    out = capsys.readouterr().out
    assert "Grants (Snowflake accessPolicy)" in out
    assert "role LIBRARY_READER does not hold SELECT" in out
    assert "NOT CHECKED" in out


# -- the exit code of fluid verify --------------------------------------------------------


def _verify_exit(tmp_path: Any, contract: Dict[str, Any], fake: FakeSnowflake, strict: bool) -> int:
    """``fluid verify`` on ``contract`` against ``fake``, through the real Snowflake verifier."""
    import argparse
    import logging

    from fluid_build.cli.verify import run

    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text("id: library.loans\n")
    args = argparse.Namespace(
        contract=str(contract_file),
        expose_id=None,
        strict=strict,
        out=None,
        show_diffs=False,
        env=None,
    )
    _Connection.fake = fake
    with (
        patch("fluid_build.cli.verify.load_contract_with_overlay", return_value=contract),
        patch(
            "fluid_build.providers.snowflake.util.config.resolve_snowflake_settings",
            return_value={"account": "garden-shed", "warehouse": "WH", "user": "GARDENER"},
        ),
        patch("fluid_build.providers.snowflake.util.config.get_connection_params", return_value={}),
        patch("fluid_build.providers.snowflake.connection.SnowflakeConnection", _Connection),
    ):
        return run(args, logger=logging.getLogger("test"))


@pytest.mark.parametrize("binding", [{}, VIEW], ids=["table", "view"])
@pytest.mark.parametrize(
    "fake",
    [FakeSnowflake(tags=[]), FakeSnowflake(refuse="SELECT TAG_NAME")],
    ids=["untagged", "tags-unreadable"],
)
@pytest.mark.parametrize("strict", [True, False], ids=["strict", "not-strict"])
def test_a_product_that_declares_no_governance_keeps_its_exit_code(
    tmp_path: Any, binding: Dict[str, Any], fake: FakeSnowflake, strict: bool
) -> None:
    """A matching table or a dbt-built view exits 0, as before governance rows existed, however
    its attribution tags stand."""
    assert _verify_exit(tmp_path, _declares_nothing(**binding), fake, strict) == 0


def test_a_declared_product_missing_a_tag_still_fails_strict(tmp_path: Any) -> None:
    assert _verify_exit(tmp_path, CONTRACT, FakeSnowflake(tags=[]), strict=True) == 1
    assert _verify_exit(tmp_path, CONTRACT, FakeSnowflake(tags=[]), strict=False) == 0


def test_a_declared_product_whose_tags_cannot_be_read_does_not_fail(tmp_path: Any) -> None:
    unreadable = FakeSnowflake(refuse="SELECT TAG_NAME")
    assert _verify_exit(tmp_path, CONTRACT, unreadable, strict=True) == 0


def test_a_tag_row_that_breaks_is_not_checked_never_an_error() -> None:
    with patch.object(gov, "_product_owns_a_schema", side_effect=RuntimeError("packaging")):
        dimension = _dims(FakeSnowflake())["tags"]
    assert dimension == {"status": "skip", "message": "not checked: RuntimeError"}


# -- the roles the masks and row filters cover ---------------------------------------------


def test_a_session_that_holds_a_covered_role_is_warned_never_failed() -> None:
    result = _verify(FakeSnowflake(session_roles={"LIBRARY_READER"}))
    covered = result["dimensions"]["covered_roles"]
    assert covered["status"] == "warn"
    assert "LIBRARY_READER (columnRestrictions, rowFilters)" in covered["message"]
    assert "writes them downstream" in covered["message"]
    assert covered["warnings"]
    assert result["status"] == "match"
    assert result["severity"]["level"] != "CRITICAL"


def test_a_session_that_holds_no_covered_role_passes_the_notice() -> None:
    covered = _dims(FakeSnowflake())["covered_roles"]
    assert covered == {
        "status": "pass",
        "message": "this session holds none of the 1 role(s) the masks and row filters cover",
    }


def test_an_expose_with_no_mask_or_filter_has_no_notice() -> None:
    contract = _with(exposes__0__policy={"authz": {}})
    assert "covered_roles" not in _dims(FakeSnowflake(), contract)


def test_a_covered_principal_with_no_role_leaves_the_notice_unchecked() -> None:
    contract = _with(
        exposes__0__policy={
            "authz": {"rowFilters": [{"principal": "group:visitors", "where": "branch = 'n'"}]}
        }
    )
    covered = _dims(FakeSnowflake(), contract)["covered_roles"]
    assert covered["status"] == "skip"
    assert covered["message"].startswith("not checked: principal 'group:visitors'")


def test_a_session_read_that_is_refused_leaves_the_notice_unchecked() -> None:
    covered = _dims(FakeSnowflake(refuse="SELECT IS_ROLE_IN_SESSION"))["covered_roles"]
    assert covered == {
        "status": "skip",
        "message": "not checked: could not read the session's roles (Snowflake error 2003)",
    }


def test_the_console_shows_the_covered_role_notice_with_its_fix(capsys: Any) -> None:
    from fluid_build.cli.verify import _render_findings_dimensions

    dims = _dims(FakeSnowflake(session_roles={"LIBRARY_READER"}))
    _render_findings_dimensions(dims)
    out = capsys.readouterr().out
    assert "Roles the masks and row filters cover" in out
    assert "WARN - this session holds LIBRARY_READER" in out
    assert "Fix: Run builds and own tables as a role" in out
