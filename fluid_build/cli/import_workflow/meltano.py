# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Meltano project → FLUID contract importer."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from fluid_build.util.source_names import usable_names

from ._held_version import built_for_held_version
from ._settings import as_id, connection_settings
from .registry import Importer, ImportReport


@dataclass
class MeltanoImporter(Importer):
    name: str = "meltano"

    def can_import(self, source: str) -> bool:
        return (Path(source) / "meltano.yml").exists()

    def import_to_contract(
        self, source: str, *, options: Optional[Dict[str, Any]] = None
    ) -> tuple[Dict[str, Any], ImportReport]:
        project_dir = Path(source)
        meltano_yml = project_dir / "meltano.yml"
        if not meltano_yml.exists():
            raise FileNotFoundError(meltano_yml)
        with meltano_yml.open(encoding="utf-8") as f:
            meltano = yaml.safe_load(f) or {}

        report = ImportReport()
        plugins = meltano.get("plugins") or {}
        extractors = plugins.get("extractors") or []
        if not extractors:
            report.unsupported.append("no extractors found in meltano.yml")
            return {}, report

        # Take the first extractor as the source.
        extractor = extractors[0]
        tap_name = extractor.get("name")
        if not isinstance(tap_name, str):  # no name, or ``name: 7``
            tap_name = "tap-unknown"
        tap_kind = tap_name.replace("tap-", "")
        config = extractor.get("config", {}) or {}
        report.mapped_one_to_one.append(f"extractor.{tap_name}")

        loaders = plugins.get("loaders") or []
        if loaders:
            report.mapped_one_to_one.append(f"loader.{loaders[0].get('name', 'unknown')}")

        environment = meltano.get("default_environment") or "imported"
        product_id = as_id(f"bronze.{environment}_{tap_kind}")
        # The newest stable bundled schema, never a literal: one goes stale every release.
        from fluid_build._schema_versions import latest_bundled_version

        def build(version: str, said: ImportReport) -> Dict[str, Any]:
            return {
                "fluidVersion": version,
                "kind": "DataProduct",
                "id": product_id,
                "name": f"Imported from Meltano: {tap_name}",
                "domain": "imported",
                "description": f"Auto-converted from Meltano project at {project_dir}",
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
                                "connection": connection_settings(config, said, version=version),
                                "mode": "full_refresh",
                                "streams": usable_names(
                                    "stream",
                                    _streams_from_select(extractor),
                                    said.unsupported.append,
                                ),
                            },
                            "sink": {"format": "parquet"},
                            "meltano": {"tap": tap_name, "project_dir": str(project_dir)},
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
        if not config:
            report.required_defaults.append("source.connection (provide tap-specific config)")
        return contract, report


def _streams_from_select(extractor: Dict[str, Any]) -> List[str]:
    select = extractor.get("select") or []
    streams: List[str] = []
    for entry in select:
        if not isinstance(entry, str):
            continue
        # Meltano select pattern: <tap>.<entity>.<column>; we keep the entity.
        parts = entry.split(".")
        if len(parts) >= 2:
            streams.append(parts[1])
    return list(dict.fromkeys(streams))  # dedupe, preserve order
