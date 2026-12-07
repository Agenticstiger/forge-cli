# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The two products of the logical asset tests: a producer whose expose is bound per environment
(``{{ env.X }}``, so no storage asset can be computed when its DAG is generated) and a consumer
whose DAG runs when that expose is updated. Shared by the rendering tests and the one that loads
both in a real Airflow (``test_logical_assets_airflow_live.py``).
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

TEMPLATED = {
    "platform": "local",
    "format": "parquet",
    "location": {"path": "{{ env.GARDEN_DATA_DIR }}/sites/sites.parquet"},
}
#: The logical asset of the producer's expose.
SITES = "x-fluid://garden.sites_v1/sites"


def producer() -> Dict[str, Any]:
    return {
        "id": "garden.sites_v1",
        "builds": [
            {
                "id": "ingest_sites",
                "engine": "sql",
                "outputs": ["sites"],
                "execution": {"trigger": {"type": "schedule", "schedule": "0 4 * * *"}},
            }
        ],
        "exposes": [{"exposeId": "sites", "binding": copy.deepcopy(TEMPLATED)}],
    }


def consumer(datasets: List[Any], **trigger: Any) -> Dict[str, Any]:
    return {
        "id": "garden.inventory_v1",
        "consumes": [{"productId": "garden.sites_v1", "exposeId": "sites"}],
        "builds": [
            {
                "id": "build-inventory",
                "engine": "sql",
                "outputs": ["inventory"],
                "execution": {
                    "trigger": {
                        "type": "dataset",
                        "datasets": datasets,
                        "datasetsOperator": "all",
                        **trigger,
                    }
                },
            }
        ],
        "exposes": [{"exposeId": "inventory", "binding": copy.deepcopy(TEMPLATED)}],
    }
