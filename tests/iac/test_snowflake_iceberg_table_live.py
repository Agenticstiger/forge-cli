# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` and ``fluid verify`` on real Snowflake for an Iceberg expose on Snowflake's own
storage (``external_volume: SNOWFLAKE_MANAGED``).

The module creates an Iceberg table, with the expose's grant and the product's tags, and a second
apply changes nothing. ``fluid verify`` reads the table as Iceberg. A plain table that the contract
now declares Iceberg stops at the data-loss gate with a note that names it, and keeps its rows; under
``--allow-data-loss`` the apply refuses it too, and once the plain table is dropped the next apply
creates the Iceberg table.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). Each test names its database and role with
``LIVE_NAMES`` and drops both afterwards.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, Tuple

import pytest
import yaml

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_rows

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "LENDING"
# An underscore, which ``SHOW ... LIKE`` reads as a wildcard unless escaped.
_TABLE = "BOOK_LOANS"
_READER = "group:readers@library.example"
_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}


def _fluid(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )


def _contract(database: str, role: str, fmt: str = "iceberg", **binding: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.iceberg",
        "name": "Book loans",
        "description": "loans of the lending desk",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "circulation"}},
        "accessPolicy": {"grants": [{"principal": _READER, "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": fmt,
                    "location": {"database": database, "schema": _SCHEMA, "table": _TABLE},
                    "principals": {_READER: role},
                    **binding,
                },
                "contract": {
                    "schema": [
                        {"name": "LOAN_ID", "type": "integer", "required": True},
                        {"name": "BORROWED_ON", "type": "date"},
                    ]
                },
            }
        ],
    }


@pytest.fixture()
def iceberg_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, str, Path]]:
    database = LIVE_NAMES.snowflake_database("ICEBERG")
    role = f"{database}_READER"
    sf_rows(sf_connection, f'CREATE ROLE IF NOT EXISTS "{role}"')
    try:
        yield database, role, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP ROLE IF EXISTS "{role}"')


def _apply(workdir: Path, contract: Dict[str, Any], *extra: str) -> subprocess.CompletedProcess:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    return _fluid("apply", "contract.fluid.yaml", "--mode", "amend", "--yes", *extra, cwd=workdir)


def _verify(workdir: Path, contract: Dict[str, Any]) -> Dict[str, Any]:
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False))
    report = workdir / "report.json"
    _fluid("verify", "contract.fluid.yaml", "--out", str(report), cwd=workdir)
    loaded = json.loads(report.read_text()) if report.exists() else {}
    return loaded.get("results", {}).get("loans", {})


def _iceberg_row(conn: Any, database: str) -> Dict[str, Any]:
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(f'SHOW ICEBERG TABLES LIKE \'{_TABLE}\' IN SCHEMA "{database}"."{_SCHEMA}"')
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, row, strict=True)) for row in cur.fetchall()]
    return next((row for row in rows if row["name"] == _TABLE), {})


def _out(run: subprocess.CompletedProcess) -> str:
    return (run.stdout or "") + (run.stderr or "")


def test_a_managed_iceberg_expose_is_an_iceberg_table_and_a_second_apply_changes_nothing(
    iceberg_db, sf_connection
) -> None:
    database, role, workdir = iceberg_db
    contract = _contract(database, role, **_MANAGED)

    first = _apply(workdir, contract)
    assert first.returncode == 0, _out(first)[-4000:]
    row = _iceberg_row(sf_connection, database)
    assert row.get("external_volume_name") == "SNOWFLAKE_MANAGED", row
    assert row.get("catalog_name") == "SNOWFLAKE", row

    qualified = f'"{database}"."{_SCHEMA}"."{_TABLE}"'
    grants = sf_rows(sf_connection, f"SHOW GRANTS ON TABLE {qualified}")
    assert any(g[1] == "SELECT" and str(g[5]).strip('"') == role for g in grants), grants
    tags = {
        str(name).upper(): value
        for name, value in sf_rows(
            sf_connection,
            f'SELECT TAG_NAME, TAG_VALUE FROM TABLE("{database}".INFORMATION_SCHEMA.'
            f"TAG_REFERENCES('{qualified}', 'table'))",
        )
    }
    assert tags.get("FLUID_PRODUCT_ID") == "library.loans.iceberg", tags

    second = _apply(workdir, contract)
    assert second.returncode == 0, _out(second)[-4000:]
    assert "tofu plan: +0 ~0 -0" in second.stdout, second.stdout[-4000:]

    result = _verify(workdir, contract)
    assert result.get("dimensions", {}).get("iceberg", {}).get("status") == "pass", result


#: A column of each kind an Iceberg table holds, with what Snowflake reports for it. The
#: provider writes a bare VARCHAR, BINARY, TIME or TIMESTAMP at the length or scale of a plain
#: table, which Snowflake refuses for an Iceberg table.
_EVERY_KIND = {
    "LOAN_ID": ("integer", "NUMBER(38,0)"),
    "TITLE": ("string", "VARCHAR(134217728)"),
    "SHELF_CODE": ("varchar(8)", "VARCHAR(134217728)"),
    "FEE": ("decimal(6,2)", "NUMBER(6,2)"),
    "RATE": ("double", "FLOAT"),
    "RETURNED": ("boolean", "BOOLEAN"),
    "BORROWED_ON": ("date", "DATE"),
    "OPENS_AT": ("time", "TIME(6)"),
    "CLOSES_AT": ("time(3)", "TIME(6)"),
    "BORROWED_AT": ("timestamp", "TIMESTAMP_NTZ(6)"),
    "SCANNED_AT": ("timestamp_ltz", "TIMESTAMP_LTZ(6)"),
    "COVER": ("binary", "BINARY(67108864)"),
    "THUMBNAIL": ("varbinary", "BINARY(67108864)"),
}


def test_a_managed_iceberg_expose_takes_a_column_of_each_kind(iceberg_db, sf_connection) -> None:
    database, role, workdir = iceberg_db
    contract = _contract(database, role, **_MANAGED)
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": name, "type": declared, **({"required": True} if name == "LOAN_ID" else {})}
        for name, (declared, _) in _EVERY_KIND.items()
    ]

    first = _apply(workdir, contract)
    assert first.returncode == 0, _out(first)[-4000:]
    qualified = f'"{database}"."{_SCHEMA}"."{_TABLE}"'
    described = {row[0]: row[1] for row in sf_rows(sf_connection, f"DESCRIBE TABLE {qualified}")}
    assert described == {name: held for name, (_, held) in _EVERY_KIND.items()}, described

    second = _apply(workdir, contract)
    assert second.returncode == 0, _out(second)[-4000:]
    assert "tofu plan: +0 ~0 -0" in second.stdout, second.stdout[-4000:]

    dimensions = _verify(workdir, contract).get("dimensions", {})
    for name in ("structure", "types", "constraints", "iceberg"):
        assert dimensions.get(name, {}).get("status") == "pass", (name, dimensions)


def test_a_plain_table_the_contract_now_declares_iceberg_stops_at_the_gate(
    iceberg_db, sf_connection
) -> None:
    database, role, workdir = iceberg_db
    plain = _apply(workdir, _contract(database, role, fmt="snowflake_table"))
    assert plain.returncode == 0, _out(plain)[-4000:]
    qualified = f'"{database}"."{_SCHEMA}"."{_TABLE}"'
    sf_rows(sf_connection, f"INSERT INTO {qualified} (LOAN_ID) VALUES (42)")
    iceberg = _contract(database, role, **_MANAGED)

    result = _verify(workdir, iceberg)
    dimension = result.get("dimensions", {}).get("iceberg", {})
    assert dimension.get("status") == "fail", result
    assert "not an Iceberg table" in json.dumps(dimension), dimension

    stopped = _apply(workdir, iceberg)
    assert stopped.returncode != 0
    assert "opentofu_data_loss_gate" in _out(stopped), _out(stopped)[-4000:]
    # The note is wrapped to the terminal width.
    printed = " ".join(stopped.stdout.split())
    assert f'"{database}"."{_SCHEMA}"."{_TABLE}" is a plain table' in printed, printed
    assert sf_rows(sf_connection, f"SELECT COUNT(*) FROM {qualified}")[0][0] == 1
    assert _iceberg_row(sf_connection, database) == {}

    # One apply cannot replace it, so --allow-data-loss is refused before tofu runs.
    refused = _apply(workdir, iceberg, "--allow-data-loss")
    assert refused.returncode != 0
    assert "snowflake-iceberg-replacement" in _out(refused), _out(refused)[-4000:]
    assert sf_rows(sf_connection, f"SELECT COUNT(*) FROM {qualified}")[0][0] == 1

    # The way forward the note gives: drop the plain table, then apply.
    sf_rows(sf_connection, f"DROP TABLE {qualified}")
    created = _apply(workdir, iceberg)
    assert created.returncode == 0, _out(created)[-4000:]
    row = _iceberg_row(sf_connection, database)
    assert row.get("external_volume_name") == "SNOWFLAKE_MANAGED", row
    assert sf_rows(sf_connection, f"SELECT COUNT(*) FROM {qualified}")[0][0] == 0
