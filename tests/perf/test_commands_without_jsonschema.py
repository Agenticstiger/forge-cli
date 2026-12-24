# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A command that only writes the newest schema version into a contract does not load jsonschema.

Each runs in a process of its own, for real, and says at its end whether the module was loaded.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List

import pytest

from fluid_build import _schema_versions
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

_PROBE = (
    "import sys; from fluid_build.cli import main; code = main(sys.argv[1:]); "
    "print('LOADED', code, sorted({'jsonschema', 'fluid_build.schema_manager'} & set(sys.modules)))"
)


def _manifest(folder: Path) -> None:
    model = {
        "resource_type": "model",
        "name": "loans",
        "unique_id": "model.library.loans",
        "package_name": "library",
        "path": "loans.sql",
        "original_file_path": "models/loans.sql",
        "schema": "main",
        "database": "library",
        "alias": "loans",
        "columns": {"loan_id": {"name": "loan_id", "data_type": "integer"}},
        "config": {"materialized": "table"},
        "depends_on": {"nodes": []},
    }
    manifest = {
        "metadata": {"project_name": "library", "adapter_type": "duckdb"},
        "nodes": {model["unique_id"]: model},
        "sources": {},
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


@pytest.mark.parametrize(
    "argv",
    [
        ["product-new", "--id", "gold.loans_v1"],
        ["init", "--discover", "file://{folder}/loans.csv", "--yes"],
        ["import", "dbt", "manifest.json", "--out", "imported"],
    ],
)
def test_it_does_not_load_jsonschema(argv: List[str], tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    (tmp_path / "loans.csv").write_text("loan_id\n1\n", encoding="utf-8")
    _manifest(tmp_path)
    env = {key: value for key, value in os.environ.items() if not key.startswith("FLUID_")}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])

    done = subprocess.run(
        [sys.executable, "-c", _PROBE, *(arg.format(folder=tmp_path) for arg in argv)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert "LOADED 0 []" in done.stdout, done.stdout[-1500:] + done.stderr[-1500:]


def test_the_two_places_that_name_the_versions_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    assert FluidSchemaManager.BUNDLED_VERSIONS == _schema_versions.bundled_versions()
    assert FluidSchemaManager.latest_bundled_version() == _schema_versions.latest_bundled_version()
    assert _schema_versions.newest_stable(["0.7.9", "0.7.10", "0.7.11"], {"0.7.11"}) == "0.7.10"
    assert _schema_versions.newest_stable(["0.7.9"], {"0.7.9"}) == "0.7.9"
