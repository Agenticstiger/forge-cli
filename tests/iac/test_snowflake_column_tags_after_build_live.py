# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a build that recreates a table leaves its column tags on it.

The real ``fluid`` CLI applies a library's loan table with column tags (a sensitivity, a label and
tags on its columns), then runs ``fluid apply --mode amend-and-build`` with a build that
recreates the table: inline SQL with ``CREATE OR REPLACE TABLE``, or a dbt ``table`` model.
Snowflake drops the tags set on a table it replaces, the column tags with them, so the apply puts
the module on again after the build. Afterwards the table is a new one (its creation time moved),
every column carries the tags it carried before the build, and a dry run plans nothing.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database is named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest
import yaml

from .test_snowflake_governance_after_build_live import (
    _SCHEMA,
    _TABLE,
    _created_on,
    _fluid,
    _quoted,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]


def _contract(database: str, build: Dict[str, Any]) -> Dict[str, Any]:
    runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_tagged",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "labels": {"circulation": "lending"},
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
                        {"name": "BOOK_ID", "type": "integer", "required": True},
                        {"name": "BRANCH", "type": "string", "labels": {"pii-kind": "place"}},
                        {
                            "name": "MEMBER_EMAIL",
                            "type": "string",
                            "sensitivity": "pii",
                            "labels": {"pii-kind": "email"},
                            "tags": ["contact", "member"],
                        },
                    ]
                },
            }
        ],
        "builds": [{"id": "rebuild", **build, "execution": {"runtime": runtime}}],
    }


def _column_tags(cursor: Any, database: str) -> Dict[Tuple[str, str], str]:
    """``{(column, tag): value}`` of the tags set on the columns themselves (a column also reads
    the tags of its table, which Snowflake reports as inherited)."""
    name = f"{database}.{_SCHEMA}.{_TABLE}"
    rows = cursor.execute(
        "SELECT COLUMN_NAME, TAG_NAME, TAG_VALUE, LEVEL FROM TABLE("
        f"{_quoted(database)}.INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS('{name}', 'table'))"
    ).fetchall()
    return {
        (str(c), str(t).upper()): v for c, t, v, level in rows if str(level).upper() == "COLUMN"
    }


_EXPECTED = {
    ("BRANCH", "PII_KIND"): "place",
    ("MEMBER_EMAIL", "FLUID_SENSITIVITY"): "pii",
    ("MEMBER_EMAIL", "PII_KIND"): "email",
    ("MEMBER_EMAIL", "FLUID_TAGS"): "contact,member",
}


def _rebuild_keeps_column_tags(
    workdir: Path, sf_connection: Any, database: str, contract: Dict[str, Any]
) -> None:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    _fluid(workdir, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    before = _column_tags(cur, database)
    assert before == _EXPECTED, before
    created = _created_on(cur, database)

    built = _fluid(workdir, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _created_on(cur, database) != created, "the build did not recreate the table"
    assert _column_tags(cur, database) == before
    assert "applying them again" in built

    replan = _fluid(workdir, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]


def test_live_inline_sql_that_recreates_the_table_leaves_its_column_tags(
    sf_connection, live_db, tmp_path: Path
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
    _rebuild_keeps_column_tags(tmp_path, sf_connection, live_db, _contract(live_db, build))


def test_live_a_dbt_table_model_that_recreates_the_table_leaves_its_column_tags(
    sf_connection, live_db, tmp_path: Path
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
    _rebuild_keeps_column_tags(tmp_path, sf_connection, live_db, _contract(live_db, build))


def test_live_lower_case_columns_a_build_recreates_in_upper_case_end_with_the_column_tags_back(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """A column declared in lower case is written, and tagged, in upper case, so the table an
    unquoted build recreates holds the same column and the tag is on it again afterwards."""
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    build = {
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {
            "sql": f"CREATE OR REPLACE TABLE {table} (book_id NUMBER(38,0) NOT NULL, "
            "member_email VARCHAR) AS SELECT 1, 'ada@library.test'"
        },
    }
    contract = _contract(live_db, build)
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": "book_id", "type": "integer", "required": True},
        {"name": "member_email", "type": "string", "sensitivity": "pii"},
    ]
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    cur = sf_connection.cursor()
    expected = {("MEMBER_EMAIL", "FLUID_SENSITIVITY"): "pii"}
    assert _column_tags(cur, live_db) == expected
    created = _created_on(cur, live_db)

    built = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _created_on(cur, live_db) != created, "the build did not recreate the table"
    assert _column_tags(cur, live_db) == expected
    assert "applying them again" in built

    replan = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
