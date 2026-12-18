# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's labels, classification and lineage become Snowflake object tags.

The OpenTofu emitter writes one ``snowflake_tag`` per tag name and one
``snowflake_tag_association`` per tag and object. These tests read the emitted resources
back the way Snowflake would: which tag, with which value, on which object.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.importer import import_section
from fluid_build.iac.module import build_module
from fluid_build.providers.snowflake.util.metadata import extract_snowflake_tags

_TAG_REF = re.compile(r"snowflake_tag\.([A-Za-z0-9_]+)\.")
_OBJECT_REF = re.compile(r"\$\{(snowflake_[a-z_]+\.[A-Za-z0-9_]+)\.fully_qualified_name\}")


def _table() -> Dict[str, Any]:
    return {
        "exposeId": "loans",
        "version": "2.1.0",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "LIBRARY_DB", "schema": "LENDING", "table": "LOANS"},
        },
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer", "required": True}]},
        "labels": {"retention-class": "long"},
        "policy": {"classification": "Internal"},
        "tags": ["fines"],
    }


def _view() -> Dict[str, Any]:
    return {
        "exposeId": "loans_open",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_view",
            "location": {
                "database": "LIBRARY_DB",
                "schema": "LENDING",
                "view": "LOANS_OPEN",
                "query": "SELECT 1 AS LOAN_ID",
            },
        },
        "labels": {"audience": "staff"},
    }


def _contract(**extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library Loans",
        "version": "1.4.0",
        "domain": "lending",
        "metadata": {"layer": "Silver", "productType": "ADP", "owner": {"team": "catalog-team"}},
        "labels": {"cost-center": "cc-100"},
        "tags": ["monthly", "circulation"],
        "sovereignty": {
            "jurisdiction": "CH",
            "dataResidency": True,
            "regulatoryFramework": ["GDPR"],
        },
        "exposes": [_table(), _view()],
    }
    contract.update(extra)
    return contract


_ACTIONS: List[Dict[str, Any]] = [
    {
        "op": "sf.stream.ensure",
        "database": "LIBRARY_DB",
        "schema": "LENDING",
        "name": "LOANS_STREAM",
        "source_table": "LOANS",
    },
    {
        "op": "sf.task.ensure",
        "database": "LIBRARY_DB",
        "schema": "LENDING",
        "name": "ROLLUP",
        "sql": "SELECT 1",
        "schedule": "USING CRON 0 2 * * * UTC",
        "warehouse": "COMPUTE_WH",
    },
]

#: What the contract above says about every object of the product.
_PRODUCT_TAGS = {
    "FLUID_PRODUCT_NAME": "Library Loans",
    "FLUID_LAYER": "Silver",
    "FLUID_PRODUCT_TYPE": "ADP",
    "FLUID_OWNER_TEAM": "catalog-team",
    "FLUID_VERSION": "0.7.7",
    "FLUID_CONTRACT_VERSION": "1.4.0",
    "FLUID_MANAGED_BY": "forge",
    "COST_CENTER": "cc-100",
    "FLUID_JURISDICTION": "CH",
    "FLUID_REGULATION": "GDPR",
    "FLUID_RESIDENCY": "true",
}

#: What it says about the loans table only.
_TABLE_ONLY = {
    "FLUID_PRODUCT_VERSION": "2.1.0",
    "FLUID_CLASSIFICATION": "Internal",
    "RETENTION_CLASS": "long",
}


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _emit(contract: Dict[str, Any] | None = None, actions: List[Dict[str, Any]] | None = None):
    contract = contract if contract is not None else _contract()
    plugin = get_iac_plugin("snowflake")
    return contract, plugin.emit(copy.deepcopy(contract), copy.deepcopy(actions or []))


def _applied(resources: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """``{"snowflake_table.<key>": {TAG: value}}`` as the associations apply them."""
    names = {key: body["name"] for key, body in resources.get("snowflake_tag", {}).items()}
    out: Dict[str, Dict[str, str]] = {}
    for body in resources.get("snowflake_tag_association", {}).values():
        tag = names[_TAG_REF.search(str(body["tag_id"])).group(1)]
        for identifier in body["object_identifiers"]:
            address = _OBJECT_REF.search(str(identifier)).group(1)
            out.setdefault(address, {})[tag] = body["tag_value"]
    return out


def _of_type(applied: Dict[str, Dict[str, str]], rtype: str) -> Dict[str, str]:
    (address,) = [a for a in applied if a.startswith(f"{rtype}.")]
    return applied[address]


def _owned_everything() -> Tuple[Dict[str, Any], Dict[str, Any]]:
    contract = _contract(packaging={"mode": "isolated", "pool": "library-pool"})
    contract["exposes"][0]["binding"]["location"]["warehouse"] = "LOANS_WH"
    return contract, get_iac_plugin("snowflake").emit(copy.deepcopy(contract), _ACTIONS)


# ---------------------------------------------------------------------------- what is tagged


def test_the_table_carries_the_registry_keys_the_product_tags_and_its_own_tags() -> None:
    contract, resources = _emit()
    table = _of_type(_applied(resources), "snowflake_table")
    for name, value in {**keys.tags_for("snowflake", contract), **_PRODUCT_TAGS}.items():
        assert table[name] == value, name
    assert table["FLUID_TAGS"] == "circulation,fines,monthly"
    for name, value in _TABLE_ONLY.items():
        assert table[name] == value, name


def test_the_view_carries_the_product_tags_and_its_own_labels_not_the_tables() -> None:
    _contract_, resources = _emit()
    view = _of_type(_applied(resources), "snowflake_view")
    assert view["AUDIENCE"] == "staff"
    assert view["COST_CENTER"] == "cc-100"
    assert view["FLUID_TAGS"] == "circulation,monthly"
    for name in _TABLE_ONLY:
        assert name not in view, name


def test_the_other_objects_carry_the_product_tags_only() -> None:
    contract, resources = _owned_everything()
    applied = _applied(resources)
    for rtype in ("snowflake_warehouse", "snowflake_task", "snowflake_stream_on_table"):
        carried = _of_type(applied, rtype)
        for name, value in {**keys.tags_for("snowflake", contract), **_PRODUCT_TAGS}.items():
            assert carried[name] == value, (rtype, name)
        assert carried["FLUID_TAGS"] == "circulation,monthly", rtype
        for name in (*_TABLE_ONLY, "AUDIENCE"):
            assert name not in carried, (rtype, name)


def test_the_database_and_the_schema_the_module_creates_stay_untagged() -> None:
    _contract_, resources = _owned_everything()
    applied = _applied(resources)
    assert not [a for a in applied if a.startswith(("snowflake_database.", "snowflake_schema."))]


def test_the_emit_is_deterministic() -> None:
    assert _emit()[1] == _emit()[1]


# ---------------------------------------------------------------------------- resource model


def test_a_new_tag_has_one_association_per_object() -> None:
    second = _table()
    second["exposeId"] = "renewals"
    second["binding"]["location"]["table"] = "RENEWALS"
    contract = _contract(packaging={"mode": "isolated", "pool": "library-pool"})
    contract["exposes"].append(second)
    contract, resources = _emit(contract)
    registry = set(keys.tags_for("snowflake", contract))
    names = {key: body["name"] for key, body in resources["snowflake_tag"].items()}
    per_tag: Dict[str, List[int]] = {}
    for body in resources["snowflake_tag_association"].values():
        tag = names[_TAG_REF.search(str(body["tag_id"])).group(1)]
        if tag not in registry and body["object_type"] == "TABLE":
            per_tag.setdefault(tag, []).append(len(body["object_identifiers"]))
    assert per_tag["COST_CENTER"] == [1, 1]  # two tables, two associations, one object each
    assert all(sizes == [1] * len(sizes) for sizes in per_tag.values())
    grouped = [
        len(body["object_identifiers"])
        for body in resources["snowflake_tag_association"].values()
        if names[_TAG_REF.search(str(body["tag_id"])).group(1)] in registry
        and body["object_type"] == "TABLE"
    ]
    assert grouped and set(grouped) == {2}  # the registry keys stay one resource per type


def test_the_registry_keys_keep_the_grouped_addresses_they_had() -> None:
    from fluid_build.iac.naming import safe_ident

    contract, resources = _owned_everything()
    cid = safe_ident(contract["id"])
    kinds = {
        "snowflake_warehouse": "WAREHOUSE",
        "snowflake_table": "TABLE",
        "snowflake_view": "VIEW",
        "snowflake_task": "TASK",
        "snowflake_stream_on_table": "STREAM",
    }
    present = [kind for rtype, kind in kinds.items() if resources.get(rtype)]
    for tag in keys.tags_for("snowflake", contract):
        for kind in present:
            address = safe_ident(f"{cid}_tagged_{tag.lower()}_{kind.lower()}")
            assert address in resources["snowflake_tag_association"], address
            assert resources["snowflake_tag"][safe_ident(f"{cid}_tag_{tag.lower()}")]["name"] == tag


def test_a_new_value_changes_no_resource_address() -> None:
    before = _emit()[1]
    edited = _contract()
    edited["exposes"][0]["policy"]["classification"] = "Public"
    edited["exposes"][0]["labels"]["retention-class"] = "short"
    edited["labels"]["cost-center"] = "cc-200"
    after = _emit(edited)[1]
    assert set(before["snowflake_tag_association"]) == set(after["snowflake_tag_association"])
    assert set(before["snowflake_tag"]) == set(after["snowflake_tag"])
    table = _of_type(_applied(after), "snowflake_table")
    assert (table["FLUID_CLASSIFICATION"], table["RETENTION_CLASS"], table["COST_CENTER"]) == (
        "Public",
        "short",
        "cc-200",
    )


def test_every_tag_object_is_left_alone_where_a_person_may_have_set_it() -> None:
    _contract_, resources = _emit()
    assert resources["snowflake_tag"]
    for body in resources["snowflake_tag"].values():
        ignored = set(body["lifecycle"]["ignore_changes"])
        assert ignored == {
            "allowed_values",
            "ordered_allowed_values",
            "comment",
            "masking_policies",
            "propagate",
            "on_conflict",
        }


def test_a_contract_value_never_reaches_opentofu_as_an_expression() -> None:
    import json

    contract = _contract(labels={"cost-center": "${var.secret_tag} %{ if true }x%{ endif }"})
    text = build_module(get_iac_plugin("snowflake"), contract, actions=[])
    values = [
        body["tag_value"]
        for body in json.loads(text)["resource"]["snowflake_tag_association"].values()
    ]
    escaped = "$${var.secret_tag} %%{ if true }x%%{ endif }"
    assert escaped in values
    assert not [v for v in values if "${var.secret_tag}" in v.replace("$${", "")]


# ---------------------------------------------------------------------------- refusals


def _refused(contract: Dict[str, Any]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert caught.value.remediation
    return caught.value


def test_two_labels_that_meet_at_one_tag_name_are_refused() -> None:
    refusal = _refused(_contract(labels={"cost-center": "a", "cost_center": "b"}))
    assert refusal.kind == "snowflake-tag-collision"
    assert "COST_CENTER" in str(refusal)


def test_a_label_that_meets_a_tag_the_module_sets_is_refused() -> None:
    for label in ("fluid-layer", "fluid_env", "fluid_product_id"):
        refusal = _refused(_contract(labels={label: "x"}))
        assert refusal.kind == "snowflake-tag-collision", label


def test_a_value_longer_than_a_tag_holds_is_refused_not_cut() -> None:
    refusal = _refused(_contract(labels={"cost-center": "x" * 257}))
    assert refusal.kind == "snowflake-tag-value-too-long"
    assert "256" in str(refusal)
    _emit(_contract(labels={"cost-center": "x" * 256}))


def test_more_tags_than_an_object_holds_are_refused() -> None:
    labels = {f"label-{i:02d}": "v" for i in range(60)}
    refusal = _refused(_contract(labels=labels))
    assert refusal.kind == "snowflake-tags-too-many"
    assert "50" in str(refusal)


# ---------------------------------------------------------------------------- no tag home


def _pooled() -> Dict[str, Any]:
    return _contract(packaging={"mode": "shared", "pool": "library-pool"})


def test_a_product_on_a_shared_schema_emits_no_tag_and_the_apply_says_which_were_dropped() -> None:
    contract = _pooled()
    _contract_, resources = _emit(contract)
    assert "snowflake_tag" not in resources
    assert "snowflake_tag_association" not in resources
    notices = get_iac_plugin("snowflake").plan_notices(contract)
    text = " ".join(notices)
    assert "library.loans" in text
    assert "no schema of its own" in text
    assert "COST_CENTER" in text and "FLUID_CLASSIFICATION" in text


def test_a_product_with_a_schema_of_its_own_gets_no_such_notice() -> None:
    assert get_iac_plugin("snowflake").plan_notices(_contract()) == []


# ---------------------------------------------------------------------------- adoption


def test_each_tag_is_adopted_once_its_schema_is_in_state_and_nothing_else_is() -> None:
    plugin = get_iac_plugin("snowflake")
    contract = _contract()
    blocks = plugin.discover_imports(contract, [])
    resources = plugin.emit(copy.deepcopy(contract), [])
    (schema_key,) = resources["snowflake_schema"]
    tag_blocks = {b.to: b for b in blocks if b.to.startswith("snowflake_tag.")}
    assert set(tag_blocks) == {f"snowflake_tag.{k}" for k in resources["snowflake_tag"]}
    for address, block in tag_blocks.items():
        name = resources["snowflake_tag"][address.split(".", 1)[1]]["name"]
        assert block.id == '{}."' + name + '"'
        assert block.id_from == (f"snowflake_schema.{schema_key}", "fully_qualified_name")
        assert block.best_effort is True
    assert not [b for b in blocks if b.to.startswith("snowflake_tag_association.")]
    assert import_section(list(tag_blocks.values())) == {}


def test_a_product_with_no_tag_home_adopts_no_tag() -> None:
    blocks = get_iac_plugin("snowflake").discover_imports(_pooled(), [])
    assert not [b for b in blocks if b.to.startswith("snowflake_tag")]


# ---------------------------------------------------------------------------- one source


def test_the_planned_table_tags_are_the_ones_apply_emits() -> None:
    contract, resources = _emit()
    planned = extract_snowflake_tags(contract, contract["exposes"][0])
    assert planned == _of_type(_applied(resources), "snowflake_table")


# ---------------------------------------------------------------------------- hardening


def test_tag_names_that_differ_only_by_a_trailing_underscore_get_two_addresses() -> None:
    _contract_, resources = _emit(_contract(labels={"team": "a", "team_": "b"}))
    names = {body["name"]: key for key, body in resources["snowflake_tag"].items()}
    assert {"TEAM", "TEAM_"} <= set(names)
    assert names["TEAM"] != names["TEAM_"]
    table = _of_type(_applied(resources), "snowflake_table")
    assert (table["TEAM"], table["TEAM_"]) == ("a", "b")


def test_validate_and_emit_agree_on_how_many_tags_are_too_many() -> None:
    from fluid_build.iac.providers.snowflake_tags import validate_snowflake_tags

    for count in range(30, 50):
        contract = _contract(labels={f"k{i:03d}": "v" for i in range(count)})
        with keys.use_environment(None):
            validated = bool(validate_snowflake_tags(contract)[0])
        try:
            _emit(contract)
            refused = False
        except UnsupportedBindingError:
            refused = True
        assert validated == refused, count


@pytest.mark.parametrize("platform", ["gcp", "snowflake"])
def test_validate_never_raises_on_packaging_it_cannot_read(platform: str) -> None:
    from fluid_build.iac.providers.snowflake_tags import validate_snowflake_tags

    expose = _table()
    expose["binding"]["platform"] = platform
    contract = {"id": "p", "exposes": [expose], "packaging": {"mode": "bogus"}}
    assert validate_snowflake_tags(contract) == ([], [])
    assert get_iac_plugin("snowflake").plan_notices(contract) == []


def test_adoption_plans_the_tags_without_running_the_emitter(monkeypatch) -> None:
    plugin = get_iac_plugin("snowflake")

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("discover_imports must not run emit")

    monkeypatch.setattr(type(plugin), "emit", refuse)
    blocks = plugin.discover_imports(_contract(), [])
    assert [b for b in blocks if b.to.startswith("snowflake_tag.")]
    broken = _contract()
    broken["exposes"][0]["contract"] = "text"
    broken["metadata"] = "text"
    plugin.discover_imports(broken, [])  # a malformed contract never breaks the import list


def test_notices_never_raise_on_an_exposes_that_is_not_a_list() -> None:
    for exposes in (5, True, 3.5, "text", {"a": 1}):
        assert get_iac_plugin("snowflake").plan_notices(_contract(exposes=exposes)) == []


def test_a_label_that_is_not_text_is_refused() -> None:
    refusal = _refused(_contract(labels={"cost-center": {"x": 1}}))
    assert refusal.kind == "snowflake-tag-value-invalid"
    assert "cost-center" in str(refusal)


def test_two_objects_and_tags_that_meet_at_one_association_address_are_refused() -> None:
    def table(database: str, schema: str, table_name: str, expose_id: str) -> Dict[str, Any]:
        expose = _table()
        expose["exposeId"] = expose_id
        expose["binding"]["location"] = {
            "database": database,
            "schema": schema,
            "table": table_name,
        }
        return expose

    contract = _contract(labels={"l": "1", "l_on_p_x": "2"}, id="p")
    contract["exposes"] = [
        table("x", "on", "p_d2_s2_t2", "first"),
        table("d2", "s2", "t2", "second"),
    ]
    refusal = _refused(contract)
    assert refusal.kind == "snowflake-tag-collision"
    assert "resource address" in str(refusal)


def test_a_label_key_that_would_lose_characters_is_refused() -> None:
    for key in ("k\u00e4se", "k" * 64):
        assert _refused(_contract(labels={key: "x"})).kind == "snowflake-tag-key-invalid", key
    _emit(_contract(labels={"k" * 63: "x"}))


def test_a_label_value_too_large_to_print_is_a_finding_not_an_exception() -> None:
    from fluid_build.iac.providers.snowflake_tags import plan_all

    findings = plan_all(_contract(labels={"cost-center": 10**5000})).findings
    assert [f.kind for f in findings] == ["snowflake-tag-value-invalid"]


def test_removing_a_tag_object_keeps_the_data_loss_gate_and_an_association_does_not() -> None:
    from fluid_build.cli._apply_opentofu_engine import ACCESS_ONLY_RESOURCE_TYPES

    assert "snowflake_tag_association" in ACCESS_ONLY_RESOURCE_TYPES
    # Dropping a tag also unassigns the masking policies on it and removes every assignment.
    assert "snowflake_tag" not in ACCESS_ONLY_RESOURCE_TYPES


def _bare_contract(**expose_fields: Any) -> Dict[str, Any]:
    expose = _table()
    for field in ("labels", "policy", "tags", "version"):
        expose.pop(field, None)
    expose.update(expose_fields)
    return {
        "id": "library.loans",
        "name": "Library Loans",
        "version": "1.0.0",
        "metadata": {"layer": "Silver"},
        "exposes": [expose],
    }


def test_a_contract_declares_tags_only_when_it_states_one() -> None:
    from fluid_build.iac.providers.snowflake_tags import declares_tags

    def declares(contract: Dict[str, Any]) -> bool:
        return declares_tags(contract, contract["exposes"][0])

    assert not declares(_bare_contract())  # name, layer and version are always written
    assert declares(_bare_contract(labels={"cost-center": "cc-1"}))
    assert declares(_bare_contract(policy={"classification": "Public"}))
    assert declares(_bare_contract(tags=["circulation"]))
    jurisdiction = _bare_contract()
    jurisdiction["sovereignty"] = {"jurisdiction": "CH"}
    assert declares(jurisdiction)
    contract_labels = _bare_contract()
    contract_labels["labels"] = {"team": "x"}
    assert declares(contract_labels)
