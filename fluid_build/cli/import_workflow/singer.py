# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Singer tap+target config → FLUID contract importer.

Singer config files are plain JSON. The importer accepts either a single
tap config path (e.g., ``configs/tap-postgres.json``) or a colon-delimited
``<tap-cfg>:<target-cfg>`` pair. Output: a contract using the Meltano
engine (since Meltano runs Singer taps directly).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from ._held_version import built_for_held_version
from ._settings import as_id, connection_settings
from .registry import Importer, ImportReport


@dataclass
class SingerImporter(Importer):
    name: str = "singer"

    def can_import(self, source: str) -> bool:
        # ``source`` is "<tap-cfg>" or "<tap-cfg>:<target-cfg>"
        first = source.split(":", 1)[0]
        return Path(first).exists()

    def import_to_contract(
        self, source: str, *, options: Optional[Dict[str, Any]] = None
    ) -> tuple[Dict[str, Any], ImportReport]:
        parts = source.split(":", 1)
        tap_cfg_path = Path(parts[0])
        target_cfg_path = Path(parts[1]) if len(parts) == 2 else None
        if not tap_cfg_path.exists():
            raise FileNotFoundError(tap_cfg_path)

        with tap_cfg_path.open(encoding="utf-8") as f:
            tap_cfg = json.load(f)
        report = ImportReport()
        report.mapped_one_to_one.append("tap.config")
        target_cfg: Dict[str, Any] = {}
        if target_cfg_path and target_cfg_path.exists():
            with target_cfg_path.open(encoding="utf-8") as f:
                target_cfg = json.load(f)
            report.mapped_one_to_one.append("target.config")
        elif target_cfg_path:
            report.required_defaults.append("target config: file missing")

        # Heuristic: derive the tap kind from the file name (`tap-postgres.json` → postgres).
        tap_kind = tap_cfg_path.stem.replace("tap-", "")
        product_id = as_id(f"bronze.singer_{tap_kind}")
        # The newest stable bundled schema, never a literal: one goes stale every release.
        from fluid_build._schema_versions import latest_bundled_version

        def build(version: str, said: ImportReport) -> Dict[str, Any]:
            return {
                "fluidVersion": version,
                "kind": "DataProduct",
                "id": product_id,
                "name": f"Imported from Singer: tap-{tap_kind}",
                "domain": "imported",
                "description": f"Auto-converted from Singer tap config {tap_cfg_path}",
                "metadata": {
                    "layer": "Bronze",
                    "productType": "SDP",
                    "owner": {"team": "imported"},
                },
                "builds": [
                    {
                        "id": as_id(f"ingest_{tap_kind}"),
                        "pattern": "acquisition",
                        "engine": "meltano",
                        "capabilities": ["full_refresh"],
                        "properties": {
                            "source": {
                                "kind": tap_kind,
                                "connection": connection_settings(tap_cfg, said, version=version),
                                "mode": "full_refresh",
                            },
                            "sink": {"format": "parquet"},
                            "meltano": {"tap": f"tap-{tap_kind}"},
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
                            "location": {"path": "./out/data.parquet"},
                        },
                        "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
                    }
                ],
            }

        contract = built_for_held_version(
            options, product_id, latest_bundled_version(), build, report
        )
        return contract, report
