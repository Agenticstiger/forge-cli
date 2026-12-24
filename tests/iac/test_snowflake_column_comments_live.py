# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` on real Snowflake: a changed column description reaches a table that exists.

The module writes a column's comment when it creates the table and ignores the column after
that. On a plain table and on an Iceberg table, the apply that follows a change writes the
differing comments, a comment edited by hand is read at the refresh and written again, and the
next apply writes nothing. A table made again with ``CREATE OR REPLACE`` gets its comments back.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). Each test names its database with
``LIVE_NAMES`` and drops it afterwards.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from .conftest import LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_rows

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "LENDING"
_SAID = "column descriptions updated"


def _contract(database: str, title: str, iceberg: bool) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "iceberg" if iceberg else "snowflake_table",
        "location": {"database": database, "schema": _SCHEMA, "table": "BOOKS"},
    }
    if iceberg:
        binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    columns = [
        {"name": "TITLE", "type": "string", "description": title},
        {"name": "COPIES", "type": "integer", "description": "How many the shelf holds."},
    ]
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.books",
        "name": "Shelf books",
        "metadata": {"layer": "Silver", "owner": {"team": "shelf"}},
        "exposes": [
            {
                "exposeId": "books",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": columns},
            }
        ],
    }


def _apply(workdir: Path, contract: Dict[str, Any]) -> str:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "COLUMNS": "200"}
    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "apply", "contract.fluid.yaml", "--yes"],
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    return " ".join((run.stdout + run.stderr).split())


def _title_comment(conn: Any, database: str) -> str:
    rows = sf_rows(conn, f'DESC TABLE "{database}"."{_SCHEMA}"."BOOKS"')
    return next(str(row[9]) for row in rows if row[0] == "TITLE")


@pytest.mark.parametrize("iceberg", [False, True], ids=["table", "iceberg"])
def test_a_changed_or_edited_column_comment_is_written_once(
    iceberg: bool, live_db: str, sf_connection: Any, tmp_path: Path
) -> None:
    books = f'"{live_db}"."{_SCHEMA}"."BOOKS"'
    _apply(tmp_path, _contract(live_db, "The title.", iceberg))

    changed = _contract(live_db, "The title on the spine, it's ${x}.", iceberg)
    assert _SAID in _apply(tmp_path, changed)
    assert _title_comment(sf_connection, live_db) == "The title on the spine, it's ${x}."
    assert _SAID not in _apply(tmp_path, changed)

    # The contract is unchanged: only the refresh can bring the edit into the state.
    alter = "ALTER ICEBERG TABLE" if iceberg else "ALTER TABLE"
    sf_rows(sf_connection, f"{alter} {books} ALTER (COLUMN TITLE COMMENT 'by hand')")
    assert _SAID in _apply(tmp_path, changed)
    assert _title_comment(sf_connection, live_db) == "The title on the spine, it's ${x}."

    if not iceberg:
        sf_rows(sf_connection, f"CREATE OR REPLACE TABLE {books} (TITLE STRING, COPIES INTEGER)")
        assert _SAID in _apply(tmp_path, changed)
        assert _title_comment(sf_connection, live_db) == "The title on the spine, it's ${x}."
