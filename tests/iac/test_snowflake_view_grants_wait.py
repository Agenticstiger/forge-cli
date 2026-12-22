# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A grant on a Snowflake view over a governed table waits for the table's policies.

Each grant on a view that reads a table with a row access policy or a column mask depends on the
table and its column mask applications, in the module ``fluid generate iac`` writes as in the one
the apply emits, so an apply makes the grant after them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.providers.snowflake_view_reads import governed_views

pytestmark = pytest.mark.unit

PLUGIN = get_iac_plugin("snowflake")
TABLE = "snowflake_table.garden_sites_GARDEN_S_SITES"
MASK = (
    "snowflake_table_column_masking_policy_application."
    "garden_sites_garden_sites_GARDEN_S_SITES_mask_COUNTRY"
)
VIEW = "snowflake_view.garden_sites_GARDEN_S_SITES_V"


def _table(*, governed: bool = True, rows: bool = True) -> Dict[str, Any]:
    authz: Dict[str, Any] = {}
    if governed:
        authz["columnRestrictions"] = [
            {
                "principal": "role:READER",
                "columns": ["COUNTRY"],
                "access": "mask",
                "mask": "last_four",
            }
        ]
        if rows:
            authz["rowFilters"] = [{"principal": "role:READER", "where": "STATUS = 'open'"}]
    expose: Dict[str, Any] = {
        "exposeId": "sites",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "GARDEN", "schema": "S", "table": "SITES"},
        },
        "contract": {
            "schema": [
                {"name": "SITE_ID", "type": "integer"},
                {"name": "COUNTRY", "type": "string"},
                {"name": "STATUS", "type": "string"},
            ]
        },
    }
    if authz:
        expose["policy"] = {"authz": authz}
    return expose


def _view(query: str = "SELECT * FROM sites", name: str = "SITES_V") -> Dict[str, Any]:
    return {
        "exposeId": name.lower(),
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_view",
            "location": {"database": "GARDEN", "schema": "S", "view": name, "query": query},
        },
        "policy": {"authz": {"readers": ["role:READER"]}},
    }


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.sites",
        "name": "Garden sites",
        "exposes": list(exposes),
    }


def _view_grant(module: Dict[str, Any], view: str = VIEW) -> Dict[str, Any]:
    (grant,) = [
        body
        for body in module["snowflake_grant_privileges_to_account_role"].values()
        if (body.get("on_schema_object") or {}).get("object_name")
        == "${" + view + ".fully_qualified_name}"
    ]
    return grant


def test_a_grant_on_a_view_over_a_governed_table_waits_for_its_masks_and_row_filter() -> None:
    grant = _view_grant(PLUGIN.emit(_contract(_view(), _table())))
    assert grant["depends_on"] == [TABLE, MASK]


def test_a_mask_alone_is_enough_to_wait_for() -> None:
    grant = _view_grant(PLUGIN.emit(_contract(_view(), _table(rows=False))))
    assert grant["depends_on"] == [TABLE, MASK]


def test_a_grant_on_a_view_over_a_table_with_no_policy_waits_for_nothing_more() -> None:
    assert "depends_on" not in _view_grant(PLUGIN.emit(_contract(_view(), _table(governed=False))))


def test_a_view_over_a_view_over_a_governed_table_waits_too() -> None:
    module = PLUGIN.emit(_contract(_table(), _view(), _view("SELECT * FROM sites_v", "OPEN_SITES")))
    grant = _view_grant(module, "snowflake_view.garden_sites_GARDEN_S_OPEN_SITES")
    assert grant["depends_on"] == [TABLE, MASK]


def test_a_view_whose_body_cannot_be_read_waits_for_every_governed_table() -> None:
    module = PLUGIN.emit(_contract(_view("SELECT * FROM IDENTIFIER('X')"), _table()))
    assert governed_views(module) == {VIEW: [TABLE]}
    assert _view_grant(module)["depends_on"] == [TABLE, MASK]


def test_the_module_generate_iac_writes_carries_both_waits(tmp_path: Path) -> None:
    """``fluid generate iac`` writes the module a person applies with their own ``tofu``: the
    view waits for its table, and the view's grant for the table's mask and row filter."""
    from fluid_build.cli import main

    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(_view(), _table()), sort_keys=False), encoding="utf-8")
    assert main(["generate", "iac", str(path), "--out", str(tmp_path / "out")]) == 0

    module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
    resources = module["resource"]
    (view,) = resources["snowflake_view"].values()
    assert TABLE in view["depends_on"]
    assert _view_grant(resources)["depends_on"] == [TABLE, MASK]


@pytest.mark.parametrize(
    "view, object_type, object_name, waits",
    [
        ("SITES_V", "VIEW", 'GARDEN.S."SITES_V"', True),
        ("SITES_V", "VIEW", "GARDEN.S.SITES_V", True),
        ("sites_v", "VIEW", "GARDEN.S.sites_v", True),
        ("sites_v", "VIEW", 'GARDEN.S."sites_v"', True),
        ("SITES_V", "TABLE", "GARDEN.S.SITES_V", True),
        ("SITES_V", "VIEW", "GARDEN.S.sites_v", False),
        ("SITES_V", "VIEW", "GARDEN.S.PLOTS_V", False),
        ("SITES_V", "VIEW", "S.SITES_V", False),
        ("SITES_V", "STREAM", "GARDEN.S.SITES_V", False),
    ],
    ids=[
        "quoted",
        "unquoted",
        "lower case unquoted",
        "lower case quoted",
        "as a table",
        "another case",
        "another view",
        "no database",
        "another object type",
    ],
)
def test_a_grant_that_names_the_view_by_its_name_waits_too(
    view: str, object_type: str, object_name: str, waits: bool
) -> None:
    """A grant the legacy ``security.access_control.grants`` writes names its object by a
    literal name, not a reference, and the provider reads each part of it as written. A table
    and a view share one namespace in a schema, so a relation type with the view's name is the
    view."""
    module = PLUGIN.emit(_contract(_view(name=view), _table()))
    module["snowflake_grant_privileges_to_account_role"]["legacy"] = {
        "account_role_name": "ANALYST",
        "privileges": ["SELECT"],
        "on_schema_object": {"object_type": object_type, "object_name": object_name},
    }
    from fluid_build.iac.providers import snowflake_view_reads

    snowflake_view_reads.order_grants(module)
    legacy = module["snowflake_grant_privileges_to_account_role"]["legacy"]
    assert legacy.get("depends_on") == ([TABLE, MASK] if waits else None)
