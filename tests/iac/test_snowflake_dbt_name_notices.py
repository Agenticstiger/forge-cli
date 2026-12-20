# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The plan notice and the dbt refusal state one rule for a governed table's names.

Generating the dbt project of a product with a dbt build on Snowflake refuses a governed
table whose database, schema or table name Snowflake reads as a different object quoted and
unquoted. The plan notice for such a name says so, with the same rule, for every part the
refusal reads, a referenced container included. Every other lower-case name keeps the
general notice.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.engines.dbt.schema_yml import generate_schema_yml
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.providers.snowflake_bindings import UNQUOTED_NAME_RULE
from fluid_build.iac.providers.snowflake_identifiers import lower_case_name_notices

pytestmark = [pytest.mark.unit, pytest.mark.provider]

REFUSED = "generating this product's dbt project is refused until"
GENERAL = "is a different object quoted and unquoted"


def _contract(
    *,
    table: str = "LOAN_EVENTS",
    database: str = "SHELF_DB",
    schema: str = "LENDING",
    governed: bool = True,
    engine: Optional[str] = "dbt-snowflake",
    **extra: Any,
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": schema, "table": table},
        },
        "contract": {"schema": [{"name": "LOAN_ID", "type": "string"}]},
    }
    if governed:
        expose["policy"] = {
            "authz": {
                "rowFilters": [{"principal": "role:LIBRARIAN", "name": "mine", "where": "TRUE"}]
            }
        }
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "shelf.loans",
        "name": "Shelf loans",
        "metadata": {"owner": {"team": "shelf"}},
        "exposes": [expose],
        **extra,
    }
    if engine is not None:
        contract["builds"] = [
            {"id": "loans", "engine": engine, "pattern": "hybrid-reference", "outputs": ["loans"]}
        ]
    return contract


def _refusal(contract: Dict[str, Any]) -> str:
    with pytest.raises(ValueError) as caught:
        generate_schema_yml(contract, adapter="snowflake")
    return str(caught.value)


def test_a_governed_name_dbt_refuses_gets_the_refusal_and_its_rule() -> None:
    contract = _contract(table="loan_events")
    (line,) = lower_case_name_notices(contract)
    assert f"{REFUSED} the table name is written with {UNQUOTED_NAME_RULE}" in line
    assert "(it has lower-case letters)" in line
    assert "{{ env.NAME }} placeholder fills in stops the dbt build" in line
    assert "a dbt project generated before builds another table" in line
    assert GENERAL not in line


def test_the_notice_never_shows_the_name() -> None:
    """The plan reads the contract with each placeholder filled in: a name in the line could be
    a value from the environment, which the contract does not hold."""
    lines = lower_case_name_notices(_contract(database="shelf_x1", schema="lend_y2", table="b_z3"))
    assert len(lines) == 3
    assert not any(value in line for line in lines for value in ("shelf_x1", "lend_y2", "b_z3"))


def test_the_notice_and_the_refusal_state_the_same_rule() -> None:
    contract = _contract(table="loan_events")
    (line,) = lower_case_name_notices(contract)
    refusal = _refusal(contract)
    assert f"Write the table with {UNQUOTED_NAME_RULE}." in refusal
    assert f"the table name is written with {UNQUOTED_NAME_RULE}" in line
    assert "binding.location.table 'loan_events'" in refusal


def test_each_refused_part_has_its_own_line() -> None:
    notices = lower_case_name_notices(_contract(database="shelf_db", table="1LOANS"))
    assert len(notices) == 2
    assert f"{REFUSED} the database name" in notices[0]
    assert f"{REFUSED} the table name" in notices[1]
    assert "(it does not start with a letter or _)" in notices[1]


def test_a_referenced_container_dbt_refuses_gets_the_refusal_too() -> None:
    contract = _contract(
        database="library_pool",
        schema="shared_schema",
        packaging={"mode": "shared", "pool": "library_pool"},
    )
    notices: List[str] = lower_case_name_notices(contract)
    assert [n.split(REFUSED)[1].split(" is written")[0].strip() for n in notices] == [
        "the database name",
        "the schema name",
    ]


@pytest.mark.parametrize(
    "options",
    [
        {"governed": False},
        {"engine": None},
        {"engine": "dbt-bigquery"},
        {"engine": "sql"},
    ],
    ids=["not-governed", "no-build", "dbt-on-bigquery", "not-dbt"],
)
def test_a_name_no_dbt_build_refuses_keeps_the_general_notice(options: Dict[str, Any]) -> None:
    (line,) = lower_case_name_notices(_contract(table="loan_events", **options))
    assert GENERAL in line and REFUSED not in line


def test_a_dbt_build_that_names_no_adapter_reads_the_binding_s_platform() -> None:
    (line,) = lower_case_name_notices(_contract(table="loan_events", engine="dbt"))
    assert REFUSED in line


def test_a_table_only_another_build_writes_keeps_the_general_notice() -> None:
    """Generating the dbt project refuses only the tables its build writes."""
    contract = _contract(table="loan_events")
    contract["builds"][0]["outputs"] = ["loan_stage"]
    contract["builds"].append({"id": "loans_load", "engine": "sql", "outputs": ["loans"]})
    (line,) = lower_case_name_notices(contract)
    assert GENERAL in line and REFUSED not in line


def test_a_build_that_names_no_engine_is_a_dbt_build() -> None:
    """``fluid generate transformation`` generates a dbt project for a build with no engine
    (the schema's default), so its refusal applies and the notice says so."""
    contract = _contract(table="loan_events")
    del contract["builds"][0]["engine"]
    (line,) = lower_case_name_notices(contract)
    assert REFUSED in line


def test_a_view_binding_is_named_as_a_view() -> None:
    contract = _contract()
    location = contract["exposes"][0]["binding"]["location"]
    del location["table"]
    location["view"] = "loan_v"
    (line,) = lower_case_name_notices(contract)
    assert f"{REFUSED} the view name" in line


@pytest.mark.parametrize("governance", ["grants", "masks", "row filters"])
def test_each_kind_of_governance_gets_the_refusal(governance: str) -> None:
    contract = _contract(table="loan_events", governed=False)
    expose = contract["exposes"][0]
    if governance == "grants":
        contract["accessPolicy"] = {
            "grants": [{"principal": "role:LIBRARIAN", "permissions": ["read"]}]
        }
    elif governance == "masks":
        expose["policy"] = {
            "authz": {
                "columnRestrictions": [
                    {"principal": "role:LIBRARIAN", "columns": ["LOAN_ID"], "access": "mask"}
                ]
            }
        }
    else:
        expose["policy"] = {
            "authz": {"rowFilters": [{"principal": "role:LIBRARIAN", "where": "TRUE"}]}
        }
    (line,) = lower_case_name_notices(contract)
    assert REFUSED in line


def test_an_upper_case_governed_table_has_no_notice() -> None:
    assert lower_case_name_notices(_contract()) == []


def test_the_plan_shows_the_refusal_notice() -> None:
    lines = get_iac_plugin("snowflake").plan_notices(_contract(table="loan_events"))
    assert any(f"{REFUSED} the table name" in line for line in lines)
