# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a plan that fails both the region check and the role check shows both.

Each check has its own one-line explanation, and each answers only when its check is the plan's
only error. With the account in another region than the contract declares and a reader role that
does not exist, the plan stops on both postconditions, neither explanation answers, and the plan's
own output, which names both, is what is shown. Nothing is created: the test only plans.

Skips unless ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the fixtures of ``tests/iac/conftest.py``).
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.policy.sovereignty import snowflake_region_code

from .conftest import (
    LIVE_NAMES,
    LIVE_SKIP_REASON,
    LIVE_SNOWFLAKE_ENABLED,
    sf_rows,
    snowflake_plugin,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]


def _contract(database: str, region: str, reader: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plots.region_roles",
        "name": "Garden plots",
        "metadata": {"owner": {"team": "allotments"}},
        "exposes": [
            {
                "exposeId": "plots",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": database,
                        "schema": "ALLOTMENTS",
                        "table": "PLOTS",
                        "region": region,
                    },
                },
                "contract": {"schema": [{"name": "PLOT_ID", "type": "integer"}]},
                "policy": {"authz": {"readers": [f"role:{reader}"]}},
            }
        ],
    }


def test_a_plan_that_fails_both_checks_is_shown_whole(tofu_project, live_db, sf_connection):
    ((live,),) = sf_rows(sf_connection, "SELECT CURRENT_REGION()")
    other = "us-east-1" if snowflake_region_code(str(live)) == "eu-west-1" else "eu-west-1"
    absent = f"{LIVE_NAMES.snowflake}_ROLES_ABSENT"
    contract = _contract(live_db, other, absent)

    tofu_project.emit(contract)
    init = tofu_project.init()
    assert init.ok, init.stderr or init.stdout
    plan = tofu_project.plan()
    output = (plan.stdout or "") + (plan.stderr or "")

    assert not plan.ok, output[-3000:]
    assert f"binding.location.region {other}" in output, output[-3000:]
    assert absent in output, output[-3000:]
    # Two errors: neither one-line explanation answers, so the whole output is shown.
    assert snowflake_plugin().explain_plan_failure(output, contract, []) is None
