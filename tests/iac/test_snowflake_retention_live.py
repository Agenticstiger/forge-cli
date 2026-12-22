# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: ``binding.properties.data_retention_time_in_days`` on real Snowflake.

The real ``fluid`` CLI applies a library's tables with a Time Travel retention: a plain table
keeping 7 days, one keeping 0 and an Iceberg table on Snowflake's own storage keeping 3.
``SHOW TABLES`` gives each the declared retention, a second plan changes nothing, and
``fluid verify`` passes. A retention changed outside forge fails ``fluid verify``, the plan
updates it in place and the next apply sets it again.

A dbt ``table`` model rebuilds its table with CREATE OR REPLACE, which resets the retention to
the schema's, and makes it transient unless the model sets ``transient: false``. A transient
table keeps 1 day at most, so the module reads the table's kind and writes 1 day on a transient
table. A model made permanent heals a table an earlier build left transient in one
build-mode apply, and the apply after each rebuild sets the retention again. A model that keeps
building a transient table is said at every plan, never fails an apply, and fails verify.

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
from typing import Any, Dict, Optional, Tuple

import pytest
import yaml

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
]

_SCHEMA = "LENDING"
# An underscore, which ``SHOW ... LIKE`` reads as a wildcard unless escaped.
_LOANS = "BOOK_LOANS"
_RETURNS = "RETURNS"
_SHELF = "SHELF_ICEBERG"
_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}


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


def _expose(
    expose_id: str, database: str, table: str, retention: Optional[int], **binding: Any
) -> Dict[str, Any]:
    fmt = binding.pop("format", "snowflake_table")
    properties = {} if retention is None else {"data_retention_time_in_days": retention}
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": fmt,
            "location": {"database": database, "schema": _SCHEMA, "table": table},
            **({"properties": properties} if properties else {}),
            **binding,
        },
        "contract": {
            "schema": [
                {"name": "BOOK_ID", "type": "integer", "required": True},
                {"name": "BRANCH", "type": "string"},
            ]
        },
    }


def _contract(database: str, *exposes: Dict[str, Any], build: Any = None) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.loans_history",
        "name": "Library loans",
        "description": "Book loans of a public library.",
        "domain": "library",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": list(exposes),
    }
    if build is not None:
        runtime = {"platform": "snowflake", "resources": {"database": database, "schema": _SCHEMA}}
        contract["builds"] = [{"id": "loans", **build, "execution": {"runtime": runtime}}]
    return contract


def _write(workdir: Path, contract: Dict[str, Any]) -> None:
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )


def _rows(conn: Any, database: str) -> Dict[str, Dict[str, Any]]:
    """The ``SHOW TABLES`` rows of the schema, by table name."""
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(f"SHOW TABLES IN SCHEMA {_quoted(database)}.{_quoted(_SCHEMA)}")
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
    return {str(r["name"]): r for r in rows}


def _tables(conn: Any, database: str) -> Dict[str, Tuple[str, int]]:
    """``{name: (kind, retention_time)}`` of the tables ``SHOW TABLES`` lists in the schema."""
    return {
        name: (str(r["kind"]), int(r["retention_time"]))
        for name, r in _rows(conn, database).items()
    }


def _created_on(conn: Any, database: str, table: str) -> Any:
    return _rows(conn, database)[table]["created_on"]


def _time_travel(workdir: Path, expose_id: str) -> Dict[str, Any]:
    report = workdir / "report.json"
    _fluid(workdir, "verify", "contract.fluid.yaml", "--out", str(report))
    loaded = json.loads(report.read_text()) if report.exists() else {}
    return loaded.get("results", {}).get(expose_id, {}).get("dimensions", {}).get("time_travel", {})


def test_live_the_declared_retention_is_set_verified_and_set_again(
    sf_connection, live_db, tmp_path: Path
) -> None:
    contract = _contract(
        live_db,
        _expose("loans", live_db, _LOANS, 7),
        _expose("returns", live_db, _RETURNS, 0),
        _expose("shelf", live_db, _SHELF, 3, format="iceberg", **_MANAGED),
    )
    contract["exposes"][2]["binding"]["location"]["catalog"] = "snowflake"
    _write(tmp_path, contract)
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    tables = _tables(sf_connection, live_db)
    assert tables[_LOANS] == ("TABLE", 7), tables
    assert tables[_RETURNS] == ("TABLE", 0), tables
    assert tables[_SHELF][1] == 3, tables

    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
    for expose_id in ("loans", "returns", "shelf"):
        assert _time_travel(tmp_path, expose_id).get("status") == "pass", expose_id

    with contextlib.closing(sf_connection.cursor()) as cur:
        cur.execute(
            f"ALTER TABLE {_quoted(live_db)}.{_quoted(_SCHEMA)}.{_quoted(_LOANS)} "
            "SET DATA_RETENTION_TIME_IN_DAYS = 1"
        )
    drifted = _time_travel(tmp_path, "loans")
    assert drifted.get("status") == "fail", drifted
    assert "keeps 1 day of Time Travel history, the contract declares 7 days" in drifted["message"]

    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~1 -0", replan), replan[-1500:]
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert _tables(sf_connection, live_db)[_LOANS] == ("TABLE", 7)


def test_live_a_quote_in_a_table_name_reaches_the_kind_read(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """A table whose name holds a single quote, made transient outside forge, then 7 days
    declared: the kind read finds it (the provider escapes the quote in ``SHOW TABLES LIKE``),
    so the apply keeps it at 1 day instead of failing on it, and says so."""
    name = "READER'S_LOANS"
    _write(tmp_path, _contract(live_db, _expose("notes", live_db, name, None)))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    with contextlib.closing(sf_connection.cursor()) as cur:
        cur.execute(
            f"CREATE OR REPLACE TRANSIENT TABLE {_quoted(live_db)}.{_quoted(_SCHEMA)}."
            f"{_quoted(name)} (BOOK_ID NUMBER(38,0) NOT NULL, BRANCH VARCHAR)"
        )
    assert _tables(sf_connection, live_db)[name] == ("TRANSIENT", 1)

    _write(tmp_path, _contract(live_db, _expose("notes", live_db, name, 7)))
    applied = _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert "is a transient table" in applied, applied[-2000:]
    assert _tables(sf_connection, live_db)[name] == ("TRANSIENT", 1)
    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]


def _project(workdir: Path, *, transient: bool) -> Dict[str, Any]:
    """A dbt project of the product's own with one ``table`` model building the loans table, and
    the build that runs it. ``transient=False`` sets what forge pins in a project ``fluid generate
    transformation`` writes for a table that keeps more than a day."""
    project = workdir / "transform"
    (project / "models").mkdir(parents=True, exist_ok=True)
    (project / "dbt_project.yml").write_text(
        'name: library\nversion: "1.0.0"\nprofile: library\nmodel-paths: ["models"]\n',
        encoding="utf-8",
    )
    pin = "" if transient else ", transient=false"
    (project / "models" / "loans.sql").write_text(
        f"{{{{ config(materialized='table', alias='{_LOANS}'{pin}) }}}}\n"
        "select 1::number(38,0) as BOOK_ID, 'NORTH' as BRANCH\n",
        encoding="utf-8",
    )
    return {
        "pattern": "hybrid-reference",
        "engine": "dbt-snowflake",
        "repository": "./transform",
        "properties": {"model": "loans"},
    }


def test_live_a_permanent_model_heals_a_transient_table_in_one_apply(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """A table an earlier build made transient, then the model made permanent and 7 days
    declared: one build-mode apply keeps the transient table at 1 day before the build, and sets
    7 days after it. A second rebuild resets the retention, and the apply after
    it sets it again."""
    pytest.importorskip("dbt.adapters.snowflake")
    build = _project(tmp_path, transient=True)
    _write(tmp_path, _contract(live_db, _expose("loans", live_db, _LOANS, None), build=build))
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _tables(sf_connection, live_db)[_LOANS] == ("TRANSIENT", 1)

    build = _project(tmp_path, transient=False)
    _write(tmp_path, _contract(live_db, _expose("loans", live_db, _LOANS, 7), build=build))
    healed = _ok(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert "is a transient table" in healed, healed[-2000:]
    assert _tables(sf_connection, live_db)[_LOANS] == ("TABLE", 7)
    assert _time_travel(tmp_path, "loans").get("status") == "pass"
    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]
    assert "is a transient table" not in replan

    created = _created_on(sf_connection, live_db, _LOANS)
    _ok(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _created_on(sf_connection, live_db, _LOANS) != created, "the build did not recreate it"
    assert _tables(sf_connection, live_db)[_LOANS] == ("TABLE", 7)


def test_live_a_model_that_builds_a_transient_table_is_said_and_never_fails(
    sf_connection, live_db, tmp_path: Path
) -> None:
    """A project's own model that builds a transient table, and 7 days declared: every apply
    succeeds, the table keeps 1 day, the plan says why with the way on, and verify fails on
    the transient table."""
    pytest.importorskip("dbt.adapters.snowflake")
    build = _project(tmp_path, transient=True)
    _write(tmp_path, _contract(live_db, _expose("loans", live_db, _LOANS, 7), build=build))
    built = _ok(tmp_path, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")
    assert _tables(sf_connection, live_db)[_LOANS] == ("TRANSIENT", 1)
    assert "is a transient table, which keeps 1 day of Time Travel at most" in built, built[-2000:]
    assert "+transient: false" in built

    again = _ok(tmp_path, "apply", "contract.fluid.yaml", "--yes")
    assert "is a transient table" in again
    assert _tables(sf_connection, live_db)[_LOANS] == ("TRANSIENT", 1)
    replan = _ok(tmp_path, "apply", "contract.fluid.yaml", "--dry-run")
    assert re.search(r"tofu plan: \+0 ~0 -0", replan), replan[-1500:]

    verified = _time_travel(tmp_path, "loans")
    assert verified.get("status") == "fail", verified
    assert "it is a transient table, which keeps 1 day at most" in verified["message"]
