# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a database is adopted by the import id the module builds, and a lower-case name round-trips.

Opt in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and the ``SNOWFLAKE_*`` sign-in variables
(``tests/iac/_live_snowflake.py``); the run skips itself without them. Each database is named
by the run's live prefix (``LIVE_NAMES``), so the sweep that closes the session finds what a
failed test leaves.
"""

from __future__ import annotations

import contextlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import data_dir, runner
from fluid_build.iac.providers import snowflake_identifiers

from .conftest import LIVE_NAMES, TofuProject, _drop_database, sf_rows, snowflake_plugin
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]


def _contract(database: str, table: str) -> Dict[str, Any]:
    return {
        "id": "library.loans.identifierlive",
        "name": "Library Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": "S1", "table": table},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


def _summary(result: Any) -> Dict[str, int]:
    for line in (result.stdout or "").splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("type") == "change_summary":
                return obj["changes"]
    return {}


def _why(result: Any) -> str:
    found = []
    for line in ((result.stdout or "") + "\n" + (result.stderr or "")).splitlines():
        with contextlib.suppress(ValueError):
            obj = json.loads(line)
            if obj.get("@level") == "error":
                diagnostic = obj.get("diagnostic") or {}
                found.append(f"{diagnostic.get('summary')}: {diagnostic.get('detail')}")
    return " | ".join(found) or (result.stderr or "")[-400:]


def _clean(plan: Any) -> None:
    assert plan.ok, _why(plan)
    changes = _summary(plan)
    assert (changes.get("add"), changes.get("change"), changes.get("remove")) == (0, 0, 0), changes


_LOG = logging.getLogger("test.iac.snowflake.identifiers")


def _forget_state(root: Path) -> None:
    """Delete the local state, as a run on a new machine finds it."""
    for path in root.rglob("terraform.tfstate*"):
        if path.is_file():
            path.unlink()
    assert not [p for p in root.rglob("terraform.tfstate*") if p.is_file()]


@pytest.mark.parametrize("form", ["upper", "lower", "dotted"])
def test_live_a_database_is_adopted_by_the_import_id_the_module_builds(
    form: str, sf_connection: Any, tofu_env: Dict[str, str], tmp_path: Path
) -> None:
    """An apply that lost its state adopts the database the module made, whatever its name:
    upper case, lower case, or one with a dot. The id ``discover_imports`` builds must be
    the one the provider reads back as that database, and the plan after is ``+0 ~0 -0``."""
    base = LIVE_NAMES.snowflake_database("IDENT")
    database = {"upper": base, "lower": base.lower(), "dotted": base.lower() + ".x"}[form]
    contract = _contract(database, "LOANS")
    args = _apply_args(_write_plan(tmp_path / "plan.json", contract), tmp_path)
    try:
        assert engine.apply_via_opentofu(args, _LOG) == 0
        _forget_state(tmp_path)
        # The objects exist and state does not: without adoption this fails "already exists".
        assert engine.apply_via_opentofu(args, _LOG) == 0
        target = engine.resolve_state_target(args, contract, "snowflake")
        _clean(
            runner.tofu_plan(str(target.workdir), env=data_dir.env_for(target.workdir, tofu_env))
        )
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_a_lower_case_table_is_created_quoted_noted_and_replans_clean(
    tofu_project: TofuProject, sf_connection: Any
) -> None:
    database = LIVE_NAMES.snowflake_database("IDENT")
    contract = _contract(database, "gym_visits")
    try:
        notices = snowflake_plugin().plan_notices(contract)
        assert [line for line in notices if "the table name is" in line and "lower-case" in line]
        assert not [line for line in notices if "gym_visits" in line]
        assert snowflake_identifiers.lower_case_name_notices(contract) == notices

        tofu_project.apply_ok(contract)
        names: List[str] = [
            str(row[1])
            for row in sf_rows(sf_connection, f'SHOW TABLES IN SCHEMA "{database}"."S1"')
        ]
        assert names == ["gym_visits"]  # the quoted, lower-case object

        tofu_project.emit(contract)
        _clean(tofu_project.plan())
    finally:
        with contextlib.suppress(Exception):
            tofu_project.destroy()
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)
