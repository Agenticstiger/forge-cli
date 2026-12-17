# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every taggable Snowflake object the emitter writes is covered by the attribution tags."""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.attribution import carriers, keys
from fluid_build.attribution.block import classify_resources
from fluid_build.iac import get_iac_plugin
from fluid_build.providers.snowflake.util.metadata import extract_snowflake_tags

_COLUMNS = [{"name": "ID", "type": "integer", "required": True}]


def _table(expose_id: str, **location: Any) -> Dict[str, Any]:
    location.setdefault("database", "SALES_DB")
    location.setdefault("schema", "ORDERS")
    location.setdefault("table", expose_id.upper())
    return {
        "exposeId": expose_id,
        "binding": {"platform": "snowflake", "format": "snowflake_table", "location": location},
        "contract": {"schema": _COLUMNS},
    }


def _view(expose_id: str) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_view",
            "location": {
                "database": "SALES_DB",
                "schema": "ORDERS",
                "view": expose_id.upper(),
                "query": "SELECT 1 AS ID",
            },
        },
    }


def _contract(*exposes: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "id": "sales.orders",
        "name": "Orders",
        "metadata": {"domain": "sales", "layer": "Silver"},
        "exposes": list(exposes),
    }
    contract.update(extra)
    return contract


_ACTIONS: List[Dict[str, Any]] = [
    {
        "op": "sf.stream.ensure",
        "database": "SALES_DB",
        "schema": "ORDERS",
        "name": "ORDERS_STREAM",
        "source_table": "ORDERS",
    },
    {
        "op": "sf.task.ensure",
        "database": "SALES_DB",
        "schema": "ORDERS",
        "name": "ROLLUP",
        "sql": "SELECT 1",
        "schedule": "USING CRON 0 2 * * * UTC",
        "warehouse": "COMPUTE_WH",
    },
    {
        "op": "sf.view.ensure",
        "database": "SALES_DB",
        "schema": "ORDERS",
        "name": "RECENT",
        "query": "SELECT * FROM SALES_DB.ORDERS.ORDERS",
    },
]


def _table_only() -> Any:
    return _contract(_table("orders")), []


def _table_and_view() -> Any:
    return _contract(_table("orders"), _view("orders_v")), []


def _with_actions() -> Any:
    return _contract(_table("orders")), _ACTIONS


def _isolated_warehouse() -> Any:
    contract = _contract(
        _table("orders", warehouse="ORDERS_WH"),
        packaging={
            "mode": "shared",
            "pool": "sales-pool",
            "containers": {"schema": "isolated", "warehouse": "isolated"},
        },
    )
    return contract, []


def _owned_everything() -> Any:
    contract = _contract(
        _table("orders", warehouse="ORDERS_WH"),
        packaging={"mode": "isolated", "pool": "sales-pool"},
    )
    return contract, _ACTIONS


def _no_domain() -> Any:
    contract = _contract(_table("orders"))
    contract["metadata"].pop("domain")
    return contract, []


def _iceberg() -> Any:
    exposure = _table(
        "orders",
        warehouse="s3://lake/products/orders/",
        iam_role_arn="arn:aws:iam::123456789012:role/snowflake",
    )
    exposure["binding"]["format"] = "iceberg"
    return _contract(exposure), []


CASES = {
    "table only": _table_only,
    "table and view": _table_and_view,
    "planned stream task view": _with_actions,
    "isolated warehouse": _isolated_warehouse,
    "everything owned": _owned_everything,
    "no domain": _no_domain,
    "iceberg": _iceberg,
}


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _emit(case: str) -> Any:
    contract, actions = CASES[case]()
    plugin = get_iac_plugin("snowflake")
    return contract, plugin.emit(copy.deepcopy(contract), copy.deepcopy(actions))


@pytest.mark.parametrize("case", sorted(CASES))
def test_every_emitted_type_is_classified_and_every_carrier_has_the_keys(case: str) -> None:
    contract, resources = _emit(case)
    lines = classify_resources("snowflake", resources, keys.attribution_values(contract))
    assert lines["unclassified"] == []
    assert lines["billable"], "the contract emits nothing that carries keys"
    for line in lines["billable"]:
        assert line["carrier"] == carriers.FIELD_ASSOCIATION
        assert line["missing"] == [], line


@pytest.mark.parametrize("case", sorted(CASES))
def test_every_taggable_object_type_has_association_coverage(case: str) -> None:
    contract, resources = _emit(case)
    expected = keys.tags_for("snowflake", contract)
    associations = list(resources.get("snowflake_tag_association", {}).values())
    for rtype in carriers.carrier_types("snowflake"):
        for name in resources.get(rtype, {}):
            reference = f"${{{rtype}.{name}.fully_qualified_name}}"
            applied = {
                _tag_name(resources, a["tag_id"]): a["tag_value"]
                for a in associations
                if reference in a["object_identifiers"]
            }
            assert expected.items() <= applied.items(), f"{rtype}.{name}"


def _tag_name(resources: Dict[str, Any], tag_id: str) -> str:
    key = tag_id.split(".")[1]
    return resources["snowflake_tag"][key]["name"]


def test_one_tag_per_key_in_the_schema_of_the_first_table() -> None:
    contract, resources = _emit("table and view")
    tags = resources["snowflake_tag"]
    assert set(keys.tags_for("snowflake", contract)) <= {t["name"] for t in tags.values()}
    (schema_key,) = resources["snowflake_schema"]
    (table,) = resources["snowflake_table"].values()
    for body in tags.values():
        assert body["database"] == table["database"]
        assert body["schema"] == table["schema"]
        assert body["name"] == body["name"].upper()
    assert schema_key in str(table["schema"])


def test_associations_are_grouped_per_tag_and_object_type() -> None:
    _contract_, resources = _emit("planned stream task view")
    seen = {
        (a["tag_id"], a["object_type"]) for a in resources["snowflake_tag_association"].values()
    }
    assert len(seen) == len(resources["snowflake_tag_association"])
    types = {object_type for _tag, object_type in seen}
    assert {"TABLE", "VIEW", "TASK", "STREAM"} <= types
    assert not {"DATABASE", "SCHEMA"} & types
    for body in resources["snowflake_tag_association"].values():
        assert set(body) == {"object_identifiers", "object_type", "tag_id", "tag_value"}
        assert body["object_identifiers"] == sorted(body["object_identifiers"])


def _pooled(contract_id: str) -> Any:
    contract = _contract(
        _table("orders"),
        packaging={"mode": "shared", "pool": "sales-pool"},
    )
    contract["id"] = contract_id
    return contract


def test_a_pooled_product_emits_no_tag_object_and_no_association() -> None:
    resources = get_iac_plugin("snowflake").emit(_pooled("sales.orders"), [])
    assert "snowflake_schema" not in resources
    assert "snowflake_tag" not in resources
    assert "snowflake_tag_association" not in resources


def test_two_pooled_products_emit_no_tag_object() -> None:
    plugin = get_iac_plugin("snowflake")
    for contract_id in ("sales.orders", "sales.returns"):
        resources = plugin.emit(_pooled(contract_id), [])
        assert "snowflake_tag" not in resources
        assert "snowflake_tag_association" not in resources


def test_the_database_and_the_schema_the_module_creates_are_never_tagged() -> None:
    _contract_, resources = _emit("everything owned")
    assert resources["snowflake_database"] and resources["snowflake_schema"]
    for body in resources["snowflake_tag_association"].values():
        assert body["object_type"] not in {"DATABASE", "SCHEMA"}


def test_an_isolated_warehouse_is_tagged() -> None:
    _contract_, resources = _emit("isolated warehouse")
    assert any(
        a["object_type"] == "WAREHOUSE" for a in resources["snowflake_tag_association"].values()
    )


def test_values_come_from_the_registry_and_the_environment_reaches_them() -> None:
    contract, _actions = CASES["table only"]()
    resources = get_iac_plugin("snowflake").emit(contract, [])
    values = {a["tag_id"]: a["tag_value"] for a in resources["snowflake_tag_association"].values()}
    env_tag = next(k for k, t in resources["snowflake_tag"].items() if t["name"] == "FLUID_ENV")
    assert values[f"${{snowflake_tag.{env_tag}.fully_qualified_name}}"] == "prod"


def test_no_domain_means_no_domain_tag() -> None:
    _contract_, resources = _emit("no domain")
    assert "FLUID_DOMAIN" not in {t["name"] for t in resources["snowflake_tag"].values()}


def test_the_emit_is_deterministic() -> None:
    first = _emit("everything owned")[1]
    second = _emit("everything owned")[1]
    assert first == second


def test_the_native_metadata_builder_returns_the_registry_set() -> None:
    contract, _actions = CASES["table only"]()
    tags = extract_snowflake_tags(contract, contract["exposes"][0])
    for key, value in keys.tags_for("snowflake", contract).items():
        assert tags[key] == value


def test_without_an_environment_scope_the_env_tag_is_absent_and_nothing_else_is_missing() -> None:
    contract, _actions = CASES["table only"]()
    with keys.use_environment(None):
        resources = get_iac_plugin("snowflake").emit(contract, [])
        values = keys.attribution_values(contract)
    assert "FLUID_ENV" not in {t["name"] for t in resources["snowflake_tag"].values()}
    lines = classify_resources("snowflake", resources, values)
    assert lines["unclassified"] == []
    assert all(line["missing"] == [] for line in lines["billable"])


def test_a_product_on_a_shared_schema_is_named_in_a_plan_warning() -> None:
    """Nothing is tagged on a pooled schema, and the block and the plan say so, by product."""
    from fluid_build.attribution import block as attr_block

    block = attr_block.build_attribution_block(_pooled("sales.orders"), env="prod")
    snowflake_lines = [r for r in block["resources"] if r["provider"] == "snowflake"]
    assert snowflake_lines
    assert all(
        r["missing"] and r["reason"] == attr_block.NO_TAG_HOME_REASON for r in snowflake_lines
    )
    warning = attr_block.untagged_warning(block)
    assert warning is not None
    assert "'sales.orders'" in warning
    assert "no schema of its own" in warning


def test_a_fully_tagged_product_gets_no_warning() -> None:
    from fluid_build.attribution import block as attr_block

    contract, _actions = CASES["table only"]()
    block = attr_block.build_attribution_block(contract, env="prod")
    assert attr_block.untagged_warning(block) is None
