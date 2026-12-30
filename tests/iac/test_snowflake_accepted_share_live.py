# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a ``valid_values`` rule with a share, just above and just below, on Snowflake.

A loan table holds ten values in ``BRANCH`` of which nine are allowed (90 %), one of them with a
quote, and two NULLs, which do not count. ``fluid test`` passes the rule with a threshold the
share meets and fails it with one it misses. The same rule, written as the dbt test
``fluid_accepted_share`` by ``fluid generate dbt-tests``, gives the same answers on
dbt-snowflake.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database is named from the run's live names and dropped in teardown. The dbt test needs a key
pair by path (``SNOWFLAKE_PRIVATE_KEY_PATH``) and a dbt with the Snowflake adapter.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Tuple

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
#: Ten values, nine of them allowed, and two NULLs.
_VALUES = ["NORTH"] * 5 + ["SOUTH"] * 3 + ["O'Brien", "WEST", None, None]
#: ``(operator, threshold, whether 9 of 10 meets it)``.
_CASES = [(">=", 0.89, True), (">=", 0.9, True), (">", 0.9, False), (">=", 0.91, False)]


def _literal(value: Any) -> str:
    return "NULL" if value is None else "'" + value.replace("'", "''") + "'"


def _rows_sql() -> str:
    return "\nunion all ".join(
        f"select {i}::number(38,0) as BOOK_ID, {_literal(v)}::varchar as BRANCH"
        for i, v in enumerate(_VALUES, 1)
    )


def _contract(database: str, operator: str, threshold: float) -> Dict[str, Any]:
    rule = {
        "id": "known_branch",
        "type": "valid_values",
        "selector": "BRANCH",
        "operator": operator,
        "threshold": threshold,
        "severity": "error",
        # Both readers take the list from here: the generated dbt test reads no column enum
        # with "|" between its values as a list.
        "description": "BRANCH valid values: NORTH, SOUTH, O'Brien.",
    }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_share",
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
                        {"name": "BRANCH", "type": "string"},
                    ],
                    "dq": {"rules": [rule]},
                },
            }
        ],
    }


def _write(workdir: Path, contract: Dict[str, Any]) -> None:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )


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


def test_live_fluid_test_counts_the_share_of_allowed_values(
    sf_connection, live_db, tmp_path: Path
) -> None:
    cur = sf_connection.cursor()
    cur.execute(f'CREATE DATABASE "{live_db}"')
    cur.execute(f'CREATE SCHEMA "{live_db}"."{_SCHEMA}"')
    cur.execute(f'CREATE TABLE "{live_db}"."{_SCHEMA}"."{_TABLE}" AS {_rows_sql()}')
    for operator, threshold, passes in _CASES:
        _write(tmp_path, _contract(live_db, operator, threshold))
        code, out = _fluid(tmp_path, "test", "contract.fluid.yaml")
        case = f"{operator} {threshold}: exit {code}: {out[-3000:]}"
        assert (code == 0) is passes, case
        assert ("1 of 10 values" in out) is not passes, case


def _dbt_project(workdir: Path, database: str) -> Path:
    project = workdir / "transform"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0.0"\nprofile: library\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    (project / "models" / "loans.sql").write_text(
        "{{ config(materialized='table') }}\n" + _rows_sql() + "\n", encoding="utf-8"
    )
    output = {
        "type": "snowflake",
        "account": "{{ env_var('SNOWFLAKE_ACCOUNT') }}",
        "user": "{{ env_var('SNOWFLAKE_USER') }}",
        "private_key_path": "{{ env_var('SNOWFLAKE_PRIVATE_KEY_PATH') }}",
        "private_key_passphrase": "{{ env_var('SNOWFLAKE_PRIVATE_KEY_PASSPHRASE', '') }}",
        "role": "{{ env_var('SNOWFLAKE_ROLE') }}",
        "warehouse": "{{ env_var('SNOWFLAKE_WAREHOUSE') }}",
        "database": database,
        "schema": _SCHEMA,
        "threads": 1,
    }
    profile = {"library": {"target": "live", "outputs": {"live": output}}}
    (project / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    return project


def _dbt(dbt: str, project: Path, command: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [dbt, command, "--project-dir", str(project), "--profiles-dir", str(project)],
        capture_output=True,
        text=True,
        check=False,
        cwd=project,
        timeout=600,
    )


def test_live_the_dbt_test_of_a_share_answers_as_fluid_test_does(
    sf_connection, live_db, tmp_path: Path
) -> None:
    pytest.importorskip("dbt.adapters.snowflake")
    dbt = os.environ.get("FLUID_TEST_DBT", "").strip() or shutil.which("dbt")
    if not dbt:
        pytest.skip("no dbt executable (set FLUID_TEST_DBT)")
    if not os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH"):
        pytest.skip("the dbt profile here signs in with a key pair (SNOWFLAKE_PRIVATE_KEY_PATH)")
    project = _dbt_project(tmp_path, live_db)
    cur = sf_connection.cursor()
    cur.execute(f'CREATE DATABASE "{live_db}"')
    built = _dbt(dbt, project, "run")
    assert built.returncode == 0, built.stdout[-4000:]

    for operator, threshold, passes in _CASES:
        _write(tmp_path, _contract(live_db, operator, threshold))
        code, out = _fluid(
            tmp_path,
            "generate",
            "dbt-tests",
            "contract.fluid.yaml",
            "-o",
            "transform/models/schema.yml",
        )
        assert code == 0, out[-3000:]
        assert (project / "macros" / "fluid" / "fluid_accepted_share.sql").is_file(), out[-3000:]
        results_file = project / "target" / "run_results.json"
        results_file.unlink(missing_ok=True)
        tested = _dbt(dbt, project, "test")
        results = json.loads(results_file.read_text(encoding="utf-8"))["results"]
        share = [r["status"] for r in results if "fluid_accepted_share" in r["unique_id"]]
        case = f"{operator} {threshold}: {tested.stdout[-4000:]}"
        assert share == ["pass" if passes else "fail"], case
        assert (tested.returncode == 0) is passes, case
