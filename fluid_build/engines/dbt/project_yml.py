# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Generate ``dbt_project.yml`` from a FLUID contract."""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping

import yaml

from fluid_build.util.dbt_engine import GENERATED_PROJECT_HEADER
from fluid_build.util.dbt_jinja import inert

_HEADER = GENERATED_PROJECT_HEADER


def _sanitize_project_name(contract_id: str) -> str:
    """Convert a FLUID contract ID to a valid dbt project name."""
    # Take the last segment of dotted IDs (e.g. "gold.analytics.customer_360_v1" → "customer_360_v1")
    parts = contract_id.split(".")
    name = parts[-1] if parts else contract_id
    # Replace non-alphanumeric (except underscores) with underscores
    name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    # Strip leading digits/underscores
    name = re.sub(r"^[^a-zA-Z]+", "", name)
    return name or "fluid_project"


def generate_project_yml(contract: Dict[str, Any], build: Dict[str, Any]) -> str:
    """Generate ``dbt_project.yml`` content."""
    contract_id = contract.get("id", "fluid_project")
    project_name = _sanitize_project_name(contract_id)
    properties = build.get("properties", {})

    # Materializations per layer
    materializations = properties.get("materializations", {})
    staging_mat = materializations.get("staging", "view")
    marts_mat = materializations.get("marts", "table")
    include_intermediate = _should_include_intermediate_layer(contract, properties)
    model_config: Dict[str, Any] = {"staging": {"+materialized": staging_mat}}
    if include_intermediate:
        model_config["intermediate"] = {
            "+materialized": materializations.get("intermediate", "view"),
        }
    model_config["marts"] = {"+materialized": marts_mat}

    data: Dict[str, Any] = {
        "name": project_name,
        "version": "1.0.0",
        "config-version": 2,
        "profile": project_name,
        "model-paths": ["models"],
        "analysis-paths": ["analyses"],
        "test-paths": ["tests"],
        "seed-paths": ["seeds"],
        "macro-paths": ["macros"],
        "snapshot-paths": ["snapshots"],
        "target-path": "target",
        "clean-targets": ["target", "dbt_packages"],
        "models": {project_name: inert(model_config)},  # a build's text, dbt renders this file
    }

    # Variables from contract
    dbt_vars = properties.get("vars")
    if dbt_vars and isinstance(dbt_vars, dict):
        data["vars"] = dbt_vars

    return _HEADER + yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)


def pin_models(text: str, pins: Mapping[str, Mapping[str, Any]]) -> str:
    """``dbt_project.yml`` ``text`` with each model at a ``pins`` path
    (``models/<directory>/<name>.sql``) given that config, under its directories, where dbt reads
    a model's own entry."""
    data = yaml.safe_load(text)
    root = data.setdefault("models", {}).setdefault(data["name"], {})
    for path, config in pins.items():
        directories, name = path.split("/")[1:-1], path.rsplit("/", 1)[-1][: -len(".sql")]
        node = root
        for directory in directories:
            node = node.setdefault(directory, {})
        node[name] = dict(config)
    return _HEADER + yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)


def _should_include_intermediate_layer(
    contract: Dict[str, Any], properties: Dict[str, Any]
) -> bool:
    materializations = properties.get("materializations", {})
    if isinstance(materializations, dict) and "intermediate" in materializations:
        return True
    if properties.get("include_intermediate_layer") is True:
        return True
    labels = contract.get("labels", {})
    technique = str(labels.get("dataModelingTechnique", "")).replace("-", "_").lower()
    return technique == "data_vault_2"
