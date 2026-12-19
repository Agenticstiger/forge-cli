# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` on real Snowflake with a region written as ``{{ env.NAME }}``.

A variable that holds the account's own region applies, as a region written in the contract
does. A variable that holds a region the region tables do not know stops the plan of ``fluid
apply`` (and of its dry run) before anything is created, and the value is in no line of the
output: the module compares it by its SHA-256 digest, and the message names the field.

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
from typing import Any, Dict, Iterator, Tuple

import pytest
import yaml

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_exists, sf_rows

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "LENDING"

#: Reads as a region name; no region table knows it, and no account is in it.
_UNKNOWN = "shelfregionnine"


def _contract(database: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Shelf loans",
        "metadata": {"layer": "Silver", "owner": {"team": "shelf"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": database,
                        "schema": _SCHEMA,
                        "table": "LOANS",
                        "region": "{{ env.SHELF_REGION }}",
                    },
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer", "required": True}]},
            }
        ],
    }


def _apply(workdir: Path, database: str, region: str, mode: str) -> subprocess.CompletedProcess:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract(database)))
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "SHELF_REGION": region}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "apply", "contract.fluid.yaml"]
        + ["--mode", mode, "--yes"],
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )


@pytest.fixture()
def shelf_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("REGIONENV")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def test_a_variable_that_holds_the_account_region_applies(shelf_db, sf_connection) -> None:
    database, workdir = shelf_db
    ((live,),) = sf_rows(sf_connection, "SELECT CURRENT_REGION()")
    run = _apply(workdir, database, str(live), mode="amend")
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    assert sf_exists(
        sf_connection, "TABLES", "LOANS", in_clause=f'IN SCHEMA "{database}"."{_SCHEMA}"'
    )


@pytest.mark.parametrize("mode", ["amend", "dry-run"])
def test_a_variable_that_holds_an_unknown_region_stops_the_plan_unseen(
    shelf_db, sf_connection, mode: str
) -> None:
    database, workdir = shelf_db
    run = _apply(workdir, database, _UNKNOWN, mode=mode)
    output = run.stdout + run.stderr
    assert run.returncode != 0, output[-3000:]
    assert "region tables do not know" in output, output[-3000:]
    assert "the Snowflake account is in" in output, output[-3000:]
    assert _UNKNOWN not in output and _UNKNOWN.upper() not in output, output[-3000:]
    assert not sf_exists(sf_connection, "DATABASES", database)
