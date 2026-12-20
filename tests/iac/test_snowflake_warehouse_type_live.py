# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``tofu apply`` on real Snowflake: the warehouse the module owns is a STANDARD warehouse.

A contract that owns its warehouse (``packaging`` isolated) applies a STANDARD X-Small warehouse
with a 60 second auto-suspend, which suspends it once the apply has stopped using it, and plans
again with no change. A
warehouse created by a module without the type plans no change when the type is added:
provider 2.25 created it STANDARD already.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). Each test names its database and its
warehouse with ``LIVE_NAMES`` and drops them afterwards.
"""

from __future__ import annotations

import contextlib
import json
import time
from typing import Any, Dict, Iterator

import pytest

from fluid_build.iac import runner

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_WRITTEN = {"type": "STANDARD", "size": "X-Small", "auto_suspend": 60}
_NO_CHANGE = {"add": 0, "change": 0, "remove": 0}


def _contract(database: str, warehouse: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds.plantings",
        "name": "Garden plantings",
        "metadata": {"layer": "Silver", "owner": {"team": "garden"}},
        "packaging": {"mode": "isolated", "pool": "garden-pool"},
        "exposes": [
            {
                "exposeId": "plantings",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": database,
                        "schema": "BEDS",
                        "table": "PLANTINGS",
                        "warehouse": warehouse,
                    },
                },
                "contract": {"schema": [{"name": "BED_ID", "type": "string"}]},
            }
        ],
    }


@pytest.fixture()
def warehouse_name(sf_connection: Any) -> Iterator[str]:
    name = LIVE_NAMES.snowflake_database("WH")
    try:
        yield name
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP WAREHOUSE IF EXISTS "{name}"')


def _shown(conn: Any, name: str) -> Dict[str, Any]:
    with contextlib.closing(conn.cursor()) as cur:
        cur.execute(f"SHOW WAREHOUSES LIKE '{name}'")
        columns = [column[0].lower() for column in cur.description]
        (row,) = cur.fetchall()
    found = dict(zip(columns, row, strict=True))
    return {key: found[key] for key in (*_WRITTEN, "state")}


def _written(conn: Any, name: str) -> Dict[str, Any]:
    return {key: value for key, value in _shown(conn, name).items() if key in _WRITTEN}


def _suspends(conn: Any, name: str, within: float = 240.0) -> bool:
    """Whether the warehouse suspends itself within ``within`` seconds: an ADAPTIVE one keeps
    no auto-suspend. ``SHOW WAREHOUSES`` runs on no warehouse, so asking does not wake it."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if _shown(conn, name)["state"] == "SUSPENDED":
            return True
        time.sleep(10)
    return False


def test_an_owned_warehouse_applies_standard_and_plans_again_with_no_change(
    tofu_project, live_db, warehouse_name, sf_connection
) -> None:
    tofu_project.apply_ok(_contract(live_db, warehouse_name))
    assert _written(sf_connection, warehouse_name) == _WRITTEN
    assert _suspends(sf_connection, warehouse_name)

    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert runner.change_summary(replan) == _NO_CHANGE


def test_a_warehouse_made_without_the_type_plans_no_change_when_it_is_added(
    tofu_project, live_db, warehouse_name, sf_connection
) -> None:
    # The module as it was written before the type: the same warehouse with no warehouse_type.
    module = json.loads(tofu_project.emit(_contract(live_db, warehouse_name)))
    (body,) = module["resource"]["snowflake_warehouse"].values()
    del body["warehouse_type"]
    (tofu_project.workdir / "main.tf.json").write_text(json.dumps(module), encoding="utf-8")
    for step in (tofu_project.init, tofu_project.plan, tofu_project.apply):
        result = step()
        assert result.ok, result.stderr or result.stdout
    assert _written(sf_connection, warehouse_name) == _WRITTEN

    tofu_project.emit(_contract(live_db, warehouse_name))
    replan = tofu_project.plan()
    assert replan.ok, replan.stderr or replan.stdout
    assert runner.change_summary(replan) == _NO_CHANGE
