# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``orchestration.tasks`` on real Snowflake: a task is created as declared, or refused.

With the run's Snowflake settings naming a database and schema, the planner's task is applied:
it exists, ``SHOW TASKS`` shows the schedule (``3 HOURS`` written as 180 minutes), and the module
plans again with no change. With no database in the run's settings, ``fluid apply`` refuses the
task, names the settings to set, and creates nothing.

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

from fluid_build.iac import runner
from fluid_build.providers.snowflake.plan.planner import plan_actions

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_exists

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "LENDING"
_TASK = "ROLLUP_LOANS"
_NO_CHANGE = {"add": 0, "change": 0, "remove": 0}


def _contract(database: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.tasks_v1",
        "name": "Library loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
        "orchestration": {
            "engine": "none",
            "tasks": [
                {
                    "name": _TASK,
                    "schedule": "3 HOURS",
                    "sql": "SELECT COUNT(*) FROM LOANS",
                    "warehouse": os.environ.get("SNOWFLAKE_WAREHOUSE", ""),
                }
            ],
        },
    }


def _task(conn: Any, database: str) -> Dict[str, Any]:
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(f'SHOW TASKS LIKE \'{_TASK}\' IN SCHEMA "{database}"."{_SCHEMA}"')
        columns = [column[0].lower() for column in cur.description]
        (row,) = cur.fetchall()
    return dict(zip(columns, row, strict=True))


def test_a_placed_task_applies_with_its_schedule_and_plans_again_with_no_change(
    tofu_project, live_db, sf_connection
) -> None:
    contract = _contract(live_db)
    actions = plan_actions(
        contract,
        os.environ.get("SNOWFLAKE_ACCOUNT", ""),
        os.environ.get("SNOWFLAKE_WAREHOUSE", ""),
        live_db,
        _SCHEMA,
    )
    assert any(a.get("op") == "sf.task.ensure" for a in actions), actions
    tofu_project.apply_ok(contract, actions=actions)
    task = _task(sf_connection, live_db)
    assert task["schedule"] == "180 MINUTE"
    assert task["warehouse"] == os.environ.get("SNOWFLAKE_WAREHOUSE")

    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert runner.change_summary(replan) == _NO_CHANGE


@pytest.fixture()
def shelf_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("TASKS")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def test_a_run_with_no_database_refuses_the_task_and_creates_nothing(
    shelf_db, sf_connection
) -> None:
    database, workdir = shelf_db
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract(database)))
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("SNOWFLAKE_DATABASE", "SNOWFLAKE_SCHEMA")
    }
    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "apply", "contract.fluid.yaml"]
        + ["--mode", "amend", "--yes"],
        cwd=str(workdir),
        env={**env, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )
    output = run.stdout + run.stderr
    assert run.returncode != 0, output[-3000:]
    assert f"orchestration.tasks[{_TASK}] has no database" in output, output[-3000:]
    assert "SNOWFLAKE_DATABASE and SNOWFLAKE_SCHEMA" in output, output[-3000:]
    # The task's database is the expose's: with no database, nothing holds a task either.
    assert not sf_exists(sf_connection, "DATABASES", database)
