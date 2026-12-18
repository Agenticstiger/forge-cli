# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A grant on a Snowflake table waits for the table's column masks.

A build that recreates a governed table drops its grants and its masks, and the apply after the
build attaches both again. Were they attached side by side, a reader's grant could land before
its mask, and a mask that fails would leave the reader on an unmasked column. Each grant on the
table therefore depends on every mask attachment of that table, so a failed mask leaves the
grant unapplied.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

from .test_snowflake_governance import _contract, _expose

pytestmark = pytest.mark.unit

APPLICATION = "snowflake_table_column_masking_policy_application"


def _table_grants(resources: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        body
        for body in resources["snowflake_grant_privileges_to_account_role"].values()
        if "on_schema_object" in body
    ]


def test_each_grant_on_the_table_waits_for_every_mask_of_it() -> None:
    resources = SnowflakeIacPlugin().emit(_contract())
    masks = sorted(f"{APPLICATION}.{key}" for key in resources[APPLICATION])
    assert len(masks) == 2
    grants = _table_grants(resources)
    assert len(grants) == 2
    for grant in grants:
        assert sorted(grant["depends_on"]) == masks


def test_usage_grants_wait_for_nothing() -> None:
    resources = SnowflakeIacPlugin().emit(_contract())
    usage = [
        body
        for body in resources["snowflake_grant_privileges_to_account_role"].values()
        if "on_schema_object" not in body
    ]
    assert usage and all("depends_on" not in body for body in usage)


def test_a_table_with_no_mask_grants_without_waiting() -> None:
    contract = _contract()
    _expose(contract)["policy"]["authz"].pop("columnRestrictions")
    resources = SnowflakeIacPlugin().emit(contract)
    assert APPLICATION not in resources
    grants = _table_grants(resources)
    assert grants and all("depends_on" not in grant for grant in grants)
