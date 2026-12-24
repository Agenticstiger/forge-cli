# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table the catalog gives no columns for stops the forge, by name."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fluid_build.copilot.agents.logical_agent import LogicalAgent
from fluid_build.copilot.catalog.base import CatalogConfigError
from fluid_build.copilot.catalog.models import CatalogColumn, CatalogScope, CatalogTable


def test_the_table_without_columns_is_named_and_nothing_is_modelled(monkeypatch):
    tables = {
        "db.plants": [CatalogColumn(name="plant_id", data_type="STRING")],
        "db.orders": [],
    }

    def table(fqn: str) -> CatalogTable:
        return CatalogTable(fqn=fqn, name=fqn.split(".")[-1], columns=tables[fqn])

    adapter = SimpleNamespace(
        name="garden", list_tables=lambda scope: [table(fqn) for fqn in tables], get_table=table
    )
    agent = LogicalAgent()
    monkeypatch.setattr(agent._modeler, "from_tables", lambda *_a, **_k: pytest.fail("modelled"))

    with pytest.raises(CatalogConfigError) as refused:
        agent.from_catalog(
            None, name="shop", adapter=adapter, scope=CatalogScope(), technique="dimensional"
        )

    assert "db.orders" in refused.value.message and "db.plants" not in refused.value.message
    assert "--tables" in refused.value.suggestions[0]
