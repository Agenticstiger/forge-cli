# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``lifecycle.expire`` on a Snowflake table: the storage lifecycle policy the module derives
from ``lifecycle.retention`` and the age column ``binding.location.partitionBy``, refused when it
could not delete what the contract says, and the notice the plan prints."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.providers import snowflake_lifecycle
from fluid_build.iac.providers.snowflake_lifecycle import Expiry

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_SCHEMA = [
    {"name": "LOAN_ID", "type": "integer"},
    {"name": "RETURNED_ON", "type": "date"},
    {"name": "RETURNED_AT", "type": "timestamp"},
    {"name": "NOTE", "type": "string"},
]
_ABSENT = object()


def _expose(
    expose_id: str = "loans",
    *,
    retention: Any = "P30D",
    expire: Any = True,
    partition_by: Any = _ABSENT,
    fmt: Optional[str] = "snowflake_table",
    table: str = "LOANS",
    schema: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": table}
    location["partitionBy"] = ["RETURNED_ON"] if partition_by is _ABSENT else partition_by
    if location["partitionBy"] is None:
        del location["partitionBy"]
    lifecycle: Dict[str, Any] = {"expire": expire}
    if retention is not None:
        lifecycle["retention"] = retention
    binding: Dict[str, Any] = {"platform": "snowflake", "location": location}
    if fmt is not None:
        binding["format"] = fmt
    if fmt == "snowflake_view":
        location.pop("table")
        location.update(view="LOANS_V", query="SELECT 1 AS LOAN_ID")
    return {
        "exposeId": expose_id,
        "binding": binding,
        "lifecycle": lifecycle,
        "contract": {"schema": list(_SCHEMA if schema is None else schema)},
    }


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": "silver.shelf.loans", "name": "Loans", "exposes": list(exposes or [_expose()])}


def _errors(contract: Dict[str, Any]) -> List[str]:
    errors, _ = validate_governance(contract)
    return list(errors)


def _only(contract: Dict[str, Any]) -> Expiry:
    found = snowflake_lifecycle.expiries(contract)
    assert len(found) == 1, found
    return found[0]


# ---------------------------------------------------------------------------- what is written


def test_a_date_column_keeps_the_rows_dated_within_the_period():
    contract = _contract()
    assert _errors(contract) == []
    expiry = _only(contract)
    assert (expiry.column, expiry.column_type, expiry.days) == ("RETURNED_ON", "DATE", 30)
    assert expiry.body == "AGE < DATEADD(day, -30, CURRENT_DATE())"


@pytest.mark.parametrize(
    "declared, expected",
    [
        ("timestamp", "TIMESTAMP_NTZ"),
        ("timestamp_ntz", "TIMESTAMP_NTZ"),
        ("TIMESTAMP(3)", "TIMESTAMP_NTZ"),
        ("timestamp_ltz", "TIMESTAMP_LTZ"),
        ("timestamptz", "TIMESTAMP_TZ"),
        ("datetime", "TIMESTAMP_NTZ"),
    ],
)
def test_a_timestamp_column_keeps_the_rows_of_the_last_n_days_of_hours(declared, expected):
    schema = [{"name": "LOAN_ID", "type": "integer"}, {"name": "RETURNED_AT", "type": declared}]
    contract = _contract(_expose(partition_by=["RETURNED_AT"], schema=schema))
    assert _errors(contract) == []
    expiry = _only(contract)
    # The policy's argument takes the column's own type: Snowflake refuses another (003554).
    assert expiry.column_type == expected
    assert expiry.body == "AGE < DATEADD(day, -30, CURRENT_TIMESTAMP())"


@pytest.mark.parametrize(
    "period, days",
    [
        ("P1D", 1),
        ("PT1H", 1),
        ("PT25H", 2),
        ("P1W", 7),
        ("P1M", 30),
        ("P1Y", 365),
        ("P1Y2M3D", 428),
        ("P999999999D", 999_999_999),
    ],
)
def test_the_period_counts_as_the_s3_rule_and_bigquery_count_it(period, days):
    # Years as 365 days, months as 30, a part of a day rounded up: one rule for the field.
    assert _only(_contract(_expose(retention=period))).days == days


def test_a_lower_case_column_is_named_as_an_unquoted_build_creates_it():
    schema = [{"name": "loan_id", "type": "integer"}, {"name": "returned_on", "type": "date"}]
    expiry = _only(_contract(_expose(partition_by=["returned_on"], schema=schema)))
    assert expiry.column == "RETURNED_ON"


def test_the_policy_name_follows_the_column_and_its_type_never_the_days():
    base = _only(_contract())
    assert base.policy_name.startswith("FLUID_EXPIRY_LOANS_RETURNED_ON_")
    assert _only(_contract(_expose(retention="P90D"))).policy_name == base.policy_name
    other = _only(_contract(_expose(partition_by=["RETURNED_AT"])))
    assert other.policy_name != base.policy_name
    retyped = [{"name": "LOAN_ID", "type": "integer"}, {"name": "RETURNED_ON", "type": "timestamp"}]
    assert _only(_contract(_expose(schema=retyped))).policy_name != base.policy_name


def test_two_exposes_of_one_table_that_expire_it_alike_share_one_policy():
    contract = _contract(_expose("loans"), _expose("loans_copy"))
    assert [e for e in _errors(contract) if "expire" in e] == []
    assert len(snowflake_lifecycle.expiries(contract)) == 1


def test_an_expose_that_does_not_expire_is_left_alone():
    contract = _contract(_expose(expire=False, partition_by=None))
    assert _errors(contract) == []
    assert snowflake_lifecycle.expiries(contract) == []
    assert not snowflake_lifecycle.declares_expiry(contract)
    assert snowflake_lifecycle.declares_expiry(_contract())


# ---------------------------------------------------------------------------- what is refused


def _one_refusal(contract: Dict[str, Any], *words: str) -> str:
    errors = _errors(contract)
    matching = [e for e in errors if all(w in e for w in words)]
    assert len(matching) == 1, errors
    assert snowflake_lifecycle.expiries(contract) == []
    return matching[0]


def test_a_view_is_refused():
    _one_refusal(_contract(_expose(fmt="snowflake_view")), "on a view", "holds no rows")


@pytest.mark.parametrize("fmt", ["iceberg", "ICEBERG", "iceberg_table"])
def test_an_iceberg_table_is_refused(fmt):
    _one_refusal(_contract(_expose(fmt=fmt)), "on an Iceberg table", "plain table only")


def test_expire_without_a_retention_is_refused():
    _one_refusal(_contract(_expose(retention=None)), "lifecycle.retention is not set")


@pytest.mark.parametrize("period", ["P0D", "PT0S"])
def test_a_period_under_a_day_is_refused(period):
    _one_refusal(_contract(_expose(retention=period)), "under a day", "every row older than now")


@pytest.mark.parametrize("period", ["P2739727Y", "P1000000000D", "P999999999DT1H"])
def test_a_period_longer_than_the_module_counts_is_refused(period):
    _one_refusal(_contract(_expose(retention=period)), "longer than the 999999999 days")


def test_a_period_that_is_no_iso_duration_is_refused():
    _one_refusal(_contract(_expose(retention="30 days")), "not an ISO 8601 duration")


def test_no_age_column_is_refused():
    _one_refusal(_contract(_expose(partition_by=None)), "partitionBy names no column")


@pytest.mark.parametrize("named", [["RETURNED_ON", "RETURNED_AT"], "RETURNED_ON", [7]])
def test_anything_but_one_named_column_is_refused(named):
    _one_refusal(_contract(_expose(partition_by=named)), "reads the age of a row from one column")


def test_a_column_the_schema_does_not_declare_is_refused_with_its_spelling():
    message = _one_refusal(
        _contract(_expose(partition_by=["returned_on"])), "not a column of the expose's schema"
    )
    assert "the schema spells it 'RETURNED_ON'" in message


def test_a_column_of_another_type_is_refused():
    message = _one_refusal(_contract(_expose(partition_by=["NOTE"])), "a VARCHAR column")
    assert "DATE or TIMESTAMP" in message


def test_two_exposes_of_one_table_that_expire_it_differently_are_refused():
    contract = _contract(_expose("loans"), _expose("loans_copy", retention="P60D"))
    message = _one_refusal(contract, "both expire SHELF_DB.LENDING.LOANS")
    assert "one storage lifecycle policy" in message


def test_partition_by_stays_refused_on_a_table_that_does_not_expire():
    errors = _errors(_contract(_expose(expire=False)))
    assert any("binding.location.partitionBy" in e and "does not read it" in e for e in errors)
    assert any(
        "If you just removed lifecycle.expire, remove partitionBy as well: a policy already on "
        "the table goes on deleting rows until an apply succeeds." in e
        for e in errors
    )


# ---------------------------------------------------------------------------- the plan notice


def test_the_notice_says_what_is_deleted_when_and_what_stays_readable():
    (line,) = snowflake_lifecycle.notices(_contract())
    assert line.startswith("exposes[loans] expires SHELF_DB.LENDING.LOANS after 30 days (P30D)")
    for words in (
        "keeps the rows whose RETURNED_ON is within 30 days of today",
        "first run within minutes of the apply",
        "about once a day",
        "STORAGE_LIFECYCLE_POLICY_EXECUTION",
        "A row whose RETURNED_ON is NULL is never deleted",
        "AT and BEFORE still read a deleted row",
        "after that it is gone",
        "A clone of the table does not carry the policy",
    ):
        assert words in line, words
    # Fail-safe is not measured, so the notice claims nothing about it.
    assert "Fail-safe" not in line


def test_a_timestamp_notice_counts_in_hours():
    (line,) = snowflake_lifecycle.notices(_contract(_expose(partition_by=["RETURNED_AT"])))
    assert "the rows whose RETURNED_AT is within the last 30 x 24 hours" in line


def test_no_notice_without_an_expiry():
    assert snowflake_lifecycle.notices(_contract(_expose(expire=False, partition_by=None))) == []


# ---------------------------------------------------------------------------- what removal costs


def test_removing_the_policy_and_its_attachment_deletes_no_row():
    removals = [
        ("snowflake_storage_lifecycle_policy.loans_expiry", "snowflake_storage_lifecycle_policy"),
        (
            "snowflake_table_storage_lifecycle_policy_attachment.loans_expiry",
            "snowflake_table_storage_lifecycle_policy_attachment",
        ),
        ("snowflake_table.loans", "snowflake_table"),
    ]
    assert snowflake_lifecycle.expiry_definitions(removals) == [
        "snowflake_storage_lifecycle_policy.loans_expiry",
        "snowflake_table_storage_lifecycle_policy_attachment.loans_expiry",
    ]


def test_the_plugin_spares_the_policy_and_its_attachment_each_once():
    from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

    policy = (
        "snowflake_storage_lifecycle_policy.loans_expiry",
        "snowflake_storage_lifecycle_policy",
    )
    attached = (
        "snowflake_table_storage_lifecycle_policy_attachment.loans_expiry",
        "snowflake_table_storage_lifecycle_policy_attachment",
    )
    spared = SnowflakeIacPlugin().retired_definitions([policy, attached, policy])
    assert spared == [policy[0], attached[0]]
    assert SnowflakeIacPlugin().retired_definitions_label(spared) == (
        "Snowflake storage lifecycle policies (removing one deletes no row)"
    )


def test_the_plan_notices_carry_the_expiry():
    from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

    lines = SnowflakeIacPlugin().plan_notices(_contract())
    assert any(line.startswith("exposes[loans] expires SHELF_DB.LENDING.LOANS") for line in lines)


# ---------------------------------------------------------------------------- a refused apply

_ATTACHMENT = "snowflake_table_storage_lifecycle_policy_attachment.library_loans_expiry"
_POLICY = "snowflake_storage_lifecycle_policy.library_loans_expiry"


def _diagnostic(address: str, summary: str) -> Dict[str, str]:
    return {"address": address, "summary": summary, "detail": ""}


@pytest.mark.parametrize(
    "address, summary, said",
    [
        (
            _ATTACHMENT,
            "003549 (23505): Object LOANS already has a STORAGE_LIFECYCLE_POLICY. Only one "
            "STORAGE_LIFECYCLE_POLICY is allowed at a time.",
            "ALTER TABLE LOANS DROP STORAGE LIFECYCLE POLICY",
        ),
        (
            _ATTACHMENT,
            "003554 (42601): SQL compilation error: Column 'RETURNED_ON' data type "
            "'TIMESTAMP_NTZ(9)' does not match with Storage lifecycle policy data type 'DATE'.",
            "The column RETURNED_ON is TIMESTAMP_NTZ(9) and the storage lifecycle policy reads a DATE",
        ),
        (
            _ATTACHMENT,
            "510803 (0A000): Storage lifecycle policy is not supported for temporary tables.",
            "no storage lifecycle policy on a temporary table",
        ),
        (
            _POLICY,
            "003531 (23001): SQL compilation error: Policy FLUID_EXPIRY_LOANS_RETURNED_ON_8FB94975 "
            "cannot be dropped/replaced as it is associated with one or more entities.",
            "cannot drop or replace a storage lifecycle policy while a table uses it",
        ),
        (
            _POLICY,
            "003001 (42501): SQL access control error: Insufficient privileges to operate on "
            "schema 'LENDING'",
            "CREATE STORAGE LIFECYCLE POLICY on the schema",
        ),
    ],
)
def test_each_refusal_snowflake_measured_gets_its_way_on(address, summary, said):
    hint = snowflake_lifecycle.failure_hint(_diagnostic(address, summary))
    assert hint is not None and said in hint
    assert "fluid apply" in hint


@pytest.mark.parametrize(
    "address",
    [
        "snowflake_row_access_policy.library_branch_only",
        "snowflake_table.library_loans",
        "",
        "data.snowflake_tables.library_loans_kind",
    ],
)
def test_the_same_errors_on_another_resource_get_no_hint_from_this_entry(address):
    for summary in (
        "003531 (23001): SQL compilation error: Policy BRANCH_ONLY cannot be dropped/replaced "
        "as it is associated with one or more entities.",
        "003001 (42501): Insufficient privileges to operate on schema 'LENDING'",
    ):
        assert snowflake_lifecycle.failure_hint(_diagnostic(address, summary)) is None


def test_a_code_or_a_sentence_alone_gets_no_hint():
    for summary in (
        "003549 (23505): something else",
        "Object LOANS already has a STORAGE_LIFECYCLE_POLICY.",
        "Error 1003549: Object LOANS already has a STORAGE_LIFECYCLE_POLICY.",
    ):
        assert snowflake_lifecycle.failure_hint(_diagnostic(_ATTACHMENT, summary)) is None


# ---------------------------------------------------------------------------- the module


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    from fluid_build.iac import get_iac_plugin

    return get_iac_plugin("snowflake").emit(contract)


_KEY = "silver_shelf_loans_SHELF_DB_LENDING_LOANS"


def test_the_module_writes_the_policy_and_attaches_it_beside_the_table():
    resources = _emit(_contract())
    assert _KEY in resources["snowflake_table"]
    (policy_key,) = resources["snowflake_storage_lifecycle_policy"]
    digest = _only(_contract()).policy_name.rsplit("_", 1)[-1].lower()
    assert policy_key == f"{_KEY}_expiry_{digest}"
    policy = resources["snowflake_storage_lifecycle_policy"][policy_key]
    table = resources["snowflake_table"][_KEY]
    assert policy["database"] == table["database"] and policy["schema"] == table["schema"]
    assert policy["name"] == _only(_contract()).policy_name
    assert policy["argument"] == [{"name": "AGE", "type": "DATE"}]
    assert policy["body"] == "AGE < DATEADD(day, -30, CURRENT_DATE())"
    attached = resources["snowflake_table_storage_lifecycle_policy_attachment"][f"{_KEY}_expiry"]
    assert attached == {
        "table_name": f"${{snowflake_table.{_KEY}.fully_qualified_name}}",
        "table_type": "TABLE",
        "storage_lifecycle_policy_name": (
            f"${{snowflake_storage_lifecycle_policy.{policy_key}.fully_qualified_name}}"
        ),
        "on": ["RETURNED_ON"],
    }


def test_another_column_is_a_policy_at_a_new_address_and_the_same_attachment():
    """A replacement at one address would drop the attached policy first (003531, measured):
    the new policy gets its own address, and the attachment stays at its own and moves to it."""
    first = _emit(_contract())
    moved = _emit(_contract(_expose(partition_by=["RETURNED_AT"])))
    assert set(first["snowflake_storage_lifecycle_policy"]).isdisjoint(
        moved["snowflake_storage_lifecycle_policy"]
    )
    assert set(first["snowflake_table_storage_lifecycle_policy_attachment"]) == set(
        moved["snowflake_table_storage_lifecycle_policy_attachment"]
    )
    longer = _emit(_contract(_expose(retention="P90D")))
    assert set(longer["snowflake_storage_lifecycle_policy"]) == set(
        first["snowflake_storage_lifecycle_policy"]
    )


def test_two_exposes_of_one_table_write_one_policy():
    resources = _emit(_contract(_expose("loans"), _expose("loans_copy")))
    assert len(resources["snowflake_storage_lifecycle_policy"]) == 1
    assert len(resources["snowflake_table_storage_lifecycle_policy_attachment"]) == 1


def test_a_table_that_does_not_expire_gets_no_policy():
    resources = _emit(_contract(_expose(expire=False, partition_by=None)))
    assert "snowflake_storage_lifecycle_policy" not in resources
    assert "snowflake_table_storage_lifecycle_policy_attachment" not in resources


def test_the_emitter_refuses_what_validate_refuses():
    from fluid_build.iac.base import UnsupportedBindingError

    with pytest.raises(UnsupportedBindingError) as refused:
        _emit(_contract(_expose(retention="P0D")))
    assert "under a day" in str(refused.value)


def test_the_new_policy_exists_before_the_old_one_is_dropped():
    """Snowflake refuses to drop a policy a table still uses (003531). OpenTofu drops a resource
    before it updates what depended on it, unless the resource says ``create_before_destroy``
    (which its state records on the first apply), so each policy says it."""
    for column in ("RETURNED_ON", "RETURNED_AT"):
        resources = _emit(_contract(_expose(partition_by=[column])))
        (policy,) = resources["snowflake_storage_lifecycle_policy"].values()
        assert policy["lifecycle"] == {"create_before_destroy": True}
        (attachment,) = resources["snowflake_table_storage_lifecycle_policy_attachment"].values()
        assert "lifecycle" not in attachment


def test_a_day_change_keeps_the_address_and_the_name_and_changes_only_the_body():
    """The hash covers what forces a replacement (the column and its type), never the days: a
    day change is the same policy with a new body, which the gate judges by fewer or more days."""
    thirty, ninety = _emit(_contract()), _emit(_contract(_expose(retention="P90D")))
    (address,) = thirty["snowflake_storage_lifecycle_policy"]
    assert list(ninety["snowflake_storage_lifecycle_policy"]) == [address]
    before = thirty["snowflake_storage_lifecycle_policy"][address]
    after = ninety["snowflake_storage_lifecycle_policy"][address]
    assert before["name"] == after["name"]
    assert {k: v for k, v in before.items() if k != "body"} == {
        k: v for k, v in after.items() if k != "body"
    }
    assert after["body"] == "AGE < DATEADD(day, -90, CURRENT_DATE())"
    assert (
        thirty["snowflake_table_storage_lifecycle_policy_attachment"]
        == ninety["snowflake_table_storage_lifecycle_policy_attachment"]
    )
    plan = {
        "resource_changes": [
            {
                "address": f"snowflake_storage_lifecycle_policy.{address}",
                "type": "snowflake_storage_lifecycle_policy",
                "change": {"actions": ["update"], "before": before, "after": after},
            }
        ]
    }
    assert snowflake_lifecycle.data_changes(plan) == []
    plan["resource_changes"][0]["change"].update(before=after, after=before)
    assert snowflake_lifecycle.data_changes(plan) == [
        f"the storage lifecycle policy {before['name']} deletes after 30 days instead of 90"
    ]


@pytest.mark.parametrize("other_expire", [False, None])
def test_a_table_one_expose_expires_and_another_keeps_is_refused(other_expire):
    other = _expose("loans_copy", expire=False, partition_by=None)
    if other_expire is None:
        del other["lifecycle"]
    message = _one_refusal(_contract(_expose("loans"), other), "another expose of that table")
    assert "exposes[loans] expires SHELF_DB.LENDING.LOANS and exposes[loans_copy]" in message
