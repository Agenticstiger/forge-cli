# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The session-zone note of ``DATE(x)`` names the types the Databricks writer declares as TIMESTAMP.

The rules path holds its own list of them (it may not import the type table, whose BigQuery path
reaches the IaC emitters); this pins the list to the table for every timestamp FLUID SQL/1 reads.
"""

from __future__ import annotations

import pytest

from fluid_build.data_rules._lint import _DATABRICKS_LOCAL_ZONE_TYPES
from fluid_build.fluid_sql._types import _TIMESTAMP_TYPES
from fluid_build.util import type_table

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("declared", sorted(_TIMESTAMP_TYPES))
def test_the_list_agrees_with_the_type_table(declared: str) -> None:
    written = type_table.sql_type(declared, "databricks")
    assert (declared in _DATABRICKS_LOCAL_ZONE_TYPES) == (written == "timestamp"), (
        declared,
        written,
    )
