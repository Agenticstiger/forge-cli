# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Minimal fixture: filesystem CSV source, single stream, full_refresh."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict


def minimal_acquisition_contract(workdir: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.conformance_minimal",
        "name": "Conformance: minimal acquisition",
        "metadata": {
            "layer": "Bronze",
            "productType": "SDP",
            "owner": {"team": "core", "email": "core@co.example"},
        },
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "duckdb",
                "capabilities": ["full_refresh"],
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "connection": {"uri": f"{workdir}/in/*.csv"},
                        "mode": "full_refresh",
                        "reader": {"format": "csv", "options": {"header": True}},
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["data"],
            }
        ],
        "exposes": [
            {
                "exposeId": "data",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": f"{workdir}/out/data.parquet"},
                },
                "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
            }
        ],
    }


def write_minimal_input(workdir: str) -> None:
    """Write the CSV the minimal contract reads, at ``<workdir>/in/customers.csv``."""
    source = Path(workdir) / "in"
    source.mkdir(parents=True, exist_ok=True)
    rows = ["id,name,city", "1,Ada,Leeds", "2,Grace,Bath", "3,Alan,York"]
    (source / "customers.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
