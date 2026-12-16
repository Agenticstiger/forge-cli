# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The project files the dbt engine writes carry a contract's text as text.

dbt renders ``dbt_project.yml``, ``catalogs.yml`` and ``profiles.yml`` as Jinja when it loads a
project, so a materialization, a catalog location or an output folder that held
``{{ env_var('X') }}`` would read an environment variable at ``dbt parse``. Each writer sends the
contract's text through ``inert`` (``fluid_build/util/dbt_jinja.py``): text dbt would read as
Jinja is written as a Jinja literal of itself, which dbt renders back to the same text.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import jinja2
import pytest
import yaml

from fluid_build.engines.dbt.catalogs_yml import generate_catalogs_yml
from fluid_build.engines.dbt.profiles import generate_profiles
from fluid_build.engines.dbt.project_yml import generate_project_yml
from tests.engines.test_dbt_jinja_inert import _strings

pytestmark = pytest.mark.unit

TEXTS = [
    pytest.param("{{ env_var('AUDIT_X') }}", id="expression"),
    pytest.param("a{{ run_query('select 1') }}b", id="call-inside-text"),
    pytest.param("{% set x = env_var('AUDIT_X') %}", id="statement"),
    pytest.param("{# note #}", id="comment"),
]

LAYERS = ("staging", "intermediate", "marts")
JINJA = jinja2.Environment()


def calls_in(doc: Any) -> list:
    """Every call the Jinja of any string in ``doc`` makes."""
    return [
        call for text in _strings(doc) for call in JINJA.parse(text).find_all(jinja2.nodes.Call)
    ]


def rendered(text: str) -> str:
    return JINJA.from_string(text).render()


def project_models(text: str) -> Dict[str, Any]:
    build = {"properties": {"materializations": dict.fromkeys(LAYERS, text)}}
    return yaml.safe_load(generate_project_yml({"id": "gold.demo.p_v1"}, build))["models"]["p_v1"]


def written_integration(platform: str, location: Dict[str, Any]) -> Dict[str, Any]:
    binding = {"platform": platform, "format": "iceberg", "location": location}
    contract = {"id": "gold.demo.p_v1", "exposes": [{"exposeId": "orders", "binding": binding}]}
    build = {"id": "b", "engine": "dbt", "execution": {"runtime": {"platform": platform}}}
    return yaml.safe_load(generate_catalogs_yml(contract, build))["catalogs"][0][
        "write_integrations"
    ][0]


@pytest.mark.parametrize("text", TEXTS)
def test_a_materialization_is_written_as_text(text: str) -> None:
    models = project_models(text)
    assert calls_in(models) == []
    assert {layer: rendered(config["+materialized"]) for layer, config in models.items()} == {
        layer: text for layer in LAYERS
    }


@pytest.mark.parametrize("text", TEXTS)
def test_catalog_locations_are_written_as_text(text: str) -> None:
    linked = {"database": text, "glue_database": text, "catalog": "glue"}
    adapter_properties = written_integration("snowflake", linked)["adapter_properties"]
    assert calls_in(adapter_properties) == []
    assert rendered(adapter_properties["catalog_linked_database"]) == text

    volume = written_integration("bigquery", {"bucket": text, "path": "warehouse"})
    assert calls_in(volume) == []
    assert text in rendered(volume["external_volume"])


@pytest.mark.parametrize("text", TEXTS)
def test_the_duckdb_path_is_written_as_text(text: str, tmp_path: Path) -> None:
    folder = tmp_path / f"out_{text}"
    profile = generate_profiles(
        {"id": "gold.demo.p_v1"}, {"id": "b", "engine": "dbt"}, output_dir=folder
    )
    written = yaml.safe_load(profile)["p_v1"]["outputs"]["dev"]
    assert calls_in(written) == []
    assert rendered(written["path"]) == str((folder / "dev.duckdb").resolve())


def test_plain_contracts_are_written_as_before(tmp_path: Path) -> None:
    assert project_models("ephemeral") == {
        layer: {"+materialized": "ephemeral"} for layer in LAYERS
    }
    glue = {"database": "ANALYTICS", "glue_database": "glue_db", "catalog": "glue"}
    assert written_integration("snowflake", glue) == {
        "name": "orders_write_integration",
        "table_format": "iceberg",
        "catalog_type": "iceberg_rest",
        "adapter_properties": {
            "catalog_linked_database": "glue_db",
            "catalog_linked_database_type": "glue",
        },
    }
    assert written_integration("bigquery", {"bucket": "my-bucket", "path": "warehouse/orders"}) == {
        "name": "orders_write_integration",
        "external_volume": "gs://my-bucket/warehouse/orders",
        "table_format": "iceberg",
        "file_format": "parquet",
        "catalog_type": "biglake_metastore",
    }
    profile = generate_profiles(
        {"id": "gold.demo.p_v1"}, {"id": "b", "engine": "dbt"}, output_dir=tmp_path
    )
    assert yaml.safe_load(profile)["p_v1"]["outputs"]["dev"] == {
        "type": "duckdb",
        "path": str((tmp_path / "dev.duckdb").resolve()),
        "threads": 4,
    }


def test_project_vars_are_written_as_given() -> None:
    """dbt renders a var's string only when a model's ``var()`` reads it. Generated models never do,
    and a var holding Jinja (``env_var`` with a default) is a pattern authors use, so the build's
    ``vars`` are written as given, like the author's own SQL."""
    cutoff = "{{ env_var('CUTOFF', '2024-01-01') }}"
    build = {"properties": {"vars": {"cutoff": cutoff}}}
    doc = yaml.safe_load(generate_project_yml({"id": "gold.demo.p_v1"}, build))
    assert doc["vars"] == {"cutoff": cutoff}
