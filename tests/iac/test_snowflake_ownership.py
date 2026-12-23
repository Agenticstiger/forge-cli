# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whose a Snowflake object is that already exists: the marker on its comment."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from fluid_build.iac.providers import snowflake_ownership as ownership

pytestmark = [pytest.mark.unit, pytest.mark.provider]

PRODUCT = "library.loans-v1"


def _record(*lines: str, id_line: str = f"id: {PRODUCT}") -> str:
    """The comment a release before the marker wrote: sections, then the contract's YAML."""
    yaml_lines = ["exposes:", "- id: loans", "  kind: table", id_line, "kind: DataProduct"]
    yaml_text = "\n".join(line for line in yaml_lines if line)
    sections = [*lines, "FLUID contract:\n```yaml\n" + yaml_text + "\n```"]
    return "\n\n".join(sections)


@pytest.mark.parametrize("product", ["a", "library.loans-v1", "Gold_Loans.v2", "x-y_z.0"])
def test_a_product_id_is_written_as_the_first_line(product: str) -> None:
    assert ownership.marker_line(product) == f"FLUID product: {product}"
    assert ownership.with_marker("About loans.", product).splitlines()[0] == (
        f"FLUID product: {product}"
    )


@pytest.mark.parametrize(
    "product",
    ["", "a b", "a\nb", "abc\n", "a\r", "a'b", 'a"b', "a;b", "a\u2028b", "\u202eab", None, 7],
)
def test_an_id_that_cannot_be_read_back_exactly_gets_no_marker(product) -> None:
    assert ownership.marker_line(product) is None
    assert ownership.with_marker("About loans.", product) == "About loans."


def test_the_marker_comes_before_the_text_and_a_blank_line_apart() -> None:
    assert ownership.with_marker("About loans.", PRODUCT) == (
        f"FLUID product: {PRODUCT}\n\nAbout loans."
    )
    assert ownership.with_marker("", PRODUCT) == f"FLUID product: {PRODUCT}"


def test_the_first_line_names_the_product() -> None:
    assert ownership.product_of(ownership.with_marker("About loans.", PRODUCT)) == PRODUCT
    assert ownership.product_of(f"FLUID product: {PRODUCT}") == PRODUCT


def test_the_marker_counts_only_as_the_first_line() -> None:
    assert ownership.product_of(f"About loans.\n\nFLUID product: {PRODUCT}") is None
    assert ownership.product_of(f" FLUID product: {PRODUCT}") is None
    assert ownership.product_of(f"fluid product: {PRODUCT}") is None


def test_the_id_is_read_as_written_after_the_prefix() -> None:
    assert ownership.product_of(f"FLUID product: {PRODUCT} ") == f"{PRODUCT} "
    assert ownership.product_of(f"FLUID product: {PRODUCT}\r\nrest") == f"{PRODUCT}\r"
    assert ownership.product_of("FLUID product: ") is None
    assert ownership.product_of("FLUID product: \n\nrest") is None


@pytest.mark.parametrize("empty", [None, "", 5, ["FLUID product: x"], b"FLUID product: x"])
def test_no_text_names_no_product(empty) -> None:
    assert ownership.product_of(empty) is None
    assert not ownership.names_no_product(empty)


def test_a_comment_an_earlier_release_wrote_names_its_product_by_the_contract_it_holds() -> None:
    assert ownership.product_of(_record()) == PRODUCT
    assert ownership.product_of(_record("About loans.")) == PRODUCT
    assert ownership.product_of(
        _record("About loans.", "FLUID classification:\n- fluid_layer: Gold")
    ) == (PRODUCT)


@pytest.mark.parametrize(
    ("line", "named"),
    [
        (f"id: '{PRODUCT}'", PRODUCT),
        (f'id: "{PRODUCT}"', PRODUCT),
        (f"id:   {PRODUCT}   ", PRODUCT),
        ("id: '123'", "123"),
    ],
)
def test_the_recorded_id_is_read_with_its_quotes_taken_off(line: str, named: str) -> None:
    assert ownership.product_of(_record(id_line=line)) == named


def test_an_id_nested_in_the_record_is_not_the_products() -> None:
    nested_only = _record(id_line="")
    assert "- id: loans" in nested_only
    assert ownership.product_of(nested_only) is None
    assert ownership.product_of(_record(id_line="  id: other")) is None


def test_an_id_line_outside_the_record_does_not_count() -> None:
    assert ownership.product_of(_record("id: other")) == PRODUCT
    assert ownership.product_of("id: other\n\nAbout loans.") is None
    after = _record() + "\n\nid: other"
    assert ownership.product_of(after) == PRODUCT


def test_two_records_name_no_product() -> None:
    one = _record()
    assert ownership.product_of(one + "\n\n" + one.replace(PRODUCT, "other")) is None
    assert ownership.product_of(one.replace(PRODUCT, "other") + "\n\n" + one) is None


def test_a_record_with_no_end_or_two_top_level_ids_names_no_product() -> None:
    assert ownership.product_of("FLUID contract:\n```yaml\nid: " + PRODUCT) is None
    two = _record(id_line=f"id: {PRODUCT}\nid: other")
    assert ownership.product_of(two) is None


def test_a_record_must_start_its_line() -> None:
    assert ownership.product_of(f"note FLUID contract:\n```yaml\nid: {PRODUCT}\n```") is None


@pytest.mark.parametrize(
    "comment",
    [
        "FLUID classification:\n- fluid_layer: Gold",
        "About loans.\n\nFLUID classification:\n- fluid_domain: library",
        "FLUID contract:\n```yaml\nkind: DataProduct\n```",
        "FLUID product: ",
        _record(id_line="  id: other"),
        _record("About loans.") + "\n\n" + _record(),
    ],
)
def test_a_comment_forge_wrote_that_names_no_product_is_told_apart(comment: str) -> None:
    assert ownership.product_of(comment) is None
    assert ownership.names_no_product(comment)


@pytest.mark.parametrize(
    "comment",
    ["", "Loans, by hand.", "FLUID is a name", "see FLUID classification: nowhere", _record()],
)
def test_other_comments_are_not_forges_unnamed(comment: str) -> None:
    assert not ownership.names_no_product(comment)


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("snowflake_database.d", "DATABASE"),
        ("snowflake_schema.s", "SCHEMA"),
        ("snowflake_table.t", "TABLE"),
        ("snowflake_iceberg_table.t", "ICEBERG TABLE"),
        ("snowflake_view.v", "VIEW"),
    ],
)
def test_the_statement_that_marks_an_object_names_its_kind_and_quoted_path(
    address: str, kind: str
) -> None:
    assert ownership.mark_statement(address, '"LIB"."CIRC"', PRODUCT) == (
        f'ALTER {kind} "LIB"."CIRC" SET COMMENT = \'FLUID product: {PRODUCT}\''
    )


def test_no_statement_is_offered_for_an_unknown_kind_or_an_id_that_cannot_be_marked() -> None:
    assert ownership.mark_statement("snowflake_tag.t", '"LIB"', PRODUCT) is None
    assert ownership.mark_statement("snowflake_table.t", '"LIB"', "a b") is None


# ── a marker and a record that disagree ─────────────────────────────────────


def test_a_marker_and_a_record_that_name_different_products_name_none() -> None:
    comment = ownership.with_marker(_record(id_line="id: other"), PRODUCT)
    assert ownership.product_of(comment) is None
    assert ownership.names_no_product(comment)


def test_a_marker_and_a_record_that_agree_name_the_product() -> None:
    assert ownership.product_of(ownership.with_marker(_record(), PRODUCT)) == PRODUCT


def test_a_description_that_starts_like_a_marker_does_not_override_the_record() -> None:
    """A product whose id cannot be a marker has none: its comment starts with its description,
    and a description that poses as another product's marker is not believed over the record."""
    spoof = "FLUID product: library.other\n\n" + _record(id_line="id: 'library loans'")
    assert ownership.product_of(spoof) is None


# ── the provider's own words for an object that is not there ────────────────

_SCHEMA_ID = '"LIB"."S1"'
_TABLE_ID = '"LIB"."S1"."LOANS"'
_TASK_ID = '"LIB"."S1"."NIGHTLY"'
_POLICY_ID = '"LIB"."S1"."BRANCH_ONLY"'


def _block(address: str, import_id: str) -> Any:
    return SimpleNamespace(to=address, id=import_id)


def _said(kind: str, quoted_id: str, reason: str) -> str:
    """The error of ``tofu import`` as the provider's version 2.25 prints it, measured."""
    return (
        f'Error: failed to import {kind} with id "{quoted_id}": {reason}\n\n\n'
        f'{kind}.x: Importing from ID "{quoted_id}"...\n'
    )


_GONE = "object does not exist"
_NO_PARENT = "[errors.go:22] object does not exist, or operation cannot be performed"
#: The same for a task and a row access policy.
_NO_SCHEMA = "[errors.go:23] object does not exist or not authorized"


@pytest.mark.parametrize(
    ("address", "import_id", "kind", "reason"),
    [
        ("snowflake_schema.x", _SCHEMA_ID, "snowflake_schema", _GONE),
        ("snowflake_schema.x", _SCHEMA_ID, "snowflake_schema", _NO_PARENT),
        ("snowflake_table.x", _TABLE_ID, "snowflake_table", _GONE),
        ("snowflake_view.x", _TABLE_ID, "snowflake_view", _GONE),
        ("snowflake_iceberg_table.x", _TABLE_ID, "snowflake_iceberg_table", _GONE),
        ("snowflake_task.x", _TASK_ID, "snowflake_task", _GONE),
        ("snowflake_row_access_policy.x", _POLICY_ID, "snowflake_row_access_policy", _GONE),
        ("snowflake_table.x", _TABLE_ID, "snowflake_table", _NO_PARENT),
        ("snowflake_view.x", _TABLE_ID, "snowflake_view", _NO_PARENT),
        # The provider looks up the schema and the database of an Iceberg table too, a line each.
        (
            "snowflake_iceberg_table.x",
            _TABLE_ID,
            "snowflake_iceberg_table",
            f"{_NO_PARENT}\n{_GONE}",
        ),
        (
            "snowflake_iceberg_table.x",
            _TABLE_ID,
            "snowflake_iceberg_table",
            f"{_NO_PARENT}\n{_NO_PARENT}\n{_GONE}",
        ),
        ("snowflake_task.x", _TASK_ID, "snowflake_task", _NO_SCHEMA),
        ("snowflake_row_access_policy.x", _POLICY_ID, "snowflake_row_access_policy", _NO_SCHEMA),
    ],
)
def test_the_provider_words_for_a_missing_object_are_read_as_absent(
    address: str, import_id: str, kind: str, reason: str
) -> None:
    output = _said(kind, import_id.replace('"', '\\"'), reason)
    assert ownership.import_is_absent(_block(address, import_id), output)


@pytest.mark.parametrize(
    "output",
    [
        "",
        'Error: failed to import snowflake_table with id "x": object does not exist',
        # another object's id, another kind, another reason, no id, an id that is not quoted
        _said("snowflake_table", '\\"LIB\\".\\"S1\\".\\"OTHER\\"', _GONE),
        _said("snowflake_view", '\\"LIB\\".\\"S1\\".\\"LOANS\\"', _GONE),
        _said("snowflake_table", '\\"LIB\\".\\"S1\\".\\"LOANS\\"', "insufficient privileges"),
        _said(
            "snowflake_table",
            '\\"LIB\\".\\"S1\\".\\"LOANS\\"',
            "object does not exist or is not authorized",
        ),
        _said("snowflake_table", '\\"LIB\\".\\"S1\\".\\"LOANS\\"', "Object does not exist"),
        'Error: failed to import snowflake_table with id "LIB"."S1"."LOANS": object does not exist',
        "Error: Cannot import non-existent remote object",
    ],
)
def test_any_other_text_is_not_read_as_absent(output: str) -> None:
    assert not ownership.import_is_absent(_block("snowflake_table.x", _TABLE_ID), output)


@pytest.mark.parametrize(
    ("kind", "import_id", "reason"),
    [
        ("snowflake_table", _TABLE_ID, _NO_SCHEMA),
        ("snowflake_task", _TASK_ID, _NO_PARENT),
        ("snowflake_task", _TASK_ID, "object does not exist or not authorized"),
        ("snowflake_row_access_policy", _POLICY_ID, _NO_PARENT),
        ("snowflake_row_access_policy", _POLICY_ID, "insufficient privileges"),
    ],
)
def test_the_words_of_another_kind_are_not_read_as_absent(
    kind: str, import_id: str, reason: str
) -> None:
    output = _said(kind, import_id.replace('"', '\\"'), reason)
    assert not ownership.import_is_absent(_block(f"{kind}.x", import_id), output)


def test_a_database_is_never_read_as_absent_by_the_plugin() -> None:
    output = _said("snowflake_database", "LIB", _GONE)
    assert not ownership.import_is_absent(_block("snowflake_database.x", "LIB"), output)


def test_a_quote_or_a_backslash_in_an_id_is_written_as_the_provider_writes_it() -> None:
    import_id = '"LIB"."S\\1"'
    output = 'Error: failed to import snowflake_schema with id "\\"LIB\\".\\"S\\\\1\\"": object does not exist'
    assert ownership.import_is_absent(_block("snowflake_schema.x", import_id), output)


# ── a description cannot take the first line, nor double the record ─────────


def test_a_product_with_no_marker_keeps_a_description_that_poses_as_one_off_the_first_line() -> (
    None
):
    posing = "FLUID product: library.other\n\nAbout loans."
    comment = ownership.with_marker(posing, "library loans")
    assert comment == "\n" + posing
    assert ownership.product_of(comment) is None
    assert ownership.with_marker("About loans.", "library loans") == "About loans."


def test_a_marker_beside_two_record_headers_names_no_product() -> None:
    one = "FLUID contract:\n```yaml\nid: " + PRODUCT + "\n```"
    assert ownership.product_of(f"FLUID product: {PRODUCT}\n\n{one}") == PRODUCT
    assert ownership.product_of(f"FLUID product: {PRODUCT}\n\n{one}\n\n{one}") is None
    assert (
        ownership.product_of(f"FLUID product: {PRODUCT}\n\nFLUID contract:\n```yaml\n\n{one}")
        is None
    )


def test_the_way_to_mark_a_task_suspends_and_resumes_the_root_of_its_graph() -> None:
    path = '"LIBRARY"."CIRC"."NIGHTLY"'
    block = SimpleNamespace(to="snowflake_task.nightly", table=path)
    _error, way_on = ownership.refusal([block], [], {"id": PRODUCT})
    (line,) = [step for step in way_on if f"ALTER TASK {path} SET COMMENT" in step]
    assert "ALTER TASK <root> SUSPEND" in line and "ALTER TASK <root> RESUME" in line
    assert '<root> written quoted ("DATABASE"."SCHEMA"."TASK")' in line
    assert "may belong to another product" in line
    assert f"<root> is {path} itself" in line


def test_no_root_is_named_for_an_object_that_is_no_task() -> None:
    block = SimpleNamespace(to="snowflake_table.loans", table='"LIBRARY"."CIRC"."LOANS"')
    _error, way_on = ownership.refusal([block], [], {"id": PRODUCT})
    assert not any("SUSPEND" in step for step in way_on)
