# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The catalog-move probe re-emits a moved expose as the old release saw it. Only the Iceberg
storage refusal of that re-emit means "nothing emitted": every other refusal still stops it."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.catalog_moves import detect_catalog_moves
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

VOLUME = "snowflake_external_volume.garden_beds_vol_FLUID_GARDEN_BEDS_VOL"
TABLE = "snowflake_table.garden_beds_GARDEN_DB_BEDS_PLOTS"


def _contract() -> Dict[str, Any]:
    # A Lakekeeper warehouse is a catalog name: an earlier release gave the expose a volume.
    location = {
        "database": "GARDEN_DB",
        "schema": "BEDS",
        "table": "PLOTS",
        "catalog": "lakekeeper",
        "warehouse": "garden",
        "uri": "http://lakekeeper:8181/catalog",
    }
    return {
        "id": "garden.beds",
        "name": "Garden beds",
        "exposes": [
            {
                "exposeId": "plots",
                "binding": {"platform": "snowflake", "format": "iceberg", "location": location},
                "contract": {"schema": [{"name": "PLOT_ID", "type": "integer"}]},
            }
        ],
    }


class _RefusesTheOldView(SnowflakeIacPlugin):
    """The real plugin, except that the re-emit of the old view refuses with ``kind``."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.emits = 0

    def emit(self, contract: Any, actions: Any = ()) -> Dict[str, Any]:
        self.emits += 1
        if self.emits > 1:
            raise UnsupportedBindingError(self.kind, "refused by the test")
        return super().emit(contract, actions)


def _detect(plugin: SnowflakeIacPlugin, state: List[str]) -> Any:
    return detect_catalog_moves(plugin, _contract(), state)


def test_another_refusal_in_the_old_view_still_stops_the_probe() -> None:
    with pytest.raises(UnsupportedBindingError) as caught:
        _detect(_RefusesTheOldView("snowflake-binding-shape"), [TABLE, VOLUME])
    assert caught.value.kind == "snowflake-binding-shape"


def test_the_storage_refusal_still_finds_the_old_volume() -> None:
    plugin = _RefusesTheOldView("snowflake-iceberg-storage")
    assert _detect(plugin, [TABLE, VOLUME]) == (VOLUME,)
    assert plugin.emits == 2
