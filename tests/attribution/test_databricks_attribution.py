# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every billable Databricks resource the emitter writes carries the attribution key set."""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.attribution import keys
from fluid_build.attribution.block import classify_resources
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.providers import databricks as dbx

WAREHOUSE = "wh-0123456789abcdef"
GIT = "https://github.com/o/r?tag=v1.2.0"
QUERY = "SELECT 1 AS site_id"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(dbx.WAREHOUSE_ENV, WAREHOUSE)
    monkeypatch.delenv("FLUID_UPSTREAM_CONTRACTS", raising=False)
    monkeypatch.delenv("FLUID_ENV", raising=False)


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _table(expose_id: str = "orders") -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"database": "Main", "schema": "sales", "table": expose_id},
        },
        "contract": {"schema": [{"name": "id", "type": "bigint"}]},
    }


def _base(**extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "sales.orders",
        "name": "Orders",
        "metadata": {"owner": {"team": "data-platform"}, "layer": "Silver", "domain": "sales"},
        "exposes": [_table()],
    }
    contract.update(extra)
    return contract


def _dbt_job() -> Dict[str, Any]:
    return _base(
        builds=[
            {
                "id": "transform",
                "engine": "dbt",
                "repository": GIT,
                "outputs": ["orders"],
                "properties": {"model": "orders"},
                "execution": {"runtime": {"platform": "databricks"}},
            }
        ]
    )


def _lakeflow() -> Dict[str, Any]:
    return _base(
        builds=[
            {
                "id": "build-orders",
                "pattern": "embedded-logic",
                "engine": "lakeflow",
                "outputs": ["orders"],
                "execution": {"trigger": {"type": "manual"}, "runtime": {"platform": "databricks"}},
                "properties": {"sql": QUERY},
            }
        ]
    )


def _no_domain() -> Dict[str, Any]:
    contract = _dbt_job()
    contract["metadata"].pop("domain")
    return contract


def _access() -> Dict[str, Any]:
    contract = _dbt_job()
    contract["accessPolicy"] = {
        "grants": [
            {
                "principal": "group:analysts",
                "permissions": ["read"],
                "resources": ["$.exposes[?(@.exposeId=='orders')]"],
            }
        ]
    }
    return contract


CONTRACTS = {
    "table only": _base,
    "dbt job": _dbt_job,
    "lakeflow pipeline": _lakeflow,
    "no domain": _no_domain,
    "access grants": _access,
}


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("databricks").emit(copy.deepcopy(contract), [])


@pytest.mark.parametrize("name", sorted(CONTRACTS))
def test_every_emitted_type_is_classified_and_every_carrier_has_the_keys(name: str) -> None:
    resources = _emit(CONTRACTS[name]())
    values = keys.attribution_values(CONTRACTS[name](), env="prod")
    sorted_lines = classify_resources("databricks", resources, values)
    assert sorted_lines["unclassified"] == []
    assert sorted_lines["billable"], "the contract emits nothing that carries keys"
    for line in sorted_lines["billable"]:
        assert line["missing"] == [], line


def test_catalogs_and_schemas_carry_no_attribution_key() -> None:
    contract = _base()
    resources = _emit(contract)
    spelled = set(keys.tags_for("databricks", contract, legacy=False))
    assert resources["databricks_schema"]
    assignments = resources["databricks_entity_tag_assignment"].values()
    on_tables = {a["tag_key"] for a in assignments if a["entity_type"] == "tables"}
    assert spelled <= on_tables
    assert not [a for a in assignments if a["entity_type"] in {"schemas", "catalogs"}]


def test_a_job_carries_the_full_key_set_and_the_old_spelling() -> None:
    contract = _dbt_job()
    (job,) = _emit(contract)["databricks_job"].values()
    tags = job["tags"]
    expected = keys.tags_for("databricks", contract, compute=True)
    for key, value in expected.items():
        assert tags[key] == value
    assert tags[keys.KEY_PRODUCT_ID] == "sales.orders"
    assert tags[keys.KEY_DOMAIN] == "sales"
    assert tags["fluid_product"] == "sales.orders"
    assert tags["fluid_build"] == "transform"


def test_a_pipeline_carries_the_full_key_set_and_the_old_spelling() -> None:
    contract = _lakeflow()
    (pipeline,) = _emit(contract)["databricks_pipeline"].values()
    tags = pipeline["tags"]
    for key, value in keys.tags_for("databricks", contract, compute=True).items():
        assert tags[key] == value
    assert tags["fluid_product"] == "sales.orders"


def test_a_table_is_tagged_with_the_hash_and_the_environment() -> None:
    contract = _base()
    assignments = _emit(contract)["databricks_entity_tag_assignment"].values()
    table_tags = {a["tag_key"]: a["tag_value"] for a in assignments if a["entity_type"] == "tables"}
    expected = keys.tags_for("databricks", contract, legacy=False)
    for key, value in expected.items():
        assert table_tags[key] == value


def test_the_environment_the_command_names_reaches_every_carrier() -> None:
    contract = _dbt_job()
    resources = _emit(contract)
    (job,) = resources["databricks_job"].values()
    assert job["tags"][keys.KEY_ENV] == "prod"
    assert any(
        a["tag_key"] == keys.KEY_ENV and a["tag_value"] == "prod"
        for a in resources["databricks_entity_tag_assignment"].values()
    )


def test_no_domain_means_no_domain_key_and_nothing_missing() -> None:
    (job,) = _emit(_no_domain())["databricks_job"].values()
    assert keys.KEY_DOMAIN not in job["tags"]


def test_the_runners_still_find_a_build_by_its_old_tags() -> None:
    from fluid_build.iac.providers.databricks_jobs import BUILD_TAG, PRODUCT_TAG

    (job,) = _emit(_dbt_job())["databricks_job"].values()
    assert job["tags"][PRODUCT_TAG] == "sales.orders"
    assert job["tags"][BUILD_TAG] == "transform"


def _types(resources: Dict[str, Any]) -> List[str]:
    return sorted(resources)


def test_without_an_environment_scope_the_env_key_is_absent_and_nothing_else_is_missing() -> None:
    contract = _dbt_job()
    with keys.use_environment(None):
        resources = _emit(contract)
        values = keys.attribution_values(contract)
    (job,) = resources["databricks_job"].values()
    assert keys.KEY_ENV not in job["tags"]
    lines = classify_resources("databricks", resources, values)
    assert lines["unclassified"] == []
    assert all(line["missing"] == [] for line in lines["billable"])


def _spaced(make) -> Dict[str, Any]:
    contract = make()
    contract["metadata"]["domain"] = "Customer Analytics / EMEA"
    return contract


@pytest.mark.parametrize(
    "make,rtype", [(_dbt_job, "databricks_job"), (_lakeflow, "databricks_pipeline")]
)
def test_compute_tags_never_carry_a_space_or_a_slash(make, rtype: str) -> None:
    """A job's or pipeline's tags land on cloud resource tags, which refuse spaces and ``/``."""
    contract = _spaced(make)
    (resource,) = _emit(contract)[rtype].values()
    tags = resource["tags"]
    assert tags[keys.KEY_DOMAIN] == "Customer_Analytics___EMEA"
    for key, value in tags.items():
        assert not set(" /") & set(value), (key, value)


def test_unity_catalog_tags_keep_the_domain_as_written() -> None:
    contract = _spaced(_base)
    assignments = _emit(contract)["databricks_entity_tag_assignment"].values()
    domain = [a["tag_value"] for a in assignments if a["tag_key"] == keys.KEY_DOMAIN]
    assert domain and set(domain) == {"Customer Analytics / EMEA"}


def test_the_compute_rule_keeps_letters_digits_and_the_allowed_marks() -> None:
    assert keys.databricks_compute_value("a-b_c.d:e=f+g@h 1/2,3") == "a-b_c.d:e=f+g@h_1_2_3"
    assert len(keys.databricks_compute_value("x" * 400)) == 256


def test_the_block_states_the_values_jobs_and_pipelines_carry_as_well_as_the_catalog_ones() -> None:
    """The reviewed block must not misstate a compute tag: ``computeValues`` is what a job gets."""
    from fluid_build.attribution.block import block_schema, build_attribution_block

    jsonschema = pytest.importorskip("jsonschema")
    contract = _base(domain="fin ance")
    contract["id"] = "acme/orders v2"
    contract["metadata"].pop("domain", None)
    block = build_attribution_block(contract, env="prod")
    dbx = block["clouds"]["databricks"]
    assert dbx["values"][keys.KEY_PRODUCT_ID] == "acme/orders v2"
    assert dbx["computeValues"][keys.KEY_PRODUCT_ID] == "acme_orders_v2"
    assert dbx["computeValues"][keys.KEY_DOMAIN] == "fin_ance"
    jsonschema.validate(block, block_schema())
    contract["builds"] = _dbt_job()["builds"]
    (job,) = _emit(contract)["databricks_job"].values()
    for key, value in dbx["computeValues"].items():
        assert job["tags"][key] == value


def test_a_data_quality_alert_is_classified_as_unable_to_carry_the_keys() -> None:
    """The owner alert (a ``databricks_alert_v2``) has no tags: the block must say so, not
    leave it unclassified."""
    from fluid_build.attribution.block import build_attribution_block

    contract = _base()
    contract["metadata"]["owner"]["email"] = "curator@library.example.org"
    contract["exposes"][0]["qos"] = {"freshnessSLO": "PT1H"}
    resources = _emit(contract)
    assert "databricks_alert_v2" in resources
    block = build_attribution_block(contract, env="prod")
    assert "unclassified" not in block
    assert any(line["type"] == "databricks_alert_v2" for line in block["uncarried"])
