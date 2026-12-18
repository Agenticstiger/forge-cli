# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The grant on a Snowflake relation names the relation's own object type.

Snowflake lists a grant on an Iceberg table as ``granted_on ICEBERG_TABLE``. A grant the module
made with ``object_type TABLE`` reads back as missing, so every later apply granted it again.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

READER = "group:members@gym.example"


def _contract(fmt: str, **binding: Any) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "GYM_DB", "schema": "CLASSES"}
    location["view" if fmt == "snowflake_view" else "table"] = "BOOKINGS"
    if fmt == "snowflake_view":
        location["query"] = "SELECT 1 AS BOOKING_ID"
    return {
        "id": "gym.bookings",
        "name": "Bookings",
        "accessPolicy": {"grants": [{"principal": READER, "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "bookings",
                "binding": {
                    "platform": "snowflake",
                    "format": fmt,
                    "location": location,
                    "principals": {READER: "GYM_READER"},
                    **binding,
                },
                "contract": {"schema": [{"name": "BOOKING_ID", "type": "integer"}]},
            }
        ],
    }


def _object_types(contract: Dict[str, Any]) -> List[str]:
    resources = get_iac_plugin("snowflake").emit(contract)
    grants = resources.get("snowflake_grant_privileges_to_account_role") or {}
    return sorted(
        body["on_schema_object"]["object_type"]
        for body in grants.values()
        if "on_schema_object" in body
    )


@pytest.mark.parametrize(
    ("fmt", "binding", "expected"),
    [
        (
            "iceberg",
            {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}},
            "ICEBERG TABLE",
        ),
        ("snowflake_table", {}, "TABLE"),
        ("snowflake_view", {}, "VIEW"),
    ],
)
def test_the_grant_names_the_relation_s_own_object_type(
    fmt: str, binding: Dict[str, Any], expected: str
) -> None:
    types = _object_types(_contract(fmt, **binding))
    assert types and set(types) == {expected}, types
