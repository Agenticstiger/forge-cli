# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` on real Snowflake: a declared region is checked against the account.

A contract that declares the account's own region (written as the cloud's code) applies, plans
again with no change, and ``fluid verify``'s region dimension passes. One that declares another
region stops at the plan of ``fluid apply``, of its dry run and of the module ``fluid generate
iac`` writes, run by hand, with a line naming both regions, and nothing is created.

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

from fluid_build.cli._verify_snowflake_platform import region_dimension
from fluid_build.iac import runner
from fluid_build.iac.module import write_dependency_lock
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.policy.sovereignty import snowflake_region_code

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


def _expose(database: str, region: str) -> Dict[str, Any]:
    return {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {
                "database": database,
                "schema": _SCHEMA,
                "table": "LOANS",
                "region": region,
            },
        },
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer", "required": True}]},
    }


def _contract(database: str, region: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Shelf loans",
        "metadata": {"layer": "Silver", "owner": {"team": "shelf"}},
        "exposes": [_expose(database, region)],
    }


def _apply(
    workdir: Path, database: str, region: str, mode: str = "amend"
) -> subprocess.CompletedProcess:
    contract = _contract(database, region)
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    return _fluid("apply", "contract.fluid.yaml", "--mode", mode, "--yes", cwd=workdir)


def _query(conn: Any):
    def run(sql: str, params: Any = None) -> List[tuple]:
        with contextlib.closing(conn.cursor()) as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())

    return run


def _account_region(conn: Any) -> str:
    ((region,),) = sf_rows(conn, "SELECT CURRENT_REGION()")
    return str(region)


@pytest.fixture()
def shelf_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("REGION")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def test_the_account_region_applies_and_verifies(shelf_db, sf_connection) -> None:
    database, workdir = shelf_db
    live = _account_region(sf_connection)
    declared = str(snowflake_region_code(live))  # the cloud's code: eu-central-2
    run = _apply(workdir, database, declared)
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    assert sf_exists(
        sf_connection, "TABLES", "LOANS", in_clause=f'IN SCHEMA "{database}"."{_SCHEMA}"'
    )

    dimension = region_dimension(_query(sf_connection), _expose(database, declared))
    assert dimension is not None
    assert dimension["status"] == "pass", dimension


def test_the_account_region_plans_again_with_no_change(tofu_project, live_db, sf_connection):
    declared = str(snowflake_region_code(_account_region(sf_connection)))
    tofu_project.apply_ok(_contract(live_db, declared))
    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert runner.change_summary(replan) == {"add": 0, "change": 0, "remove": 0}


def _other_region(live: str) -> str:
    return "us-east-1" if snowflake_region_code(live) == "eu-west-1" else "eu-west-1"


@pytest.mark.parametrize("mode", ["amend", "dry-run"])
def test_another_region_stops_the_plan_and_makes_nothing(
    shelf_db, sf_connection, mode: str
) -> None:
    database, workdir = shelf_db
    live = _account_region(sf_connection)
    other = _other_region(live)
    run = _apply(workdir, database, other, mode=mode)
    output = run.stdout + run.stderr
    assert run.returncode != 0, output[-3000:]
    assert f"binding.location.region {other}" in output, output[-3000:]
    assert f"{live} ({snowflake_region_code(live)})" in output, output[-3000:]
    assert not sf_exists(sf_connection, "DATABASES", database)

    dimension = region_dimension(_query(sf_connection), _expose(database, other))
    assert dimension is not None
    assert dimension["status"] == "fail", dimension


@pytest.mark.parametrize("refresh", [True, False], ids=["plan", "plan-refresh-false"])
def test_a_generated_module_run_by_hand_stops_at_the_plan(
    shelf_db, sf_connection, tofu_env, refresh: bool
) -> None:
    """``fluid generate iac`` writes the check into the module: a ``tofu plan`` run by hand
    stops on it too, with or without a refresh."""
    database, workdir = shelf_db
    live = _account_region(sf_connection)
    other = _other_region(live)
    contract = _contract(database, other)
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    out = workdir / "iac"
    generated = _fluid("generate", "iac", "contract.fluid.yaml", "--out", str(out), cwd=workdir)
    assert generated.returncode == 0, generated.stdout[-3000:] + generated.stderr[-3000:]
    write_dependency_lock(SnowflakeIacPlugin(), str(out))
    init = runner.tofu_init(str(out), env=tofu_env)
    assert init.ok, init.stderr or init.stdout
    plan = (runner.tofu_plan if refresh else runner.tofu_plan_check)(str(out), env=tofu_env)
    output = (plan.stdout or "") + (plan.stderr or "")
    assert not plan.ok, output[-3000:]
    assert "Resource postcondition failed" in output, output[-3000:]
    assert f"binding.location.region {other}" in output, output[-3000:]
    assert live in output, output[-3000:]
    assert not sf_exists(sf_connection, "DATABASES", database)
