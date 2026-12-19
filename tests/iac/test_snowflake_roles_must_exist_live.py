# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a plan stops, before any change, when a role the contract names does not exist.

The module reads each role a grant, mask or row filter names with
``data.snowflake_account_roles`` and checks the exact name is among the rows ``SHOW ROLES``
returns. These tests only plan: nothing is created but the roles the fixture makes, which are
named from the run's live names and dropped in teardown.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from .conftest import LIVE_NAMES, snowflake_plugin

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_NOT_FOUND = "SHOW ROLES returns no role of that exact name"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@pytest.fixture
def garden_roles(sf_connection: Any) -> Iterator[Dict[str, str]]:
    """A plain role and a quoted one whose name holds a backslash, a percent sign and lower
    case letters (each special to LIKE or to identifier case), and a role granted to the
    signed-in user, so this session holds it as a secondary role; dropped after."""
    stem = f"{LIVE_NAMES.snowflake}_ROLES"
    roles = {"PLAIN": f"{stem}_PLAIN", "ODD": f"{stem}_odd\\50%", "HELD": f"{stem}_HELD"}
    cur = sf_connection.cursor()
    try:
        for role in roles.values():
            cur.execute(f"CREATE ROLE IF NOT EXISTS {_quoted(role)}")
        user = cur.execute("SELECT CURRENT_USER()").fetchone()[0]
        cur.execute(f"GRANT ROLE {_quoted(roles['HELD'])} TO USER {_quoted(user)}")
        yield roles
    finally:
        for role in roles.values():
            with contextlib.suppress(Exception):
                cur.execute(f"DROP ROLE IF EXISTS {_quoted(role)}")


def _contract(database: str, readers: List[str], masked_for: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plots.live",
        "name": "Garden plots",
        "description": "Allotments of a community garden.",
        "domain": "garden",
        "metadata": {"owner": {"team": "allotments"}},
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": "ALLOTMENTS", "table": "PLOTS"},
                },
                "contract": {
                    "schema": [
                        {"name": "PLOT_ID", "type": "integer", "required": True},
                        {"name": "HOLDER_PHONE", "type": "string"},
                    ]
                },
                "policy": {
                    "authz": {
                        "readers": readers,
                        "columnRestrictions": [
                            {
                                "principal": masked_for,
                                "columns": ["HOLDER_PHONE"],
                                "access": "mask",
                                "mask": "last_four",
                            }
                        ],
                    }
                },
            }
        ],
    }


def _plan(tofu_project: Any, contract: Dict[str, Any]) -> Any:
    tofu_project.emit(contract)
    init = tofu_project.init()
    assert init.ok, init.stderr or init.stdout
    return tofu_project.plan()


def test_live_roles_that_exist_plan(tofu_project, live_db, garden_roles) -> None:
    """Both roles are found by their exact names, the one with a backslash and a percent sign
    in it too, so the plan goes ahead."""
    plain, odd = garden_roles["PLAIN"], garden_roles["ODD"]
    plan = _plan(
        tofu_project,
        _contract(live_db, [f"role:{plain}", f"role:{_quoted(odd)}"], f"role:{_quoted(odd)}"),
    )
    assert plan.ok, plan.stderr or plan.stdout
    assert "to add" in (plan.stdout or "")


@pytest.mark.parametrize(
    "named",
    [
        pytest.param(lambda roles: f"{roles['PLAIN']}_GONE", id="missing"),
        # LIKE is not case sensitive: the lower case name matches the role, the name does not.
        pytest.param(lambda roles: _quoted(roles["PLAIN"].lower()), id="other-case"),
        # A percent sign matches the existing role in LIKE; the exact name is not there.
        pytest.param(lambda roles: _quoted(roles["PLAIN"][:-2] + "%"), id="pattern"),
        # So does an underscore, which LIKE reads as any one character.
        pytest.param(lambda roles: _quoted(roles["PLAIN"][:-1] + "_"), id="underscore"),
    ],
)
def test_live_a_role_that_is_not_there_stops_the_plan(
    tofu_project, live_db, garden_roles, named
) -> None:
    """A role the account does not hold under that exact name fails the plan, which names the
    role and says why, before anything is created."""
    plain = garden_roles["PLAIN"]
    absent = named(garden_roles)
    contract = _contract(live_db, [f"role:{plain}"], f"role:{absent}")
    plan = _plan(tofu_project, contract)
    assert not plan.ok, plan.stdout
    # What fluid apply shows: the message whole, read back from OpenTofu's JSON lines.
    explained = snowflake_plugin().explain_plan_failure(
        (plan.stdout or "") + (plan.stderr or ""), contract, []
    )
    assert explained is not None and absent.strip('"') in str(explained)
    assert _NOT_FOUND in str(explained)
    # The message as one line: OpenTofu wraps it, and may frame each line with a bar.
    words = f"{plan.stderr or ''} {plan.stdout or ''}".split()
    output = " ".join(word for word in words if word != "\u2502")
    assert _NOT_FOUND in output
    assert absent.strip('"') in output


def test_live_verify_warns_when_this_session_holds_a_covered_role(
    tofu_project, live_db, garden_roles, tmp_path: Path
) -> None:
    """The mask covers a role the signed-in user holds: ``fluid verify --strict`` still passes,
    and its covered-role row warns that this identity reads, and a build running as it writes,
    the masked values. A role the session does not hold is not named."""
    held, plain = garden_roles["HELD"], garden_roles["PLAIN"]
    contract = _contract(live_db, [f"role:{plain}"], f"role:{held}")
    tofu_project.apply_ok(contract)
    contract_file = tmp_path / "contract.fluid.yaml"
    contract_file.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    report = tmp_path / "report.json"
    verify = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "verify", str(contract_file)]
        + ["--strict", "--out", str(report)],
        cwd=tmp_path,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert verify.returncode == 0, verify.stdout[-2000:]
    result = json.loads(report.read_text())["results"]["plots"]
    covered = result["dimensions"]["covered_roles"]
    assert covered["status"] == "warn", covered
    assert held in covered["message"] and plain not in covered["message"]
    assert result["status"] == "match"
    assert "WARN - this session holds" in verify.stdout
