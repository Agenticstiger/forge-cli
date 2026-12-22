# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: ``fluid preview`` makes a private copy of a governed product and drops only its own.

A library's loans table is applied with ``fluid apply`` (a mask and a row filter for a reviewer
role, reader grants for it and for another role). Then ``fluid preview create`` clones it:

* the preview is TRANSIENT, retention 0 and tagged; no copied grant is left on it; the reviewer
  reads exactly what it reads on the source (masked, filtered), the other source reader reads
  nothing, and a reviewer with no access to the source reads nothing either;
* ``fluid preview destroy`` refuses an untagged look-alike database and leaves it;
* ``fluid preview sweep --expired`` drops an expired preview, refuses the look-alike once it has
  expired too, and leaves the preview that has not;
* ``fluid preview destroy`` drops that preview from a project with no record of it, through the
  live guard alone.

``create`` runs once, because it reads every grant its role holds, and that takes minutes for a
role that owns a lot. What it refuses before its first change (a role with account-level APPLY
privileges, a product without the preview tags) and the dry run of a sweep are in
``tests/providers/test_snowflake_preview.py`` and ``tests/cli/test_preview_cli.py``.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1``. Every database, role and the warehouse are named
from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest
import yaml

from ._live_snowflake import connect_kwargs
from .conftest import LIVE_NAMES

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    # Past the suite's 10 minutes a test (see above). The signal method fails the test instead of
    # ending the process, so the teardown still drops what the test made.
    pytest.mark.timeout(2400, method="signal"),
]

_SCHEMA = "LENDING"
_TABLE = "LOANS"
_TAGS = ("FLUID_PREVIEW", "FLUID_PREVIEW_PR", "FLUID_PREVIEW_SOURCE", "FLUID_PREVIEW_EXPIRES_AT")


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def preview_roles(sf_connection: Any) -> Iterator[Dict[str, str]]:
    """A reviewer, another reader and a role with no access, granted to the signed-in user, on
    a warehouse of their own; dropped after."""
    stem = f"{LIVE_NAMES.snowflake}_PRV"
    roles = {kind: f"{stem}_{kind}" for kind in ("REVIEW", "OTHER", "NOBODY")}
    warehouse = f"{stem}_WH"
    cur = sf_connection.cursor()
    session_warehouse = cur.execute("SELECT CURRENT_WAREHOUSE()").fetchone()[0]
    try:
        cur.execute(
            f"CREATE WAREHOUSE IF NOT EXISTS {_q(warehouse)} WAREHOUSE_TYPE = 'STANDARD' "
            "WAREHOUSE_SIZE = 'XSMALL' AUTO_SUSPEND = 60 AUTO_RESUME = TRUE INITIALLY_SUSPENDED = TRUE"
        )
        if session_warehouse:
            cur.execute(f"USE WAREHOUSE {_q(session_warehouse)}")
        user = cur.execute("SELECT CURRENT_USER()").fetchone()[0]
        for role in roles.values():
            cur.execute(f"CREATE ROLE IF NOT EXISTS {_q(role)}")
            cur.execute(f"GRANT USAGE ON WAREHOUSE {_q(warehouse)} TO ROLE {_q(role)}")
            cur.execute(f"GRANT ROLE {_q(role)} TO USER {_q(user)}")
        yield {**roles, "WAREHOUSE": warehouse}
    finally:
        for role in roles.values():
            with contextlib.suppress(Exception):
                cur.execute(f"DROP ROLE IF EXISTS {_q(role)}")
        with contextlib.suppress(Exception):
            cur.execute(f"DROP WAREHOUSE IF EXISTS {_q(warehouse)}")
        if session_warehouse:
            with contextlib.suppress(Exception):
                cur.execute(f"USE WAREHOUSE {_q(session_warehouse)}")


def _as_role(role: str, warehouse: str, sql: str) -> Optional[List[Any]]:
    """``sql`` as ``role`` alone; ``None`` when Snowflake refuses it for want of a privilege."""
    import snowflake.connector

    conn = snowflake.connector.connect(**connect_kwargs(os.environ))
    try:
        cur = conn.cursor()
        cur.execute(f"USE ROLE {_q(role)}")
        cur.execute("USE SECONDARY ROLES NONE")
        cur.execute(f"USE WAREHOUSE {_q(warehouse)}")
        try:
            return cur.execute(sql).fetchall()
        except snowflake.connector.errors.ProgrammingError as exc:
            assert exc.errno in (2003, 3001), f"{sql} as {role}: unexpected error {exc.errno}"
            return None
    finally:
        conn.close()


def _contract(database: str, reviewer: str, other: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.preview",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "accessPolicy": {
            "grants": [
                {"principal": f"role:{reviewer}", "permissions": ["read"]},
                {"principal": f"role:{other}", "permissions": ["read"]},
            ]
        },
        "exposes": [
            {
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
                    ]
                },
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": f"role:{reviewer}",
                                "columns": ["MEMBER_EMAIL"],
                                "access": "mask",
                                "mask": "last_four",
                            }
                        ],
                        "rowFilters": [
                            {"principal": f"role:{reviewer}", "where": "BRANCH = 'NORTH'"}
                        ],
                    }
                },
            }
        ],
    }


def _fluid(workdir: Path, *args: str, ok: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=900,
    )
    if ok:
        assert (
            done.returncode == 0
        ), f"fluid {' '.join(args)}: {(done.stdout + done.stderr)[-3000:]}"
    return done


def _databases(cur: Any, name: str) -> List[Dict[str, Any]]:
    cur.execute(f"SHOW DATABASES LIKE '{name}'")
    cols = [d[0] for d in cur.description]
    return [
        dict(zip(cols, row, strict=True))
        for row in cur.fetchall()
        if row[cols.index("name")] == name
    ]


def test_live_a_preview_is_private_and_only_its_own_databases_are_dropped(
    sf_connection, live_db, preview_roles, tmp_path: Path
) -> None:
    roles, warehouse = preview_roles, preview_roles["WAREHOUSE"]
    contract = _contract(live_db, roles["REVIEW"], roles["OTHER"])
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    table = f"{_q(live_db)}.{_q(_SCHEMA)}.{_q(_TABLE)}"
    cur.execute(
        f"INSERT INTO {table} VALUES (1, 'ada@library.test', 'NORTH'), (2, 'bea@library.test', 'SOUTH')"
    )
    home = f"{_q(live_db)}.{_q(_SCHEMA)}"
    preview = f"{live_db}__PR_7"
    expired = f"{live_db}__PR_8"
    look_alike = f"{live_db}__PR_99"
    try:
        for tag in _TAGS:
            allowed = " ALLOWED_VALUES 'true'" if tag == "FLUID_PREVIEW" else ""
            cur.execute(f"CREATE TAG IF NOT EXISTS {home}.{_q(tag)}{allowed}")
        made = _fluid(
            tmp_path,
            "preview",
            "create",
            "contract.fluid.yaml",
            "--pr",
            "7",
            "--allow-governance-role",
            "--reviewer-role",
            roles["REVIEW"],
            "--reviewer-role",
            roles["NOBODY"],
            "--json",
        )
        record = json.loads(made.stdout)
        assert record["privacy"] == "done" and record["databases"][0]["preview"] == preview

        (row,) = _databases(cur, preview)
        assert "TRANSIENT" in str(row["options"]) and str(row["retention_time"]) == "0"
        for tag, value in (
            ("FLUID_PREVIEW", "true"),
            ("FLUID_PREVIEW_PR", "7"),
            ("FLUID_PREVIEW_SOURCE", live_db),
        ):
            got = cur.execute(
                f"SELECT SYSTEM$GET_TAG('{live_db}.{_SCHEMA}.{tag}', '{preview}', 'database')"
            ).fetchone()[0]
            assert got == value, (tag, got)
        privileges = cur.execute(
            f"SELECT GRANTEE, PRIVILEGE_TYPE, TABLE_NAME FROM {_q(preview)}.INFORMATION_SCHEMA.TABLE_PRIVILEGES "
            "WHERE PRIVILEGE_TYPE <> 'OWNERSHIP'"
        ).fetchall()
        assert sorted(privileges) == [(roles["REVIEW"], "SELECT", _TABLE)], privileges

        read = f"SELECT LOAN_ID, MEMBER_EMAIL, BRANCH FROM {{db}}.{_q(_SCHEMA)}.{_q(_TABLE)} ORDER BY 1"
        on_source = _as_role(roles["REVIEW"], warehouse, read.format(db=_q(live_db)))
        assert on_source == [(1, "XXXXXtest", "NORTH")]
        assert _as_role(roles["REVIEW"], warehouse, read.format(db=_q(preview))) == on_source
        assert _as_role(roles["OTHER"], warehouse, read.format(db=_q(live_db))) is not None
        assert _as_role(roles["OTHER"], warehouse, read.format(db=_q(preview))) is None
        assert _as_role(roles["NOBODY"], warehouse, read.format(db=_q(preview))) is None

        cur.execute(f"CREATE TRANSIENT DATABASE {_q(look_alike)}")
        refused = _fluid(
            tmp_path, "preview", "destroy", "contract.fluid.yaml", "--pr", "99", ok=False
        )
        assert refused.returncode != 0 and "Refusing to drop" in refused.stdout + refused.stderr
        assert _databases(cur, look_alike) != []

        # An expired preview, tagged by the statement that makes it as ``create`` does, and the
        # look-alike with an expiry that has passed and still no FLUID_PREVIEW tag: the sweep
        # lists both as expired, drops the first, refuses the second and says so. The preview made
        # above has not expired, so the sweep leaves it.
        past = "2026-01-01T00:00:00Z"
        cur.execute(
            f"CREATE TRANSIENT DATABASE {_q(expired)} DATA_RETENTION_TIME_IN_DAYS = 0 WITH TAG ("
            f"{home}.FLUID_PREVIEW = 'true', {home}.FLUID_PREVIEW_PR = '8', "
            f"{home}.FLUID_PREVIEW_SOURCE = '{live_db}', {home}.FLUID_PREVIEW_EXPIRES_AT = '{past}')"
        )
        cur.execute(
            f"ALTER DATABASE {_q(look_alike)} SET TAG {home}.FLUID_PREVIEW_EXPIRES_AT = '{past}'"
        )
        swept = _fluid(
            tmp_path, "preview", "sweep", "contract.fluid.yaml", "--expired", "--json", ok=False
        )
        body = json.loads(swept.stdout)
        assert swept.returncode == 1 and body["expired"] == [expired, look_alike], body
        assert body["dropped"] == [expired] and list(body["refused"]) == [look_alike], body
        assert "no FLUID_PREVIEW tag" in body["refused"][look_alike], body
        assert _databases(cur, expired) == []
        assert _databases(cur, look_alike) != [], "the sweep dropped a database it did not make"
        assert _databases(cur, preview) != [], "the sweep dropped a preview that has not expired"

        # As a CI job on a closed pull request does, from a checkout with no record: destroy
        # finds the preview through the contract and the live guard alone.
        shutil.rmtree(tmp_path / ".fluid" / "previews")
        _fluid(tmp_path, "preview", "destroy", "contract.fluid.yaml", "--pr", "7")
        assert _databases(cur, preview) == []
    finally:
        for name in (preview, look_alike, expired):
            with contextlib.suppress(Exception):
                cur.execute(f"DROP DATABASE IF EXISTS {_q(name)}")
