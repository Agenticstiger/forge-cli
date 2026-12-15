# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The dbt model forge generates for a governed BigQuery table builds the table the module
declares.

The GCP module declares ``binding.location.table`` (else the expose id), puts the table's row
access policies on it, and grants its readers ``roles/bigquery.dataViewer`` on the dataset. dbt
names a model's relation after the model, and a versioned model's after the model and its
version (``<model>_v<n>``). Where those differ, dbt wrote the rows into another table, one
without the row access policies, which the filtered readers could read whole. So a model that
builds a governed BigQuery table takes the declared table as its alias: on the latest version
of a versioned model, and on an unversioned model whose table is not named after it. A
``{{ env.NAME }}`` table becomes dbt's own ``env_var``, and a governed table the generated
project cannot alias, or that no generated model is named after, is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Set

import pytest
import yaml

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._capabilities import LEGACY, MODERN, resolve_dbt_capabilities
from fluid_build.engines.dbt.schema_yml import generate_schema_yml

pytestmark = pytest.mark.unit

ANALYSTS = "group:analysts@company.example"


def _contract(
    *,
    table: Optional[str] = "orders",
    version: Optional[str] = "1",
    platform: str = "gcp",
    governed: bool = True,
) -> Dict[str, Any]:
    location: Dict[str, Any] = {"dataset": "sales"} if platform == "gcp" else {"schema": "SALES"}
    location["project" if platform == "gcp" else "database"] = "garden-demo-001"
    if table:
        location["table"] = table
    expose: Dict[str, Any] = {
        "exposeId": "orders",
        "kind": "table",
        "binding": {
            "platform": platform,
            "format": "bigquery_table" if platform == "gcp" else "snowflake_table",
            "location": location,
        },
        "contract": {"schema": [{"name": "order_id", "type": "string", "required": True}]},
    }
    if governed:
        expose["policy"] = {
            "authz": {"rowFilters": [{"principal": ANALYSTS, "name": "mine", "where": "TRUE"}]}
        }
    if version:
        expose["contract"]["version"] = version
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.orders",
        "name": "Garden orders",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [expose],
        "builds": [
            {
                "id": "orders_model",
                "engine": "dbt-bigquery" if platform == "gcp" else "dbt-snowflake",
                "pattern": "hybrid-reference",
                "outputs": ["orders"],
                "properties": {"model": "orders"},
            }
        ],
    }


def _model(contract: Dict[str, Any], adapter: str = "bigquery", **options: Any) -> Dict[str, Any]:
    out = generate_schema_yml(contract, adapter=adapter, **options)
    return yaml.safe_load(out["models/marts/schema.yml"])["models"][0]


@pytest.mark.parametrize("table", ["orders", "orders_governed"])
def test_the_latest_version_builds_the_declared_table(table: str) -> None:
    model = _model(_contract(table=table), capabilities=MODERN)
    assert model["versions"] == [{"v": "1", "config": {"alias": table}}]
    assert model["config"]["latest_version_pointer"] == {"enabled": False}


@pytest.mark.parametrize(
    ("capabilities", "pointer"),
    [
        (None, False),
        (LEGACY, False),
        (resolve_dbt_capabilities("core", "1.11.2"), False),
        (resolve_dbt_capabilities("core", "1.12.8"), True),
        (MODERN, True),
    ],
    ids=["unknown", "legacy", "core-1.11", "core-1.12.8", "v2"],
)
def test_the_pointer_view_is_turned_off_only_where_dbt_has_one(
    capabilities: Any, pointer: bool
) -> None:
    model = _model(_contract(), capabilities=capabilities)
    assert model["versions"] == [{"v": "1", "config": {"alias": "orders"}}]
    assert ("latest_version_pointer" in model["config"]) is pointer


def test_a_versioned_model_without_a_table_builds_the_expose_id_the_module_falls_back_to() -> None:
    assert _model(_contract(table=None))["versions"] == [{"v": "1", "config": {"alias": "orders"}}]


def test_an_unversioned_model_is_aliased_only_when_its_table_has_another_name() -> None:
    assert _model(_contract(table="orders_governed", version=None))["config"]["alias"] == (
        "orders_governed"
    )
    assert "alias" not in _model(_contract(table="orders", version=None))["config"]


@pytest.mark.parametrize(
    ("options", "adapter"),
    [({"governed": False}, "bigquery"), ({"platform": "snowflake"}, "snowflake")],
    ids=["ungoverned-bigquery-table", "other-platform"],
)
def test_other_models_keep_dbt_s_own_names(options: Dict[str, Any], adapter: str) -> None:
    model = _model(_contract(table="orders_governed", **options), adapter=adapter)
    assert model["versions"] == [{"v": "1"}]
    assert "alias" not in model.get("config", {})


@pytest.mark.parametrize("version", ["1", None], ids=["versioned", "unversioned"])
def test_a_templated_table_takes_dbt_s_env_var(version: Optional[str]) -> None:
    model = _model(_contract(table="{{ env.ORDERS_TABLE }}", version=version))
    alias = (model["versions"][0]["config"] if version else model["config"])["alias"]
    assert alias == "{{ env_var('ORDERS_TABLE') }}"


def test_a_table_name_with_text_beside_its_placeholder_keeps_the_text() -> None:
    model = _model(_contract(table="orders_{{ env.ORDERS_SUFFIX }}"))
    assert model["versions"][0]["config"]["alias"] == "orders_{{ env_var('ORDERS_SUFFIX') }}"


@pytest.mark.parametrize(
    "table",
    [
        "{{ env.ORDERS_TOKEN }}",
        "orders_{{ var('suffix') }}",
        "orders'x",
        # apply fills in {{ env.NAME }} only, so the module would declare these as written
        "${ORDERS_TABLE}",
        "$ORDERS_TABLE",
        "${ORDERS_TABLE:-orders}",
        "orders'_{{ env.ORDERS_SUFFIX }}",
    ],
)
def test_a_governed_table_dbt_cannot_be_given_is_refused(table: str) -> None:
    with pytest.raises(ValueError, match="exposes\\[orders\\].*governed BigQuery table"):
        _model(_contract(table=table))


def test_a_governed_table_no_generated_model_is_named_after_is_refused() -> None:
    """Embedded SQL is written to a model named after the build: dbt would put the rows in
    ``orders_model``, a table without the declared table's row access policies."""
    emitted: Set[str] = {"orders_model"}
    with pytest.raises(ValueError, match="no model named 'orders'.*orders_model"):
        generate_schema_yml(_contract(), adapter="bigquery", emitted_models=emitted)


@pytest.mark.parametrize("technique", ["dimensional", "data_vault_2"])
def test_a_modelling_layout_that_owns_its_schema_must_name_the_model_after_the_table(
    technique: str,
) -> None:
    """These layouts write their own models and no schema.yml forge could alias: a governed
    table is built only by a model already named after it, and refused otherwise."""
    intent = TransformationIntent(data_modeling_technique=technique)
    built = _contract(table="orders", version=None)
    assert "models/marts/orders.sql" in DbtEngine().generate(
        built, built["builds"][0], transformation_intent=intent
    )
    elsewhere = _contract(table="orders_governed", version=None)
    with pytest.raises(ValueError, match="orders_governed.*no model is named after it"):
        DbtEngine().generate(elsewhere, elsewhere["builds"][0], transformation_intent=intent)


def _dbt() -> Optional[str]:
    found = shutil.which("dbt")
    if found:
        return found
    sibling = Path(sys.executable).parent / "dbt"
    return str(sibling) if sibling.is_file() else None


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.parametrize(
    ("table", "version", "relation"),
    [
        ("orders", "1", "orders"),
        ("orders_governed", None, "orders_governed"),
        ("{{ env.ORDERS_TABLE }}", "1", "orders_secure"),
    ],
    ids=["versioned", "unversioned-other-name", "templated"],
)
def test_dbt_parse_names_the_relation_after_the_declared_table(
    tmp_path: Path, table: str, version: Optional[str], relation: str
) -> None:
    """The real dbt: its manifest names the model's relation after the declared table. The
    project is parsed with a DuckDB profile (dbt-core resolves the alias the same way on every
    adapter), so the lane that installs dbt-duckdb runs it."""
    dbt = _dbt()
    if dbt is None:
        pytest.skip("dbt CLI not available")
    contract = _contract(table=table, version=version)
    project = tmp_path / "dbt_project"
    files = DbtEngine().generate(contract, contract["builds"][0], output_dir=project)
    for rel_path, content in files.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    name = yaml.safe_load((project / "dbt_project.yml").read_text())["profile"]
    profile = {name: {"target": "dev", "outputs": {"dev": {"type": "duckdb", "path": ":memory:"}}}}
    (project / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    result = subprocess.run(
        [dbt, "parse", "--project-dir", str(project), "--profiles-dir", str(project)],
        capture_output=True,
        text=True,
        check=False,
        cwd=project,
        timeout=300,
        env={**os.environ, "ORDERS_TABLE": "orders_secure"},
    )
    if "Could not find adapter type duckdb" in result.stdout + result.stderr:
        pytest.skip("dbt-duckdb not installed")
    assert result.returncode == 0, f"dbt parse failed:\n{result.stdout}\n{result.stderr}"
    nodes = json.loads((project / "target" / "manifest.json").read_text())["nodes"]
    aliases = [
        n["alias"]
        for n in nodes.values()
        if n["resource_type"] == "model" and n["name"] == "orders"
    ]
    assert aliases == [relation]
