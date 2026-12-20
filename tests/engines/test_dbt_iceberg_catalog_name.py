# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake Iceberg expose is built as Iceberg only when its dbt model names the catalog
``catalogs.yml`` defines for it; the names come from one code path."""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt.catalogs_yml import catalog_names, generate_catalogs_yml
from fluid_build.iac.base import UnsupportedBindingError

pytestmark = [pytest.mark.unit, pytest.mark.provider]

S3 = {
    "warehouse": "s3://shelf-archive/lending/",
    "iam_role_arn": "arn:aws:iam::123456789012:role/r",
}


def _expose(expose_id: str, fmt: str = "iceberg", **location: Any) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": fmt,
            "location": {
                "database": "SHELF_DB",
                "schema": "LENDING",
                "table": expose_id.upper(),
                "catalog": "snowflake",
                **location,
            },
        },
        "contract": {"schema": [{"name": "BOOK_ID", "type": "integer"}]},
    }


def _contract(exposes: List[Dict[str, Any]], builds: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.shelf.loans",
        "name": "Shelf loans",
        "exposes": exposes,
        "builds": builds,
    }


def _embedded(build_id: str = "loans", outputs: Any = ("loans",), platform: str = "snowflake"):
    build: Dict[str, Any] = {
        "id": build_id,
        "pattern": "embedded-logic",
        "engine": "dbt",
        "properties": {"sql": "SELECT 7 AS BOOK_ID"},
        "execution": {"runtime": {"platform": platform}},
    }
    if outputs is not None:
        build["outputs"] = list(outputs)
    return build


def _files(contract: Dict[str, Any], build: Dict[str, Any]) -> Dict[str, str]:
    files = DbtEngine().generate(contract, build)
    return getattr(files, "files", files)


def _model_text(files: Dict[str, str], name: str) -> str:
    (text,) = [t for n, t in files.items() if n.endswith(f"/{name}.sql")]
    return text


def test_the_dbt_model_of_an_iceberg_expose_names_its_catalog() -> None:
    contract = _contract([_expose("loans", **S3)], [_embedded()])
    files = _files(contract, contract["builds"][0])
    catalogs = yaml.safe_load(files["catalogs.yml"])["catalogs"]
    (catalog,) = [c["name"] for c in catalogs]
    configs = []
    for name, text in files.items():
        if name.endswith("schema.yml"):
            for model in yaml.safe_load(text).get("models") or []:
                configs.append((model.get("name"), (model.get("config") or {}).get("catalog_name")))
        if name.endswith(".sql") and "catalog_name" in text:
            configs.append((name, catalog if f"catalog_name='{catalog}'" in text else "other"))
    assert catalog in [c for _, c in configs], (catalog, configs)


def test_catalog_names_are_the_names_catalogs_yml_lists() -> None:
    exposes = [
        _expose("garden.beds", **S3),
        _expose("garden_beds", **S3),
        _expose("seeds", **S3),
        _expose("tools", fmt="snowflake_table"),
    ]
    contract = _contract(exposes, [_embedded(outputs=None)])
    build = contract["builds"][0]
    listed = [c["name"] for c in yaml.safe_load(generate_catalogs_yml(contract, build))["catalogs"]]
    names = catalog_names(contract, build)
    assert list(names) == ["garden.beds", "garden_beds", "seeds"]
    assert list(names.values()) == listed
    assert len(set(listed)) == 3, "colliding ids get distinct names"


def test_catalog_names_skip_an_expose_without_a_catalog() -> None:
    contract = _contract([_expose("loans")], [_embedded()])
    assert catalog_names(contract, contract["builds"][0]) == {}
    assert generate_catalogs_yml(contract, contract["builds"][0]) is None


def test_an_expose_without_storage_gets_no_catalog_and_no_derived_volume(caplog) -> None:
    contract = _contract([_expose("loans"), _expose("seeds", **S3)], [_embedded(outputs=None)])
    build = contract["builds"][0]
    with caplog.at_level(logging.WARNING):
        text = generate_catalogs_yml(contract, build)
    assert list(catalog_names(contract, build)) == ["seeds"]
    assert "FLUID_" not in text.split("seeds")[0]
    assert len(yaml.safe_load(text)["catalogs"]) == 1
    assert "loans" in caplog.text


def test_a_managed_volume_is_written_as_it_is() -> None:
    expose = _expose("loans")
    expose["binding"]["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    contract = _contract([expose], [_embedded()])
    text = generate_catalogs_yml(contract, contract["builds"][0])
    assert "external_volume: SNOWFLAKE_MANAGED" in text
    assert not re.search(r"FLUID_\w*VOL", text)


def test_the_hybrid_mart_names_its_catalog() -> None:
    contract = _contract(
        [_expose("loans", **S3), _expose("seeds", fmt="snowflake_table")],
        [
            {
                "id": "loans_build",
                "pattern": "hybrid-reference",
                "engine": "dbt",
                "execution": {"runtime": {"platform": "snowflake"}},
            }
        ],
    )
    build = contract["builds"][0]
    files = _files(contract, build)
    name = catalog_names(contract, build)["loans"]
    assert f"config(materialized='table', catalog_name='{name}')" in _model_text(files, "loans")
    assert "catalog_name" not in _model_text(files, "seeds")


def test_the_embedded_model_names_the_catalog_of_the_one_expose_it_writes() -> None:
    contract = _contract([_expose("loans", **S3)], [_embedded()])
    build = contract["builds"][0]
    name = catalog_names(contract, build)["loans"]
    text = _model_text(_files(contract, build), "loans")
    assert f"config(materialized='table', catalog_name='{name}')" in text


def test_the_embedded_model_of_a_build_writing_two_iceberg_exposes_is_refused() -> None:
    contract = _contract(
        [_expose("loans", **S3), _expose("seeds", **S3)], [_embedded(outputs=("loans", "seeds"))]
    )
    with pytest.raises(UnsupportedBindingError) as caught:
        _files(contract, contract["builds"][0])
    assert caught.value.kind == "snowflake-iceberg-shared-model"


def test_a_plain_expose_has_no_catalog_name() -> None:
    contract = _contract([_expose("loans", fmt="snowflake_table")], [_embedded()])
    assert "catalog_name" not in _model_text(_files(contract, contract["builds"][0]), "loans")


def test_another_adapter_has_no_catalog_name() -> None:
    expose = _expose("loans", **S3)
    expose["binding"]["platform"] = "gcp"
    expose["binding"]["location"] = {"project": "p", "dataset": "d", "table": "loans"}
    contract = _contract([expose], [_embedded(platform="gcp")])
    assert "catalog_name" not in _model_text(_files(contract, contract["builds"][0]), "loans")


def test_a_multi_stage_model_named_after_the_expose_names_its_catalog() -> None:
    contract = _contract(
        [_expose("loans", **S3)],
        [
            {
                "id": "loans_build",
                "pattern": "multi-stage",
                "engine": "dbt",
                "outputs": ["loans"],
                "execution": {"runtime": {"platform": "snowflake"}},
                "properties": {
                    "stages": [
                        {
                            "name": "final",
                            "outputs": ["loans"],
                            "properties": {"sql": "SELECT 7 AS BOOK_ID"},
                        }
                    ]
                },
            }
        ],
    )
    build = contract["builds"][0]
    name = catalog_names(contract, build)["loans"]
    assert f"catalog_name='{name}'" in _model_text(_files(contract, build), "loans")


def test_one_model_for_several_exposes_is_refused_when_one_is_iceberg() -> None:
    managed = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}
    loans = _expose("loans")
    loans["binding"].update(managed)
    contract = _contract([loans, _expose("returns", fmt="snowflake_table")], [])
    build = _embedded(outputs=None)
    with pytest.raises(UnsupportedBindingError) as caught:
        _files(contract, build)
    assert caught.value.kind == "snowflake-iceberg-shared-model"
    assert "exposes[loans] as a plain table" in str(caught.value)


def _multi_stage(
    stage_name: str, stage_outputs: List[str], build_outputs: List[str]
) -> Dict[str, Any]:
    return {
        "id": "loans_build",
        "pattern": "multi-stage",
        "engine": "dbt",
        "outputs": build_outputs,
        "execution": {"runtime": {"platform": "snowflake"}},
        "properties": {
            "stages": [
                {
                    "name": stage_name,
                    "outputs": stage_outputs,
                    "properties": {"sql": "SELECT 7 AS BOOK_ID"},
                }
            ]
        },
    }


def test_a_stage_named_as_staging_that_builds_the_declared_table_is_a_table_with_its_catalog() -> (
    None
):
    # The stage name picks the staging layer, which is a view. The model builds the declared
    # Iceberg table, and dbt would drop that table to put a view of its name there, so it is
    # built as a table, which names its catalog.
    contract = _contract(
        [_expose("loans", **S3)], [_multi_stage("stg_loans", ["loans"], ["loans"])]
    )
    build = contract["builds"][0]
    name = catalog_names(contract, build)["loans"]
    text = _model_text(_files(contract, build), "loans")
    assert "materialized='table'" in text
    assert f"catalog_name='{name}'" in text


def test_a_multi_stage_model_the_build_does_not_write_names_no_catalog() -> None:
    contract = _contract(
        [_expose("loans", **S3), _expose("seeds", fmt="snowflake_table")],
        [_multi_stage("final", ["loans"], ["seeds"])],
    )
    build = contract["builds"][0]
    assert "loans" in catalog_names(contract, build)
    text = _model_text(_files(contract, build), "loans")
    assert "materialized='table'" in text
    assert "catalog_name" not in text


def test_a_bigquery_build_over_a_listed_iceberg_expose_names_no_catalog() -> None:
    expose = _expose("loans")
    expose["binding"]["platform"] = "gcp"
    expose["binding"]["location"] = {
        "project": "p",
        "dataset": "d",
        "table": "loans",
        "warehouse": "gs://shelf-archive/lending/",
    }
    contract = _contract([expose], [_embedded(platform="gcp")])
    build = contract["builds"][0]
    # catalogs.yml lists it, so the absence below is the model's, not an omitted expose.
    assert list(catalog_names(contract, build)) == ["loans"]
    assert "catalog_name" not in _model_text(_files(contract, build), "loans")
