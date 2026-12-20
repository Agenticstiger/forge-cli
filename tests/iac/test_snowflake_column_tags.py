# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract column's sensitivity, labels and tags become Snowflake column tags.

The OpenTofu emitter writes one ``snowflake_tag_association`` per tag and column, on the table
or the Snowflake-cataloged Iceberg table it creates. These tests read the emitted resources
back the way Snowflake would: which tag, with which value, on which column.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.module import build_module
from fluid_build.iac.naming import safe_ident, tofu_ref
from fluid_build.iac.providers import snowflake_tags

from .test_snowflake_tags import _applied as _applied_everywhere
from .test_snowflake_tags import _contract, _emit, _of_type, _table, _view

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_TAG_REF = re.compile(r"snowflake_tag\.([A-Za-z0-9_]+)\.")
_CID = safe_ident("library.loans")
_TABLE_KEY = safe_ident(f"{_CID}_LIBRARY_DB_LENDING_LOANS")
_COLUMN_TYPES = ("COLUMN", "ICEBERG TABLE COLUMN")
_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}
_GLUE = {
    "catalog": "glue",
    "iam_role_arn": "arn:aws:iam::123456789012:role/library-reader",
    "account": "123456789012",
}


def _columns() -> List[Dict[str, Any]]:
    return [
        {
            "name": "LOAN_ID",
            "type": "integer",
            "sensitivity": "pii",
            "labels": {"pii-kind": "id"},
            "tags": ["key", "ids", "key"],
        },
        {"name": "due date", "type": "date", "sensitivity": "internal"},
        {"name": "TITLE", "type": "string"},
    ]


def _with_columns(contract: Dict[str, Any] | None = None) -> Dict[str, Any]:
    contract = contract if contract is not None else _contract()
    contract["exposes"][0]["contract"]["schema"] = _columns()
    return contract


def _iceberg(contract: Dict[str, Any], **binding: Any) -> Dict[str, Any]:
    expose = contract["exposes"][0]
    expose["binding"]["format"] = "iceberg"
    expose["binding"].update(binding)
    return contract


def _identifier(rtype: str, column: str, key: str = _TABLE_KEY) -> str:
    return str(tofu_ref(f"{rtype}.{key}.fully_qualified_name")) + f'."{column}"'


def _on_columns(resources: Dict[str, Any]) -> Dict[Tuple[str, str], Dict[str, str]]:
    """``{(object type, identifier): {TAG: value}}`` of the column associations."""
    names = {key: body["name"] for key, body in resources.get("snowflake_tag", {}).items()}
    out: Dict[Tuple[str, str], Dict[str, str]] = {}
    for body in resources.get("snowflake_tag_association", {}).values():
        if body["object_type"] not in _COLUMN_TYPES:
            continue
        tag = names[_TAG_REF.search(str(body["tag_id"])).group(1)]
        (identifier,) = body["object_identifiers"]
        out.setdefault((body["object_type"], str(identifier)), {})[tag] = body["tag_value"]
    return out


def _applied(resources: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """The tags the table-level associations apply (the column associations name the table in
    their identifier too, so they are left out)."""
    table_level = {
        address: body
        for address, body in resources.get("snowflake_tag_association", {}).items()
        if body["object_type"] not in _COLUMN_TYPES
    }
    return _applied_everywhere({**resources, "snowflake_tag_association": table_level})


def _column_associations(resources: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        address: body
        for address, body in resources.get("snowflake_tag_association", {}).items()
        if body["object_type"] in _COLUMN_TYPES
    }


# ---------------------------------------------------------------------------- what is tagged


def test_a_columns_sensitivity_is_a_column_tag_on_the_exact_identifier() -> None:
    _contract_, resources = _emit(_with_columns())
    on = _on_columns(resources)
    assert on[("COLUMN", _identifier("snowflake_table", "LOAN_ID"))]["FLUID_SENSITIVITY"] == "pii"
    assert on[("COLUMN", _identifier("snowflake_table", "due date"))] == {
        "FLUID_SENSITIVITY": "internal"
    }


#: Values with quotes and backslashes: the provider writes a tag value inside single quotes and
#: escapes them (the live test proves what Snowflake stores), so the module hands them over as is.
_AWKWARD = {
    "curator": "O'Brien",
    "windows": "C:\\library\\",
    "speech": 'He said "hi"',
    "mixed": "it's a \\' mix",
}


def test_a_value_with_quotes_and_backslashes_reaches_the_module_as_written() -> None:
    contract = _with_columns()
    contract["labels"] = dict(_AWKWARD)
    contract["exposes"][0]["contract"]["schema"][0]["labels"] = {
        "note": "D'Arcy\\",
        "speech": 'say "x"',
    }
    _contract_, resources = _emit(contract)
    table = _applied(resources)[f"snowflake_table.{_TABLE_KEY}"]
    for key, value in _AWKWARD.items():
        assert table[key.upper()] == value
    column = _on_columns(resources)[("COLUMN", _identifier("snowflake_table", "LOAN_ID"))]
    assert column["NOTE"] == "D'Arcy\\" and column["SPEECH"] == 'say "x"'
    # And the rendered module carries each value, which OpenTofu reads back as it was written.
    module = json.loads(build_module(get_iac_plugin("snowflake"), copy.deepcopy(contract)))
    written = {a["tag_value"] for a in module["resource"]["snowflake_tag_association"].values()}
    assert set(_AWKWARD.values()) | {"D'Arcy\\", 'say "x"'} <= written


def test_a_column_name_with_a_space_is_kept_as_written() -> None:
    _contract_, resources = _emit(_with_columns())
    identifiers = {identifier for _type, identifier in _on_columns(resources)}
    assert identifiers == {
        _identifier("snowflake_table", "LOAN_ID"),
        _identifier("snowflake_table", "due date"),
    }
    assert [c["name"] for c in resources["snowflake_table"][_TABLE_KEY]["column"]] == [
        "LOAN_ID",
        "due date",
        "TITLE",
    ]


def test_a_columns_labels_and_tags_are_column_tags_and_an_untagged_column_has_none() -> None:
    _contract_, resources = _emit(_with_columns())
    on = _on_columns(resources)
    assert on[("COLUMN", _identifier("snowflake_table", "LOAN_ID"))] == {
        "FLUID_SENSITIVITY": "pii",
        "PII_KIND": "id",
        "FLUID_TAGS": "ids,key",
    }
    assert not [i for _t, i in on if i.endswith('."TITLE"')]


def test_a_column_inherits_nothing_from_the_table_and_the_table_nothing_from_its_columns() -> None:
    plain = _emit()[1]
    contract, resources = _emit(_with_columns())
    table = _of_type(_applied(resources), "snowflake_table")
    assert table == _of_type(_applied(plain), "snowflake_table")
    assert table["FLUID_TAGS"] == "circulation,fines,monthly"
    assert "FLUID_SENSITIVITY" not in table and "PII_KIND" not in table
    column = _on_columns(resources)[("COLUMN", _identifier("snowflake_table", "due date"))]
    assert set(column) == {"FLUID_SENSITIVITY"}
    assert contract["exposes"][0]["labels"] == {"retention-class": "long"}


def test_one_tag_object_serves_a_name_used_on_the_table_and_on_a_column() -> None:
    contract = _with_columns()
    contract["exposes"][0]["labels"]["pii-kind"] = "table-level"
    _contract_, resources = _emit(contract)
    tags = [body["name"] for body in resources["snowflake_tag"].values()]
    assert tags.count("PII_KIND") == 1
    assert tags.count("FLUID_TAGS") == 1
    assert tags.count("FLUID_SENSITIVITY") == 1
    assert _of_type(_applied(resources), "snowflake_table")["PII_KIND"] == "table-level"
    column = _on_columns(resources)[("COLUMN", _identifier("snowflake_table", "LOAN_ID"))]
    assert column["PII_KIND"] == "id"


def test_a_column_only_tag_is_created_in_the_tag_home_and_left_alone_like_the_others() -> None:
    _contract_, resources = _emit(_with_columns())
    (schema_key,) = resources["snowflake_schema"]
    sensitivity = [
        b for b in resources["snowflake_tag"].values() if b["name"] == "FLUID_SENSITIVITY"
    ]
    assert len(sensitivity) == 1
    assert sensitivity[0]["schema"] == tofu_ref(f"snowflake_schema.{schema_key}.name")
    assert set(sensitivity[0]["lifecycle"]["ignore_changes"]) == {
        "allowed_values",
        "ordered_allowed_values",
        "comment",
        "masking_policies",
        "propagate",
        "on_conflict",
    }


def test_a_sensitivity_that_is_a_number_or_flag_is_written_as_text() -> None:
    contract = _with_columns()
    contract["exposes"][0]["contract"]["schema"][1]["sensitivity"] = 3
    contract["exposes"][0]["contract"]["schema"][2]["sensitivity"] = "   "
    _contract_, resources = _emit(contract)
    on = _on_columns(resources)
    assert on[("COLUMN", _identifier("snowflake_table", "due date"))] == {"FLUID_SENSITIVITY": "3"}
    assert not [i for _t, i in on if i.endswith('."TITLE"')]


def test_the_public_helper_returns_the_columns_in_contract_order() -> None:
    contract = _with_columns()
    expected = snowflake_tags.expose_column_tags(contract, contract["exposes"][0])
    assert list(expected) == ["LOAN_ID", "due date"]
    assert expected["LOAN_ID"] == {
        "FLUID_SENSITIVITY": "pii",
        "PII_KIND": "id",
        "FLUID_TAGS": "ids,key",
    }


# ---------------------------------------------------------------------------- addresses


def test_each_tag_and_column_has_its_own_address_that_a_new_value_does_not_move() -> None:
    before = _column_associations(_emit(_with_columns())[1])
    edited = _with_columns()
    edited["exposes"][0]["contract"]["schema"][0]["sensitivity"] = "restricted"
    edited["exposes"][0]["contract"]["schema"][0]["labels"]["pii-kind"] = "other"
    after = _column_associations(_emit(edited)[1])
    assert len(before) == 4  # three tags on LOAN_ID, one on due date
    assert set(before) == set(after)
    assert {a: b["tag_value"] for a, b in after.items()} != {
        a: b["tag_value"] for a, b in before.items()
    }


def test_the_column_emit_is_deterministic() -> None:
    first = _emit(_with_columns())[1]
    second = _emit(_with_columns())[1]
    assert first == second
    assert list(_column_associations(first)) == list(_column_associations(second))


def test_a_column_name_that_folds_gets_a_digest_so_two_columns_never_meet() -> None:
    contract = _with_columns()
    schema = contract["exposes"][0]["contract"]["schema"]
    schema.append({"name": "DUE_DATE", "type": "date", "sensitivity": "internal"})
    _contract_, resources = _emit(contract)
    addresses = list(_column_associations(resources))
    assert len(addresses) == len(set(addresses)) == 5
    assert len([a for a in addresses if "due" in a.lower()]) == 2


# ---------------------------------------------------------------------------- Iceberg and others


def test_a_snowflake_cataloged_iceberg_table_takes_the_iceberg_column_object_type() -> None:
    contract = _iceberg(_with_columns(), **_MANAGED)
    _contract_, resources = _emit(contract)
    assert resources["snowflake_iceberg_table"]
    on = _on_columns(resources)
    key = next(iter(resources["snowflake_iceberg_table"]))
    assert set(on) == {
        ("ICEBERG TABLE COLUMN", _identifier("snowflake_iceberg_table", "LOAN_ID", key)),
        ("ICEBERG TABLE COLUMN", _identifier("snowflake_iceberg_table", "due date", key)),
    }
    assert not [t for t, _i in on if t == "COLUMN"]


def test_an_iceberg_table_in_a_glue_catalog_gets_no_column_tag_and_a_notice() -> None:
    contract = _iceberg(_with_columns())
    contract["exposes"][0]["binding"]["location"].update(_GLUE)
    _contract_, resources = _emit(contract)
    assert not _column_associations(resources)
    notices = get_iac_plugin("snowflake").plan_notices(contract)
    assert any("expose loans" in n and "columns belong to its build" in n for n in notices)


def test_a_view_gets_no_column_tag_and_a_notice() -> None:
    contract = _contract()
    view = _view()
    view["contract"] = {"schema": _columns()}
    contract["exposes"] = [_table(), view]
    _contract_, resources = _emit(contract)
    assert not _column_associations(resources)
    notices = get_iac_plugin("snowflake").plan_notices(contract)
    assert notices == [
        "expose loans_open: its columns belong to its build, so the sensitivity, labels and "
        "tags its columns declare are not applied"
    ]


def test_a_table_whose_columns_declare_nothing_gets_no_notice() -> None:
    assert get_iac_plugin("snowflake").plan_notices(_contract()) == []
    assert get_iac_plugin("snowflake").plan_notices(_with_columns()) == []


# ---------------------------------------------------------------------------- no tag home


def _pooled() -> Dict[str, Any]:
    return _with_columns(_contract(packaging={"mode": "shared", "pool": "library-pool"}))


def test_a_product_with_no_tag_home_applies_no_column_tag_and_the_notice_names_them() -> None:
    contract = _pooled()
    _contract_, resources = _emit(contract)
    assert "snowflake_tag" not in resources
    assert "snowflake_tag_association" not in resources
    plugin = get_iac_plugin("snowflake")
    text = " ".join(plugin.plan_notices(contract))
    assert "no schema of its own" in text

    def more(notice: str) -> int:
        found = re.search(r"and (\d+) more", notice)
        return int(found.group(1)) if found else 0

    without = _pooled()
    for column in without["exposes"][0]["contract"]["schema"]:
        for field in ("sensitivity", "labels", "tags"):
            column.pop(field, None)
    # Three column tag names (sensitivity, a label, tags) are listed with the others; the
    # tags name is the table's own too, so two names are new.
    assert more(text) == more(" ".join(plugin.plan_notices(without))) + 2


# ---------------------------------------------------------------------------- adoption


def test_the_tag_names_of_the_columns_are_adopted_with_the_others() -> None:
    plugin = get_iac_plugin("snowflake")
    contract = _with_columns()
    blocks = plugin.discover_imports(contract, [])
    resources = plugin.emit(copy.deepcopy(contract), [])
    adopted = {b.to for b in blocks if b.to.startswith("snowflake_tag.")}
    assert adopted == {f"snowflake_tag.{k}" for k in resources["snowflake_tag"]}
    for name in ("FLUID_SENSITIVITY", "PII_KIND"):
        assert f"snowflake_tag.{snowflake_tags.tag_key(_CID, name)}" in adopted


def test_import_blocks_leave_out_the_columns_of_a_view() -> None:
    contract = _contract()
    view = _view()
    view["contract"] = {"schema": [{"name": "LOAN_ID", "type": "integer", "labels": {"zz": "1"}}]}
    contract["exposes"] = [view]
    blocks = get_iac_plugin("snowflake").discover_imports(contract, [])
    assert "snowflake_tag." + snowflake_tags.tag_key(_CID, "ZZ") not in {b.to for b in blocks}


# ---------------------------------------------------------------------------- declares tags


def test_an_expose_declares_tags_when_a_column_declares_any_of_the_three() -> None:
    def declares(column: Dict[str, Any]) -> bool:
        expose = _table()
        for field in ("labels", "policy", "tags", "version"):
            expose.pop(field, None)
        expose["contract"] = {"schema": [{"name": "LOAN_ID", "type": "integer", **column}]}
        contract = {
            "id": "library.loans",
            "name": "Library Loans",
            "version": "1.0.0",
            "metadata": {"layer": "Silver"},
            "exposes": [expose],
        }
        return snowflake_tags.declares_tags(contract, expose)

    assert not declares({})
    assert declares({"sensitivity": "pii"})
    assert declares({"labels": {"pii-kind": "id"}})
    assert declares({"tags": ["key"]})
    assert not declares({"sensitivity": "  ", "tags": [], "labels": {}})


# ---------------------------------------------------------------------------- injection


def _rendered_identifiers(contract: Dict[str, Any]) -> List[str]:
    text = build_module(get_iac_plugin("snowflake"), contract, actions=[])
    associations = json.loads(text)["resource"]["snowflake_tag_association"]
    return [
        identifier
        for body in associations.values()
        if body["object_type"] in _COLUMN_TYPES
        for identifier in body["object_identifiers"]
    ]


def test_a_column_name_never_reaches_opentofu_as_an_expression() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": "x${file(/etc/passwd)}", "type": "string", "sensitivity": "pii"},
        {"name": "y%{if true}", "type": "string", "sensitivity": "pii"},
        {"name": "z$${w}", "type": "string", "sensitivity": "pii"},
    ]
    identifiers = _rendered_identifiers(contract)
    assert len(identifiers) == 3
    reference = "${snowflake_table." + _TABLE_KEY + ".fully_qualified_name}"
    columns = [i[len(reference) :] for i in identifiers]
    assert all(i.startswith(reference) for i in identifiers)
    assert '."x$${file(/etc/passwd)}"' in columns
    assert '."y%%{if true}"' in columns
    for column in columns:
        assert "${" not in column.replace("$${", "")
        assert "%{" not in column.replace("%%{", "")


def test_the_emitter_escapes_the_column_part_itself() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": "x${a}", "type": "string", "sensitivity": "pii"}
    ]
    _contract_, resources = _emit(contract)
    ((_type, identifier),) = _on_columns(resources)
    assert identifier.endswith('."x$${a}"')


def test_a_column_name_with_a_double_quote_is_refused_before_anything_renders() -> None:
    from fluid_build.iac.base import UnsupportedBindingError

    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": 'x${file("/etc/passwd")}', "type": "string", "sensitivity": "pii"}
    ]
    with pytest.raises(UnsupportedBindingError) as caught:
        build_module(get_iac_plugin("snowflake"), contract, actions=[])
    assert caught.value.kind == "snowflake-tag-column-invalid"


def test_a_quoted_name_is_fine_while_its_column_carries_no_tag() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [{"name": 'say "hi"', "type": "string"}]
    _contract_, resources = _emit(contract)
    assert not _column_associations(resources)


def test_the_registry_keys_still_carry_no_column() -> None:
    _contract_, resources = _emit(_with_columns())
    registry = set(keys.tags_for("snowflake", _with_columns()))
    names = {key: body["name"] for key, body in resources["snowflake_tag"].items()}
    for body in _column_associations(resources).values():
        assert names[_TAG_REF.search(str(body["tag_id"])).group(1)] not in registry


# ---------------------------------------------------------------------------- apply and verify agree


def _emitted_by_column(resources: Dict[str, Any]) -> Dict[str, Dict[str, str]]:
    """``{column: {TAG: value}}`` as the emitter puts them on the columns."""
    out: Dict[str, Dict[str, str]] = {}
    for (_type, identifier), tags in _on_columns(resources).items():
        column = identifier.split('."', 1)[1].removesuffix('"')
        out.setdefault(column, {}).update(tags)
    return out


@pytest.mark.parametrize("case", ["table", "cataloged Iceberg table"])
def test_apply_sets_the_column_tags_verify_expects(case: str) -> None:
    contract = _with_columns()
    if case != "table":
        _iceberg(contract, **_MANAGED)
    expose = contract["exposes"][0]
    expected = snowflake_tags.expose_column_tags(contract, expose)
    assert expected
    resources = get_iac_plugin("snowflake").emit(copy.deepcopy(contract), [])
    assert _emitted_by_column(resources) == expected


def test_a_relation_apply_leaves_to_its_build_has_no_expected_column_tag() -> None:
    glue = _iceberg(_with_columns())
    glue["exposes"][0]["binding"]["location"].update(_GLUE)
    view = _contract()
    view["exposes"] = [_view()]
    view["exposes"][0]["contract"] = {"schema": _columns()}
    for contract in (glue, view):
        assert snowflake_tags.expose_column_tags(contract, contract["exposes"][0]) == {}
        resources = get_iac_plugin("snowflake").emit(copy.deepcopy(contract), [])
        assert _emitted_by_column(resources) == {}


# ---------------------------------------------------------------------------- lower case names


def _lower_case_contract() -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [
        {
            "name": "loan_id",
            "type": "integer",
            "sensitivity": "pii",
            "labels": {"zone-kind": "id"},
            "tags": ["key"],
        },
        {"name": "Title", "type": "string", "sensitivity": "internal"},
    ]
    return contract


def test_a_plain_name_with_a_lower_case_letter_is_tagged_by_its_upper_case_name() -> None:
    contract = _lower_case_contract()
    _contract_, resources = _emit(contract)
    on = _on_columns(resources)
    assert set(on) == {
        ("COLUMN", _identifier("snowflake_table", "LOAN_ID")),
        ("COLUMN", _identifier("snowflake_table", "TITLE")),
    }
    assert on[("COLUMN", _identifier("snowflake_table", "LOAN_ID"))] == {
        "FLUID_SENSITIVITY": "pii",
        "ZONE_KIND": "id",
        "FLUID_TAGS": "key",
    }
    names = {body["name"] for body in resources["snowflake_tag"].values()}
    assert {"FLUID_SENSITIVITY", "ZONE_KIND"} <= names
    assert list(snowflake_tags.expose_column_tags(contract, contract["exposes"][0])) == [
        "LOAN_ID",
        "TITLE",
    ]
    assert [c["name"] for c in resources["snowflake_table"][_TABLE_KEY]["column"]] == [
        "LOAN_ID",
        "TITLE",
    ]


def test_the_plan_has_no_notice_for_a_lower_case_column() -> None:
    assert get_iac_plugin("snowflake").plan_notices(_lower_case_contract()) == []


def test_a_name_that_means_the_same_quoted_or_not_is_tagged_by_the_name_the_module_writes() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": "A$B", "type": "string", "sensitivity": "pii"},
        {"name": "Title", "type": "string", "sensitivity": "pii"},
        {"name": "due date", "type": "string", "sensitivity": "pii"},
        {"name": "loan.due", "type": "string", "sensitivity": "pii"},
        {"name": "caf\u00e9", "type": "string", "sensitivity": "pii"},
    ]
    assert list(snowflake_tags.expose_column_tags(contract, contract["exposes"][0])) == [
        "A$B",
        "TITLE",
        "due date",
        "loan.due",
        "caf\u00e9",
    ]
    _contract_, resources = _emit(contract)
    assert len(_column_associations(resources)) == 5


def test_a_view_and_a_glue_table_get_their_own_notice_and_not_the_column_one() -> None:
    glue = _iceberg(_contract())
    glue["exposes"][0]["binding"]["location"].update(_GLUE)
    view = _contract()
    view["exposes"] = [_view()]
    for contract in (glue, view):
        contract["exposes"][0]["contract"] = {
            "schema": [{"name": "loan_id", "type": "string", "sensitivity": "pii"}]
        }
        (notice,) = get_iac_plugin("snowflake").plan_notices(contract)
        assert "columns belong to its build" in notice
        assert "are not tagged" not in notice


def test_a_view_whose_only_declaration_is_a_column_sensitivity_declares_no_tag() -> None:
    expose = _view()
    expose.pop("labels")
    expose["contract"] = {"schema": [{"name": "LOAN_ID", "type": "string", "sensitivity": "pii"}]}
    contract = {
        "id": "library.loans",
        "name": "Library Loans",
        "version": "1.0.0",
        "metadata": {"layer": "Silver"},
        "exposes": [expose],
    }
    assert not snowflake_tags.declares_tags(contract, expose)


def test_the_adoption_list_includes_a_lower_case_columns_tags() -> None:
    blocks = get_iac_plugin("snowflake").discover_imports(_lower_case_contract(), [])
    targets = {b.to for b in blocks}
    assert f"snowflake_tag.{snowflake_tags.tag_key(_CID, 'ZONE_KIND')}" in targets


# ---------------------------------------------------------------------------- addresses of odd names

_ADDRESS = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _addresses_for(names: List[str]) -> Dict[str, List[str]]:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = [
        {"name": name, "type": "string", "sensitivity": "pii"} for name in names
    ]
    _contract_, resources = _emit(contract)
    out: Dict[str, List[str]] = {}
    for address, body in _column_associations(resources).items():
        column = str(body["object_identifiers"][0]).split('."', 1)[1][:-1]
        out.setdefault(column.replace("$${", "${"), []).append(address)
    return out


def test_every_column_association_address_is_a_valid_resource_name() -> None:
    names = ["area_m²", "H₂O", "½", "due date", "a${x}b", "loan.due", "PLAIN_ID"]
    found = _addresses_for(names)
    assert set(found) == set(names)
    for addresses in found.values():
        assert addresses and all(_ADDRESS.fullmatch(a) for a in addresses), addresses


def test_names_that_fold_alike_get_three_distinct_addresses() -> None:
    found = _addresses_for(["A B", "A_B", "A-B"])
    flat = [a for addresses in found.values() for a in addresses]
    assert len(flat) == len(set(flat)) == 3


def test_the_same_name_gives_the_same_address_on_every_emit() -> None:
    names = ["area_m²", "due date", "a${x}b"]
    assert _addresses_for(names) == _addresses_for(names)
