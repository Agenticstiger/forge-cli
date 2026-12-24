# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` on real Snowflake: a declared account is checked against the account the
settings name.

A contract that names the account it is applied to, as the account locator, as the locator with
its region and cloud, or as the ``<organization>-<account>`` name, applies, and the plan after
it is empty. One that names another account stops: an account locator at the plan of ``fluid
apply``, of its dry run and of the module ``fluid generate iac`` writes (run by hand), an
organization-account name before ``tofu`` starts. Nothing is created in either case, and no
refusal holds the text of an account.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). Each test names its database with
``LIVE_NAMES`` and drops it afterwards.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import pytest
import yaml

from fluid_build.iac import runner
from fluid_build.iac.module import write_dependency_lock
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.policy.sovereignty import snowflake_region_code, snowflake_region_parts

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_exists, sf_rows

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "LENDING"
_TABLES = ("LOANS", "FINES", "HOLDS", "RENEWALS")


def _fluid(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )


def _facts(conn: Any) -> Dict[str, str]:
    """The account the session is in, as Snowflake reports it."""
    ((account, region, org, name),) = sf_rows(
        conn,
        "SELECT CURRENT_ACCOUNT(), CURRENT_REGION(), CURRENT_ORGANIZATION_NAME(), "
        "CURRENT_ACCOUNT_NAME()",
    )
    return {
        "locator": str(account),
        "region": str(region),
        "org_name": f"{org}-{name}",
        "org": str(org),
        "name": str(name),
    }


def _expose(database: str, account: str, table: str) -> Dict[str, Any]:
    return {
        "exposeId": table.lower(),
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {
                "database": database,
                "schema": _SCHEMA,
                "table": table,
                "account": account,
            },
        },
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer", "required": True}]},
    }


def _contract(database: str, accounts: Sequence[str]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Shelf loans",
        "metadata": {"layer": "Silver", "owner": {"team": "shelf"}},
        "exposes": [_expose(database, a, t) for a, t in zip(accounts, _TABLES, strict=False)],
    }


def _apply(
    workdir: Path, contract: Dict[str, Any], mode: str = "amend"
) -> subprocess.CompletedProcess:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    return _fluid("apply", "contract.fluid.yaml", "--mode", mode, "--yes", cwd=workdir)


def _around(text: str, phrase: str, width: int = 300) -> str:
    """The part of ``text`` around the first ``phrase``: the refusal and nothing else."""
    index = text.index(phrase)
    return text[max(0, index - width) : index + len(phrase) + width]


def _another(locator: str) -> str:
    """A locator that is not the account's: its last character changed."""
    last = locator[-1].upper()
    return locator[:-1] + ("A" if last != "A" else "B")


@pytest.fixture()
def shelf_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("ACCOUNT")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def _spellings(facts: Dict[str, str]) -> List[str]:
    """The ways the session's own account can be written: the organization-account name, the
    locator, and the locator with its region and cloud when Snowflake's region id names an AWS
    region (the legacy locator form spells the region as the cloud's code)."""
    found = [facts["org_name"], facts["locator"].lower()]
    parts = snowflake_region_parts(facts["region"])
    if parts is not None and parts[0] == "AWS":
        code = snowflake_region_code(facts["region"])
        found.append(f"{facts['locator']}.{code}.aws")
    return found


def test_every_spelling_of_the_session_account_applies(shelf_db, sf_connection) -> None:
    database, workdir = shelf_db
    spellings = _spellings(_facts(sf_connection))
    run = _apply(workdir, _contract(database, spellings))
    assert run.returncode == 0, run.stdout[-3000:] + run.stderr[-3000:]
    for table in _TABLES[: len(spellings)]:
        assert sf_exists(
            sf_connection, "TABLES", table, in_clause=f'IN SCHEMA "{database}"."{_SCHEMA}"'
        )
    assert "not checked" not in " ".join((run.stdout + run.stderr).split())


def test_the_account_plans_again_with_no_change(tofu_project, live_db, sf_connection):
    spelling = _spellings(_facts(sf_connection))[1]  # the locator: the module's own check
    tofu_project.apply_ok(_contract(live_db, [spelling]))
    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert runner.change_summary(replan) == {"add": 0, "change": 0, "remove": 0}


@pytest.mark.parametrize("mode", ["amend", "dry-run"])
def test_another_locator_stops_the_plan_and_makes_nothing(
    shelf_db, sf_connection, mode: str
) -> None:
    database, workdir = shelf_db
    facts = _facts(sf_connection)
    other = _another(facts["locator"])
    run = _apply(workdir, _contract(database, [other]), mode=mode)
    output = run.stdout + run.stderr
    assert run.returncode != 0, output[-3000:]
    assert "connected to a different account" in " ".join(output.split()), output[-3000:]
    # The refusal names the field and the settings, never an account.
    assert other.lower() not in output.lower(), output[-3000:]
    assert facts["locator"].lower() not in output.lower(), output[-3000:]
    assert not sf_exists(sf_connection, "DATABASES", database)


def test_another_locator_is_refused_for_the_account_when_the_database_exists(
    shelf_db, sf_connection
) -> None:
    """``tofu import`` only warns when the account check fails, so the check has to run first:
    a database made by hand, which the run would have to adopt, is not what it reports, and the
    state stays empty."""
    database, workdir = shelf_db
    with contextlib.closing(sf_connection.cursor()) as cur:
        cur.execute(f'CREATE DATABASE "{database}"')
    other = _another(_facts(sf_connection)["locator"])
    run = _apply(workdir, _contract(database, [other]))
    output = " ".join((run.stdout + run.stderr).split())
    assert run.returncode != 0, output[-3000:]
    assert "connected to a different account" in output, output[-3000:]
    assert "--adopt-tables" not in output and "SET COMMENT" not in output, output[-3000:]
    assert list(workdir.rglob("main.tf.json")), "the run wrote no module"
    held = [
        resource
        for path in workdir.rglob("terraform.tfstate*")
        for resource in json.loads(path.read_text(encoding="utf-8")).get("resources") or []
    ]
    assert held == [], [resource.get("type") for resource in held]


def test_another_locator_and_region_show_no_account_of_the_session(shelf_db, sf_connection) -> None:
    """Both checks fail, and ``tofu``'s own output of that holds the session's account: the run
    says it is another account and prints none of it."""
    database, workdir = shelf_db
    facts = _facts(sf_connection)
    contract = _contract(database, [_another(facts["locator"])])
    region = "us-west-2" if "EU_CENTRAL_1" in facts["region"].upper() else "eu-central-1"
    contract["exposes"][0]["binding"]["location"]["region"] = region
    run = _apply(workdir, contract)
    output = run.stdout + run.stderr
    assert run.returncode != 0, output[-3000:]
    assert "connected to a different account" in " ".join(output.split()), output[-3000:]
    assert facts["locator"].lower() not in output.lower()
    assert not sf_exists(sf_connection, "DATABASES", database)


def test_another_organization_account_name_stops_before_tofu_starts(
    shelf_db, sf_connection
) -> None:
    database, workdir = shelf_db
    facts = _facts(sf_connection)
    other = f"{facts['org']}-{facts['name']}x"
    run = _apply(workdir, _contract(database, [other]))
    output = " ".join((run.stdout + run.stderr).split())
    assert run.returncode != 0, output[-3000:]
    assert "exposes[loans].binding.location.account" in output, output[-3000:]
    assert "names a different account" in output, output[-3000:]
    assert "Resource postcondition failed" not in output  # refused before the plan
    # The refusal itself names neither account. (forge logs the settings it resolved, the
    # session's account among them, in an event of its own, which is not the refusal.)
    refusal = _around(output, "names a different account")
    assert other.lower() not in refusal.lower(), refusal
    assert facts["org"].lower() not in refusal.lower(), refusal
    assert not sf_exists(sf_connection, "DATABASES", database)


@pytest.mark.parametrize("refresh", [True, False], ids=["plan", "plan-refresh-false"])
def test_a_generated_module_run_by_hand_stops_at_the_plan(
    shelf_db, sf_connection, tofu_env, refresh: bool
) -> None:
    """``fluid generate iac`` writes the check into the module: a ``tofu plan`` run by hand
    stops on it too, with or without a refresh."""
    database, workdir = shelf_db
    other = _another(_facts(sf_connection)["locator"])
    contract = _contract(database, [other])
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    out = workdir / "iac"
    generated = _fluid("generate", "iac", "contract.fluid.yaml", "--out", str(out), cwd=workdir)
    assert generated.returncode == 0, generated.stdout[-3000:] + generated.stderr[-3000:]
    write_dependency_lock(SnowflakeIacPlugin(), str(out))
    init = runner.tofu_init(str(out), env=tofu_env)
    assert init.ok, init.stderr or init.stdout
    plan = (runner.tofu_plan if refresh else runner.tofu_plan_check)(str(out), env=tofu_env)
    output = (plan.stdout or "") + (plan.stderr or "")
    assert not plan.ok, output[-3000:]
    assert "Resource postcondition failed" in output, output[-3000:]
    assert "connected to a different account" in " ".join(output.split()), output[-3000:]
    assert not sf_exists(sf_connection, "DATABASES", database)
