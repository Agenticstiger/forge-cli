# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: the check before a build on Snowflake sees a covered role through the role hierarchy.

A scratch role that a column restriction covers is granted to the role this run signs in as,
so the session holds it through the hierarchy, as ``SYSADMIN`` holds a custom role granted to
it. The check, with the session the build runner would open, warns about it; once the grant
is revoked it does not. Nothing else is created; the scratch role is named from the run's live
names and dropped in teardown.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``).
"""

from __future__ import annotations

import argparse
import contextlib
import logging
from typing import Any, Dict, Iterator

import pytest

from fluid_build.cli import _snowflake_build_role as build_role

from .conftest import LIVE_NAMES

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def covered_role(sf_connection: Any) -> Iterator[Dict[str, str]]:
    """A scratch role granted to the role this run signs in as; revoked and dropped after."""
    role = f"{LIVE_NAMES.snowflake}_COVERED"
    cur = sf_connection.cursor()
    session_role = cur.execute("SELECT CURRENT_ROLE()").fetchone()[0]
    try:
        cur.execute(f"CREATE ROLE IF NOT EXISTS {_quoted(role)}")
        cur.execute(f"GRANT ROLE {_quoted(role)} TO ROLE {_quoted(session_role)}")
        yield {"covered": role, "session": session_role}
    finally:
        with contextlib.suppress(Exception):
            cur.execute(f"REVOKE ROLE {_quoted(role)} FROM ROLE {_quoted(session_role)}")
        with contextlib.suppress(Exception):
            cur.execute(f"DROP ROLE IF EXISTS {_quoted(role)}")


def _contract(covered: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "id": "garden.plots.live",
        "exposes": [
            {
                "exposeId": "plots",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "GARDEN", "schema": "ALLOTMENTS", "table": "PLOTS"},
                },
                "contract": {"schema": [{"name": "HOLDER_PHONE", "type": "string"}]},
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": f"role:{covered}",
                                "columns": ["HOLDER_PHONE"],
                                "access": "deny",
                            }
                        ]
                    }
                },
            }
        ],
        "builds": [
            {
                "id": "plots",
                "engine": "sql",
                "pattern": "embedded-logic",
                "properties": {"sql": "SELECT 1"},
                "execution": {"runtime": {"platform": "snowflake"}},
            }
        ],
    }


def _check(contract: Dict[str, Any]) -> Any:
    args = argparse.Namespace(dry_run=True, build_id=None)
    return build_role.warn_covered_build_roles(args, logging.getLogger("test"), contract)


def test_live_a_build_whose_role_holds_the_covered_role_is_warned_about(
    sf_connection: Any, covered_role: Dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    covered, session = covered_role["covered"], covered_role["session"]
    (warned,) = _check(_contract(covered))
    assert warned.current_role == session
    assert warned.held == (covered,)
    out = " ".join(capsys.readouterr().out.split())
    assert f"Warning: build plots runs on Snowflake as {session}, which holds {covered}" in out
    assert f"exposes[plots] column HOLDER_PHONE (covers {covered})" in out

    sf_connection.cursor().execute(f"REVOKE ROLE {_quoted(covered)} FROM ROLE {_quoted(session)}")
    assert _check(_contract(covered)) == []
    assert "Warning:" not in capsys.readouterr().out
