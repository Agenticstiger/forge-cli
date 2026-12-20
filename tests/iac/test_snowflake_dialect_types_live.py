# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` on real Snowflake: dialect column types become Snowflake's own types.

A table that declares the dialect spellings the schema admits (``mediumint``, ``datetime2``,
``bytea``, ``super``, ``geom`` ...) applies with each column in the Snowflake type the spelling
names, a length and a fractional-second count at Snowflake's limits included, and plans again
with no change. A column the module first wrote as VARCHAR, which the contract now types as a
NUMBER, plans no change either: the module leaves a table's columns to whoever builds into it
(``ignore_changes``), so the apply keeps the column and its rows and names it as drift.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). Each test names its database with
``LIVE_NAMES`` and drops it afterwards.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build.iac import runner

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_rows

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "BEDS"
_TABLE = "PLANTINGS"

#: Declared type, and the type Snowflake reports for the column the module writes.
_COLUMNS: List[Tuple[str, str]] = [
    ("mediumint", "NUMBER(38,0)"),
    ("longint", "NUMBER(38,0)"),
    ("bigserial", "NUMBER(38,0)"),
    ("year", "NUMBER(38,0)"),
    ("datetime2(7)", "TIMESTAMP_NTZ(7)"),
    ("smalldatetime", "TIMESTAMP_NTZ(9)"),
    ("timestampntz", "TIMESTAMP_NTZ(9)"),
    ("row", "OBJECT"),
    ("super", "VARIANT"),
    ("bytea", "BINARY(8388608)"),
    ("raw(16)", "BINARY(16)"),
    ("blob", "BINARY(8388608)"),
    ("geom", "GEOMETRY"),
    ("point", "GEOMETRY"),
    ("varchar2(30)", "VARCHAR(30)"),
    ("uniqueidentifier", "VARCHAR(16777216)"),
    ("varchar(134217728)", "VARCHAR(134217728)"),
    ("binary(67108864)", "BINARY(67108864)"),
    ("time(9)", "TIME(9)"),
]


def _contract(database: str, columns: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds.plantings",
        "name": "Garden plantings",
        "metadata": {"layer": "Silver", "owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "plantings",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
                },
                "contract": {"schema": columns},
            }
        ],
    }


def _column(index: int, declared: str) -> Dict[str, Any]:
    return {"name": f"C{index}", "type": declared}


def _live_types(conn: Any, database: str) -> Dict[str, str]:
    rows = sf_rows(conn, f'DESC TABLE "{database}"."{_SCHEMA}"."{_TABLE}"')
    return {str(row[0]): str(row[1]) for row in rows}


def _fluid(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )


def _apply(workdir: Path, contract: Dict[str, Any]) -> subprocess.CompletedProcess:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    return _fluid("apply", "contract.fluid.yaml", "--mode", "amend", "--yes", cwd=workdir)


@pytest.fixture()
def garden_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("TYPES")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def test_dialect_types_apply_as_snowflake_types(tofu_project, live_db, sf_connection) -> None:
    columns = [_column(i, declared) for i, (declared, _) in enumerate(_COLUMNS)]
    tofu_project.apply_ok(_contract(live_db, columns))

    expected = {f"C{i}": written for i, (_, written) in enumerate(_COLUMNS)}
    assert _live_types(sf_connection, live_db) == expected

    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert runner.change_summary(replan) == {"add": 0, "change": 0, "remove": 0}


def test_a_column_written_as_varchar_keeps_its_rows_and_is_named_as_drift(
    garden_db, sf_connection
) -> None:
    database, workdir = garden_db
    first = _apply(workdir, _contract(database, [{"name": "SEEDS", "type": "string"}]))
    assert first.returncode == 0, first.stdout[-3000:] + first.stderr[-3000:]
    sf_rows(sf_connection, f'INSERT INTO "{database}"."{_SCHEMA}"."{_TABLE}" VALUES (\'42\')')

    again = _apply(workdir, _contract(database, [{"name": "SEEDS", "type": "mediumint"}]))
    output = again.stdout + again.stderr
    assert again.returncode == 0, output[-3000:]
    assert "column drift NOT reconciled" in output, output[-3000:]
    assert "SEEDS: contract=NUMBER live=STRING" in output, output[-3000:]

    assert _live_types(sf_connection, database) == {"SEEDS": "VARCHAR(16777216)"}
    rows = sf_rows(sf_connection, f'SELECT SEEDS FROM "{database}"."{_SCHEMA}"."{_TABLE}"')
    assert rows == [("42",)]
