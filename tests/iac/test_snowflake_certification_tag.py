# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's certification becomes the Snowflake tag ``FLUID_CERTIFICATION``.

The label ``certification: certified`` and ``lifecycle.state: deprecated`` set it on the expose's
table or view, as Databricks sets Unity Catalog's certification tag. The label does not also
become a tag named ``CERTIFICATION``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_tags

from .test_snowflake_tags import (
    _ACTIONS,
    _applied,
    _contract,
    _emit,
    _of_type,
    _owned_everything,
    _pooled,
)

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

_TAG = "FLUID_CERTIFICATION"

#: The tags the library contract of ``test_snowflake_tags`` emitted before certification existed.
_TAGS_BEFORE = [
    "AUDIENCE",
    "COST_CENTER",
    "FLUID_CLASSIFICATION",
    "FLUID_CONTRACT_ID",
    "FLUID_CONTRACT_VERSION",
    "FLUID_DOMAIN",
    "FLUID_ENV",
    "FLUID_JURISDICTION",
    "FLUID_LAYER",
    "FLUID_MANAGED_BY",
    "FLUID_OWNER_TEAM",
    "FLUID_PRODUCT_HASH",
    "FLUID_PRODUCT_ID",
    "FLUID_PRODUCT_NAME",
    "FLUID_PRODUCT_TYPE",
    "FLUID_PRODUCT_VERSION",
    "FLUID_REGULATION",
    "FLUID_RESIDENCY",
    "FLUID_TAGS",
    "FLUID_VERSION",
    "RETENTION_CLASS",
]


@pytest.fixture(autouse=True)
def _environment():
    with keys.use_environment("prod"):
        yield


def _tags_by_relation(contract: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    _contract_, resources = _emit(contract)
    applied = _applied(resources)
    return {
        "table": _of_type(applied, "snowflake_table"),
        "view": _of_type(applied, "snowflake_view"),
    }


def _labelled(table: Any = None, view: Any = None, product: Any = None) -> Dict[str, Any]:
    contract = _contract()
    if product is not None:
        contract["labels"]["certification"] = product
    for expose, value in zip(contract["exposes"], (table, view), strict=True):
        if value is not None:
            expose["labels"]["certification"] = value
    return contract


def _refused(contract: Dict[str, Any]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert caught.value.remediation
    return caught.value


def test_an_expose_label_certifies_its_table_and_nothing_else() -> None:
    by = _tags_by_relation(_labelled(table="certified"))
    assert by["table"][_TAG] == "certified"
    assert _TAG not in by["view"]


def test_the_tag_and_its_association_are_emitted_on_the_table() -> None:
    _contract_, resources = _emit(_labelled(table="certified"))
    (tag_key,) = [k for k, body in resources["snowflake_tag"].items() if body["name"] == _TAG]
    body = resources["snowflake_tag"][tag_key]
    assert "lifecycle" in body and "comment" in body["lifecycle"]["ignore_changes"]
    (association,) = [
        a for a in resources["snowflake_tag_association"].values() if tag_key in str(a["tag_id"])
    ]
    assert association["tag_value"] == "certified"
    assert association["object_type"] == "TABLE"
    assert len(association["object_identifiers"]) == 1


def test_a_product_label_certifies_every_expose_and_an_expose_label_wins() -> None:
    by = _tags_by_relation(_labelled(product="certified"))
    assert by["table"][_TAG] == "certified" and by["view"][_TAG] == "certified"
    # The expose's own label replaces the product's, so an invalid one is refused, not ignored.
    refusal = _refused(_labelled(product="certified", table="approved"))
    assert refusal.kind == "snowflake-certification-invalid"


def test_a_deprecated_lifecycle_state_gives_deprecated_and_wins_over_the_label() -> None:
    contract = _labelled(table="certified")
    contract["exposes"][0]["lifecycle"] = {"state": "deprecated"}
    by = _tags_by_relation(contract)
    assert by["table"][_TAG] == "deprecated"
    assert _TAG not in by["view"]


def test_a_deprecated_product_deprecates_every_expose() -> None:
    contract = _labelled(product="certified")
    contract["lifecycle"] = {"state": "Deprecated"}
    by = _tags_by_relation(contract)
    assert by["table"][_TAG] == by["view"][_TAG] == "deprecated"


def test_another_lifecycle_state_declares_nothing() -> None:
    contract = _contract()
    contract["lifecycle"] = {"state": "active"}
    by = _tags_by_relation(contract)
    assert _TAG not in by["table"] and _TAG not in by["view"]


def test_a_label_value_other_than_certified_is_refused_with_its_kind_and_text() -> None:
    refusal = _refused(_labelled(table="approved"))
    assert refusal.kind == "snowflake-certification-invalid"
    text = str(refusal)
    assert "the label certification is 'approved'" in text
    assert "takes 'certified' or 'deprecated'" in text
    assert any("labels.certification: certified" in r for r in refusal.remediation)
    assert any("lifecycle.state: deprecated" in r for r in refusal.remediation)


@pytest.mark.parametrize(
    "value",
    [{"state": "certified"}, ["certified"], pytest.param(10**5000, id="an-integer-too-long")],
)
def test_a_label_value_that_is_not_text_is_refused_as_the_label_path_refused_it(
    value: Any,
) -> None:
    refusal = _refused(_labelled(table=value))
    assert refusal.kind == "snowflake-certification-invalid"
    assert "the label certification is not text" in str(refusal)


def test_a_yaml_boolean_is_no_certification() -> None:
    refusal = _refused(_labelled(product=True))
    assert refusal.kind == "snowflake-certification-invalid"
    assert "the label certification is 'true'" in str(refusal)


def test_a_blank_label_value_declares_nothing() -> None:
    assert _TAG not in _tags_by_relation(_labelled(table="  "))["table"]


def test_the_label_does_not_also_become_a_certification_tag() -> None:
    contract = _labelled(table="certified", product="certified")
    _contract_, resources = _emit(contract)
    names = {body["name"] for body in resources["snowflake_tag"].values()}
    assert "CERTIFICATION" not in names and _TAG in names
    for tags in _applied(resources).values():
        assert "CERTIFICATION" not in tags
    assert snowflake_tags.expose_tags(contract, contract["exposes"][0]).get(_TAG) == "certified"


def test_a_label_in_another_case_is_read_as_the_label() -> None:
    contract = _contract()
    contract["exposes"][0]["labels"]["Certification"] = "certified"
    by = _tags_by_relation(contract)
    assert by["table"][_TAG] == "certified"


def test_a_column_label_named_certification_is_not_a_table_certification() -> None:
    """The column keeps its label as a column tag named ``CERTIFICATION``; only the product's and
    the expose's label became ``FLUID_CERTIFICATION``."""
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"][0]["labels"] = {"certification": "yes"}
    by = _tags_by_relation(contract)
    assert _TAG not in by["table"]
    columns = snowflake_tags.expose_column_tags(contract, contract["exposes"][0])
    assert [tags["CERTIFICATION"] for tags in columns.values() if "CERTIFICATION" in tags] == [
        "yes"
    ]
    assert not any(_TAG in tags for tags in columns.values())


def test_a_contract_with_no_certification_emits_what_it_emitted_before() -> None:
    _contract_, resources = _emit(_contract())
    assert sorted(body["name"] for body in resources["snowflake_tag"].values()) == _TAGS_BEFORE
    applied = _applied(resources)
    assert all(_TAG not in tags for tags in applied.values())


def test_an_empty_certification_label_declares_nothing() -> None:
    by = _tags_by_relation(_labelled(table=""))
    assert _TAG not in by["table"]


def test_a_certification_alone_is_a_declared_tag() -> None:
    contract = _contract(labels={})
    for expose in contract["exposes"]:
        expose.pop("labels", None)
        expose.pop("policy", None)
        expose.pop("tags", None)
    contract.pop("tags")
    contract.pop("sovereignty")
    assert snowflake_tags.declares_tags(contract, contract["exposes"][0]) is False
    contract["labels"] = {"certification": "certified"}
    assert snowflake_tags.declares_tags(contract, contract["exposes"][0]) is True


def test_a_product_without_a_tag_home_is_told_the_certification_was_not_applied() -> None:
    contract = _pooled()
    contract["labels"]["certification"] = "certified"
    _contract_, resources = _emit(contract)
    assert "snowflake_tag" not in resources
    text = " ".join(get_iac_plugin("snowflake").plan_notices(contract))
    assert "no schema of its own" in text
    assert _TAG in text


def test_a_deprecated_product_without_a_tag_home_is_told_too() -> None:
    contract = _pooled()
    contract["lifecycle"] = {"state": "deprecated"}
    assert _TAG in " ".join(get_iac_plugin("snowflake").plan_notices(contract))


def test_the_tag_is_a_reserved_module_name() -> None:
    assert _TAG in snowflake_tags._module_tag_names()


@pytest.mark.parametrize("label", ["fluid_certification", "fluid-certification"])
def test_a_user_label_named_like_the_tag_is_refused_as_fluid_sensitivity_is(label: str) -> None:
    for where in ("product", "expose"):
        contract = _contract()
        if where == "product":
            contract["labels"][label] = "certified"
        else:
            contract["exposes"][0]["labels"][label] = "certified"
        refusal = _refused(contract)
        assert refusal.kind == "snowflake-tag-collision"
        assert _TAG in str(refusal)


def test_a_column_label_named_like_the_tag_is_refused() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"][0]["labels"] = {"fluid-certification": "x"}
    assert _refused(contract).kind == "snowflake-tag-collision"


def test_validate_reports_an_invalid_certification_and_a_clean_one_passes() -> None:
    errors, _warnings = snowflake_tags.validate_snowflake_tags(_labelled(table="approved"))
    assert any("certification" in e and "'approved'" in e for e in errors)
    assert snowflake_tags.validate_snowflake_tags(_labelled(table="certified")) == ([], [])


def test_the_tag_is_adopted_when_it_already_exists() -> None:
    plugin = get_iac_plugin("snowflake")
    contract = _labelled(table="certified")
    blocks = plugin.discover_imports(contract, [])
    resources = plugin.emit(copy.deepcopy(contract), [])
    (tag_key,) = [k for k, body in resources["snowflake_tag"].items() if body["name"] == _TAG]
    assert any(b.to == f"snowflake_tag.{tag_key}" and b.best_effort for b in blocks)


def test_the_snowflake_certification_status_tag_is_never_emitted() -> None:
    """A guard: the module has never written Snowflake's own certification tag, which needs a
    grant forge does not require."""
    contract = _labelled(table="certified")
    contract["exposes"][0]["lifecycle"] = {"state": "deprecated"}
    _contract_, resources = _emit(contract)
    text = repr(resources)
    assert "CERTIFICATION_STATUS" not in text and "OOB_TAG_APPLY" not in text


# ---------------------------------------------------------------------------- precedence edges


def test_an_expose_label_replaces_an_invalid_product_label() -> None:
    contract = _labelled(table="certified", view="certified", product="gold")
    assert _tags_by_relation(contract)["table"][_TAG] == "certified"


def test_an_expose_state_replaces_the_products_deprecated_state() -> None:
    contract = _labelled(table="certified", view="certified")
    contract["lifecycle"] = {"state": "deprecated"}
    contract["exposes"][0]["lifecycle"] = {"state": "active"}
    tags = _tags_by_relation(contract)
    assert tags["table"][_TAG] == "certified"
    assert tags["view"][_TAG] == "deprecated"


def test_a_null_certification_label_declares_nothing() -> None:
    contract = _contract()
    contract["exposes"][0]["labels"]["certification"] = None
    assert _TAG not in _tags_by_relation(contract)["table"]


def test_only_tables_and_views_carry_the_tag() -> None:
    contract, _resources = _owned_everything()
    contract["labels"]["certification"] = "certified"
    carriers = _carriers(contract, _TAG)
    assert carriers <= _RELATIONS and carriers


# ---------------------------------------------------------------------------- upgrade

_RELATIONS = {"snowflake_table", "snowflake_view", "snowflake_iceberg_table"}


def _addresses(contract: Dict[str, Any]) -> Dict[str, str]:
    """``{address: resource type}`` of everything the module writes for ``contract``."""
    _contract_, resources = _emit(contract, _ACTIONS)
    return {f"{rtype}.{key}": rtype for rtype, bodies in resources.items() for key in bodies}


def _carriers(contract: Dict[str, Any], tag: str) -> set:
    """The resource types of the objects that carry ``tag``."""
    _contract_, resources = _emit(contract, _ACTIONS)
    return {address.split(".")[0] for address, tags in _applied(resources).items() if tag in tags}


def test_the_upgrade_drops_the_old_label_tag_and_the_data_loss_gate_stops_the_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A product applied while the label became a tag named ``CERTIFICATION`` holds that tag on
    every object the module tags. The plan after the upgrade drops it, and the gate counts the
    tag (an association alone is access only), so ``fluid apply`` stops until
    ``--allow-data-loss``."""
    from fluid_build.cli._apply_opentofu_engine import _data_bearing_changes, _data_loss_blocked

    contract, _resources = _owned_everything()
    contract["labels"]["certification"] = "certified"
    with monkeypatch.context() as as_before:
        as_before.setattr(snowflake_tags, "CERTIFICATION_LABEL", "not-the-label")
        before = _addresses(contract)
        old_carriers = _carriers(contract, "CERTIFICATION")
    after = _addresses(contract)

    removals = sorted((address, before[address]) for address in before.keys() - after.keys())
    assert {kind for _address, kind in removals} == {"snowflake_tag", "snowflake_tag_association"}
    counted, _revoked = _data_bearing_changes(
        {"add": 0, "change": 0, "remove": len(removals)}, removals, get_iac_plugin("snowflake")
    )
    assert counted["remove"] == 1  # the tag: its associations are access only
    assert _data_loss_blocked(counted, False) and not _data_loss_blocked(counted, True)

    # The same plan sets the new tag, on tables and views only, where the old one sat on every
    # taggable object (warehouses, tasks and streams too).
    added = {kind for address, kind in after.items() if address not in before}
    assert added == {"snowflake_tag", "snowflake_tag_association"}
    assert old_carriers - _RELATIONS
    assert _carriers(contract, _TAG) <= _RELATIONS


# ---------------------------------------------------------------------------- label edges


@pytest.mark.parametrize(
    "order", [("Certification", "certification"), ("certification", "CERTIFICATION")]
)
def test_two_spellings_of_the_label_are_a_collision_whichever_comes_last(order: Any) -> None:
    contract = _contract()
    first, second = order
    contract["exposes"][0]["labels"].update({first: "approved", second: "certified"})
    refusal = _refused(contract)
    assert refusal.kind == "snowflake-tag-collision"
    assert "both name the certification" in str(refusal)


def test_the_product_and_the_expose_spelling_the_label_two_ways_is_a_collision() -> None:
    contract = _labelled(product="certified")
    contract["exposes"][0]["labels"]["Certification"] = "certified"
    assert _refused(contract).kind == "snowflake-tag-collision"


def test_one_spelling_at_both_levels_is_no_collision() -> None:
    assert _tags_by_relation(_labelled(table="certified", product="certified"))["table"][_TAG] == (
        "certified"
    )


def test_a_blank_second_spelling_is_no_collision() -> None:
    contract = _labelled(table="certified")
    contract["exposes"][0]["labels"]["Certification"] = "  "
    assert _tags_by_relation(contract)["table"][_TAG] == "certified"


def test_a_deprecated_state_decides_whatever_the_label_says() -> None:
    """The state wins and the label is not read, as the Databricks emitter reads it: a deprecated
    product that still carries an old label is deprecated, not refused."""
    contract = _labelled(table="bogus")
    contract["exposes"][0]["lifecycle"] = {"state": "deprecated"}
    assert _tags_by_relation(contract)["table"][_TAG] == "deprecated"
    assert snowflake_tags.validate_snowflake_tags(contract) == ([], [])


def test_an_invalid_certification_is_refused_without_a_tag_home_too() -> None:
    contract = _pooled()
    contract["labels"]["certification"] = "gold"
    refusal = _refused(contract)
    assert refusal.kind == "snowflake-certification-invalid"
    errors, _warnings = snowflake_tags.validate_snowflake_tags(contract)
    assert any("'gold'" in e for e in errors)
    # A certification the tag can take, or none, is no refusal there.
    contract["labels"]["certification"] = "certified"
    assert snowflake_tags.validate_snowflake_tags(contract) == ([], [])
    _contract_, resources = _emit(contract)
    assert "snowflake_tag" not in resources


def test_the_notice_names_the_certification_among_many_labels() -> None:
    contract = _pooled()
    contract["labels"].update({f"a{i}": "x" for i in range(8)})
    contract["labels"]["certification"] = "certified"
    text = " ".join(get_iac_plugin("snowflake").plan_notices(contract))
    assert _TAG in text
    assert " more" in text  # the list is cut, and the certification is not what is cut


def test_a_lifecycle_state_alone_is_a_declared_tag() -> None:
    contract = _contract(labels={})
    for expose in contract["exposes"]:
        expose.pop("labels", None)
        expose.pop("policy", None)
        expose.pop("tags", None)
    contract.pop("tags")
    contract.pop("sovereignty")
    assert snowflake_tags.declares_tags(contract, contract["exposes"][0]) is False
    contract["lifecycle"] = {"state": "deprecated"}
    assert snowflake_tags.declares_tags(contract, contract["exposes"][0]) is True


def _counted(contract: Dict[str, Any]) -> int:
    tags = snowflake_tags.expose_tags(contract, contract["exposes"][0])
    return len(set(tags) | {"FLUID_ENV"})


def test_the_certification_counts_toward_the_fifty_tags_an_object_holds() -> None:
    contract = _contract()
    index = 0
    while _counted(contract) < snowflake_tags.MAX_TAGS_PER_OBJECT:
        contract["labels"][f"filler{index}"] = "x"
        index += 1
    assert _counted(contract) == snowflake_tags.MAX_TAGS_PER_OBJECT
    _emit(copy.deepcopy(contract))  # fifty is allowed
    contract["exposes"][0]["labels"]["certification"] = "certified"
    refusal = _refused(contract)
    assert refusal.kind == "snowflake-tags-too-many"


def test_an_iceberg_table_in_snowflakes_catalog_carries_the_tag() -> None:
    contract = _labelled(table="certified")
    binding = contract["exposes"][0]["binding"]
    binding["format"] = "iceberg"
    binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    assert "snowflake_iceberg_table" in _carriers(contract, _TAG)


def test_a_long_label_value_is_cut_where_a_message_shows_it() -> None:
    refusal = _refused(_labelled(table="x" * 5000))
    assert len(str(refusal)) < 500
    assert "..." in str(refusal)


def test_a_label_key_nothing_can_read_is_no_certification_label() -> None:
    assert snowflake_tags._label_key(10**5000) == ""
