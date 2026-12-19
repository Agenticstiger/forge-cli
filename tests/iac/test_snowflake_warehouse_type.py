# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A warehouse the Snowflake module creates is a STANDARD warehouse.

The module sizes a dedicated warehouse (X-Small) and suspends it after 60 seconds idle. A
warehouse created without a type takes the account's default type, and where that is
ADAPTIVE neither the size nor the auto-suspend is kept. Provider 2.25 sends STANDARD itself,
so the type is written to keep it so whatever the provider's default becomes.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

import pytest

from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]


def _contract(packaging: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "id": "garden-beds",
        "name": "Garden beds",
        "exposes": [
            {
                "exposeId": "plantings",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": "GARDEN",
                        "schema": "BEDS",
                        "table": "PLANTINGS",
                        "warehouse": "GARDEN_WH",
                    },
                },
                "contract": {"schema": [{"name": "BED_ID", "type": "string"}]},
            }
        ],
    }
    if packaging is not None:
        contract["packaging"] = packaging
    return contract


def test_an_owned_warehouse_is_standard_and_keeps_its_size_and_suspend():
    resources = SnowflakeIacPlugin().emit(_contract({"mode": "isolated", "pool": "garden-pool"}))
    (warehouse,) = resources["snowflake_warehouse"].values()
    assert warehouse["name"] == "GARDEN_WH"
    assert warehouse["warehouse_type"] == "STANDARD"
    assert warehouse["warehouse_size"] == "XSMALL"
    assert warehouse["auto_suspend"] == 60
    assert warehouse["initially_suspended"] == "true"


@pytest.mark.parametrize(
    "packaging",
    [None, {"mode": "shared", "pool": "garden-pool"}],
    ids=["no-packaging", "shared"],
)
def test_a_warehouse_the_module_does_not_own_is_not_created(packaging):
    assert "snowflake_warehouse" not in SnowflakeIacPlugin().emit(_contract(packaging))
