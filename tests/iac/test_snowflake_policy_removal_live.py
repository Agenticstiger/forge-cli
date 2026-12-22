# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: an apply stops before it takes a row access or masking policy off a Snowflake table.

A library's loan table is applied from a contract, a row access policy, a column masking
policy and tags are then set on it outside the contract, and the same contract is applied
again: with the state kept, and in a fresh workspace that adopts the table. The plan would
unset the row access policy, so the apply stops (``opentofu_policy_removal_gate``) and the
policy stays; with ``--allow-policy-removal`` it comes off. The masking policy and the tags set
outside the contract stay either way, as the module leaves them as they are. A mask and a row
filter the contract declared and then drops stop the apply the same way.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). Each
database is named from the run's live names and dropped in teardown; no role is made.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError

from .conftest import LIVE_NAMES, _drop_database, requires_governance_policies, sf_rows
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan

pytestmark = [pytest.mark.integration, pytest.mark.snowflake, pytest.mark.slow]

_LOG = logging.getLogger("test.policy.removal.live")
_SCHEMA = "LENDING"
_TABLE = "LOANS"


def _contract(database: str, authz: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
        },
        "contract": {
            "schema": [
                {"name": "LOAN_ID", "type": "integer", "required": True},
                {"name": "MEMBER_EMAIL", "type": "string"},
                {"name": "BRANCH", "type": "string"},
                {"name": "FEE", "type": "decimal(12,2)"},
            ]
        },
    }
    if authz:
        expose["policy"] = {"authz": authz}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.policies",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [expose],
    }


def _policies(conn: Any, database: str) -> List[List[str]]:
    rows = sf_rows(
        conn,
        "SELECT POLICY_KIND, POLICY_NAME, COALESCE(REF_COLUMN_NAME, '') FROM TABLE("
        f'"{database}".INFORMATION_SCHEMA.POLICY_REFERENCES('
        f"REF_ENTITY_NAME => '{database}.{_SCHEMA}.{_TABLE}', REF_ENTITY_DOMAIN => 'table'))",
    )
    return sorted([str(c) for c in row] for row in rows)


def _hand_tags(conn: Any, database: str) -> List[List[str]]:
    rows = sf_rows(
        conn,
        "SELECT TAG_NAME, TAG_VALUE, COLUMN_NAME FROM TABLE("
        f'"{database}".INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS('
        f"'{database}.{_SCHEMA}.{_TABLE}', 'table')) WHERE TAG_NAME = 'SHELF_TAG'",
    )
    return sorted([str(c) for c in row] for row in rows)


def _set_by_hand(conn: Any, database: str) -> None:
    q = f'"{database}"."{_SCHEMA}"'
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(
            f'CREATE ROW ACCESS POLICY {q}."SHELF_FILTER" AS (V NUMBER) RETURNS BOOLEAN -> TRUE'
        )
        cur.execute(
            f'ALTER TABLE {q}."{_TABLE}" ADD ROW ACCESS POLICY {q}."SHELF_FILTER" ON ("LOAN_ID")'
        )
        cur.execute(
            f"CREATE MASKING POLICY {q}.\"SHELF_MASK\" AS (V STRING) RETURNS STRING -> '***'"
        )
        cur.execute(
            f'ALTER TABLE {q}."{_TABLE}" MODIFY COLUMN "MEMBER_EMAIL" SET MASKING POLICY '
            f'{q}."SHELF_MASK"'
        )
        cur.execute(f'CREATE TAG {q}."SHELF_TAG"')
        cur.execute(
            f'ALTER TABLE {q}."{_TABLE}" MODIFY COLUMN "FEE" SET TAG {q}."SHELF_TAG" = \'fee\''
        )


def _apply(workspace: Path, contract: Dict[str, Any], **flags: Any) -> int:
    workspace.mkdir(exist_ok=True)
    args = _apply_args(_write_plan(workspace / "plan.json", contract), workspace, **flags)
    return engine.apply_via_opentofu(args, _LOG)


@pytest.mark.parametrize("state", ["kept", "lost"])
def test_live_a_policy_set_outside_the_contract_stops_the_apply_until_the_flag(
    state: str, sf_connection: Any, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    requires_governance_policies(sf_connection)
    database = LIVE_NAMES.snowflake_database("POLRM" + state[0].upper())
    contract = _contract(database)
    first = tmp_path / "first"
    again = first if state == "kept" else tmp_path / "again"
    try:
        assert _apply(first, contract) == 0
        _set_by_hand(sf_connection, database)
        held = _policies(sf_connection, database)
        tags = _hand_tags(sf_connection, database)
        assert ["ROW_ACCESS_POLICY", "SHELF_FILTER", ""] in held

        capsys.readouterr()
        with pytest.raises(CLIError) as stopped:
            _apply(again, contract)
        assert stopped.value.event == "opentofu_policy_removal_gate"
        said = " ".join(capsys.readouterr().out.split())
        assert f"row access policy {database}.{_SCHEMA}.SHELF_FILTER comes off table" in said
        assert _policies(sf_connection, database) == held

        assert _apply(again, contract, allow_policy_removal=True) == 0
        assert _policies(sf_connection, database) == [
            ["MASKING_POLICY", "SHELF_MASK", "MEMBER_EMAIL"]
        ]
        assert _hand_tags(sf_connection, database) == tags
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_a_filter_and_mask_the_contract_drops_stop_the_apply_until_the_flag(
    sf_connection: Any, tmp_path: Path
) -> None:
    requires_governance_policies(sf_connection)
    database = LIVE_NAMES.snowflake_database("POLRMD")
    governed = _contract(
        database,
        {
            # PUBLIC exists in every account; the policies only name it, nothing is granted.
            "columnRestrictions": [
                {
                    "principal": "role:PUBLIC",
                    "columns": ["MEMBER_EMAIL"],
                    "access": "mask",
                    "mask": "last_four",
                }
            ],
            "rowFilters": [{"principal": "role:PUBLIC", "where": "BRANCH = 'NORTH'"}],
        },
    )
    workspace = tmp_path / "ws"
    try:
        assert _apply(workspace, governed) == 0
        held = _policies(sf_connection, database)
        assert [kind for kind, _name, _col in held] == ["MASKING_POLICY", "ROW_ACCESS_POLICY"]

        with pytest.raises(CLIError) as stopped:
            _apply(workspace, _contract(database))
        assert stopped.value.event == "opentofu_policy_removal_gate"
        assert _policies(sf_connection, database) == held

        assert _apply(workspace, _contract(database), allow_policy_removal=True) == 0
        assert _policies(sf_connection, database) == []
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)
