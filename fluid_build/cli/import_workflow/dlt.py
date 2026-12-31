# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dlt pipeline → FLUID contract importer.

Reads a dlt pipeline state directory (``~/.dlt/pipelines/<name>/``) and
emits a Bronze contract referencing the same source/destination.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from fluid_build.util.source_names import usable_names

from ._held_version import keep_versions
from ._settings import as_id
from .registry import Importer, ImportReport


@dataclass
class DltImporter(Importer):
    name: str = "dlt"

    def can_import(self, source: str) -> bool:
        path = self._resolve_pipeline_path(source)
        return path.exists()

    def import_to_contract(
        self, source: str, *, options: Optional[Dict[str, Any]] = None
    ) -> tuple[Dict[str, Any], ImportReport]:
        path = self._resolve_pipeline_path(source)
        if not path.exists():
            raise FileNotFoundError(path)
        report = ImportReport()
        # dlt pipeline state is a JSON file under <pipeline>/state.json
        state_file = path / "state.json"
        state: Dict[str, Any] = {}
        if state_file.exists():
            with state_file.open(encoding="utf-8") as f:
                state = json.load(f)
            report.mapped_one_to_one.append("pipeline.state")
        else:
            report.required_defaults.append("pipeline.state (no state.json found)")

        destination_type = state.get("destination_type") or "duckdb"
        dataset_name = state.get("dataset_name") or "bronze"
        source_name = state.get("source_name")
        if not isinstance(source_name, str) or not source_name:
            source_name = source
        schemas = state.get("schemas")
        if not isinstance(schemas, (dict, list)):  # ``null``, or no list of names at all
            schemas = []

        # FLUID identifier regex: ``^[a-z0-9_][a-z0-9_.-]*[a-z0-9_]$``. When
        # the source is an absolute path we slug the basename, not the full
        # path, so the id stays readable.
        basename = Path(source).name if "/" in source else source
        slug = "".join(c.lower() if (c.isalnum() or c in "_.-") else "_" for c in basename).strip(
            "_-."
        )
        if not slug:
            slug = "pipeline"
        product_id = as_id(f"bronze.dlt_{slug}")
        # The newest stable bundled schema, never a literal: one goes stale every release.
        from fluid_build._schema_versions import latest_bundled_version

        contract = {
            "fluidVersion": latest_bundled_version(),
            "kind": "DataProduct",
            "id": product_id,
            "name": f"Imported from dlt: {source}",
            "domain": "imported",
            "description": f"Auto-converted from dlt pipeline {source}",
            "metadata": {
                "layer": "Bronze",
                "productType": "SDP",
                "owner": {"team": "imported"},
            },
            "builds": [
                {
                    "id": "ingest",
                    "pattern": "acquisition",
                    "engine": "dlt",
                    "capabilities": ["full_refresh"],
                    "properties": {
                        "source": {
                            "kind": source_name,
                            "connection": {},
                            "mode": "full_refresh",
                            "streams": usable_names(
                                "stream",
                                [name for name in schemas if isinstance(name, str)],
                                report.unsupported.append,
                            ),
                        },
                        "sink": {"format": "parquet"},
                        "dlt": {
                            "pipeline_name": source,
                            "destination": destination_type,
                            "dataset_name": dataset_name,
                        },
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
                        "location": {"path": "./out/data.duckdb"},
                    },
                    "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
                }
            ],
        }
        keep_versions([contract], options)
        return contract, report

    def _resolve_pipeline_path(self, source: str) -> Path:
        """``source`` may be an absolute path or a pipeline name. We honor
        ``DLT_DATA_DIR`` env var for the latter.
        """
        p = Path(source)
        if p.is_absolute() or "/" in source:
            return p
        root = Path(os.environ.get("DLT_DATA_DIR", str(Path.home() / ".dlt"))) / "pipelines"
        return root / source
