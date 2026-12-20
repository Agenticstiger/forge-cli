# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the dbt model forge generates for a Snowflake table fills the table the module declares.

The table is declared in its own database and schema under a name that is not the expose's id,
and the profile points dbt at another schema, as the build runner's does by default. The
generated project must build the declared table, and nothing named after the model. Runs only
with ``FLUID_IAC_LIVE_SNOWFLAKE=1``, a Snowflake account in the environment, and a dbt with the
Snowflake adapter (``FLUID_TEST_DBT`` names one); it creates one database and drops it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest
import yaml

from fluid_build.engines.dbt import DbtEngine
from tests._infrastructure import live_snowflake
from tests.iac._live_names import LiveNames

pytestmark = [pytest.mark.integration, pytest.mark.snowflake, pytest.mark.slow]

_SKIP = live_snowflake.skip_reason()

SCHEMA = "LENDING"
TABLE = "LOAN_EVENTS"
EXPOSE = "loans"


def _dbt() -> Optional[str]:
    configured = os.environ.get("FLUID_TEST_DBT", "").strip()
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which("dbt")
    if found:
        return found
    sibling = Path(sys.executable).parent / "dbt"
    return str(sibling) if sibling.is_file() else None


def _contract(database: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_v1",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "accessPolicy": {"grants": [{"principal": "role:LIBRARIAN", "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": EXPOSE,
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": SCHEMA, "table": TABLE},
                },
                "contract": {"schema": [{"name": "BOOK_ID", "type": "integer", "required": True}]},
            }
        ],
        "builds": [
            {
                "id": EXPOSE,
                "engine": "dbt-snowflake",
                "pattern": "embedded-logic",
                "outputs": [EXPOSE],
                "properties": {"sql": "SELECT 7 AS BOOK_ID"},
            }
        ],
    }


def _project(tmp_path: Path, contract: Dict[str, Any], database: str) -> Path:
    """The generated project, with the build runner's default profile: the account's settings,
    and schema PUBLIC, which is where dbt would build a model that pins nothing."""
    project = tmp_path / "dbt_project"
    files = DbtEngine().generate(contract, contract["builds"][0], output_dir=project)
    for rel_path, content in files.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    name = yaml.safe_load((project / "dbt_project.yml").read_text(encoding="utf-8"))["profile"]
    output = {
        "type": "snowflake",
        "account": "{{ env_var('SNOWFLAKE_ACCOUNT') }}",
        "user": "{{ env_var('SNOWFLAKE_USER') }}",
        "private_key_path": "{{ env_var('SNOWFLAKE_PRIVATE_KEY_PATH') }}",
        "private_key_passphrase": "{{ env_var('SNOWFLAKE_PRIVATE_KEY_PASSPHRASE', '') }}",
        "role": "{{ env_var('SNOWFLAKE_ROLE') }}",
        "warehouse": "{{ env_var('SNOWFLAKE_WAREHOUSE') }}",
        "database": database,
        "schema": "PUBLIC",
        "threads": 1,
    }
    profile = {name: {"target": "live", "outputs": {"live": output}}}
    (project / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    return project


def _dbt_run(dbt: str, project: Path, env: Dict[str, str]) -> "subprocess.CompletedProcess[str]":
    result = subprocess.run(
        [dbt, "run", "--project-dir", str(project), "--profiles-dir", str(project)],
        capture_output=True,
        text=True,
        check=False,
        cwd=project,
        timeout=600,
        env=env,
    )
    if "Could not find adapter type snowflake" in result.stdout + result.stderr:
        pytest.skip("dbt-snowflake not installed")
    return result


def _ready() -> Tuple[str, Dict[str, str]]:
    dbt = _dbt()
    if dbt is None:
        pytest.skip("no dbt executable (set FLUID_TEST_DBT)")
    env = dict(os.environ)
    if not env.get("SNOWFLAKE_PRIVATE_KEY_PATH"):
        pytest.skip("the dbt profile here signs in with a key pair (SNOWFLAKE_PRIVATE_KEY_PATH)")
    return dbt, env


@pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")
def test_the_generated_model_fills_the_declared_table(tmp_path: Path) -> None:
    dbt, env = _ready()
    database = LiveNames.for_this_process().snowflake_database("dbtnaming")
    project = _project(tmp_path, _contract(database), database)
    with live_snowflake.connection() as conn:
        conn.execute(f"CREATE DATABASE {database}")
        try:
            conn.execute(f"CREATE SCHEMA {database}.{SCHEMA}")
            conn.execute(f"CREATE TABLE {database}.{SCHEMA}.{TABLE} (BOOK_ID NUMBER(38,0))")
            result = _dbt_run(dbt, project, env)
            assert result.returncode == 0, f"dbt run failed:\n{result.stdout[-4000:]}"
            rows = conn.execute(f"SELECT BOOK_ID FROM {database}.{SCHEMA}.{TABLE}") or []
            assert [tuple(r) for r in rows] == [(7,)]
            stray = conn.execute(f"SHOW TABLES LIKE '{EXPOSE.upper()}' IN DATABASE {database}")
            assert list(stray or []) == []
        finally:
            conn.execute(f"DROP DATABASE IF EXISTS {database}")


@pytest.mark.skipif(_SKIP is not None, reason=_SKIP or "")
def test_a_schema_filled_in_as_another_object_stops_the_run_before_it_creates_anything(
    tmp_path: Path,
) -> None:
    """The schema is written as ``{{ env.NAME }}`` and the environment fills it in lower case.
    Generating the project cannot see the value; dbt stops when it parses the project, before it
    creates a schema or a table."""
    dbt, env = _ready()
    database = LiveNames.for_this_process().snowflake_database("dbtguard")
    contract = _contract(database)
    contract["exposes"][0]["binding"]["location"]["schema"] = "{{ env.FLUID_DBT_LIVE_SCHEMA }}"
    project = _project(tmp_path, contract, database)
    env["FLUID_DBT_LIVE_SCHEMA"] = "lending_guard"
    with live_snowflake.connection() as conn:
        conn.execute(f"CREATE DATABASE {database}")
        try:
            result = _dbt_run(dbt, project, env)
            output = result.stdout + result.stderr
            assert result.returncode != 0, output[-4000:]
            assert "The schema of model loans, as dbt fills it in" in output, output[-4000:]
            schemas = [str(row[1]) for row in conn.execute(f"SHOW SCHEMAS IN DATABASE {database}")]
            assert sorted(schemas) == ["INFORMATION_SCHEMA", "PUBLIC"]
            assert list(conn.execute(f"SHOW TABLES IN DATABASE {database}") or []) == []
        finally:
            conn.execute(f"DROP DATABASE IF EXISTS {database}")
