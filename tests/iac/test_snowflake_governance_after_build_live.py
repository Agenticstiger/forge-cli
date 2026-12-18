# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a build that recreates a governed Snowflake table leaves it governed.

The real ``fluid`` CLI applies a library's loan table with two grants, a column mask, a row
filter and the contract's tags, then runs ``fluid apply --mode amend-and-build`` with a build
that recreates the table: inline SQL with ``CREATE OR REPLACE TABLE``, or a dbt ``table`` model.
Snowflake drops everything attached to the table it replaces, so the apply puts the module on
again after the build. Afterwards the table is a new one (its creation time moved), it carries
the same grants, policies and tags it had before the build, and a dry run plans nothing.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database and the roles are named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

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
    """The two roles the contract grants to; dropped after."""
    stem = f"{LIVE_NAMES.snowflake}_REBUILD"
    roles = {kind: f"{stem}_{kind}" for kind in ("READ", "CATALOG")}
    cur = sf_connection.cursor()
    try:
        for role in roles.values():
            cur.execute(f"CREATE ROLE IF NOT EXISTS {_quoted(role)}")
        yield roles
    finally:
        for role in roles.values():
            with contextlib.suppress(Exception):
                cur.execute(f"DROP ROLE IF EXISTS {_quoted(role)}")


def _contract(database: str, roles: Dict[str, str], build: Dict[str, Any]) -> Dict[str, Any]:
    runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_rebuilt",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "labels": {"circulation": "lending"},
        "accessPolicy": {
            "grants": [
                {"principal": f"role:{roles['READ']}", "permissions": ["read"]},
                {"principal": f"role:{roles['CATALOG']}", "permissions": ["read"]},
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
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": f"role:{roles['READ']}",
                                "columns": ["MEMBER_EMAIL"],
                                "access": "mask",
                                "mask": "last_four",
                            }
                        ],
                        "rowFilters": [
                            {"principal": f"role:{roles['CATALOG']}", "where": "BRANCH = 'NORTH'"}
                        ],
                    }
                },
                "contract": {
                    "schema": [
                        {"name": "BOOK_ID", "type": "integer", "required": True},
                        {"name": "BRANCH", "type": "string"},
                        {"name": "MEMBER_EMAIL", "type": "string"},
                    ]
                },
            }
        ],
        "builds": [{"id": "rebuild", **build, "execution": {"runtime": runtime}}],
    }


def _fluid(workdir: Path, *args: str) -> str:
    """Run the ``fluid`` CLI in ``workdir``; its output, the run asserted to succeed."""
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=1200,
    )
    out = done.stdout + done.stderr
    assert done.returncode == 0, f"fluid {' '.join(args)}: {out[-3000:]}"
    return " ".join(out.split())


def _governance(cur: Any, database: str) -> Dict[str, List[Tuple[Any, ...]]]:
    """What is attached to the table: its grants (bar ownership), its policies and its tags."""
    table = f"{_quoted(database)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    name = f"{database}.{_SCHEMA}.{_TABLE}"
    info = f"{_quoted(database)}.INFORMATION_SCHEMA"
    grants = cur.execute(f"SHOW GRANTS ON TABLE {table}").fetchall()
    return {
        "grants": sorted((r[5], r[1]) for r in grants if r[4] == "ROLE" and r[1] != "OWNERSHIP"),
        "policies": sorted(
            tuple(row)
            for row in cur.execute(
                "SELECT POLICY_KIND, POLICY_NAME, REF_COLUMN_NAME FROM TABLE("
                f"{info}.POLICY_REFERENCES(REF_ENTITY_NAME => '{name}', "
                "REF_ENTITY_DOMAIN => 'table'))"
            ).fetchall()
        ),
        "tags": sorted(
            tuple(row)
            for row in cur.execute(
                "SELECT TAG_NAME, TAG_VALUE, COLUMN_NAME FROM TABLE("
                f"{info}.TAG_REFERENCES_ALL_COLUMNS('{name}', 'table'))"
            ).fetchall()
        )
        + sorted(
            tuple(row)
            for row in cur.execute(
                f"SELECT TAG_NAME, TAG_VALUE FROM TABLE({info}.TAG_REFERENCES('{name}', 'table'))"
            ).fetchall()
        ),
    }


def _created_on(cur: Any, database: str) -> Any:
    rows = cur.execute(
        f"SHOW TABLES LIKE '{_TABLE}' IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}"
    ).fetchall()
    assert len(rows) == 1, rows
    return rows[0][0]


def _rebuild_keeps_governance(
    workdir: Path, sf_connection: Any, database: str, contract: Dict[str, Any]
) -> None:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    _fluid(workdir, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    before = _governance(cur, database)
    assert len(before["grants"]) == 2 and len(before["policies"]) == 2, before
    assert ("CIRCULATION", "lending") in before["tags"], before["tags"]
    created = _created_on(cur, database)

    built = _fluid(workdir, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _created_on(cur, database) != created, "the build did not recreate the table"
    assert _governance(cur, database) == before
    assert "applying them again" in built

    replan = _fluid(workdir, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]


def test_live_inline_sql_that_recreates_the_table_leaves_it_governed(
    sf_connection, live_db, library_roles, tmp_path: Path
) -> None:
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    build = {
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {
            "sql": f"CREATE OR REPLACE TABLE {table} "
            "(BOOK_ID NUMBER(38,0) NOT NULL, BRANCH VARCHAR, MEMBER_EMAIL VARCHAR) AS "
            "SELECT 1, 'NORTH', 'ada@library.test' UNION ALL SELECT 2, 'SOUTH', 'bea@library.test'"
        },
    }
    contract = _contract(live_db, library_roles, build)
    _rebuild_keeps_governance(tmp_path, sf_connection, live_db, contract)


def test_live_a_dbt_table_model_that_recreates_the_table_leaves_it_governed(
    sf_connection, live_db, library_roles, tmp_path: Path
) -> None:
    pytest.importorskip("dbt.adapters.snowflake")
    project = tmp_path / "transform"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0.0"\nprofile: library\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    (project / "models" / "loans.sql").write_text(
        "{{ config(materialized='table', alias='LOANS') }}\n"
        "select 1::number(38,0) as BOOK_ID, 'NORTH' as BRANCH, 'ada@library.test' as MEMBER_EMAIL\n"
        "union all select 3, 'EAST', 'cy@library.test'\n",
        encoding="utf-8",
    )
    build = {
        "pattern": "hybrid-reference",
        "engine": "dbt-snowflake",
        "repository": "./transform",
        "properties": {"model": "loans"},
    }
    contract = _contract(live_db, library_roles, build)
    _rebuild_keeps_governance(tmp_path, sf_connection, live_db, contract)
