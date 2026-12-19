# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the plan-time guard for a table the module created earlier with lower case columns.

The module writes a plain column name in upper case. A library's loan table that an earlier
module created with quoted lower case columns, and that no build has recreated, would lose its
mask half way through the apply, so the plan is refused and prints the ``ALTER TABLE ... RENAME
COLUMN`` statements. The old state is made by running the emitter as it was before the change
(``snowflake_column_name`` is the identity for one emit, see :func:`_pre_change_module`), then
applying the module as it is now.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database and the roles are named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import copy
import json
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest import mock

import pytest
import yaml

from fluid_build.attribution import keys
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac.providers import (
    snowflake,
    snowflake_columns,
    snowflake_governance,
    snowflake_tags,
)

from .conftest import sf_rows
from .test_iac_snowflake_apply_engine import _apply_args, _write_plan
from .test_snowflake_column_tags_after_build_live import _column_tags
from .test_snowflake_column_tags_live import _summary, _why
from .test_snowflake_governance_after_build_live import (  # noqa: F401  (library_roles is a fixture)
    _SCHEMA,
    _TABLE,
    _created_on,
    _fluid,
    _quoted,
    library_roles,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_LOWER = ("book_id", "branch", "member_email")
_UPPER = ("BOOK_ID", "BRANCH", "MEMBER_EMAIL")
#: The tags the contract below puts on its columns (names as Snowflake reports them).
_COLUMN_TAGS = {
    ("BRANCH", "FLUID_SENSITIVITY"): "internal",
    ("MEMBER_EMAIL", "FLUID_SENSITIVITY"): "pii",
}
_ALTER = re.compile(r'ALTER (?:ICEBERG )?TABLE [^\n]*? RENAME COLUMN "[^"\n]+" TO [^\s;]+;')


def _contract(
    database: str,
    roles: Dict[str, str],
    *,
    names: Tuple[str, str, str] = _LOWER,
    build: Optional[Dict[str, Any]] = None,
    row_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """A library's loan table: a mask on the member's email, a row filter on the branch, a role
    that reads it and tags on its columns."""
    book, branch, email = names
    runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_guarded",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "labels": {"circulation": "lending"},
        "accessPolicy": {
            "grants": [
                {"principal": f"role:{roles['READ']}", "permissions": ["read"]},
                {"principal": f"role:{roles['CATALOG']}", "permissions": ["read"]},
            ]
        },
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
                },
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": f"role:{roles['READ']}",
                                "columns": [email],
                                "access": "mask",
                                "mask": "last_four",
                            }
                        ],
                        "rowFilters": [
                            {
                                "principal": f"role:{roles['CATALOG']}",
                                "where": row_filter or f"{branch} = 'NORTH'",
                            }
                        ],
                    }
                },
                "contract": {
                    "schema": [
                        {"name": book, "type": "integer", "required": True},
                        {"name": branch, "type": "string", "sensitivity": "internal"},
                        {"name": email, "type": "string", "sensitivity": "pii"},
                    ]
                },
            }
        ],
    }
    if build is not None:
        contract["builds"] = [{"id": "rebuild", **build, "execution": {"runtime": runtime}}]
    return contract


@contextlib.contextmanager
def _pre_change_module() -> Iterator[None]:
    """The emitter as it was before columns were named in upper case: every column keeps the
    spelling the contract gives it, and the mask attachments sit at the old addresses."""
    with contextlib.ExitStack() as stack:
        for module in (snowflake, snowflake_governance, snowflake_columns, snowflake_tags):
            stack.enter_context(
                mock.patch.object(module, "snowflake_column_name", lambda name: name)
            )
        # The parent also numbered a row policy's arguments in the alphabetical order of the names.
        stack.enter_context(
            mock.patch.object(snowflake_governance, "provider_set_order_key", lambda name: name)
        )
        yield


def _apply_old(project: Any, contract: Dict[str, Any]) -> None:
    """Create the state an earlier module left: lower case columns, the masks and tags on them."""
    with keys.use_environment("prod"), _pre_change_module():
        project.emit(contract)
    _init_plan_apply(project)


def _emit_new(project: Any, contract: Dict[str, Any]) -> None:
    with keys.use_environment("prod"):
        project.emit(contract)


def _init_plan_apply(project: Any) -> None:
    init = project.init()
    assert init.ok, _why(init)
    plan = project.plan()
    assert plan.ok, _why(plan)
    applied = project.apply()
    assert applied.ok, _why(applied)


def _columns(conn: Any, database: str) -> List[str]:
    rows = sf_rows(
        conn,
        f"SELECT COLUMN_NAME FROM {_quoted(database)}.INFORMATION_SCHEMA.COLUMNS "
        f"WHERE TABLE_SCHEMA = '{_SCHEMA}' AND TABLE_NAME = '{_TABLE}' ORDER BY ORDINAL_POSITION",
    )
    return [str(r[0]) for r in rows]


def _policy_references(conn: Any, database: str) -> List[Tuple[str, str, str]]:
    """``(kind, policy, column)`` of every policy on the loan table: the column of a masking
    policy, the list of columns a row access policy reads."""
    rows = sf_rows(
        conn,
        "SELECT POLICY_KIND, POLICY_NAME, COALESCE(REF_COLUMN_NAME, TO_VARCHAR(REF_ARG_COLUMN_NAMES)) "
        "FROM TABLE("
        f"{_quoted(database)}.INFORMATION_SCHEMA.POLICY_REFERENCES("
        f"REF_ENTITY_NAME => '{database}.{_SCHEMA}.{_TABLE}', REF_ENTITY_DOMAIN => 'table'))",
    )
    return sorted((str(r[0]), str(r[1]), str(r[2])) for r in rows)


def _assert_governed_in_upper_case(conn: Any, database: str) -> None:
    refs = _policy_references(conn, database)
    masks = [r for r in refs if r[0] == "MASKING_POLICY"]
    rows = [r for r in refs if r[0] == "ROW_ACCESS_POLICY"]
    assert [r[2] for r in masks] == ["MEMBER_EMAIL"], refs
    assert len(rows) == 1 and "BRANCH" in rows[0][2], refs
    assert _COLUMN_TAGS.items() <= _column_tags(conn.cursor(), database).items()


def _assert_replans_clean(project: Any) -> None:
    plan = project.plan()
    assert plan.ok, _why(plan)
    changes = _summary(plan)
    assert (changes["add"], changes["change"], changes["remove"]) == (0, 0, 0), changes


def _alter_statements(text: str) -> List[str]:
    found = list(dict.fromkeys(_ALTER.findall(text)))
    assert found, text[-1500:]
    return found


def _printed_statements(table: str, names: Tuple[str, ...]) -> List[str]:
    return [f'ALTER TABLE {table} RENAME COLUMN "{n}" TO "{n.upper()}";' for n in names]


def _unquoted_table(database: str) -> str:
    return f"{_quoted(database)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"


def _unquoted_build_sql(database: str) -> str:
    return (
        f"CREATE OR REPLACE TABLE {_unquoted_table(database)} "
        "(BOOK_ID NUMBER(38,0) NOT NULL, BRANCH VARCHAR, MEMBER_EMAIL VARCHAR) AS "
        "SELECT 1, 'NORTH', 'ada@library.test' UNION ALL SELECT 2, 'SOUTH', 'bea@library.test'"
    )


# ---------------------------------------------------------------------------- (a) never rebuilt


def test_live_a_table_never_rebuilt_is_refused_with_the_statements_and_nothing_changes(
    tofu_project, live_db, sf_connection, library_roles  # noqa: F811
) -> None:
    contract = _contract(live_db, library_roles)
    _apply_old(tofu_project, contract)
    assert _columns(sf_connection, live_db) == list(_LOWER)
    refs_before = _policy_references(sf_connection, live_db)
    assert [r[2] for r in refs_before if r[0] == "MASKING_POLICY"] == ["member_email"]
    tags_before = _column_tags(sf_connection.cursor(), live_db)

    # The module as it is now: the plan is refused, and so is the apply.
    _emit_new(tofu_project, contract)
    assert tofu_project.init().ok
    plan = tofu_project.plan()
    assert not plan.ok
    refusal = _why(plan)
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    for statement in _printed_statements(table, _LOWER):
        assert statement in refusal, refusal
    assert "never renames a column" in refusal
    assert not tofu_project.apply().ok

    # Nothing changed: the mask is still on member_email, the row policy and the columns stay.
    assert _policy_references(sf_connection, live_db) == refs_before
    assert _columns(sf_connection, live_db) == list(_LOWER)
    assert _column_tags(sf_connection.cursor(), live_db) == tags_before

    # The owner runs the printed statements, once. The apply then succeeds and re-plans clean,
    # with the guard's depends_on in place.
    cur = sf_connection.cursor()
    for statement in _alter_statements(refusal):
        cur.execute(statement)
    assert _columns(sf_connection, live_db) == list(_UPPER)
    planned = tofu_project.plan()  # the refused plan was never saved: plan again, then apply it
    assert planned.ok, _why(planned)
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    _assert_governed_in_upper_case(sf_connection, live_db)
    _assert_replans_clean(tofu_project)


def test_live_the_apply_engine_stops_at_the_guard_with_one_refusal_that_holds_the_statements(
    live_db, sf_connection, library_roles, tmp_path: Path  # noqa: F811
) -> None:
    """Through the engine ``fluid apply`` runs: the plan stops at the guard, and the error is the
    plugin's one refusal with the statements to run, not tofu's frame of error text."""
    log = logging.getLogger("test.iac.snowflake.column_guard")
    args = _apply_args(
        _write_plan(tmp_path / "plan.json", _contract(live_db, library_roles)), tmp_path
    )
    with _pre_change_module():
        assert engine.apply_via_opentofu(args, log) == 0
    assert _columns(sf_connection, live_db) == list(_LOWER)

    with pytest.raises(CLIError) as failed:
        engine.apply_via_opentofu(args, log)
    refusal = failed.value
    assert refusal.event == "opentofu_plan_failed"
    assert refusal.context["kind"] == "snowflake-column-guard"
    said = refusal.context["error"]
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    assert said.startswith(f"{table} holds columns the module now writes in upper case"), said
    assert said.endswith("The module never renames a column. Nothing was applied."), said
    assert "postcondition" not in said
    assert sorted(refusal.suggestions[1:]) == sorted(_printed_statements(table, _LOWER))
    assert "run the apply again" in refusal.suggestions[0]
    assert _columns(sf_connection, live_db) == list(_LOWER)


# ---------------------------------------------------------------------------- (b) rebuilt


def test_live_a_table_a_build_recreated_in_upper_case_needs_no_rename(
    tofu_project, live_db, sf_connection, library_roles  # noqa: F811
) -> None:
    contract = _contract(live_db, library_roles)
    _apply_old(tofu_project, contract)
    # An unquoted build recreates the table: Snowflake drops every policy and tag it carried.
    sf_rows(sf_connection, _unquoted_build_sql(live_db))
    assert _columns(sf_connection, live_db) == list(_UPPER)
    assert _policy_references(sf_connection, live_db) == []

    _emit_new(tofu_project, contract)
    assert tofu_project.init().ok
    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    _assert_governed_in_upper_case(sf_connection, live_db)
    _assert_replans_clean(tofu_project)


# ---------------------------------------------------------------------------- fresh


def test_live_a_fresh_deployment_survives_an_unquoted_build_without_mentioning_the_guard(
    sf_connection, live_db, library_roles, tmp_path: Path  # noqa: F811
) -> None:
    build = {
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": _unquoted_build_sql(live_db)},
    }
    contract = _contract(live_db, library_roles, build=build)
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    first = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    for word in ("RENAME COLUMN", "never renames", "columns_guard"):
        assert word not in first
    cur = sf_connection.cursor()
    assert _columns(sf_connection, live_db) == list(_UPPER)
    created = _created_on(cur, live_db)

    built = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _created_on(cur, live_db) != created, "the build did not recreate the table"
    assert "applying them again" in built
    _assert_governed_in_upper_case(sf_connection, live_db)
    replan = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]


# ---------------------------------------------------------------------------- hand-run


def test_live_a_hand_run_plan_of_a_generated_module_is_stopped_with_the_statements(
    tofu_project, live_db, sf_connection, library_roles, tmp_path: Path  # noqa: F811
) -> None:
    """The guard is in the module, so ``fluid`` is not involved after ``generate iac``."""
    contract = _contract(live_db, library_roles)
    _apply_old(tofu_project, contract)

    source = tmp_path / "source"
    source.mkdir()
    (source / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    generated = source / "generated"
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "generate", "iac", "contract.fluid.yaml"]
        + ["--out", str(generated)],
        cwd=source,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-3000:]
    # Put the generated module over the old state's workdir and run tofu by hand.
    for item in generated.iterdir():
        if item.is_file():
            shutil.copy(item, tofu_project.workdir / item.name)
    assert tofu_project.init().ok
    plan = tofu_project.plan()
    assert not plan.ok
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    for statement in _printed_statements(table, _LOWER):
        assert statement in _why(plan), _why(plan)
    assert _columns(sf_connection, live_db) == list(_LOWER)


# ---------------------------------------------------------------------------- row policy order


def test_live_a_row_filter_on_columns_written_in_mixed_order_replans_clean(
    tofu_project, live_db, sf_connection, library_roles  # noqa: F811
) -> None:
    """``Branch`` sorts before ``book_id`` as declared and after it once written in upper case.
    The module writes the row access policy's ``on`` list in the declared names' sorted order;
    the provider keeps a set, so the re-plan shows whether that order plans a one-time change."""
    names = ("book_id", "Branch", "member_email")
    contract = _contract(
        live_db,
        library_roles,
        names=names,
        row_filter="Branch = 'NORTH' AND book_id > 0",
    )
    with keys.use_environment("prod"):
        tofu_project.emit(copy.deepcopy(contract))
    _init_plan_apply(tofu_project)
    assert _columns(sf_connection, live_db) == list(_UPPER)
    rows = [r for r in _policy_references(sf_connection, live_db) if r[0] == "ROW_ACCESS_POLICY"]
    assert len(rows) == 1 and "BRANCH" in rows[0][2] and "BOOK_ID" in rows[0][2], rows
    _assert_replans_clean(tofu_project)
    # A second apply of the same module changes nothing either.
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    _assert_replans_clean(tofu_project)


def _row_policies(conn: Any, database: str) -> List[Tuple[str, List[str]]]:
    """``(policy name, argument columns)`` of every row access policy on the loan table."""
    rows = sf_rows(
        conn,
        "SELECT POLICY_NAME, REF_ARG_COLUMN_NAMES FROM TABLE("
        f"{_quoted(database)}.INFORMATION_SCHEMA.POLICY_REFERENCES("
        f"REF_ENTITY_NAME => '{database}.{_SCHEMA}.{_TABLE}', REF_ENTITY_DOMAIN => 'table')) "
        "WHERE POLICY_KIND = 'ROW_ACCESS_POLICY'",
    )
    found = []
    for name, columns in rows:
        listed = json.loads(columns) if isinstance(columns, str) else list(columns)
        found.append((str(name), [str(c).strip('"') for c in listed]))
    return sorted(found)


def test_live_a_row_filter_on_columns_in_the_providers_order_applies(
    tofu_project, live_db, sf_connection, library_roles  # noqa: F811
) -> None:
    """The provider lists a table's ``on`` set in the hash order of the names (``USER_ID`` before
    ``USERNAME``), and a policy's arguments are positional with that list. The module numbers its
    arguments in the same order, so the number argument reads ``user_id`` and the apply works."""
    contract = _contract(
        live_db,
        library_roles,
        names=("user_id", "username", "MEMBER_EMAIL"),
        row_filter="user_id > 0 AND username <> ''",
    )
    contract["exposes"][0]["policy"]["authz"]["columnRestrictions"] = []
    _emit_new(tofu_project, contract)
    assert tofu_project.init().ok
    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)

    ((_name, columns),) = _row_policies(sf_connection, live_db)
    assert columns == ["USER_ID", "USERNAME"]
    _assert_replans_clean(tofu_project)


def test_live_an_upgrade_replaces_a_row_policy_that_bound_its_columns_the_wrong_way_round(
    tofu_project, live_db, sf_connection, library_roles  # noqa: F811
) -> None:
    """``branch`` and ``region`` are both strings. The earlier module numbered the policy's
    arguments in the alphabetical order of the names, the provider listed ``on`` as
    ``region``, ``branch``: the apply worked and the filter read the columns swapped. The new
    module numbers them in the provider's order, so the policy's name changes once and the old
    policy is replaced."""
    contract = _contract(
        live_db,
        library_roles,
        names=("book_id", "branch", "region"),
        row_filter="branch = 'NORTH' AND region = 'EU'",
    )
    contract["exposes"][0]["policy"]["authz"]["columnRestrictions"] = []
    _apply_old(tofu_project, contract)
    ((old_name, old_columns),) = _row_policies(sf_connection, live_db)
    assert old_columns == ["region", "branch"]

    # The owner renames the lower case columns, as the refusal prints.
    table = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"
    cur = sf_connection.cursor()
    for statement in _printed_statements(table, ("book_id", "branch", "region")):
        cur.execute(statement)

    _emit_new(tofu_project, contract)
    assert tofu_project.init().ok
    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)

    ((new_name, new_columns),) = _row_policies(sf_connection, live_db)
    assert new_name != old_name
    assert new_columns == ["REGION", "BRANCH"]
    _assert_replans_clean(tofu_project)
