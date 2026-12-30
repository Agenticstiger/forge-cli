# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a dbt model that an earlier forge wrote and nobody filled in stops ``fluid apply`` before
dbt builds it, and the filled table keeps its rows.

The real ``fluid`` CLI applies a library's loan table and builds it with a filled dbt ``table``
model. The model is then replaced by ``tests/fixtures/dbt_unwritten_models/mart_from_dual.sql``,
as forge-cli 0.55.0 wrote it: dbt would replace the table with one row of NULLs. The next
``fluid apply --mode amend-and-build`` fails and names the file; the table is the same object
(``created_on``) with the same rows.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database is named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "LENDING"
_TABLE = "LOANS"
_PLACEHOLDER = (
    Path(__file__).resolve().parents[1] / "fixtures" / "dbt_unwritten_models" / "mart_from_dual.sql"
)
_FILLED = (
    "{{ config(materialized='table') }}\n"
    "select 1::number(38,0) as BOOK_ID, 'Dune' as TITLE\n"
    "union all select 2, 'Emma'\n"
)


def _contract(database: str) -> Dict[str, Any]:
    runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_unwritten",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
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
                        {"name": "BOOK_ID", "type": "integer"},
                        {"name": "TITLE", "type": "string"},
                    ]
                },
            }
        ],
        "builds": [
            {
                "id": "rebuild",
                "pattern": "hybrid-reference",
                "engine": "dbt-snowflake",
                "repository": "./transform",
                "properties": {"model": "loans"},
                "execution": {"runtime": runtime},
            }
        ],
    }


def _fluid(workdir: Path, *args: str) -> Tuple[int, str]:
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING", "COLUMNS": "1000"},
        capture_output=True,
        text=True,
        timeout=1200,
    )
    return done.returncode, " ".join((done.stdout + done.stderr).split())


def _table(cur: Any, database: str) -> Tuple[Any, List[Tuple[Any, ...]]]:
    """``(created_on, rows)`` of the loan table."""
    cur.execute(f'SHOW TABLES LIKE \'{_TABLE}\' IN SCHEMA "{database}"."{_SCHEMA}"')
    found = cur.fetchall()
    assert len(found) == 1, found
    cur.execute(f'SELECT BOOK_ID, TITLE FROM "{database}"."{_SCHEMA}"."{_TABLE}" ORDER BY 1')
    return found[0][0], [tuple(row) for row in cur.fetchall()]


def test_live_an_unwritten_model_stops_the_apply_and_the_table_keeps_its_rows(
    sf_connection, live_db, tmp_path: Path
) -> None:
    pytest.importorskip("dbt.adapters.snowflake")
    project = tmp_path / "transform"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0.0"\nprofile: library\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    model = project / "models" / "loans.sql"
    model.write_text(_FILLED, encoding="utf-8")
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(live_db), sort_keys=False), encoding="utf-8"
    )
    command = ("apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")

    code, out = _fluid(tmp_path, *command)
    assert code == 0, out[-3000:]
    cur = sf_connection.cursor()
    created, rows = _table(cur, live_db)
    assert rows == [(1, "Dune"), (2, "Emma")]

    model.write_text(_PLACEHOLDER.read_text(encoding="utf-8"), encoding="utf-8")
    code, out = _fluid(tmp_path, *command)
    assert code != 0, out[-3000:]
    assert "is a placeholder" in out and "models/loans.sql" in out, out[-3000:]
    assert _table(cur, live_db) == (created, rows)
