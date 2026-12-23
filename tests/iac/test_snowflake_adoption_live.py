# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: an apply that lost its state adopts the objects the module made, instead of failing
with "already exists", and the plan after it is ``+0 ~0 -0``.

Opt in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` and the ``SNOWFLAKE_*`` sign-in variables
(``tests/iac/_live_snowflake.py``); the run skips itself without them. Each case applies a
contract, deletes the local state files (a run on a new machine) and applies again. The row
access policy and the task are adopted in place: their ``created_on`` does not change. A view of
the ``views`` list is not adopted: the provider re-creates it (``CREATE OR REPLACE VIEW``) after an
import, and a tag or a row access policy set on it outside forge is dropped, so its apply stops
(``test_snowflake_brownfield_live.py``). Databases are named by the run's live prefix
(``LIVE_NAMES``) and dropped at the end. A warehouse, a stream, a masking policy, an external
volume and a Glue catalog integration are not adopted (``snowflake_adoption``), so none is run
here.
"""

from __future__ import annotations

import contextlib
import logging
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import data_dir, runner
from fluid_build.iac.importer import ImportBlock

from .conftest import (
    LIVE_NAMES,
    TofuProject,
    _drop_database,
    requires_governance_policies,
    sf_rows,
    snowflake_plugin,
    table_contract,
    task_action,
)
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan
from .test_snowflake_identifiers_live import _clean, _why

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_LOG = logging.getLogger("test.iac.snowflake.adoption")
_SCHEMA = "S1"
_CID = "library.adoption"


def _contract(database: str) -> Dict[str, Any]:
    contract = table_contract(database, _SCHEMA, "LOANS", cid=_CID)
    contract["security"] = {
        "policies": {
            "row_access": [
                {
                    "name": "BRANCH_ONLY",
                    "condition": "TRUE",
                    "signature": "(VAL VARCHAR) RETURNS BOOLEAN",
                }
            ]
        }
    }
    return contract


def _state_files(root: Path) -> List[Path]:
    return [p for p in root.rglob("terraform.tfstate*") if p.is_file()]


def _forget_state(root: Path) -> None:
    """Delete the local state, as a run on a new machine finds it."""
    for path in _state_files(root):
        path.unlink()
    assert not _state_files(root)


def _created_on(conn: Any, sql: str) -> Any:
    """``created_on`` of the first row ``sql`` (a ``SHOW``) returns, read by column name."""
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(sql)
        names = [str(column[0]).lower() for column in cur.description]
        rows = cur.fetchall()
    return dict(zip(names, rows[0], strict=True))["created_on"] if rows else None


def test_live_a_lost_state_reapply_adopts_the_row_access_policy_and_replans_clean(
    sf_connection: Any, tofu_env: Dict[str, str], tmp_path: Path
) -> None:
    requires_governance_policies(sf_connection)
    database = LIVE_NAMES.snowflake_database("ADOPT")
    contract = _contract(database)
    plan = _write_plan(tmp_path / "plan.json", contract)
    args = _apply_args(plan, tmp_path)
    show = f'SHOW ROW ACCESS POLICIES IN SCHEMA "{database}"."{_SCHEMA}"'
    try:
        assert engine.apply_via_opentofu(args, _LOG) == 0
        before = _created_on(sf_connection, show)
        assert before is not None, show

        _forget_state(tmp_path)
        # The objects exist and state does not: without adoption this fails "already exists".
        assert engine.apply_via_opentofu(args, _LOG) == 0

        assert _created_on(sf_connection, show) == before  # adopted in place, not re-created
        target = engine.resolve_state_target(args, contract, "snowflake")
        env = data_dir.env_for(target.workdir, tofu_env)
        _clean(runner.tofu_plan(str(target.workdir), env=env))
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def _policy_state(conn: Any, database: str, table: str) -> Any:
    """The row access policies of the schema and the ones ``table`` uses."""
    shown = sf_rows(conn, f'SHOW ROW ACCESS POLICIES IN SCHEMA "{database}"."{_SCHEMA}"')
    used = sf_rows(
        conn,
        "SELECT POLICY_NAME, TO_VARCHAR(REF_ARG_COLUMN_NAMES) FROM TABLE("
        f'"{database}".INFORMATION_SCHEMA.POLICY_REFERENCES('
        f"REF_ENTITY_NAME => '{database}.{_SCHEMA}.{table}', REF_ENTITY_DOMAIN => 'table'))",
    )
    return [[str(c) for c in row] for row in shown], [[str(c) for c in row] for row in used]


def test_live_a_policy_with_another_signature_that_a_table_uses_fails_with_the_hint(
    sf_connection: Any, tmp_path: Path
) -> None:
    """A policy of the declared name, made by hand with another signature and used by a table:
    the plan replaces it, the provider refuses (003531), the failure says how to go on, and the
    policy and the table's use of it are as they were. The contract does not declare that table:
    an apply that takes a policy off a declared table stops before it reaches the provider."""
    requires_governance_policies(sf_connection)
    database = LIVE_NAMES.snowflake_database("ADOPT")
    q = f'"{database}"."{_SCHEMA}"'
    base = table_contract(database, _SCHEMA, "LOANS", cid=_CID)
    try:
        first = tmp_path / "first"
        first.mkdir()
        args = _apply_args(_write_plan(first / "plan.json", base), first)
        assert engine.apply_via_opentofu(args, _LOG) == 0
        with contextlib.closing(sf_connection.cursor()) as cur:
            # Marked as this product's, so the run takes it over and reaches the replace.
            cur.execute(
                f'CREATE ROW ACCESS POLICY {q}."BRANCH_ONLY" AS (VAL NUMBER) RETURNS BOOLEAN -> TRUE '
                f"COMMENT = 'FLUID product: {_CID}'"
            )
            cur.execute(f'CREATE TABLE {q}."RETURNS" ("ID" NUMBER)')
            cur.execute(
                f'ALTER TABLE {q}."RETURNS" ADD ROW ACCESS POLICY {q}."BRANCH_ONLY" ON ("ID")'
            )
        before = _policy_state(sf_connection, database, "RETURNS")
        assert before[1], "the table does not use the policy"

        second = tmp_path / "second"
        second.mkdir()
        declared = _contract(database)  # BRANCH_ONLY with the signature (VAL VARCHAR)
        args = _apply_args(_write_plan(second / "plan.json", declared), second)
        with pytest.raises(CLIError) as failed:
            engine.apply_via_opentofu(args, _LOG)
        assert failed.value.event == "opentofu_apply_failed"
        hints = [
            x
            for x in failed.value.suggestions
            if "The policy BRANCH_ONLY cannot be dropped or replaced" in x
        ]
        assert hints, failed.value.suggestions
        assert _policy_state(sf_connection, database, "RETURNS") == before
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_a_task_is_imported_in_place_after_a_lost_state(
    tofu_project: TofuProject, live_db: str, sf_connection: Any
) -> None:
    """Tasks come from planned actions, so the module is driven directly: the plan after the
    import must hold the task's address as an import, never a create, replace or delete. The task
    sits in a schema the module creates, the only place a task is adopted; the tags the apply
    made are imported too, with their id completed from that schema as the engine does."""
    contract = table_contract(live_db, _SCHEMA, "LOANS", cid="library.adoption.task")
    actions: List[Dict[str, Any]] = [
        task_action(live_db, _SCHEMA, os.environ["SNOWFLAKE_WAREHOUSE"], name="NIGHTLY_TASK")
    ]
    show = f'SHOW TASKS LIKE \'NIGHTLY_TASK\' IN SCHEMA "{live_db}"."{_SCHEMA}"'
    tofu_project.apply_ok(contract, actions=actions)
    before = _created_on(sf_connection, show)
    assert before is not None, "the task was not created"

    for path in Path(tofu_project.workdir).glob("terraform.tfstate*"):
        path.unlink()
    assert tofu_project.state() == []
    schema_path = f'"{live_db}"."{_SCHEMA}"'
    blocks = [
        ImportBlock(to=b.to, id=b.id.replace("{}", schema_path)) if b.id_from else b
        for b in snowflake_plugin().discover_imports(contract, actions)
    ]
    (address,) = [b.to for b in blocks if b.to.startswith("snowflake_task.")]

    tofu_project.emit(contract, actions=actions, imports=blocks)
    init = tofu_project.init()
    assert init.ok, _why(init)
    adopting = tofu_project.plan()
    assert adopting.ok, _why(adopting)
    seen = [
        str((event.get("change") or {}).get("action"))
        for event in adopting.events
        if event.get("type") == "planned_change"
        and ((event.get("change") or {}).get("resource") or {}).get("addr") == address
    ]
    assert seen, f"no planned change for {address}"
    assert not {"create", "replace", "delete"} & set(seen), seen
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    assert _created_on(sf_connection, show) == before  # adopted in place, not re-created

    tofu_project.emit(contract, actions=actions)
    _clean(tofu_project.plan())
