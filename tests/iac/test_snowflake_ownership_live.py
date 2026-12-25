# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: an object forge did not make for a product is taken over only when asked.

A database, a schema and a table the first product made carry its marker in their comment. A
second product that names them is refused, and the objects stay as they were. Objects made by
hand are refused too, with the statements that mark them; once those have run, the apply
re-attaches them, and with ``--adopt-tables`` it takes them over in place. The same flow runs
with ``tofu`` faked in ``test_snowflake_ownership_engine.py``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import data_dir, runner

from .conftest import LIVE_NAMES, _drop_database, policy_name, sf_rows, table_contract
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan
from .test_snowflake_identifiers_live import _clean

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_LOG = logging.getLogger("test.iac.snowflake.ownership")
_SCHEMA = "S1"
_FIRST = "library.first"
_SECOND = "library.second"


def _row(conn: Any, sql: str) -> Dict[str, Any]:
    """The first row ``sql`` (a ``SHOW``) returns, by lower-case column name."""
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(sql)
        names = [str(column[0]).lower() for column in cur.description]
        rows = cur.fetchall()
    assert rows, sql
    return dict(zip(names, rows[0], strict=True))


def _objects(conn: Any, database: str) -> Dict[str, Dict[str, Any]]:
    """The ``created_on`` and the comment of the database, the schema and the table."""
    shown = {
        "database": f"SHOW DATABASES LIKE '{database}'",
        "schema": f"SHOW SCHEMAS LIKE '{_SCHEMA}' IN DATABASE \"{database}\"",
        "table": f'SHOW TABLES LIKE \'LOANS\' IN SCHEMA "{database}"."{_SCHEMA}"',
    }
    return {
        kind: {
            key: value for key, value in _row(conn, sql).items() if key in ("created_on", "comment")
        }
        for kind, sql in shown.items()
    }


def _made_by_hand(conn: Any, database: str) -> None:
    for statement in (
        f"CREATE DATABASE \"{database}\" COMMENT = 'made by hand'",
        f'CREATE SCHEMA "{database}"."{_SCHEMA}" COMMENT = \'made by hand\'',
        f'CREATE TABLE "{database}"."{_SCHEMA}"."LOANS" (ID NUMBER NOT NULL, LABEL VARCHAR, '
        "AMOUNT NUMBER(12,2), CREATED_AT TIMESTAMP_NTZ) COMMENT = 'made by hand'",
    ):
        sf_rows(conn, statement)


def _run(contract: Dict[str, Any], root: Path, **over: Any) -> Any:
    plan = _write_plan(root / "plan.json", contract)
    return _apply_args(plan, root, **over)


def _resources_in_state(root: Path) -> List[str]:
    """The resources the local state under ``root`` holds, as ``type.name``."""
    found: List[str] = []
    for path in root.rglob("terraform.tfstate"):
        state = json.loads(path.read_text(encoding="utf-8"))
        found += [f"{r.get('type')}.{r.get('name')}" for r in state.get("resources") or []]
    return found


def _statements(error: CLIError) -> List[str]:
    """The ``ALTER`` statements the refusal prints, as it prints them."""
    found = []
    for line in error.context["remediation"]:
        match = re.search(r": (ALTER [A-Z ]+ .+)$", line)
        if match:
            found.append(match.group(1))
    return found


def test_live_a_second_product_is_refused_the_objects_of_the_first_and_changes_none(
    sf_connection: Any, tmp_path: Path
) -> None:
    database = LIVE_NAMES.snowflake_database("OWN1")
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    try:
        assert (
            engine.apply_via_opentofu(
                _run(table_contract(database, _SCHEMA, "LOANS", cid=_FIRST), first), _LOG
            )
            == 0
        )
        before = _objects(sf_connection, database)
        for kind in ("database", "schema", "table"):
            assert before[kind]["comment"].startswith(f"FLUID product: {_FIRST}"), kind

        other = table_contract(database, _SCHEMA, "LOANS", cid=_SECOND)
        with pytest.raises(CLIError) as raised:
            engine.apply_via_opentofu(_run(other, second), _LOG)

        error = raised.value
        assert error.event == "table_adoption_requires_flag"
        assert len(error.context["tables"]) == 3
        assert _objects(sf_connection, database) == before
        assert _resources_in_state(second) == []
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_the_statements_the_refusal_prints_let_the_apply_re_attach_the_objects(
    sf_connection: Any, tofu_env: Dict[str, str], tmp_path: Path
) -> None:
    database = LIVE_NAMES.snowflake_database("OWN2")
    contract = table_contract(database, _SCHEMA, "LOANS", cid=_SECOND)
    args = _run(contract, tmp_path)
    try:
        _made_by_hand(sf_connection, database)
        before = _objects(sf_connection, database)

        with pytest.raises(CLIError) as raised:
            engine.apply_via_opentofu(args, _LOG)
        statements = _statements(raised.value)
        assert len(statements) == 3
        assert _objects(sf_connection, database) == before

        for statement in statements:
            sf_rows(sf_connection, statement)
        marked = _objects(sf_connection, database)
        for kind in ("database", "schema", "table"):
            assert marked[kind]["comment"] == f"FLUID product: {_SECOND}", kind

        assert engine.apply_via_opentofu(args, _LOG) == 0
        after = _objects(sf_connection, database)
        for kind in ("database", "schema", "table"):
            assert after[kind]["created_on"] == before[kind]["created_on"], kind  # in place
        target = engine.resolve_state_target(args, contract, "snowflake")
        env = data_dir.env_for(target.workdir, tofu_env)
        _clean(runner.tofu_plan(str(target.workdir), env=env))
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_with_the_flag_objects_nobody_marked_are_adopted_in_place_and_a_table_takes_the_marker(
    sf_connection: Any, tofu_env: Dict[str, str], tmp_path: Path
) -> None:
    database = LIVE_NAMES.snowflake_database("OWN3")
    contract = table_contract(database, _SCHEMA, "LOANS", cid=_SECOND)
    args = _run(contract, tmp_path, adopt_tables=True)
    try:
        _made_by_hand(sf_connection, database)
        before = _objects(sf_connection, database)

        assert engine.apply_via_opentofu(args, _LOG) == 0

        after = _objects(sf_connection, database)
        for kind in ("database", "schema", "table"):
            assert after[kind]["created_on"] == before[kind]["created_on"], kind  # in place
        # forge sets the comment of a table it manages, and leaves that of a database or a schema
        # that exists as it is: the statements the refusal prints mark those.
        assert after["table"]["comment"].startswith(f"FLUID product: {_SECOND}")
        assert after["database"]["comment"] == "made by hand"
        assert after["schema"]["comment"] == "made by hand"
        target = engine.resolve_state_target(args, contract, "snowflake")
        env = data_dir.env_for(target.workdir, tofu_env)
        _clean(runner.tofu_plan(str(target.workdir), env=env))
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_a_first_apply_with_the_flag_creates_what_does_not_exist_yet(
    sf_connection: Any, tofu_env: Dict[str, str], tmp_path: Path
) -> None:
    """The flag makes a look-up strict: an import that fails for any reason but "no such
    object" stops the run. Nothing exists here, so each look-up must read as absent."""
    database = LIVE_NAMES.snowflake_database("OWN4")
    contract = table_contract(database, _SCHEMA, "LOANS", cid=_SECOND)
    args = _run(contract, tmp_path, adopt_tables=True)
    try:
        assert engine.apply_via_opentofu(args, _LOG) == 0

        made = _objects(sf_connection, database)
        for kind in ("database", "schema", "table"):
            assert made[kind]["comment"].startswith(f"FLUID product: {_SECOND}"), kind
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


def test_live_a_table_and_a_view_this_product_made_are_re_attached_after_a_lost_state(
    sf_connection: Any, tofu_env: Dict[str, str], tmp_path: Path
) -> None:
    database = LIVE_NAMES.snowflake_database("OWN5")
    contract = table_contract(database, _SCHEMA, "LOANS", cid=_FIRST)
    contract["exposes"].append(
        {
            "exposeId": "v",
            "binding": {
                "platform": "snowflake",
                "format": "snowflake_view",
                "location": {
                    "database": database,
                    "schema": _SCHEMA,
                    "view": "LOANS_V",
                    "statement": "SELECT 1 AS LOAN_ID",
                },
            },
            "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
        }
    )
    args = _run(contract, tmp_path)
    show_view = f'SHOW VIEWS LIKE \'LOANS_V\' IN SCHEMA "{database}"."{_SCHEMA}"'
    try:
        assert engine.apply_via_opentofu(args, _LOG) == 0
        before = _objects(sf_connection, database)
        view = _row(sf_connection, show_view)
        assert view["comment"].startswith(f"FLUID product: {_FIRST}")

        for path in tmp_path.rglob("terraform.tfstate*"):
            path.unlink()
        # The objects exist and the state does not: they carry the marker, so no flag is needed.
        assert engine.apply_via_opentofu(args, _LOG) == 0

        assert _objects(sf_connection, database) == before
        # The provider creates a view again after an import, so only the comment is checked.
        assert _row(sf_connection, show_view)["comment"].startswith(f"FLUID product: {_FIRST}")
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)


#: A task graph: a scheduled root and two tasks that run after it.
_ROOT = "NIGHTLY"
_TASKS = (_ROOT, "REPORT", "CLEANUP")


def _marked_objects(conn: Any, database: str, policy: str) -> Dict[str, Dict[str, Any]]:
    """The ``created_on``, comment and (for a task) state of the tasks and the row access
    policy, by name."""
    where = f'IN SCHEMA "{database}"."{_SCHEMA}"'
    found = {}
    for name in _TASKS:
        task = _row(conn, f"SHOW TASKS LIKE '{name}' {where}")
        found[name] = {key: task[key] for key in ("created_on", "comment", "state")}
    row = _row(conn, f"SHOW ROW ACCESS POLICIES LIKE '{policy}' {where}")
    found[policy] = {key: row[key] for key in ("created_on", "comment")}
    return found


def _made_once(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]]) -> None:
    """Each object of ``after`` is the one of ``before``, marked, and each task runs."""
    for name, shown in after.items():
        assert shown["created_on"] == before[name]["created_on"], name
        assert shown["comment"] == f"FLUID product: {_FIRST}", name
        assert shown.get("state", "started") == "started", name


def test_live_the_marker_is_written_in_place_on_a_task_graph_and_a_row_access_policy(
    sf_connection: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first apply with ``--adopt-tables`` creates the tasks and the policy, which are not
    there yet. Tasks and a policy the state holds without a comment get the marker by an update:
    none is created again, and the graph goes on running, its root and the tasks after it."""
    database = LIVE_NAMES.snowflake_database("OWN6")
    monkeypatch.setenv("SNOWFLAKE_DATABASE", database)
    monkeypatch.setenv("SNOWFLAKE_SCHEMA", _SCHEMA)
    path = f'"{database}"."{_SCHEMA}"'
    contract = table_contract(database, _SCHEMA, "LOANS", cid=_FIRST)
    task = {"sql": "SELECT 1", "warehouse": os.environ.get("SNOWFLAKE_WAREHOUSE", "")}
    after = {"after": [f"{database}.{_SCHEMA}.{_ROOT}"]}
    contract["orchestration"] = {
        "engine": "none",
        "tasks": [
            {"name": name, **task, **({"schedule": "3 HOURS"} if name == _ROOT else after)}
            for name in reversed(_TASKS)
        ],
    }
    (expose,) = contract["exposes"]
    expose["binding"]["principals"] = {"group:volunteers": "PUBLIC"}
    where = "LABEL = 'NORTH'"
    expose["policy"] = {
        "authz": {"rowFilters": [{"principal": "group:volunteers", "where": where}]}
    }
    policy = policy_name(contract)
    try:
        assert engine.apply_via_opentofu(_run(contract, tmp_path, adopt_tables=True), _LOG) == 0
        made = _marked_objects(sf_connection, database, policy)
        _made_once(made, made)

        # As a release before the marker left them: no comment, and the graph running.
        for name in _TASKS:
            sf_rows(sf_connection, f'ALTER TASK {path}."{name}" SUSPEND')
            sf_rows(sf_connection, f'ALTER TASK {path}."{name}" UNSET COMMENT')
        sf_rows(sf_connection, f"SELECT SYSTEM$TASK_DEPENDENTS_ENABLE('{path}.\"{_ROOT}\"')")
        sf_rows(sf_connection, f'ALTER ROW ACCESS POLICY {path}."{policy}" UNSET COMMENT')
        bare = _marked_objects(sf_connection, database, policy)
        assert {shown.get("state", "started") for shown in bare.values()} == {"started"}
        assert not any(shown["comment"] for shown in bare.values())

        assert engine.apply_via_opentofu(_run(contract, tmp_path), _LOG) == 0
        _made_once(made, _marked_objects(sf_connection, database, policy))

        # With the state lost, the marker read back on import re-attaches them, without the flag.
        for state in tmp_path.rglob("terraform.tfstate*"):
            state.unlink()
        assert engine.apply_via_opentofu(_run(contract, tmp_path), _LOG) == 0
        _made_once(made, _marked_objects(sf_connection, database, policy))
    finally:
        with contextlib.suppress(Exception):
            _drop_database(sf_connection, database)
