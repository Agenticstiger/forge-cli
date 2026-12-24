# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Singer target makes its BigQuery dataset in the region that the binding names."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.build_runners.meltano import runner

pytestmark = [pytest.mark.unit]


@pytest.fixture
def handed(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """The settings each run hands to the target."""
    for name in ("BIGQUERY_LOCATION", "GCP_LOCATION"):
        monkeypatch.delenv(name, raising=False)
    found: List[Dict[str, Any]] = []
    rows = {"exit_code": 0, "stderr": "", "state": None, "schemas": {}, "records": {"loans": [{}]}}
    monkeypatch.setattr(runner, "_resolve_tap_binary", lambda *_a, **_k: "/tap")
    monkeypatch.setattr(runner, "_resolve_target_binary", lambda *_a, **_k: "/target")
    monkeypatch.setattr(runner, "discover_tap_catalog", lambda *_a, **_k: None)
    monkeypatch.setattr(runner, "invoke_tap", lambda *_a, **_k: rows)

    def target(*_args: Any, config: Dict[str, Any], **_kwargs: Any) -> Dict[str, Any]:
        found.append(dict(config))
        return {"exit_code": 0, "stderr": ""}

    monkeypatch.setattr(runner, "invoke_target", target)
    return found


def _made(platform: str, fmt: str, settings: Dict[str, Any], **where: Any) -> Any:
    source = {"kind": "faker", "connection": {}, "mode": "full_refresh", "streams": ["loans"]}
    meltano = {"target": "target-bigquery", "target_config": settings}
    build = {
        "id": "ingest",
        "pattern": "acquisition",
        "engine": "meltano",
        "capabilities": ["full_refresh"],
        "properties": {"source": source, "sink": {"format": "parquet"}, "meltano": meltano},
        "outputs": ["loans"],
    }
    binding = {"platform": platform, "format": fmt, "location": {"dataset": "library", **where}}
    expose = {
        "exposeId": "loans",
        "kind": "table",
        "binding": binding,
        "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
    }
    contract = {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": [build],
        "exposes": [expose],
    }
    return build, contract


def _location(
    folder: Path,
    handed: List[Dict[str, Any]],
    platform: str = "bigquery",
    fmt: str = "bigquery_table",
    settings: Optional[Dict[str, Any]] = None,
    **where: Any,
) -> Any:
    build, contract = _made(platform, fmt, settings or {}, **where)
    assert runner.execute_meltano_build(build, contract, folder, dry_run=False) == 0
    return handed[-1].get("location")


@pytest.mark.parametrize("platform", ["bigquery", "gcp"])
def test_the_target_gets_the_binding_s_region(tmp_path, monkeypatch, handed, platform):
    monkeypatch.setenv("BIGQUERY_LOCATION", "US")
    assert _location(tmp_path, handed, platform, region="europe-west1") == "europe-west1"
    # The upgrade note says which of the two names the dataset.
    assert handed[-1].get("dataset") == ("library" if platform == "bigquery" else None)


def test_what_the_build_gives_the_target_stays(tmp_path, monkeypatch, handed):
    monkeypatch.setenv("BIGQUERY_LOCATION", "US")
    settings = {"location": "EU"}
    assert _location(tmp_path, handed, settings=settings, region="europe-west1") == "EU"


def test_without_a_region_it_is_the_environment_s(tmp_path, monkeypatch, handed):
    assert _location(tmp_path, handed) is None
    monkeypatch.setenv("BIGQUERY_LOCATION", "EU")
    assert _location(tmp_path, handed) == "EU"


def test_one_build_writes_to_one_region(tmp_path, handed):
    build, contract = _made("bigquery", "bigquery_table", {}, project="library", region="EU")
    (loans,) = contract["exposes"]
    there = {**loans["binding"], "location": {"project": "library", "region": "US"}}
    contract["exposes"].append({**loans, "exposeId": "fines", "binding": there})
    build["outputs"] = ["loans", "fines"]
    assert runner.execute_meltano_build(build, contract, tmp_path, dry_run=False) != 0
    assert handed == []


def test_another_target_gets_none(tmp_path, handed):
    where = {"region": "eu-central-1"}
    assert _location(tmp_path, handed, "snowflake", "snowflake_table", **where) is None
