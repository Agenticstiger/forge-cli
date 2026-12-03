# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One key set on every resource type every provider emits.

Each cloud's OpenTofu emitter runs over every shipped example and template contract (and over
one contract with an id that stresses each cloud's rules). Every emitted resource type must be
decided in ``carriers.py``, and every resource of a carrier type must hold the full key set with
the value that cloud's rules give. A new resource type fails here until it is classified.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import yaml

from fluid_build.attribution import block as attr_block
from fluid_build.attribution import carriers, keys
from fluid_build.iac import get_iac_plugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

REPO = Path(__file__).resolve().parents[2]
STRESS_ID = "Gold.Garden_Plots-2"


def _shipped_contracts() -> List[Tuple[str, Dict[str, Any]]]:
    paths = sorted(
        p
        for root in (REPO / "examples", REPO / "fluid_build" / "templates")
        for p in root.rglob("*.yaml")
        if "contract" in p.name
    )
    out: List[Tuple[str, Dict[str, Any]]] = []
    for path in paths:
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - not a contract
            continue
        if isinstance(doc, dict) and doc.get("exposes"):
            out.append((str(path.relative_to(REPO)), doc))
    return out


def _emitted(
    cloud: str, env: Optional[str] = "prod"
) -> Iterator[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
    plugin = get_iac_plugin(cloud)
    assert plugin is not None, cloud
    for name, contract in _shipped_contracts():
        stressed = dict(contract, id=STRESS_ID)
        for variant in (contract, stressed):
            try:
                with keys.use_environment(env):
                    resources = plugin.emit(variant, [])
            except Exception:  # noqa: BLE001 - a contract this cloud refuses emits nothing
                continue
            if resources:
                yield name, variant, resources


@pytest.mark.parametrize("cloud", keys.CLOUDS)
def test_every_emitted_resource_type_is_decided_and_fully_attributed(cloud: str):
    seen_types = set()
    for name, contract, resources in _emitted(cloud):
        values = keys.attribution_values(contract, env="prod")
        lines = attr_block.classify_resources(cloud, resources, values)
        assert not lines["unclassified"], (name, lines["unclassified"])
        expected = keys.tags_for(cloud, contract, env="prod")
        for line in lines["billable"]:
            assert line["missing"] == [], (name, line)
            seen_types.add(line["type"])
            for key, value in line["tags"].items():
                assert value == expected[key], (name, line["address"], key)
    # The shipped contracts reach this cloud's emitter at all (Databricks and Snowflake shapes
    # that the examples do not cover are exercised in their own test modules).
    if cloud in ("aws", "gcp"):
        assert seen_types, f"no shipped contract reached the {cloud} emitter"


@pytest.mark.parametrize("cloud", ("aws", "gcp"))
def test_a_run_with_no_environment_writes_no_fluid_env(cloud: str):
    seen = 0
    for name, contract, resources in _emitted(cloud, env=None):
        lines = attr_block.classify_resources(cloud, resources, keys.attribution_values(contract))
        for line in lines["billable"]:
            seen += 1
            assert line["missing"] == [], (name, line)
            assert "fluid_env" not in line["tags"], (name, line)
    assert seen


@pytest.mark.parametrize("cloud", keys.CLOUDS)
def test_the_carrier_table_names_only_this_clouds_types(cloud: str):
    for resource_type in list(carriers.CARRIERS[cloud]) + list(carriers.CANNOT_CARRY[cloud]):
        owner = carriers.cloud_of_resource_type(resource_type)
        assert owner in (None, cloud), (cloud, resource_type)


def test_the_same_key_names_appear_on_every_cloud():
    contract = {"id": STRESS_ID, "metadata": {"domain": "Parks"}}
    values = keys.attribution_values(contract, env="prod")
    for cloud in keys.CLOUDS:
        written = {k.lower() for k in keys.canonical_tags(cloud, values)}
        assert written == set(keys.CANONICAL_KEYS), cloud


def test_no_contract_label_replaces_a_key_on_a_native_path():
    """A label the contract writes (root, metadata or exposure) never overrides the registry."""
    from fluid_build.forge.core.provider_actions import ProviderActionParser
    from fluid_build.providers.aws.plan.planner import _get_resource_tags
    from fluid_build.providers.gcp.plan.planner import _get_resource_labels
    from fluid_build.providers.snowflake.util.metadata import extract_snowflake_tags

    spoof = {"fluid_product_id": "other.product", "fluid_product_hash": "000000000000"}
    contract = {
        "id": "gold.garden_plots",
        "labels": dict(spoof),
        "metadata": {"labels": dict(spoof), "tags": dict(spoof)},
    }
    exposure = {"labels": dict(spoof)}
    real = keys.attribution_values(contract)

    gcp = _get_resource_labels(contract, exposure)
    assert gcp["fluid_product_id"] == "gold_garden_plots"
    assert gcp["fluid_product_hash"] == real.product_hash

    actions = ProviderActionParser()._extract_labels(contract, exposure, provider="gcp")
    assert actions["fluid_product_id"] == "gold_garden_plots"
    assert actions["fluid_product_hash"] == real.product_hash

    snowflake = extract_snowflake_tags(contract, exposure)
    assert snowflake["FLUID_PRODUCT_ID"] == "gold.garden_plots"
    assert snowflake["FLUID_PRODUCT_HASH"] == real.product_hash

    aws = _get_resource_tags(contract)
    assert aws["fluid_product_id"] == "gold.garden_plots"
    assert aws["fluid_product_hash"] == real.product_hash
