# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` on real Snowflake: a binding's ``cluster_by`` and ``comment`` land on
the table, and a binding the module cannot apply is refused before any object is made.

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


def _contract(database: str, binding: Dict[str, Any]) -> Dict[str, Any]:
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
                    "location": {"database": database, "schema": _SCHEMA, "table": "LOANS"},
                    **binding,
                },
                "contract": {
                    "schema": [
                        {"name": "LOAN_ID", "type": "integer", "required": True},
                        {"name": "BORROWED_ON", "type": "date"},
                    ]
                },
            }
        ],
    }


@pytest.fixture()
def shelf_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("SHAPE")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def _apply(workdir: Path, contract: Dict[str, Any]) -> subprocess.CompletedProcess:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    return _fluid("apply", "contract.fluid.yaml", "--mode", "amend", "--yes", cwd=workdir)


def test_cluster_by_and_comment_land_on_the_table(shelf_db, sf_connection) -> None:
    database, workdir = shelf_db
    contract = _contract(
        database,
        {
            "format": "snowflake_table",
            "properties": {"cluster_by": ["BORROWED_ON", "LOAN_ID"], "comment": "Shelf loans"},
        },
    )
    run = _apply(workdir, contract)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]

    with contextlib.closing(sf_connection.cursor()) as cur:
        cur.execute(f'SHOW TABLES LIKE \'LOANS\' IN SCHEMA "{database}"."{_SCHEMA}"')
        names = [d[0] for d in cur.description]
        (row,) = cur.fetchall()
    table = dict(zip(names, row, strict=True))
    assert table["cluster_by"] == "LINEAR(BORROWED_ON, LOAN_ID)"
    marker, described = table["comment"].split("\n\n")[:2]
    assert marker == "FLUID product: silver.shelf.loans"
    assert described == "Shelf loans"


def test_a_refused_binding_makes_nothing(shelf_db, sf_connection) -> None:
    database, workdir = shelf_db
    contract = _contract(
        database, {"format": "snowflake_table", "properties": {"change_tracking": True}}
    )
    run = _apply(workdir, contract)
    assert run.returncode != 0
    assert "binding.properties.change_tracking" in run.stdout + run.stderr
    assert not sf_exists(sf_connection, "DATABASES", database)
    assert not sf_rows(sf_connection, f"SHOW DATABASES LIKE '{database}'")
