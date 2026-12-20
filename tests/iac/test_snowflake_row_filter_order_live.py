# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a row filter's policy arguments follow the order the provider lists ``on`` in.

The provider lists a table's ``row_access_policy.on`` set in the order of the decimal text of
``crc32(name + ";")``, and a policy's arguments are positional with that list. Columns of
different types fail to apply when the module numbers them in another order, and columns of one
type apply and read each other's values. The old state of the second test is made by running the
emitter with the alphabetical numbering (``provider_set_order_key`` is the identity for one emit).
The module writes a plain column name in upper case, so the policies and the reads below name
``BRANCH`` and ``REGION``, ``USER_ID`` and ``USERNAME``.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database and the role are named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import copy
import json
from typing import Any, Dict, Iterator, List, Tuple
from unittest import mock

import pytest

from fluid_build.attribution import keys
from fluid_build.iac.providers import snowflake_governance

from .conftest import LIVE_NAMES, sf_rows
from .test_snowflake_column_tags_live import _summary, _why

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "LENDING"
_TABLE = "VISITS"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def reader_role(sf_connection: Any) -> Iterator[str]:
    """The role the filter covers; dropped after, and its grant to the session's role revoked."""
    role = f"{LIVE_NAMES.snowflake}_ROWORDER_R"
    cur = sf_connection.cursor()
    granted_to = ""
    try:
        cur.execute(f"CREATE ROLE IF NOT EXISTS {_quoted(role)}")
        granted_to = str(sf_rows(sf_connection, "SELECT CURRENT_ROLE()")[0][0])
        yield role
    finally:
        with contextlib.suppress(Exception):
            if granted_to:
                cur.execute(f"REVOKE ROLE {_quoted(role)} FROM ROLE {_quoted(granted_to)}")
        with contextlib.suppress(Exception):
            cur.execute(f"DROP ROLE IF EXISTS {_quoted(role)}")


def _contract(
    database: str, role: str, columns: List[Tuple[str, str]], where: str
) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.visits_order",
        "name": "Library visits",
        "description": "Visits to a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "accessPolicy": {"grants": [{"principal": f"role:{role}", "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
                },
                "policy": {
                    "authz": {"rowFilters": [{"principal": f"role:{role}", "where": where}]}
                },
                "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
            }
        ],
    }


def _emit_new(project: Any, contract: Dict[str, Any]) -> None:
    with keys.use_environment("prod"):
        project.emit(copy.deepcopy(contract))


def _emit_old(project: Any, contract: Dict[str, Any]) -> None:
    """The emitter as it was: the arguments numbered in the alphabetical order of the names."""
    with (
        keys.use_environment("prod"),
        mock.patch.object(snowflake_governance, "provider_set_order_key", lambda name: name),
    ):
        project.emit(copy.deepcopy(contract))


def _init_plan_apply(project: Any) -> None:
    init = project.init()
    assert init.ok, _why(init)
    plan = project.plan()
    assert plan.ok, _why(plan)
    applied = project.apply()
    assert applied.ok, _why(applied)


def _assert_replans_clean(project: Any) -> None:
    plan = project.plan()
    assert plan.ok, _why(plan)
    changes = _summary(plan)
    assert (changes["add"], changes["change"], changes["remove"]) == (0, 0, 0), changes


def _row_policies(conn: Any, database: str) -> List[Tuple[str, List[str]]]:
    """``(policy name, argument columns)`` of every row access policy on the table."""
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


def _table(database: str) -> str:
    return f"{_quoted(database)}.{_quoted(_SCHEMA)}.{_quoted(_TABLE)}"


def _read(conn: Any, database: str) -> List[Tuple[str, str]]:
    rows = sf_rows(
        conn, f'SELECT "BRANCH", "REGION" FROM {_table(database)} ORDER BY "BRANCH", "REGION"'
    )
    return [(str(a), str(b)) for a, b in rows]


def test_live_a_filter_on_columns_of_different_types_applies(
    tofu_project, live_db, sf_connection, reader_role  # noqa: F811
) -> None:
    contract = _contract(
        live_db,
        reader_role,
        [("user_id", "integer"), ("username", "string")],
        "user_id > 0 AND username = 'ada'",
    )
    _emit_new(tofu_project, contract)
    _init_plan_apply(tofu_project)
    policies = _row_policies(sf_connection, live_db)
    assert len(policies) == 1, policies
    assert policies[0][1] == ["USER_ID", "USERNAME"], policies
    _assert_replans_clean(tofu_project)


def test_live_an_upgrade_replaces_a_policy_that_read_the_wrong_columns(
    tofu_project, live_db, sf_connection, reader_role  # noqa: F811
) -> None:
    contract = _contract(
        live_db,
        reader_role,
        [("branch", "string"), ("region", "string")],
        "branch = 'NORTH' AND region = 'WEST'",
    )
    cur = sf_connection.cursor()

    # The old state: arguments numbered alphabetically. The types match, so the apply succeeds.
    _emit_old(tofu_project, contract)
    _init_plan_apply(tofu_project)
    old = _row_policies(sf_connection, live_db)
    assert len(old) == 1 and old[0][1] == ["REGION", "BRANCH"], old
    cur.execute(f"INSERT INTO {_table(live_db)} VALUES ('NORTH', 'WEST'), ('WEST', 'NORTH')")
    current = str(sf_rows(sf_connection, "SELECT CURRENT_ROLE()")[0][0])
    cur.execute(f"GRANT ROLE {_quoted(reader_role)} TO ROLE {_quoted(current)}")
    # A = ('NORTH', 'WEST') is meant to show; B = ('WEST', 'NORTH') is meant to be hidden. The old
    # policy evaluates the predicate on the other column: it shows B and hides A.
    assert _read(sf_connection, live_db) == [("WEST", "NORTH")]

    # The module as it is now: one policy, a new name, the right columns.
    _emit_new(tofu_project, contract)
    assert tofu_project.init().ok
    plan = tofu_project.plan()
    assert plan.ok, _why(plan)
    applied = tofu_project.apply()
    assert applied.ok, _why(applied)
    new = _row_policies(sf_connection, live_db)
    assert len(new) == 1, new
    assert new[0][0] != old[0][0], (old, new)
    assert new[0][1] == ["REGION", "BRANCH"], new
    assert _read(sf_connection, live_db) == [("NORTH", "WEST")]
    _assert_replans_clean(tofu_project)
