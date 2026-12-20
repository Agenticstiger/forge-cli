# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the governance a contract declares is what Snowflake enforces, through ``tofu``.

Each test applies the module the Snowflake plugin emits for a library's loan table, then signs
in as each role on its own (secondary roles off, a warehouse the roles share) and reads or
writes: a role holds what its permissions need and no more, a mask shows the masked value, a
deny shows NULL, a row filter hides the rows its role may not see. ``fluid verify --strict``
then reads the table and agrees, and a second plan finds nothing to do.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database, the roles and the warehouse are named from the run's live names and dropped in
teardown.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence

import pytest
import yaml

from ._live_snowflake import connect_kwargs
from .conftest import LIVE_NAMES

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "LENDING"
_TABLE = "LOANS"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def library_roles(sf_connection: Any) -> Iterator[Dict[str, str]]:
    """Roles a library's contract names and a warehouse they share, granted to the signed-in
    user so a session can take each on its own; dropped after.

    ``CREATE WAREHOUSE`` makes the new warehouse the session's own, and the session is shared
    by the whole live run, so the warehouse it had is put back at once."""
    stem = f"{LIVE_NAMES.snowflake}_GOV"
    roles = {kind: f"{stem}_{kind}" for kind in ("INGEST", "READ", "WRITE", "ANALYST", "SUPPORT")}
    warehouse = f"{stem}_WH"
    cur = sf_connection.cursor()
    session_warehouse = cur.execute("SELECT CURRENT_WAREHOUSE()").fetchone()[0]
    try:
        cur.execute(
            f"CREATE WAREHOUSE IF NOT EXISTS {_quoted(warehouse)} WAREHOUSE_SIZE = XSMALL "
            "AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE"
        )
        if session_warehouse:
            cur.execute(f"USE WAREHOUSE {_quoted(session_warehouse)}")
        user = cur.execute("SELECT CURRENT_USER()").fetchone()[0]
        for role in roles.values():
            cur.execute(f"CREATE ROLE IF NOT EXISTS {_quoted(role)}")
            cur.execute(f"GRANT USAGE ON WAREHOUSE {_quoted(warehouse)} TO ROLE {_quoted(role)}")
            cur.execute(f"GRANT ROLE {_quoted(role)} TO USER {_quoted(user)}")
        yield {**roles, "WAREHOUSE": warehouse}
    finally:
        for role in roles.values():
            with contextlib.suppress(Exception):
                cur.execute(f"DROP ROLE IF EXISTS {_quoted(role)}")
        with contextlib.suppress(Exception):
            cur.execute(f"DROP WAREHOUSE IF EXISTS {_quoted(warehouse)}")


def _as_role(role: str, warehouse: str, statements: Sequence[str]) -> List[Any]:
    """Run ``statements`` as ``role`` alone, in a session of its own: each result is its rows,
    or ``None`` when Snowflake refuses it for want of a privilege."""
    import snowflake.connector

    out: List[Any] = []
    conn = snowflake.connector.connect(**connect_kwargs(os.environ))
    try:
        cur = conn.cursor()
        cur.execute(f"USE ROLE {_quoted(role)}")
        cur.execute("USE SECONDARY ROLES NONE")
        cur.execute(f"USE WAREHOUSE {_quoted(warehouse)}")
        for sql in statements:
            try:
                out.append(cur.execute(sql).fetchall())
            except snowflake.connector.errors.ProgrammingError as exc:
                assert exc.errno == 3001, f"{sql} as {role}: unexpected error {exc.errno}"
                out.append(None)
    finally:
        conn.close()
    return out


def _contract(
    database: str,
    grants: List[Dict[str, Any]],
    columns: List[Dict[str, Any]],
    authz: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.live",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "accessPolicy": {"grants": grants},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
                },
                "contract": {"schema": columns},
                "policy": {"authz": authz},
            }
        ],
    }


def _replans_to_nothing(tofu_project: Any) -> None:
    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert "Plan: 0 to add, 0 to change, 0 to destroy." in (replan.stdout or "")


def test_live_each_role_holds_what_its_verbs_need(
    tofu_project, live_db, sf_connection, library_roles
) -> None:
    """An ``insert`` grant inserts but cannot read, a reader reads, a writer changes and reads."""
    contract = _contract(
        live_db,
        [{"principal": f"role:{library_roles['INGEST']}", "permissions": ["insert"]}],
        [
            {"name": "BOOK_ID", "type": "integer", "required": True},
            {"name": "BRANCH", "type": "string"},
        ],
        {
            "readers": [f"role:{library_roles['READ']}"],
            "writers": [f"role:{library_roles['WRITE']}"],
        },
    )
    tofu_project.apply_ok(contract)
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    sf_connection.cursor().execute(f"INSERT INTO {table} VALUES (1, 'NORTH')")
    statements = [
        f"INSERT INTO {table} VALUES (2, 'SOUTH')",
        f"SELECT COUNT(*) FROM {table}",
        f"UPDATE {table} SET BRANCH = 'EAST' WHERE BOOK_ID = 1",
        f"DELETE FROM {table} WHERE BOOK_ID = 2",
    ]

    def ran(kind: str) -> List[bool]:
        results = _as_role(library_roles[kind], library_roles["WAREHOUSE"], statements)
        return [result is not None for result in results]

    assert ran("INGEST") == [True, False, False, False]
    assert ran("READ") == [False, True, False, False]
    assert ran("WRITE") == [True, True, True, True]
    _replans_to_nothing(tofu_project)


def test_live_masks_and_filters_hold_and_verify_agrees(
    tofu_project, live_db, sf_connection, library_roles, tmp_path: Path
) -> None:
    """A mask, a deny and a row filter derived from the contract hold for the roles they name,
    and ``fluid verify --strict`` reads the table and finds every declared grant and policy."""
    analyst, support = library_roles["ANALYST"], library_roles["SUPPORT"]
    contract = _contract(
        live_db,
        [
            {"principal": f"role:{analyst}", "permissions": ["read"]},
            {"principal": f"role:{support}", "permissions": ["read"]},
        ],
        [
            {"name": "LOAN_ID", "type": "integer", "required": True},
            {"name": "MEMBER_EMAIL", "type": "string"},
            {"name": "BRANCH", "type": "string"},
            {"name": "CARD_NO", "type": "string"},
        ],
        {
            "columnRestrictions": [
                {
                    "principal": f"role:{analyst}",
                    "columns": ["MEMBER_EMAIL"],
                    "access": "mask",
                    "mask": "last_four",
                },
                {"principal": f"role:{support}", "columns": ["CARD_NO"], "access": "deny"},
            ],
            "rowFilters": [{"principal": f"role:{analyst}", "where": "BRANCH = 'NORTH'"}],
        },
    )
    tofu_project.apply_ok(contract)
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    sf_connection.cursor().execute(
        f"INSERT INTO {table} VALUES (1, 'ada@library.test', 'NORTH', '4111111111111111'), "
        "(2, 'bea@library.test', 'SOUTH', '5500000000000004')"
    )
    read = [f"SELECT LOAN_ID, MEMBER_EMAIL, BRANCH, CARD_NO FROM {table} ORDER BY LOAN_ID"]
    (analyst_rows,) = _as_role(analyst, library_roles["WAREHOUSE"], read)
    assert analyst_rows == [(1, "XXXXXtest", "NORTH", "4111111111111111")]
    (support_rows,) = _as_role(support, library_roles["WAREHOUSE"], read)
    assert support_rows == [
        (1, "ada@library.test", "NORTH", None),
        (2, "bea@library.test", "SOUTH", None),
    ]

    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    report = tmp_path / "report.json"
    verify = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "verify", str(contract_file)]
        + ["--strict", "--out", str(report)],
        cwd=tmp_path,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert verify.returncode == 0, verify.stdout[-2000:]
    result = json.loads(report.read_text())["results"]["loans"]
    assert result["status"] == "match"
    for dimension in ("grants", "masking_policies", "row_access_policy"):
        assert result["dimensions"][dimension]["status"] == "pass", result["dimensions"][dimension]
    _replans_to_nothing(tofu_project)


def test_live_a_tag_selects_the_columns_it_masks(
    tofu_project, live_db, sf_connection, library_roles, tmp_path: Path
) -> None:
    """A restriction written ``tag: <word>`` masks every column whose tags hold the word, and
    no other: the analyst reads both contact columns masked, the support role reads the one
    tagged ``pii`` as NULL, and ``fluid verify --strict`` finds a policy on each of them."""
    analyst, support = library_roles["ANALYST"], library_roles["SUPPORT"]
    contract = _contract(
        live_db,
        [
            {"principal": f"role:{analyst}", "permissions": ["read"]},
            {"principal": f"role:{support}", "permissions": ["read"]},
        ],
        [
            {"name": "LOAN_ID", "type": "integer", "required": True},
            {"name": "MEMBER_EMAIL", "type": "string", "tags": ["contact", "pii"]},
            {"name": "MEMBER_PHONE", "type": "string", "tags": ["contact"]},
            {"name": "BRANCH", "type": "string"},
        ],
        {
            "columnRestrictions": [
                {
                    "principal": f"role:{analyst}",
                    "tag": "contact",
                    "access": "mask",
                    "mask": "last_four",
                },
                {"principal": f"role:{support}", "tag": "pii", "access": "deny"},
            ]
        },
    )
    tofu_project.apply_ok(contract)
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    sf_connection.cursor().execute(
        f"INSERT INTO {table} VALUES (1, 'ada@library.test', '5550001234', 'NORTH')"
    )
    read = [f"SELECT LOAN_ID, MEMBER_EMAIL, MEMBER_PHONE, BRANCH FROM {table}"]
    (analyst_rows,) = _as_role(analyst, library_roles["WAREHOUSE"], read)
    assert analyst_rows == [(1, "XXXXXtest", "XXXXX1234", "NORTH")]
    (support_rows,) = _as_role(support, library_roles["WAREHOUSE"], read)
    assert support_rows == [(1, None, "5550001234", "NORTH")]

    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    report = tmp_path / "report.json"
    verify = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "verify", str(contract_file)]
        + ["--strict", "--out", str(report)],
        cwd=tmp_path,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert verify.returncode == 0, verify.stdout[-2000:]
    result = json.loads(report.read_text())["results"]["loans"]
    assert result["status"] == "match"
    assert result["dimensions"]["masking_policies"]["status"] == "pass"
    _replans_to_nothing(tofu_project)
