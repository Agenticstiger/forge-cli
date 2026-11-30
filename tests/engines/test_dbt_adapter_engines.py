# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``builds[].engine: dbt-<adapter>`` generates through the dbt engine.

The schema accepts any ``dbt-<adapter>`` engine and the build runner runs one, but
``fluid generate transformation`` knew only ``dbt-bigquery`` and ``dbt-duckdb`` and
refused the rest with ``engine_not_found``. Pinned: every adapter generates, the
adapter the engine names is the profile's ``type``, an engine that disagrees with
the platform the build declares is refused, and an adapter forge writes no profile
for generates with a warning that says so.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.engines import get_engine
from fluid_build.engines.base import Severity
from fluid_build.engines.dbt import _types
from fluid_build.engines.dbt.profiles import generate_profiles

pytestmark = [pytest.mark.unit]


def _contract(engine: str, platform: Optional[str] = None) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "format": "delta",
        "location": {"database": "garden", "schema": "beds", "table": "plantings"},
    }
    if platform:
        binding["platform"] = platform
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.plantings",
        "name": "Garden plantings",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "plantings",
                "kind": "table",
                "binding": binding,
                "contract": {
                    "schema": [
                        {"name": "planting_id", "type": "string"},
                        {"name": "sown_on", "type": "date"},
                    ]
                },
            }
        ],
        "builds": [
            {
                "id": "b1",
                "pattern": "hybrid-reference",
                "engine": engine,
                "properties": {"model": "plantings"},
            }
        ],
    }


def _profile_type(contract: Dict[str, Any]) -> str:
    content = generate_profiles(contract, contract["builds"][0])
    assert content is not None
    return list(yaml.safe_load(content).values())[0]["outputs"]["dev"]["type"]


@pytest.mark.parametrize(
    ("engine", "adapter"),
    [
        ("dbt", None),
        ("dbt-core", None),
        ("dbt-databricks", "databricks"),
        ("dbt-snowflake", "snowflake"),
        ("dbt-glue", "glue"),
        ("dbt-athena-community", "athena"),
        ("dbt-sql-server", "sql_server"),
        ("DBT-Databricks", "databricks"),
        ("spark", None),
        ("", None),
    ],
)
def test_dbt_engine_adapter(engine: str, adapter: Optional[str]) -> None:
    assert _types.dbt_engine_adapter(engine) == adapter


@pytest.mark.parametrize(
    "engine", ["dbt-databricks", "dbt-snowflake", "dbt-redshift", "dbt-bigquery", "dbt-duckdb"]
)
def test_the_engine_adapter_is_the_profile_type(engine: str) -> None:
    contract = _contract(engine)
    adapter = engine[len("dbt-") :]
    assert _types.adapter_for_build(contract["builds"][0], contract) == adapter
    assert _profile_type(contract) == adapter


@pytest.mark.parametrize(
    ("engine", "platform"),
    [
        ("dbt-databricks", "databricks"),
        ("dbt-snowflake", "snowflake"),
        ("dbt-bigquery", "gcp"),
        ("dbt-redshift", "aws"),
        ("dbt-duckdb", "local"),
        ("dbt", "databricks"),
    ],
)
def test_an_engine_that_matches_its_platform_validates(engine: str, platform: str) -> None:
    contract = _contract(engine, platform)
    issues = get_engine("dbt").validate(contract, contract["builds"][0])
    assert [i for i in issues if i.severity is Severity.ERROR] == []


def test_an_engine_that_disagrees_with_its_platform_is_refused() -> None:
    contract = _contract("dbt-snowflake", "databricks")
    issues = get_engine("dbt").validate(contract, contract["builds"][0])
    errors = [str(i) for i in issues if i.severity is Severity.ERROR]
    assert len(errors) == 1
    assert "dbt-snowflake" in errors[0] and "databricks" in errors[0]
    assert "dbt-databricks" in errors[0]


@pytest.mark.parametrize(
    ("engine", "runtime", "binding"),
    [
        ("dbt-bigquery", "local", "gcp"),
        ("dbt-snowflake", "aws", "snowflake"),
        ("dbt-databricks", "aws", "databricks"),
        ("dbt-duckdb", "gcp", "local"),
    ],
)
def test_the_runtime_platform_names_where_dbt_runs_not_a_conflict(
    engine: str, runtime: str, binding: str
) -> None:
    contract = _contract(engine, binding)
    build = contract["builds"][0]
    build["execution"] = {"runtime": {"platform": runtime}}
    issues = get_engine("dbt").validate(contract, build)
    assert [i for i in issues if i.severity is Severity.ERROR] == []
    assert _profile_type(contract) == engine[len("dbt-") :]


@pytest.mark.parametrize("platform", ["aws", "gcp"])
def test_duckdb_writing_to_object_storage_is_not_a_conflict(platform: str) -> None:
    contract = _contract("dbt-duckdb", platform)
    issues = get_engine("dbt").validate(contract, contract["builds"][0])
    assert [i for i in issues if i.severity is Severity.ERROR] == []
    assert _profile_type(contract) == "duckdb"


def test_an_adapter_without_a_forge_profile_warns() -> None:
    contract = _contract("dbt-glue", "aws")
    issues = get_engine("dbt").validate(contract, contract["builds"][0])
    assert [i for i in issues if i.severity is Severity.ERROR] == []
    warnings = [str(i) for i in issues if i.severity is Severity.WARNING]
    assert any("dbt-glue" in w and "redshift" in w for w in warnings)
    assert _profile_type(contract) == "redshift"


def _run_generate(tmp_path: Path, contract: Dict[str, Any]) -> subprocess.CompletedProcess:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "NO_COLOR": "1"}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "generate", "transformation", str(path)]
        + ["--out", str(tmp_path / "out")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.mark.parametrize(
    ("engine", "platform", "profile_type"),
    [
        ("dbt-databricks", "databricks", "databricks"),
        ("dbt-snowflake", "snowflake", "snowflake"),
        ("dbt-glue", "aws", "redshift"),
    ],
)
def test_generate_transformation_runs_for_dbt_adapters(
    tmp_path: Path, engine: str, platform: str, profile_type: str
) -> None:
    result = _run_generate(tmp_path, _contract(engine, platform))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "engine_not_found" not in result.stdout + result.stderr
    profiles = list((tmp_path / "out").rglob("profiles.yml"))
    assert len(profiles) == 1
    content = yaml.safe_load(profiles[0].read_text(encoding="utf-8"))
    assert list(content.values())[0]["outputs"]["dev"]["type"] == profile_type


def test_generate_transformation_refuses_a_conflicting_engine(tmp_path: Path) -> None:
    result = _run_generate(tmp_path, _contract("dbt-snowflake", "databricks"))
    assert result.returncode != 0
    assert "engine_validation_failed" in result.stdout + result.stderr
    assert not list((tmp_path / "out").rglob("profiles.yml"))


@pytest.mark.parametrize(
    "engine",
    ["dbt-databricks", "DBT-Snowflake", " dbt-glue ", "dbt-athena-community", "dbt-sql-server"],
)
def test_the_runner_reads_the_engine_adapter_the_same_way(engine: str) -> None:
    from fluid_build.build_runners.dbt.runner import _infer_dbt_adapter

    assert _infer_dbt_adapter({"engine": engine}) == _types.dbt_engine_adapter(engine)
