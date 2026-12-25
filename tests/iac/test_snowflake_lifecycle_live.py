# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: ``lifecycle.expire`` on real Snowflake, through the real ``fluid`` CLI.

A library's loans table, with rows returned long ago, today and never (NULL), gets an expiry of
30 days on its ``RETURNED_ON`` column. The plan shows the storage lifecycle policy first and says
the apply will refuse it; the apply without ``--allow-data-loss`` is refused and attaches
nothing; the apply with it attaches the policy, whose body, as Snowflake stores it, matches the
old rows and not today's, those within the period or the NULL one. ``fluid verify`` passes.
Snowflake's own runs come on its schedule (44 s and 232 s after an attachment, measured, and
later under load), so the body is run as a SELECT here rather than waited for.

A dbt ``table`` model rebuilds the table with CREATE OR REPLACE, which drops the policy: the
module's apply after the build attaches it again without the flag (its plan shows the
attachment the rebuild dropped), on the first build-mode apply and on every one after it.

More days apply without the flag, fewer days need it, and removing ``expire`` removes the policy
without it. Another column, of another type, is a new policy: it is created, the attachment moves
to it and only then is the old one dropped. A policy detached outside forge fails
``fluid verify`` and comes back only with the flag; one a rebuild took off comes back without it.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``). The
database is named from the run's live names and dropped in teardown.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.iac.providers import snowflake_lifecycle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "LENDING"
_LOANS = "BOOK_LOANS"
_REFUSAL = "a storage lifecycle policy is attached"


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _fluid(workdir: Path, *args: str) -> Tuple[int, str]:
    """Run the ``fluid`` CLI in ``workdir``: its exit code and its output on one line."""
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=workdir,
        env={**os.environ, "NO_COLOR": "1", "FLUID_LOG_LEVEL": "WARNING"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1200,
    )
    return done.returncode, " ".join((done.stdout + done.stderr).split())


def _ok(workdir: Path, *args: str) -> str:
    code, out = _fluid(workdir, *args)
    assert code == 0, f"fluid {' '.join(args)}: {out[-3000:]}"
    return out


def _expose(database: str, retention: Optional[str], column: str = "RETURNED_ON") -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": database, "schema": _SCHEMA, "table": _LOANS}
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {"platform": "snowflake", "format": "snowflake_table", "location": location},
        "contract": {
            "schema": [
                {"name": "BOOK_ID", "type": "integer", "required": True},
                {"name": "RETURNED_ON", "type": "date"},
                {"name": "RETURNED_AT", "type": "timestamp"},
            ]
        },
    }
    if retention is not None:
        location["partitionBy"] = [column]
        expose["lifecycle"] = {"retention": retention, "expire": True}
    return expose


def _contract(
    database: str, retention: Optional[str], build: Any = None, column: str = "RETURNED_ON"
) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_expiry",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [_expose(database, retention, column)],
    }
    if build is not None:
        runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
        contract["builds"] = [{"id": "loans", **build, "execution": {"runtime": runtime}}]
    return contract


def _write(workdir: Path, contract: Dict[str, Any]) -> None:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )


def _run(conn: Any, sql: str) -> List[Tuple[Any, ...]]:
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(sql)
        return list(cur.fetchall())


def _table(database: str) -> str:
    return f"{_quoted(database)}.{_quoted(_SCHEMA)}.{_quoted(_LOANS)}"


def _policies(conn: Any, database: str) -> List[Tuple[str, str]]:
    """``(policy name, its columns)`` of each storage lifecycle policy on the loans table."""
    rows = _run(
        conn,
        f"SELECT POLICY_NAME, POLICY_KIND, REF_ARG_COLUMN_NAMES FROM TABLE({_quoted(database)}."
        f"INFORMATION_SCHEMA.POLICY_REFERENCES(REF_ENTITY_NAME => '{database}.{_SCHEMA}.{_LOANS}', "
        "REF_ENTITY_DOMAIN => 'TABLE'))",
    )
    return [
        (str(name), " ".join(str(columns).split()))
        for name, kind, columns in rows
        if kind == "STORAGE_LIFECYCLE_POLICY"
    ]


def _body(conn: Any, database: str) -> str:
    (name, _), *_ = _policies(conn, database)
    _run(
        conn,
        f"DESCRIBE STORAGE LIFECYCLE POLICY {_quoted(database)}.{_quoted(_SCHEMA)}.{_quoted(name)}",
    )
    (body,), *_ = _run(conn, 'SELECT "body" FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))')
    return " ".join(str(body).split())


def _created_on(conn: Any, database: str) -> Any:
    # The pattern's ``_`` matches any character; the row is then picked by its exact name.
    _run(conn, f"SHOW TABLES LIKE '{_LOANS}' IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}")
    (created,), *_ = _run(
        conn,
        'SELECT "created_on" FROM TABLE(RESULT_SCAN(LAST_QUERY_ID())) WHERE "name" = '
        f"'{_LOANS}'",
    )
    return created


def _plan(workdir: Path) -> str:
    """``fluid plan --tofu``: the plan, and whether the apply will need --allow-data-loss."""
    return _ok(
        workdir, "plan", "contract.fluid.yaml", "--tofu", "--out", str(workdir / "plan.json")
    )


def _dimension(workdir: Path) -> Dict[str, Any]:
    report = workdir / "report.json"
    _fluid(workdir, "verify", "contract.fluid.yaml", "--out", str(report))
    loaded = json.loads(report.read_text()) if report.exists() else {}
    dimensions = loaded.get("results", {}).get("loans", {}).get("dimensions", {})
    return dimensions.get("storage_lifecycle", {})


def test_live_the_first_attachment_needs_the_flag_and_its_body_matches_only_the_old_rows(
    sf_connection, live_db, tmp_path: Path
) -> None:
    _write(tmp_path, _contract(live_db, None))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    _run(
        sf_connection,
        f"INSERT INTO {_table(live_db)} (BOOK_ID, RETURNED_ON) VALUES "
        "(1, DATEADD(day, -400, CURRENT_DATE())), (2, DATEADD(day, -31, CURRENT_DATE())), "
        "(3, CURRENT_DATE()), (4, DATEADD(day, -29, CURRENT_DATE())), (5, NULL)",
    )

    _write(tmp_path, _contract(live_db, "P30D"))
    # ``fluid plan --tofu`` says what the apply will refuse; ``apply --dry-run`` enforces it.
    # The table's comment holds the contract, so it may update in place too.
    planned = _plan(tmp_path)
    assert re.search(r"tofu plan: \+2 ~[01] -0", planned), planned[-1500:]
    assert f"expires {live_db}.{_SCHEMA}.{_LOANS} after 30 days (P30D)" in planned
    assert "unless given --allow-data-loss" in planned

    code, refused = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert code != 0 and _REFUSAL in refused and "--allow-data-loss" in refused, refused[-2000:]
    assert _policies(sf_connection, live_db) == []

    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    ((name, columns),) = _policies(sf_connection, live_db)
    assert (
        name.startswith("FLUID_EXPIRY_BOOK_LOANS_RETURNED_ON_") and columns == '[ "RETURNED_ON" ]'
    )
    assert _body(sf_connection, live_db) == "AGE < DATEADD(day, -30, CURRENT_DATE())"
    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
    assert _dimension(tmp_path).get("status") == "pass"

    body = _body(sf_connection, live_db)
    assert body.startswith("AGE < "), body
    # The stored body on the table's rows: the age column for the policy's argument.
    matched = _run(
        sf_connection,
        f"SELECT BOOK_ID FROM {_table(live_db)} WHERE RETURNED_ON" + body[len("AGE") :],
    )
    # 400 and 31 days back go; today, 29 days back and the NULL row stay.
    assert sorted(row[0] for row in matched) == [1, 2], matched


def _project(workdir: Path) -> Dict[str, Any]:
    """A dbt project of the product's own with one ``table`` model building the loans table."""
    project = workdir / "transform"
    (project / "models").mkdir(parents=True, exist_ok=True)
    (project / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0.0"\nprofile: library\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    (project / "models" / "loans.sql").write_text(
        f"{{{{ config(materialized='table', alias='{_LOANS}') }}}}\n"
        "select 1::number(38,0) as BOOK_ID, current_date() as RETURNED_ON\n",
        encoding="utf-8",
    )
    return {
        "pattern": "hybrid-reference",
        "engine": "dbt-snowflake",
        "repository": "./transform",
        "properties": {"model": "loans"},
    }


def test_live_a_dbt_rebuild_drops_the_policy_and_the_apply_after_it_puts_it_back(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """The first build-mode apply attaches the policy with the flag; the build recreates the
    table, which drops it, and the apply after the build attaches it again without the flag. The
    next build-mode apply, without the flag, does the same."""
    pytest.importorskip("dbt.adapters.snowflake")
    _write(tmp_path, _contract(live_db, "P30D", build=_project(tmp_path)))
    built = _ok(
        tmp_path,
        "apply",
        "contract.fluid.yaml",
        "--mode",
        "amend-and-build",
        "--yes",
        "--allow-data-loss",
    )
    assert "data metric functions and storage lifecycle policy: applying them again" in built
    first = _created_on(sf_connection, live_db)
    assert len(_policies(sf_connection, live_db)) == 1

    again = _ok(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _REFUSAL not in again, again[-2000:]
    assert _created_on(sf_connection, live_db) != first, "the build did not recreate the table"
    assert len(_policies(sf_connection, live_db)) == 1
    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
    assert _dimension(tmp_path).get("status") == "pass"


def test_live_more_days_pass_fewer_need_the_flag_and_removing_expire_passes(
    sf_connection, live_db, tmp_path: Path
) -> None:
    _write(tmp_path, _contract(live_db, "P30D"))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")

    _write(tmp_path, _contract(live_db, "P60D"))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _body(sf_connection, live_db) == "AGE < DATEADD(day, -60, CURRENT_DATE())"

    _write(tmp_path, _contract(live_db, "P7D"))
    code, refused = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert code != 0 and "deletes after 7 days instead of 60" in refused, refused[-2000:]
    assert _body(sf_connection, live_db) == "AGE < DATEADD(day, -60, CURRENT_DATE())"
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    assert _body(sf_connection, live_db) == "AGE < DATEADD(day, -7, CURRENT_DATE())"

    _write(tmp_path, _contract(live_db, None))
    removed = _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert "storage lifecycle policies (removing one deletes no row)" in removed, removed[-2000:]
    assert _policies(sf_connection, live_db) == []


def test_live_a_policy_detached_outside_forge_comes_back_only_with_the_flag(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """Rows may have been kept on purpose since, so a plain apply is refused."""
    _write(tmp_path, _contract(live_db, "P30D"))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    _run(sf_connection, f"ALTER TABLE {_table(live_db)} DROP STORAGE LIFECYCLE POLICY")

    detached = _dimension(tmp_path)
    assert detached.get("status") == "fail", detached
    assert "no storage lifecycle policy is attached" in detached["message"]

    code, refused = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert code != 0 and "someone detached it" in " ".join(refused.split()), refused[-2000:]
    assert _policies(sf_connection, live_db) == []
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    assert len(_policies(sf_connection, live_db)) == 1
    assert _dimension(tmp_path).get("status") == "pass"


def test_live_a_table_made_again_outside_forge_gets_its_policy_back_without_the_flag(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """The proof is the table's ``created_on`` in the plan's drift, before and after: printed
    here, as the text is Snowflake's own, and read by the module."""
    _write(tmp_path, _contract(live_db, "P30D"))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    ((policy, _),) = _policies(sf_connection, live_db)
    table = _table(live_db)
    _run(sf_connection, f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {table}")
    assert _policies(sf_connection, live_db) == []

    _plan(tmp_path)
    saved = json.loads((tmp_path / "plan.tfplan.json").read_text(encoding="utf-8"))
    (drift,) = [e for e in saved["resource_drift"] if e["type"] == "snowflake_table"]
    sides = [drift["change"][side] for side in ("before", "after")]
    shown = [side["show_output"][0]["created_on"] for side in sides]
    print("drift:", drift["address"], drift["change"]["actions"], "created_on", shown)
    before, after = (snowflake_lifecycle._created(side) for side in sides)
    assert before is not None and after is not None and before < after

    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert [name for name, _ in _policies(sf_connection, live_db)] == [policy]


def test_live_snowflake_refuses_a_policy_over_a_column_the_table_does_not_have(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """What the data-loss gate rests on when it does not count such an attachment. The same
    statement on the column that is there goes through, so the column is what is refused."""
    _write(tmp_path, _contract(live_db, "P30D"))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    ((policy, _),) = _policies(sf_connection, live_db)
    table = _table(live_db)
    _run(sf_connection, f"ALTER TABLE {table} DROP STORAGE LIFECYCLE POLICY")
    name = f"{_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(policy)}"
    attach = f"ALTER TABLE {table} ADD STORAGE LIFECYCLE POLICY {name} ON "
    with pytest.raises(Exception) as refused:
        _run(sf_connection, attach + '("NOWHERE")')
    print("refused:", refused.value)
    assert _policies(sf_connection, live_db) == []
    _run(sf_connection, attach + '("RETURNED_ON")')
    assert _policies(sf_connection, live_db) == [(policy, '[ "RETURNED_ON" ]')]


def _schema_policies(conn: Any, database: str) -> List[str]:
    """The names of the storage lifecycle policies in the schema, attached or not."""
    _run(conn, f"SHOW STORAGE LIFECYCLE POLICIES IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}")
    return sorted(
        str(row[0]) for row in _run(conn, 'SELECT "name" FROM TABLE(RESULT_SCAN(LAST_QUERY_ID()))')
    )


def test_live_another_column_moves_the_attachment_to_a_new_policy_then_drops_the_old(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """From a DATE column to a TIMESTAMP one: a policy of the new column's type at a new
    address is created, the attachment moves to it, and only then is the old policy dropped.
    Refused without the flag, applied with it, with no 003531 and only the new policy left."""
    _write(tmp_path, _contract(live_db, "P30D"))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    ((old, _),) = _policies(sf_connection, live_db)

    _write(tmp_path, _contract(live_db, "P30D", column="RETURNED_AT"))
    planned = _plan(tmp_path)
    # A new policy, the attachment moved to it (and the table's comment), the old policy gone.
    assert re.search(r"tofu plan: \+1 ~[12] -1", planned), planned[-1500:]
    assert "unless given --allow-data-loss" in planned
    code, refused = _fluid(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert code != 0 and "deletes by RETURNED_AT instead of RETURNED_ON" in refused, refused[-2000:]
    assert _policies(sf_connection, live_db)[0][0] == old

    applied = _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes", "--allow-data-loss")
    assert "003531" not in applied, applied[-2000:]
    ((new, columns),) = _policies(sf_connection, live_db)
    assert new != old and new.startswith("FLUID_EXPIRY_BOOK_LOANS_RETURNED_AT_"), new
    assert columns == '[ "RETURNED_AT" ]'
    assert _body(sf_connection, live_db) == "AGE < DATEADD(day, -30, CURRENT_TIMESTAMP())"
    assert _schema_policies(sf_connection, live_db) == [new]
    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
