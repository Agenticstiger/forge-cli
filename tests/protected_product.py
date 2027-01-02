# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A bike hire's product with every part that the extensions of privacy, placeholders, data
profiles and outside producers hold, in FLUID 0.7.7 and as ``into_extensions`` moves it to 0.8.0,
and the files it describes.

Each setting that nobody outside may learn holds a text that can be searched for
(:data:`MARKS`), so that a test can tell where it went.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import yaml

from fluid_build import _forge_extensions as ext

PREVIEW = "0.8.0-preview.1"

#: The name of a secret and of a family, and a band: what only the written contract says.
MARKS = ("FLUID_DISTORTION_MARKERENV", "distortion.markerring", "MARKERfamily", "3131", "MARKERtbd")
SECRET = "MARKER-value-of-the-secret-0123456789abcdef"  # pragma: allowlist secret - made up


def _column(name: str, kind: str, **more: Any) -> Dict[str, Any]:
    return {"name": name, "type": kind, **more}


def old_product() -> Dict[str, Any]:
    """The product in FLUID 0.7.7."""
    trips = {
        "exposeId": "trips",
        "title": "Trips",
        "kind": "table",
        "version": "1.0.0",
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": "data/trips.csv", "table": "trips"},
        },
        "contract": {
            "schema": [
                _column("trip_id", "string", required=True),
                _column("rider", "string", sensitivity="pii"),
                _column("station", "string", placeholders={"prefixes": ["MARKERtbd"]}),
                _column("fee", "decimal(12,2)", sensitivity="confidential"),
                _column("day", "date"),
            ]
        },
        "policy": {
            "classification": "Internal",
            "privacy": {
                "contributorKey": ["rider"],
                "masking": [
                    {
                        "column": "fee",
                        "strategy": "scale",
                        "params": {
                            "family": "MARKERfamily",
                            # The name of a variable, not a secret.
                            "secretEnv": "FLUID_DISTORTION_MARKERENV",  # pragma: allowlist secret
                        },
                    },
                    {"column": "trip_id", "strategy": "mask", "params": {"keepLast": 2}},
                    {
                        "column": "day",
                        "strategy": "shift",
                        "params": {
                            "secretKeyring": "distortion.markerring",  # pragma: allowlist secret
                            "maxDays": 3131,
                        },
                    },
                ],
            },
        },
    }
    profile = {
        "exposeId": "trips_profile",
        "title": "Profile of the trips",
        "kind": "data_profile",
        "version": "1.0.0",
        "binding": {"platform": "local", "format": "json", "location": {"path": "data/profile"}},
        "profile": {
            "source": "trips",
            "window": {"mode": "snapshot"},
            "columns": [{"name": "station", "domain": "category"}],
            "families": ["histogram"],
            "disclosure": {"minCellSize": 11, "differencing": "accepted"},
        },
    }
    events = {
        "exposeId": "dock_events",
        "title": "Dock events",
        "kind": "topic",
        "version": "1.0.0",
        "producer": {"kind": "external", "system": "dock firmware"},
        "binding": {
            "platform": "kafka",
            "format": "kafka_topic",
            "location": {"topic": "dock-events"},
        },
        "contract": {"schema": [_column("dock", "string")]},
    }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bike.trips",
        "name": "Bike trips",
        "description": "Trips of hired bikes.",
        "domain": "mobility",
        "metadata": {
            "layer": "Gold",
            "owner": {"team": "bike-data", "email": "bike-data@example.com"},
        },
        "privacy": {
            "formalDpRequired": False,
            "minimumCell": 12,
            "sensitiveColumns": [{"expose": "trips", "column": "rider"}],
        },
        "consumers": [
            {
                "name": "city",
                "type": "dashboard",
                "exposeIds": ["trips"],
                "audience": "external",
                "clearance": "public",
            },
            {"name": "desk", "type": "application", "clearance": "restricted"},
            {"name": "plain", "type": "notebook"},
        ],
        "exposes": [trips, profile, events],
        "builds": [
            {
                "id": "land",
                "pattern": "acquisition",
                "engine": "duckdb",
                "outputs": ["trips"],
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "connection": {"uri": "in/trips.csv"},
                        "reader": {"format": "csv"},
                        "streams": ["trips"],
                        "mode": "full_refresh",
                    },
                    "sink": {"format": "csv"},
                },
            }
        ],
    }


def into_08(old: Dict[str, Any]) -> Dict[str, Any]:
    """``old``, a contract of 0.7.7, as the extensions hold its parts in 0.8.0."""
    moved, left = ext.into_extensions(old)
    assert left == [], left
    new = {**moved, "fluidVersion": PREVIEW}
    required = [name for name, _path in ext.required_by(new)]
    return {**new, "requiredExtensions": required} if required else new


def new_product() -> Dict[str, Any]:
    return into_08(old_product())


ROWS = (
    "trip_id,rider,station,fee,day\n"
    "T-0001,ann,north,10.00,2026-01-05\n"
    "T-0002,bob,MARKERtbd_1,250.50,2026-02-07\n"
    "T-0003,ann,south,31.25,2026-03-09\n"
)


def write(folder: Path, product: Dict[str, Any], rows: str = ROWS) -> Path:
    """The contract, its source and its landed file below ``folder``."""
    for name in ("in", "data"):
        (folder / name).mkdir(parents=True, exist_ok=True)
        (folder / name / "trips.csv").write_text(rows, encoding="utf-8")
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(product, sort_keys=False), encoding="utf-8")
    return path


def marks_in(text: str) -> List[str]:
    return [mark for mark in (*MARKS, SECRET, ext.READ_MARK) if mark in text]
