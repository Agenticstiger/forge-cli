# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The module writes a plain column name in upper case, as a build that does not quote does.

A table the module creates with quoted lower-case columns has other columns than the one a build
recreates, and every reference made by exact name breaks: the mask application, the row access
policy's ``on`` list and the column tag association. One rule names every column
(``snowflake_column_name``), and the names of the policies stay what they were.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.attribution import keys
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import assemble_tofu_document, build_module, render_tofu_json
from fluid_build.iac.naming import safe_ident, tofu_ref
from fluid_build.iac.providers import snowflake_columns, snowflake_tags
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.iac.providers.snowflake_bindings import snowflake_column_name

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "iac"
    / "snowflake_upper_case_columns_module.tf.json"
)
_CID = safe_ident("library.loans")
_TABLE_KEY = safe_ident(f"{_CID}_LIBRARY_DB_CIRC_LOANS")
_APPLICATION = "snowflake_table_column_masking_policy_application"
_MANAGED = {"icebergConfig": {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}}

#: The policy names the code before this change wrote for the lower-case contract below. They
#: derive from the declared spelling and must not move, or an upgrade drops and recreates them.
_MASK_POLICIES = ["FLUID_MASK_LOANS_MEMBER_EMAIL_ACBFAA87", "FLUID_MASK_LOANS_CARD_NO_FD9CA7EA"]
_ROW_POLICY = "FLUID_RF_LOANS_C0DDA09D"
#: The mask application addresses the same code wrote (the declared spelling in the address).
_OLD_ADDRESSES = [
    f"{_APPLICATION}.{_CID}_{_TABLE_KEY}_mask_card_no",
    f"{_APPLICATION}.{_CID}_{_TABLE_KEY}_mask_member_email",
]


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _contract(names: Tuple[str, str, str, str] = ("loan_id", "member_email", "branch", "card_no")):
    """A library's loan table with a masked column, a hidden one, a row filter and a tag."""
    loan, email, branch, card = names
    return {
        "id": "library.loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "LIBRARY_DB", "schema": "CIRC", "table": "LOANS"},
                    "principals": {
                        "group:volunteers": "VOLUNTEER",
                        "group:librarians": "LIBRARIAN",
                    },
                },
                "contract": {
                    "schema": [
                        {"name": loan, "type": "integer", "required": True},
                        {"name": email, "type": "string", "sensitivity": "pii"},
                        {"name": branch, "type": "string"},
                        {"name": card, "type": "string"},
                    ]
                },
                "policy": {
                    "authz": {
                        "columnRestrictions": [
                            {
                                "principal": "group:volunteers",
                                "columns": [email],
                                "access": "mask",
                                "mask": "last_four",
                            },
                            {"principal": "group:volunteers", "columns": [card], "access": "deny"},
                        ],
                        "rowFilters": [
                            {"principal": "group:volunteers", "where": f"{branch} = 'NORTH'"}
                        ],
                    }
                },
            }
        ],
        "accessPolicy": {
            "grants": [{"principal": "group:librarians", "permissions": ["read", "write"]}]
        },
    }


def _upper() -> Dict[str, Any]:
    return _contract(("LOAN_ID", "MEMBER_EMAIL", "BRANCH", "CARD_NO"))


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("snowflake").emit(copy.deepcopy(contract), [])


def _columns(resources: Dict[str, Any], rtype: str = "snowflake_table") -> List[str]:
    return [c["name"] for c in resources[rtype][_TABLE_KEY]["column"]]


def _iceberg(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["exposes"][0]["binding"]["format"] = "iceberg"
    contract["exposes"][0]["binding"].update(_MANAGED)
    return contract


# ---------------------------------------------------------------------------- the helper


@pytest.mark.parametrize(
    ("name", "written"),
    [
        ("loan_id", "LOAN_ID"),
        ("Loan_Id", "LOAN_ID"),
        ("LOAN_ID", "LOAN_ID"),
        ("A$B", "A$B"),
        ("a$b", "A$B"),
        ("_hidden", "_HIDDEN"),
        ("col9", "COL9"),
        ("due date", "due date"),
        ("loan.due", "loan.due"),
        ("loan-due", "loan-due"),
        ("café", "café"),
        ('say "hi"', 'say "hi"'),
        ("9lives", "9lives"),
        ("$cost", "$cost"),
        ("", ""),
    ],
)
def test_a_plain_identifier_is_upper_case_and_any_other_name_is_as_written(
    name: str, written: str
) -> None:
    assert snowflake_column_name(name) == written


def test_a_name_with_a_trailing_newline_is_not_a_plain_identifier() -> None:
    assert snowflake_column_name("loan_id\n") == "loan_id\n"


# ---------------------------------------------------------------------------- the table


def test_the_table_columns_of_a_lower_case_contract_are_upper_case() -> None:
    assert _columns(_emit(_contract())) == ["LOAN_ID", "MEMBER_EMAIL", "BRANCH", "CARD_NO"]


def test_a_name_that_only_exists_quoted_is_written_as_it_is() -> None:
    contract = _contract(("loan_id", "due date", "Loan.Due", "café"))
    contract["exposes"][0].pop("policy")
    assert _columns(_emit(contract)) == ["LOAN_ID", "due date", "Loan.Due", "café"]


def test_the_iceberg_table_names_its_columns_the_same_way() -> None:
    contract = _iceberg(_contract(("loan_id", "due date", "Title", "A$b")))
    contract["exposes"][0].pop("policy")
    resources = _emit(contract)
    assert _columns(resources, "snowflake_iceberg_table") == [
        "LOAN_ID",
        "due date",
        "TITLE",
        "A$B",
    ]


def test_the_columns_of_every_spelling_are_the_ones_a_build_creates() -> None:
    assert _columns(_emit(_contract())) == _columns(_emit(_upper()))


# ---------------------------------------------------------------------------- masks and filters


def _applications(resources: Dict[str, Any]) -> Dict[str, str]:
    return {key: body["column"] for key, body in resources.get(_APPLICATION, {}).items()}


def test_the_mask_application_names_the_upper_case_column_and_address() -> None:
    resources = _emit(_contract())
    assert _applications(resources) == {
        f"{_CID}_{_TABLE_KEY}_mask_MEMBER_EMAIL": "MEMBER_EMAIL",
        f"{_CID}_{_TABLE_KEY}_mask_CARD_NO": "CARD_NO",
    }


def test_the_row_access_policy_lists_upper_case_columns() -> None:
    resources = _emit(_contract())
    assert resources["snowflake_table"][_TABLE_KEY]["row_access_policy"][0]["on"] == ["BRANCH"]


def test_the_row_access_policy_follows_the_order_the_provider_lists_its_columns_in() -> None:
    """A policy's arguments are positional with the provider's list of ``on``, which is the hash
    order of the names: ``BOOK_ID`` comes before ``BRANCH`` whatever the spelling declared."""
    contract = _contract(("book_id", "member_email", "Branch", "card_no"))
    contract["exposes"][0]["policy"]["authz"]["rowFilters"] = [
        {"principal": "group:volunteers", "where": "Branch = 'NORTH' AND book_id > 0"}
    ]
    resources = _emit(contract)
    assert resources["snowflake_table"][_TABLE_KEY]["row_access_policy"][0]["on"] == [
        "BOOK_ID",
        "BRANCH",
    ]
    (body,) = resources["snowflake_row_access_policy"].values()
    kinds = [a["type"].upper() for a in body["argument"]]
    assert kinds[0].startswith("NUMBER") and not kinds[1].startswith("NUMBER"), kinds


def test_the_policy_names_of_a_lower_case_contract_are_what_they_were() -> None:
    resources = _emit(_contract())
    masks = [b["name"] for b in resources["snowflake_masking_policy"].values()]
    assert masks == _MASK_POLICIES
    (row,) = (b["name"] for b in resources["snowflake_row_access_policy"].values())
    assert row == _ROW_POLICY


def test_the_policy_bodies_and_arguments_are_unchanged_by_the_folding() -> None:
    lower = _emit(_contract())
    for body in lower["snowflake_row_access_policy"].values():
        assert [a["name"] for a in body["argument"]] == ["COL_1"]
    for body in lower["snowflake_masking_policy"].values():
        assert [a["name"] for a in body["argument"]] == ["VAL"]


# ---------------------------------------------------------------------------- column tags


def _tag_associations(resources: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        address: body
        for address, body in resources.get("snowflake_tag_association", {}).items()
        if body["object_type"] == "COLUMN"
    }


def test_a_lower_case_column_is_tagged_by_its_upper_case_name() -> None:
    resources = _emit(_contract())
    ((address, body),) = _tag_associations(resources).items()
    table = str(tofu_ref(f"snowflake_table.{_TABLE_KEY}.fully_qualified_name"))
    assert body["object_identifiers"] == [f'{table}."MEMBER_EMAIL"']
    assert address.endswith("_col_MEMBER_EMAIL")
    assert body["tag_value"] == "pii"


def test_the_address_of_a_column_tag_is_the_same_for_every_spelling() -> None:
    assert set(_tag_associations(_emit(_contract()))) == set(_tag_associations(_emit(_upper())))


def test_a_quoted_only_column_is_tagged_as_written() -> None:
    contract = _contract(("loan_id", "member email", "branch", "card_no"))
    contract["exposes"][0].pop("policy")
    ((_address, body),) = _tag_associations(_emit(contract)).items()
    assert str(body["object_identifiers"][0]).endswith('."member email"')


def test_a_lower_case_columns_tags_are_all_applied_and_none_is_left() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"][0].update(
        {"sensitivity": "internal", "labels": {"zone-kind": "id"}, "tags": ["key"]}
    )
    resources = _emit(contract)
    assert len(_tag_associations(resources)) == 4
    assert get_iac_plugin("snowflake").plan_notices(contract) == []
    plan = snowflake_tags.plan(contract)
    assert list(plan.columns[0]) == ["LOAN_ID", "MEMBER_EMAIL"]
    assert not hasattr(plan, "unapplied")


def test_verify_expects_the_column_tags_keyed_by_the_name_the_module_wrote() -> None:
    contract = _contract()
    expected = snowflake_tags.expose_column_tags(contract, contract["exposes"][0])
    assert list(expected) == ["MEMBER_EMAIL"]
    assert set(expected) <= set(_columns(_emit(contract)))


def test_the_iceberg_table_column_is_tagged_by_its_upper_case_name() -> None:
    contract = _iceberg(_contract())
    contract["exposes"][0].pop("policy")
    resources = _emit(contract)
    ((_a, body),) = [
        (a, b)
        for a, b in resources["snowflake_tag_association"].items()
        if b["object_type"] == "ICEBERG TABLE COLUMN"
    ]
    assert str(body["object_identifiers"][0]).endswith('."MEMBER_EMAIL"')


# ---------------------------------------------------------------------------- twins


def _twins() -> Dict[str, Any]:
    contract = _contract()
    contract["exposes"][0].pop("policy")
    contract["exposes"][0]["contract"]["schema"].append({"name": "LOAN_ID", "type": "string"})
    return contract


def test_two_columns_that_differ_only_by_case_are_refused_by_emit() -> None:
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(_twins())
    assert caught.value.kind == "snowflake-column-names-collide"
    text = str(caught.value)
    assert "loans" in text and "loan_id" in text and "LOAN_ID" in text
    assert any("one" in step for step in caught.value.remediation)


def test_the_refusal_comes_before_any_other_for_the_expose() -> None:
    contract = _twins()
    contract["exposes"][0]["contract"]["schema"][1]["type"] = "no_such_type"
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert caught.value.kind == "snowflake-column-names-collide"


def test_validate_reports_the_collision() -> None:
    errors, warnings = snowflake_columns.validate_snowflake_columns(_twins())
    assert len(errors) == 1 and warnings == []
    assert "loans" in errors[0] and "loan_id" in errors[0] and "LOAN_ID" in errors[0]


def test_fluid_validate_runs_the_column_check() -> None:
    from fluid_build.iac.governance_validation import validate_governance

    errors = validate_governance(_twins())[0]
    assert any("loan_id" in e and "LOAN_ID" in e for e in errors)


def test_columns_that_differ_otherwise_are_no_collision() -> None:
    contract = _contract(("loan_id", "member_email", "due date", "Due Date"))
    contract["exposes"][0].pop("policy")
    assert snowflake_columns.validate_snowflake_columns(contract) == ([], [])
    assert _columns(_emit(contract))[2:] == ["due date", "Due Date"]


def test_a_view_has_no_columns_written_so_no_collision() -> None:
    contract = _twins()
    binding = contract["exposes"][0]["binding"]
    binding["format"] = "snowflake_view"
    binding["location"] = {
        "database": "LIBRARY_DB",
        "schema": "CIRC",
        "view": "LOANS_OPEN",
        "query": "SELECT 1 AS LOAN_ID",
    }
    assert snowflake_columns.validate_snowflake_columns(contract) == ([], [])


# ---------------------------------------------------------------------------- removed blocks


def test_the_old_addresses_of_a_lower_case_contract_are_listed() -> None:
    contract = _contract()
    plugin = get_iac_plugin("snowflake")
    assert plugin.emit_removed(copy.deepcopy(contract), []) == _OLD_ADDRESSES


def test_no_removed_address_is_one_of_the_modules() -> None:
    contract = _contract()
    resources = _emit(contract)
    present = {f"{rtype}.{name}" for rtype, items in resources.items() for name in items}
    removed = get_iac_plugin("snowflake").emit_removed(copy.deepcopy(contract), [])
    assert removed and not set(removed) & present


def test_an_upper_case_contract_has_nothing_to_remove() -> None:
    assert get_iac_plugin("snowflake").emit_removed(_upper(), []) == []


def test_a_name_with_no_lower_case_letter_change_has_nothing_to_remove() -> None:
    contract = _contract(("LOAN_ID", "member email", "BRANCH", "CARD_NO"))
    assert get_iac_plugin("snowflake").emit_removed(contract, []) == []


def test_a_mixed_case_name_is_listed_under_the_spelling_the_old_address_used() -> None:
    contract = _contract(("loan_id", "Member_Email", "branch", "card_no"))
    assert f"{_APPLICATION}.{_CID}_{_TABLE_KEY}_mask_Member_Email" in (
        get_iac_plugin("snowflake").emit_removed(contract, [])
    )


def test_the_module_forgets_each_old_address_without_destroying_anything() -> None:
    text = build_module(get_iac_plugin("snowflake"), _contract())
    document = json.loads(text)
    assert document["removed"] == [
        {"from": address, "lifecycle": {"destroy": False}} for address in _OLD_ADDRESSES
    ]


def test_a_module_with_nothing_to_remove_has_no_removed_key() -> None:
    document = json.loads(build_module(get_iac_plugin("snowflake"), _upper()))
    assert "removed" not in document
    assert "removed" not in assemble_tofu_document(
        required_providers={}, resources={"a": {"b": {}}}, removed=[]
    )


def test_the_removed_section_is_sorted_and_stable() -> None:
    document = assemble_tofu_document(
        required_providers={},
        resources={"a": {"b": {}}},
        removed=["t.z", "t.a", "t.z"],
    )
    assert document["removed"] == [
        {"from": "t.a", "lifecycle": {"destroy": False}},
        {"from": "t.z", "lifecycle": {"destroy": False}},
    ]
    assert render_tofu_json(document) == render_tofu_json(copy.deepcopy(document))


def test_a_plugin_without_the_hook_is_unchanged() -> None:
    class _Plain:
        name = "plain"
        required_providers: Dict[str, Any] = {}

        def provider_block(self) -> Dict[str, Any]:
            return {}

        def emit(self, contract: Any, actions: Any = ()) -> Dict[str, Any]:
            return {"null_resource": {"x": {}}}

        def emit_data(self, contract: Any, actions: Any = ()) -> Dict[str, Any]:
            return {}

    assert "removed" not in json.loads(build_module(_Plain(), {"id": "x"}))  # type: ignore[arg-type]


def _old_addresses(contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """The mask application addresses the code before the fold wrote: the fold patched to the
    identity wherever it was imported."""
    from fluid_build.iac.providers import snowflake, snowflake_governance

    for module in (snowflake, snowflake_governance, snowflake_columns, snowflake_tags):
        monkeypatch.setattr(module, "snowflake_column_name", lambda name: name, raising=False)
    with monkeypatch.context():
        resources = _emit(contract)
    return [f"{_APPLICATION}.{key}" for key in resources.get(_APPLICATION, {})]


def _restricted(contract: Dict[str, Any], columns: List[str], access: str) -> Dict[str, Any]:
    rules = contract["exposes"][0]["policy"]["authz"]["columnRestrictions"]
    rules[:] = [
        {"principal": "group:volunteers", "columns": columns, "access": access, **extra}
        for extra in ([{"mask": "last_four"}] if access == "mask" else [{}])
    ]
    return contract


def _scenarios() -> Dict[str, Dict[str, Any]]:
    two = _restricted(_contract(), ["member_email", "card_no"], "mask")
    deny = _restricted(_contract(), ["member_email", "card_no"], "deny")
    return {
        "lower": _contract(),
        "two masked": two,
        "deny": deny,
        "mask": _restricted(_contract(), ["member_email"], "mask"),
        "upper": _upper(),
    }


@pytest.mark.parametrize("name", list(_scenarios()))
def test_every_address_the_old_emit_wrote_is_forgotten_and_not_in_the_new_module(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _scenarios()[name]
    new = [f"{_APPLICATION}.{key}" for key in _emit(contract).get(_APPLICATION, {})]
    removed = get_iac_plugin("snowflake").emit_removed(copy.deepcopy(contract), [])
    old = _old_addresses(contract, monkeypatch)
    assert old
    for address in old:
        if address not in new:
            assert address in removed, address
    assert not set(removed) & set(new)
    if name == "upper":
        assert removed == []


def test_a_restriction_spelled_in_another_case_still_lists_the_schema_spelling() -> None:
    """Emit refuses such a restriction today, so no state holds it; the superset lists the
    address of the schema column it names all the same, which is harmless."""
    contract = _contract()
    contract["exposes"][0]["policy"]["authz"]["columnRestrictions"][0]["columns"] = ["Member_Email"]
    removed = get_iac_plugin("snowflake").emit_removed(copy.deepcopy(contract), [])
    assert f"{_APPLICATION}.{_CID}_{_TABLE_KEY}_mask_member_email" in removed


def test_a_restricted_column_the_schema_lacks_lists_nothing() -> None:
    contract = _restricted(_contract(), ["nope"], "deny")
    assert get_iac_plugin("snowflake").emit_removed(contract, []) == []


def _other_plugins() -> Dict[str, Any]:
    from .test_iac_aws import _contract as aws_contract
    from .test_iac_aws import _glue_exposure
    from .test_iac_databricks import _contract as databricks_contract
    from .test_iac_gcp import _contract as gcp_contract

    gcp = gcp_contract(
        [
            {
                "exposeId": "orders",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {"dataset": "sales", "table": "orders"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer", "required": True}]},
            }
        ]
    )
    return {
        "aws": aws_contract([_glue_exposure(database="sales", table="orders", bucket="stacks")]),
        "gcp": gcp,
        "databricks": databricks_contract(),
    }


def test_the_other_plugins_modules_have_no_removed_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.iac import module
    from fluid_build.iac.providers import databricks as dbx

    monkeypatch.setenv(dbx.WAREHOUSE_ENV, "wh-0123456789abcdef")
    for platform, contract in _other_plugins().items():
        plugin = get_iac_plugin(platform)
        text = build_module(plugin, copy.deepcopy(contract))
        assert "removed" not in json.loads(text), platform
        with monkeypatch.context() as patched:
            patched.setattr(module, "plugin_removed", lambda *args, **kwargs: [])
            assert build_module(plugin, copy.deepcopy(contract)) == text, platform


def test_the_plugin_has_the_hook() -> None:
    assert callable(getattr(SnowflakeIacPlugin, "emit_removed", None))


# ---------------------------------------------------------------------------- byte stability


def test_an_all_upper_case_contract_gives_the_bytes_the_previous_code_gave() -> None:
    """The fixture is the module the code before this change wrote for ``_upper()``: generated
    by running that code's ``build_module`` on this contract under the ``prod`` environment. The
    one difference is the provider block, which now also enables ``snowflake_tables_datasource``,
    the preview feature of the data source the plan-time guards read, and the first line of the
    comment of the database, the schema and the table, which names the product
    (``snowflake_ownership``), and, on the database and the schema, a lifecycle that leaves
    that comment as it is once they exist."""
    text = build_module(get_iac_plugin("snowflake"), _upper())
    assert text == _FIXTURE.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- order changes


def _filter_over(first: Tuple[str, str], second: Tuple[str, str], where: str) -> Dict[str, Any]:
    """The loan contract with its columns ``loan_id`` and ``card_no`` replaced by two columns
    of the given ``(name, type)`` and a row filter ``where``."""
    contract = _contract(("loan_id", "member_email", "branch", "card_no"))
    exposure = contract["exposes"][0]
    exposure["contract"]["schema"] = [
        {"name": name, "type": kind} for name, kind in (first, second)
    ]
    authz = exposure["policy"]["authz"]
    authz["columnRestrictions"] = []
    authz["rowFilters"][0]["where"] = where
    return contract


def _row_policy(resources: Dict[str, Any]) -> Tuple[str, List[Tuple[str, str]], List[str]]:
    (body,) = resources["snowflake_row_access_policy"].values()
    on = resources["snowflake_table"][_TABLE_KEY]["row_access_policy"][0]["on"]
    return body["name"], [(a["name"], a["type"]) for a in body["argument"]], on


def test_a_row_policy_numbers_a_string_and_a_number_in_the_providers_order() -> None:
    contract = _filter_over(
        ("branch", "string"), ("level_x", "integer"), "branch = 'NORTH' AND level_x > 0"
    )
    _name, arguments, on = _row_policy(_emit(contract))
    assert on == ["BRANCH", "LEVEL_X"]
    assert arguments == [("COL_1", "VARCHAR"), ("COL_2", "NUMBER(38,0)")]


def test_a_row_policy_on_a_number_and_a_string_lists_the_number_first() -> None:
    contract = _filter_over(
        ("user_id", "integer"), ("username", "string"), "user_id > 0 AND username <> ''"
    )
    _name, arguments, on = _row_policy(_emit(contract))
    assert on == ["USER_ID", "USERNAME"]
    assert arguments == [("COL_1", "NUMBER(38,0)"), ("COL_2", "VARCHAR")]


@pytest.mark.parametrize(
    "spelling", [("USER_ID", "USERNAME"), ("User_Id", "UserName"), ("user_id", "username")]
)
def test_every_spelling_of_the_names_gives_the_same_columns_and_policy(spelling) -> None:
    def emitted(first: str, second: str):
        return _row_policy(
            _emit(
                _filter_over(
                    (first, "integer"), (second, "string"), f"{first} > 0 AND {second} <> ''"
                )
            )
        )

    assert emitted(*spelling)[1:] == emitted("USER_ID", "USERNAME")[1:]
    assert emitted(*spelling)[2] == ["USER_ID", "USERNAME"]


def test_a_filter_whose_columns_were_bound_the_wrong_way_round_gets_a_new_policy() -> None:
    """``branch`` and ``region`` are both strings, declared in the order [branch, region] and
    listed by the provider as [REGION, BRANCH]. The parent numbered them alphabetically, so
    ``COL_1`` read ``branch`` while the provider listed ``REGION`` first: a silent swap. The
    policy's name hashes the order, so it is replaced once."""
    from fluid_build.iac.providers import snowflake_governance

    contract = _filter_over(
        ("branch", "string"), ("region", "string"), "branch = 'NORTH' AND region = 'EU'"
    )
    new_name, _arguments, new_on = _row_policy(_emit(contract))
    assert new_on == ["REGION", "BRANCH"]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(snowflake_governance, "snowflake_column_name", lambda n: n)
        patch.setattr(snowflake_governance, "provider_set_order_key", lambda n: n)
        old_name, old_arguments, old_on = _row_policy(_emit(contract))
    assert old_on == ["branch", "region"]
    assert old_arguments == [("COL_1", "VARCHAR"), ("COL_2", "VARCHAR")]
    assert old_name != new_name


def test_a_mask_application_address_another_expose_writes_now_is_not_forgotten() -> None:
    """The old address of ``a_mask_B`` on table ``T`` is the current address of ``B`` on table
    ``T_mask_a``: a ``removed`` block for it would stand beside a resource."""

    def one(column: str, table: str, expose: str) -> Dict[str, Any]:
        contract = _restricted(
            _contract(("loan_id", column, "branch", "card_no")), [column], "mask"
        )
        exposure = contract["exposes"][0]
        exposure["exposeId"] = expose
        exposure["binding"]["location"]["table"] = table
        exposure["policy"]["authz"].pop("rowFilters")
        return exposure

    contract = _contract()
    contract["exposes"] = [one("a_mask_B", "T", "first"), one("B", "T_mask_a", "second")]
    key_t = safe_ident(f"{_CID}_LIBRARY_DB_CIRC_T")
    key_other = safe_ident(f"{_CID}_LIBRARY_DB_CIRC_T_mask_a")
    old_first = f"{_APPLICATION}.{_CID}_{key_t}_mask_a_mask_B"
    new_second = f"{_APPLICATION}.{_CID}_{key_other}_mask_B"
    assert old_first == new_second
    new = [f"{_APPLICATION}.{key}" for key in _emit(contract)[_APPLICATION]]
    assert new_second in new
    removed = get_iac_plugin("snowflake").emit_removed(copy.deepcopy(contract), [])
    assert old_first not in removed
    assert not set(removed) & set(new)
