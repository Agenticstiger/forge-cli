# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` reads a live Snowflake table's governance, and sees it drift.

Opt-in (``tests/_infrastructure/live_snowflake.py``): ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and a
Snowflake credential. The test builds a table in a scratch database with plain SQL, the way
an administrator or ``fluid apply`` leaves it (a grant, a masking policy, a projection policy,
a row access policy and the tags apply writes), runs the real ``fluid verify``
command on a contract that declares them, then removes some and runs it again. The database
is dropped when the test ends, whatever happens.

The grantee is a role the test creates, named like the database, which the contract's logical
principal maps to through ``binding.principals``; the test drops it when it ends.

A second test keeps the exit code of a product that declares no governance: a view its build
created (as a dbt model leaves one, with no tag and no grant) passes ``--strict``, while a
product that declares a grant still fails it when its table lacks the attribution tags.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest
import yaml

from fluid_build.providers._sql_safety import quote_string_literal_for
from tests._infrastructure import live_snowflake

pytestmark = [pytest.mark.integration, pytest.mark.snowflake]


READER = "group:readers@library.example"


def _contract(database: str, role: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "description": "loans of the lending desk",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation"}},
        "accessPolicy": {"grants": [{"principal": READER, "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "loans",
                "version": "1.0.0",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": "LENDING", "table": "LOANS"},
                    "principals": {READER: role},
                },
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": READER,
                                "columns": ["EMAIL"],
                                "access": "mask",
                                "mask": "nullify",
                            },
                            {
                                "principal": READER,
                                "columns": ["CARD_NUMBER"],
                                "access": "deny",
                            },
                        ],
                        "rowFilters": [{"principal": READER, "where": "BRANCH = 'north'"}],
                    }
                },
                "contract": {
                    "schema": [
                        {"name": "LOAN_ID", "type": "string"},
                        {"name": "EMAIL", "type": "string"},
                        {"name": "CARD_NUMBER", "type": "string"},
                        {"name": "BRANCH", "type": "string"},
                    ]
                },
            }
        ],
    }


def _verify(contract_file: Path, cwd: Path) -> Tuple[int, Dict[str, Any], str]:
    report = cwd / "report.json"
    result = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "verify", str(contract_file)]
        + ["--strict", "--out", str(report)],
        cwd=cwd,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    loaded = json.loads(report.read_text()) if report.exists() else {}
    return result.returncode, loaded.get("results", {}).get("loans", {}), result.stdout


def _undeclared_view(database: str) -> Dict[str, Any]:
    """A product with one view its build creates, and no grant, masking rule or row filter."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.branch_loans",
        "name": "Branch loans",
        "description": "loans per branch, a view the build creates",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "version": "1.0.0",
                "kind": "view",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_view",
                    "location": {
                        "database": database,
                        "schema": "LENDING",
                        "view": "BRANCH_LOANS",
                    },
                },
                "contract": {
                    "schema": [
                        {"name": "LOAN_ID", "type": "string"},
                        {"name": "BRANCH", "type": "string"},
                    ]
                },
            }
        ],
    }


def _declared_grant_only(database: str, role: str) -> Dict[str, Any]:
    """The table contract with its grant and nothing else declared."""
    contract = _contract(database, role)
    del contract["exposes"][0]["policy"]
    return contract


def test_a_product_that_declares_no_governance_keeps_its_exit_code(tmp_path: Path) -> None:
    reason = live_snowflake.skip_reason()
    if reason:
        pytest.skip(reason)
    with live_snowflake.scratch_database() as (conn, database):
        role = f"{database}_READER"
        conn.execute(f"CREATE ROLE {role}")
        try:
            _check_undeclared(conn, database, role, tmp_path)
        finally:
            conn.execute(f"DROP ROLE IF EXISTS {role}")


def _check_undeclared(conn: Any, database: str, role: str, tmp_path: Path) -> None:
    table = f"{database}.LENDING.LOANS"
    for statement in [
        f"CREATE SCHEMA {database}.LENDING",
        f"CREATE TABLE {table} (LOAN_ID VARCHAR, EMAIL VARCHAR, CARD_NUMBER VARCHAR, "
        "BRANCH VARCHAR)",
        # What a dbt view model leaves: a view the build created, with no tag and no grant.
        f"CREATE VIEW {database}.LENDING.BRANCH_LOANS AS SELECT LOAN_ID, BRANCH FROM {table}",
        f"GRANT SELECT ON TABLE {table} TO ROLE {role}",
    ]:
        conn.execute(statement)
    governance = {"grants", "masking_policies", "row_access_policy", "tags"}

    view_file = tmp_path / "view.fluid.yaml"
    view_file.write_text(yaml.safe_dump(_undeclared_view(database), sort_keys=False))
    code, result, stdout = _verify(view_file, tmp_path)
    assert code == 0, stdout
    assert result["status"] == "match", result
    assert not governance & set(result["dimensions"]), result["dimensions"]

    # The same tables, now in a product that declares a grant: the grant holds, the
    # attribution tags apply would set are missing, and --strict fails on them alone.
    declared_file = tmp_path / "declared.fluid.yaml"
    declared_file.write_text(yaml.safe_dump(_declared_grant_only(database, role), sort_keys=False))
    code, result, stdout = _verify(declared_file, tmp_path)
    assert code != 0, stdout
    assert result["severity"]["level"] == "CRITICAL"
    dimensions = result["dimensions"]
    assert dimensions["grants"]["status"] == "pass", dimensions["grants"]
    assert dimensions["tags"]["status"] == "fail", dimensions["tags"]
    assert {"masking_policies", "row_access_policy"}.isdisjoint(dimensions)


def test_verify_reads_the_live_governance_and_sees_it_drift(tmp_path: Path) -> None:
    reason = live_snowflake.skip_reason()
    if reason:
        pytest.skip(reason)
    with live_snowflake.scratch_database() as (conn, database):
        role = f"{database}_READER"
        conn.execute(f"CREATE ROLE {role}")
        try:
            _check(conn, database, role, tmp_path)
        finally:
            conn.execute(f"DROP ROLE IF EXISTS {role}")


def _check(conn: Any, database: str, role: str, tmp_path: Path) -> None:
    from fluid_build.iac.providers.snowflake_tags import expose_tags

    table = f"{database}.LENDING.LOANS"
    contract = _contract(database, role)
    # Every tag apply sets on the table: the cost-attribution keys and the product's own.
    tags = expose_tags(contract, contract["exposes"][0])
    for statement in [
        f"CREATE SCHEMA {database}.LENDING",
        f"CREATE TABLE {table} (LOAN_ID VARCHAR, EMAIL VARCHAR, CARD_NUMBER VARCHAR, "
        "BRANCH VARCHAR)",
        f"CREATE MASKING POLICY {database}.LENDING.MASK_EMAIL AS (V VARCHAR) "
        "RETURNS VARCHAR -> NULL",
        f"ALTER TABLE {table} MODIFY COLUMN EMAIL SET MASKING POLICY "
        f"{database}.LENDING.MASK_EMAIL",
        f"CREATE PROJECTION POLICY {database}.LENDING.HIDE_CARD AS () "
        "RETURNS PROJECTION_CONSTRAINT -> PROJECTION_CONSTRAINT(ALLOW => false)",
        f"ALTER TABLE {table} MODIFY COLUMN CARD_NUMBER SET PROJECTION POLICY "
        f"{database}.LENDING.HIDE_CARD",
        f"CREATE ROW ACCESS POLICY {database}.LENDING.BY_BRANCH AS (B VARCHAR) "
        "RETURNS BOOLEAN -> B = 'north'",
        f"ALTER TABLE {table} ADD ROW ACCESS POLICY {database}.LENDING.BY_BRANCH ON (BRANCH)",
        f"GRANT SELECT ON TABLE {table} TO ROLE {role}",
    ]:
        conn.execute(statement)
    for name, value in tags.items():
        conn.execute(f"CREATE TAG {database}.LENDING.{name}")
        conn.execute(
            f"ALTER TABLE {table} SET TAG {database}.LENDING.{name} = "
            f"{quote_string_literal_for('snowflake', value)}"
        )
    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text(yaml.safe_dump(contract, sort_keys=False))

    code, result, stdout = _verify(contract_file, tmp_path)
    assert code == 0, stdout
    dimensions = result["dimensions"]
    for name in ("grants", "masking_policies", "row_access_policy", "tags"):
        assert dimensions[name]["status"] == "pass", (name, dimensions[name])

    first_tag = sorted(tags)[0]
    for statement in [
        f"REVOKE SELECT ON TABLE {table} FROM ROLE {role}",
        f"ALTER TABLE {table} MODIFY COLUMN EMAIL UNSET MASKING POLICY",
        f"ALTER TABLE {table} DROP ROW ACCESS POLICY {database}.LENDING.BY_BRANCH",
        f"ALTER TABLE {table} UNSET TAG {database}.LENDING.{first_tag}",
    ]:
        conn.execute(statement)

    code, result, stdout = _verify(contract_file, tmp_path)
    assert code != 0, stdout
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"
    dimensions = result["dimensions"]
    assert dimensions["grants"]["findings"][0]["action"].startswith("GRANT SELECT ON TABLE")
    assert [f["message"] for f in dimensions["masking_policies"]["findings"]] == [
        "column EMAIL carries no masking policy (columnRestrictions: mask)"
    ]
    assert dimensions["row_access_policy"]["status"] == "fail"
    assert dimensions["tags"]["findings"] == [
        {"message": f"tag {first_tag} is not on the table (expected {tags[first_tag]!r})"}
    ]
