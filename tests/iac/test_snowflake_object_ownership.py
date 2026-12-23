# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake objects forge made for a product: the marker the module writes, the imports that
carry it, and the answers the plugin gives the engine's ``--adopt-tables`` check."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.providers import snowflake_ownership as ownership

from .test_snowflake_adoption import _contract, _expose
from .test_snowflake_iceberg_table_emit import KEY as ICEBERG_KEY
from .test_snowflake_iceberg_table_emit import S3 as ICEBERG_S3
from .test_snowflake_iceberg_table_emit import _contract as iceberg_contract

pytestmark = [pytest.mark.unit, pytest.mark.provider]

PRODUCT = "library.loans"
_POOLED = {"mode": "shared", "pool": "civic-pool"}


def _plugin() -> Any:
    return get_iac_plugin("snowflake")


def _view_expose() -> Dict[str, Any]:
    expose = _expose("snowflake_view", view="LOANS_V")
    expose["binding"]["location"].pop("table")
    expose["binding"]["location"]["statement"] = "SELECT 1 AS LOAN_ID"
    return expose


def _blocks(contract: Dict[str, Any]) -> Dict[str, Any]:
    return {block.to: block for block in _plugin().discover_imports(contract)}


def _marked(blocks: Dict[str, Any]) -> Dict[str, str]:
    return {to: block.table for to, block in blocks.items() if block.table}


# ── what the module writes ──────────────────────────────────────────────────


def test_the_database_and_schema_the_module_creates_carry_the_marker() -> None:
    resources = _plugin().emit(_contract())
    (database,) = resources["snowflake_database"].values()
    (schema,) = resources["snowflake_schema"].values()
    assert database["comment"] == f"FLUID product: {PRODUCT}"
    assert schema["comment"] == f"FLUID product: {PRODUCT}"


def test_a_table_and_a_view_carry_the_marker_as_the_first_line_of_their_comment() -> None:
    table = _plugin().emit(_contract())["snowflake_table"]
    (table_body,) = table.values()
    assert table_body["comment"].startswith(f"FLUID product: {PRODUCT}\n\n")
    assert "FLUID contract:" in table_body["comment"]

    views = _plugin().emit(_contract(_view_expose()))["snowflake_view"]
    (view_body,) = views.values()
    assert view_body["comment"].startswith(f"FLUID product: {PRODUCT}\n\n")


def test_the_marker_is_the_product_the_comment_names() -> None:
    (body,) = _plugin().emit(_contract())["snowflake_table"].values()
    assert ownership.product_of(body["comment"]) == PRODUCT


def test_an_id_that_cannot_be_a_marker_writes_none_and_changes_no_comment_text() -> None:
    contract = _contract(id="library loans")
    resources = _plugin().emit(contract)
    (database,) = resources["snowflake_database"].values()
    (schema,) = resources["snowflake_schema"].values()
    (table,) = resources["snowflake_table"].values()
    assert "comment" not in database and "comment" not in schema
    assert not table["comment"].startswith("FLUID product:")
    assert table["comment"].startswith("FLUID contract:")


def test_a_table_carries_the_marker_and_is_named_whatever_the_packaging() -> None:
    contract = _contract(_expose(warehouse="LIBRARY_WH"), packaging=_POOLED)
    resources = _plugin().emit(contract)
    assert not {"snowflake_database", "snowflake_schema"} & set(resources)
    (table,) = resources["snowflake_table"].values()
    assert table["comment"].startswith(f"FLUID product: {PRODUCT}\n\n")
    assert list(_marked(_blocks(contract))) == [
        "snowflake_table.library_loans_LIBRARY_DB_CIRC_LOANS"
    ]


# ── the imports that carry it ───────────────────────────────────────────────


def test_the_imports_that_can_take_an_object_over_name_it() -> None:
    blocks = _blocks(_contract())
    assert _marked(blocks) == {
        "snowflake_database.library_loans_LIBRARY_DB": '"LIBRARY_DB"',
        "snowflake_schema.library_loans_LIBRARY_DB_CIRC": '"LIBRARY_DB"."CIRC"',
        "snowflake_table.library_loans_LIBRARY_DB_CIRC_LOANS": '"LIBRARY_DB"."CIRC"."LOANS"',
    }
    for block in blocks.values():
        if block.table and not block.to.startswith("snowflake_database"):
            assert block.table == block.id


def test_a_view_is_named_too() -> None:
    marked = _marked(_blocks(_contract(_view_expose())))
    assert marked["snowflake_view.library_loans_LIBRARY_DB_CIRC_LOANS_V"] == (
        '"LIBRARY_DB"."CIRC"."LOANS_V"'
    )


def test_an_iceberg_table_is_named_and_carries_the_marker() -> None:
    contract = iceberg_contract(**ICEBERG_S3)
    blocks = _blocks(contract)
    assert blocks[f"snowflake_iceberg_table.{ICEBERG_KEY}"].table == '"GYM_DB"."CLASSES"."BOOKINGS"'
    (body,) = _plugin().emit(contract)["snowflake_iceberg_table"].values()
    assert body["comment"].startswith("FLUID product: gym.bookings\n\n")


def test_a_name_with_a_dot_or_a_space_is_one_quoted_name() -> None:
    marked = _marked(_blocks(_contract(_expose(schema="MY SCHEMA", table="A.B"))))
    assert '"LIBRARY_DB"."MY SCHEMA"."A.B"' in marked.values()


def test_only_the_objects_forge_can_make_for_a_product_are_named() -> None:
    contract = _contract()
    contract["security"] = {
        "policies": {
            "row_access": [
                {
                    "name": "BRANCH_ONLY",
                    "condition": "TRUE",
                    "signature": "(VAL VARCHAR) RETURNS BOOLEAN",
                }
            ]
        }
    }
    blocks = _blocks(contract)
    assert any(to.startswith("snowflake_row_access_policy.") for to in blocks)
    for to, block in blocks.items():
        named = block.table is not None
        assert named == to.startswith(
            (
                "snowflake_database.",
                "snowflake_schema.",
                "snowflake_table.",
                "snowflake_view.",
                "snowflake_row_access_policy.",
            )
        )


def test_the_objects_named_are_those_the_plugin_says_the_flag_is_about() -> None:
    contract = _contract()
    assert _plugin().adoptable_tables(contract) == _marked(_blocks(contract))


# ── whose an object is ──────────────────────────────────────────────────────


def _values(comment: Any) -> Dict[str, Any]:
    return {"comment": comment}


def test_an_object_with_this_products_marker_is_its_own() -> None:
    contract = _contract()
    assert _plugin().table_made_by_forge(_values(f"FLUID product: {PRODUCT}"), contract)
    assert _plugin().table_made_by_forge(
        _values(ownership.with_marker("About loans.", PRODUCT)), contract
    )


@pytest.mark.parametrize(
    "comment",
    [
        "FLUID product: library.returns",
        f"FLUID product: {PRODUCT}x",
        f"About loans.\n\nFLUID product: {PRODUCT}",
        "",
        None,
        "made by hand",
    ],
)
def test_any_other_object_is_not(comment: Any) -> None:
    assert not _plugin().table_made_by_forge(_values(comment), _contract())


def test_a_table_made_before_the_marker_is_its_own_by_the_contract_it_records() -> None:
    record = f"The library\n\nFLUID contract:\n```yaml\nexposes:\n- id: loans\nid: {PRODUCT}\n```"
    assert _plugin().table_made_by_forge(_values(record), _contract())
    other = record.replace(f"id: {PRODUCT}\n", "id: library.returns\n")
    assert not _plugin().table_made_by_forge(_values(other), _contract())


def test_a_contract_with_no_id_owns_nothing() -> None:
    contract = _contract()
    contract.pop("id")
    assert not _plugin().table_made_by_forge(_values("FLUID product: "), contract)
    assert not _plugin().table_made_by_forge(_values(""), contract)


def test_state_values_with_no_comment_are_nobodys() -> None:
    assert not _plugin().table_made_by_forge({}, _contract())
    assert not _plugin().table_names_no_product({})


def test_a_comment_forge_wrote_without_a_product_is_told_apart() -> None:
    assert _plugin().table_names_no_product(_values("FLUID classification:\n- fluid_layer: Gold"))
    assert not _plugin().table_names_no_product(_values("made by hand"))


# ── the answer to the engine ────────────────────────────────────────────────


def test_the_review_of_an_adopted_object_lists_what_the_apply_changes_in_place() -> None:
    change = {
        "actions": ["update"],
        "before": {"comment": "made by hand", "name": "LOANS", "show_output": [{"a": 1}]},
        "after": {"comment": f"FLUID product: {PRODUCT}", "name": "LOANS", "show_output": None},
        "after_unknown": {"show_output": True, "fully_qualified_name": True},
    }
    assert _plugin().review_table_adoption(change, {}) == ([], ["comment"])


def test_the_review_of_an_object_the_apply_leaves_alone_lists_nothing() -> None:
    change = {"actions": ["no-op"], "before": {"comment": "x"}, "after": {"comment": "x"}}
    assert _plugin().review_table_adoption(change, {}) == ([], [])
    assert _plugin().review_table_adoption({}, {}) == ([], [])


def test_the_refusal_names_each_object_and_the_statement_that_marks_it() -> None:
    blocks = list(_blocks(_contract()).values())
    foreign = [block for block in blocks if block.table]
    error, remediation = _plugin().adoption_refusal(foreign, (), _contract())
    assert error.startswith("3 object(s) the contract names already exist")
    assert '"LIBRARY_DB", "LIBRARY_DB"."CIRC", "LIBRARY_DB"."CIRC"."LOANS"' in error
    text = "\n".join(remediation)
    assert f"ALTER DATABASE \"LIBRARY_DB\" SET COMMENT = 'FLUID product: {PRODUCT}'" in text
    assert f'ALTER SCHEMA "LIBRARY_DB"."CIRC" SET COMMENT = \'FLUID product: {PRODUCT}\'' in text
    assert 'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" SET COMMENT = \'FLUID product: ' in text
    assert "--adopt-tables" in text and "another name" in text and "--state-backend" in text


def test_the_refusal_says_when_forge_wrote_a_comment_that_names_no_product() -> None:
    blocks = [b for b in _blocks(_contract()).values() if b.to.startswith("snowflake_table.")]
    error, _ = _plugin().adoption_refusal(blocks, ['"LIBRARY_DB"."CIRC"."LOANS"'], _contract())
    assert "without naming a single product" in error


def test_an_id_with_no_marker_gets_no_statement_but_the_flag_and_the_new_name() -> None:
    contract = _contract(id="library loans")
    blocks = [b for b in _blocks(contract).values() if b.table]
    _, remediation = _plugin().adoption_refusal(blocks, (), contract)
    text = "\n".join(remediation)
    assert "ALTER" not in text and "--adopt-tables" in text


def test_a_replace_is_worded_for_snowflake() -> None:
    assert _plugin().replace_consequence == (
        "which drops it, what it holds and the grants, tags and policies set on it"
    )


def test_nothing_in_the_words_of_the_refusal_holds_a_dash() -> None:
    blocks = [b for b in _blocks(_contract()).values() if b.table]
    error, remediation = _plugin().adoption_refusal(blocks, ["x"], _contract())
    for text in [error, *remediation, ownership.REPLACE_CONSEQUENCE]:
        assert "\u2013" not in text and "\u2014" not in text


# ── the words of the refusal, in detail ─────────────────────────────────────


def _foreign(contract: Dict[str, Any] | None = None) -> List[Any]:
    return [b for b in _blocks(contract or _contract()).values() if b.table]


def test_the_refusal_says_whose_an_object_is_when_its_marker_names_another_product() -> None:
    blocks = [b for b in _foreign() if b.to.startswith("snowflake_table.")]
    owners = {blocks[0].to: "library.first"}
    error, remediation = _plugin().adoption_refusal(blocks, (), _contract(), owners)
    assert '"LIBRARY_DB"."CIRC"."LOANS" is marked for library.first' in error
    text = "\n".join(remediation)
    assert "although its comment names library.first" in text


def test_the_product_a_marker_names_is_quoted_spelled_and_cut() -> None:
    blocks = [b for b in _foreign() if b.to.startswith("snowflake_table.")]
    owners = {blocks[0].to: "x\x1b[31m" + "y" * 200}
    error, remediation = _plugin().adoption_refusal(blocks, (), _contract(), owners)
    for text in (error, *remediation):
        assert "\x1b" not in text.replace("\\x1b", "")
        assert "y" * 81 not in text


def test_a_name_with_a_character_that_does_not_print_is_spelled_in_the_refusal() -> None:
    contract = _contract(_expose(table="A\u00a0B"))
    blocks = [b for b in _foreign(contract) if b.to.startswith("snowflake_table.")]
    error, _ = _plugin().adoption_refusal(blocks, (), contract)
    assert "\u00a0" not in error and "\\xa0" in error


def test_the_refusal_says_why_no_statement_marks_an_id_it_cannot_write() -> None:
    contract = _contract(id="library loans")
    _, remediation = _plugin().adoption_refusal(_foreign(contract), (), contract)
    assert remediation[0].startswith("The contract's id cannot be written as a marker")
    assert "ALTER" not in "\n".join(remediation)


def test_the_statement_says_it_replaces_the_comment() -> None:
    _, remediation = _plugin().adoption_refusal(_foreign(), (), _contract())
    assert all("replaces its comment" in line for line in remediation if "ALTER" in line)


def test_the_state_line_names_a_rebuild_only_for_what_a_build_can_create() -> None:
    contract = _contract()
    everything = _foreign(contract)
    only_containers = [b for b in everything if not b.to.startswith("snowflake_table.")]
    _, with_table = _plugin().adoption_refusal(everything, (), contract)
    _, without = _plugin().adoption_refusal(only_containers, (), contract)
    assert any("removes its comment" in line for line in with_table)
    assert not any("removes its comment" in line for line in without)


def test_a_comment_names_its_product_for_the_refusal() -> None:
    assert _plugin().table_marked_for({"comment": f"FLUID product: {PRODUCT}"}) == PRODUCT
    assert _plugin().table_marked_for({"comment": "made by hand"}) is None
    assert _plugin().table_marked_for({}) is None


# ── the marker of a database and a schema is written at creation only ───────


def test_the_marker_of_a_database_and_a_schema_is_left_as_it_is_once_they_exist() -> None:
    resources = _plugin().emit(_contract())
    for kind in ("snowflake_database", "snowflake_schema"):
        (body,) = resources[kind].values()
        assert body["lifecycle"] == {"ignore_changes": ["comment"]}, kind
    (table,) = resources["snowflake_table"].values()
    assert "comment" not in table["lifecycle"]["ignore_changes"]


def test_an_id_with_no_marker_adds_no_lifecycle_to_a_database_or_a_schema() -> None:
    resources = _plugin().emit(_contract(id="library loans"))
    for kind in ("snowflake_database", "snowflake_schema"):
        (body,) = resources[kind].values()
        assert "comment" not in body and "lifecycle" not in body, kind


def test_a_lookalike_letter_in_the_product_another_marker_names_is_written_as_its_code() -> None:
    blocks = [b for b in _foreign() if b.to.startswith("snowflake_table.")]
    owners = {blocks[0].to: "l\u0456brary.loans"}  # a Cyrillic i
    error, remediation = _plugin().adoption_refusal(blocks, (), _contract(), owners)
    assert "\\u0456" in error and "\u0456" not in error
    assert any("\\u0456" in line for line in remediation)


def test_the_flag_line_says_what_goes_with_a_container_and_that_its_comment_stays() -> None:
    _, remediation = _plugin().adoption_refusal(_foreign(), (), _contract())
    (line,) = [x for x in remediation if "--adopt-tables" in x]
    assert "a tag the contract declares in a database or a schema taken over goes with it" in (
        line.lower()
    )
    # A task and a row access policy are asked themselves, so they do not go with it.
    assert "task" not in line and "row access policy" not in line
    assert "keeps its comment" in line


def test_the_flag_line_offers_no_statement_when_the_id_cannot_be_marked() -> None:
    contract = _contract(id="library loans")
    _, remediation = _plugin().adoption_refusal(_foreign(contract), (), contract)
    (line,) = [x for x in remediation if "--adopt-tables" in x and "To take them over" in x]
    assert "run its statement above" not in line and "keeps its comment" in line
