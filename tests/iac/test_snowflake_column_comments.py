# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A description that differs from the live column comment is written again, and only that."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fluid_build.iac.providers import snowflake_column_comments as comments

_ADDRESS = "snowflake_table.shelf_CORE_BOOKS"


def _module(*columns: Dict[str, Any], kind: str = "snowflake_table") -> Dict[str, Any]:
    return {
        "terraform": {"required_version": ">= 1.12"},
        "provider": {"snowflake": {}},
        "resource": {kind: {"shelf_CORE_BOOKS": {"name": "BOOKS", "column": list(columns)}}},
    }


def _state(*columns: Dict[str, Any], kind: str = "snowflake_table") -> List[Dict[str, Any]]:
    values = {"database": "SHELF", "schema": "CORE", "name": "BOOKS", "column": list(columns)}
    return [{"type": kind, "name": "shelf_CORE_BOOKS", "values": values}]


def _column(name: str, comment: Optional[str] = None) -> Dict[str, Any]:
    column: Dict[str, Any] = {"name": name, "type": "VARCHAR"}
    if comment is not None:
        column["comment"] = comment
    return column


def test_equal_comments_give_nothing():
    module = _module(_column("TITLE", "The title."))
    assert comments.updates(module, _state(_column("TITLE", "The title."))) == []


def test_only_the_columns_that_differ_are_written():
    module = _module(_column("TITLE", "The title."), _column("AUTHOR", "Who wrote it."))
    state = _state(_column("TITLE", "Old."), _column("AUTHOR", "Who wrote it."))
    (update,) = comments.updates(module, state)
    assert update.columns == (("TITLE", "The title."),)
    assert update.address == _ADDRESS
    assert comments.statement(update) == (
        'ALTER TABLE "SHELF"."CORE"."BOOKS" ALTER (COLUMN "TITLE" COMMENT \'The title.\')'
    )


def test_five_hundred_columns_are_one_statement():
    module = _module(*[_column(f"C{i}", f"Shelf {i}.") for i in range(500)])
    state = _state(*[_column(f"C{i}") for i in range(500)])
    (update,) = comments.updates(module, state)
    assert len(update.columns) == 500
    assert comments.statement(update).count("COLUMN ") == 500


def test_what_is_left_alone():
    """No description, a column the table lacks, a table not in state, a view."""
    module = _module(_column("TITLE"), _column("SHELF_MARK", "Where it stands."))
    assert comments.updates(module, _state(_column("TITLE", "Set by hand."))) == []
    assert comments.updates(_module(_column("TITLE", "New.")), []) == []
    view = _module(_column("TITLE", "New."), kind="snowflake_view")
    assert comments.updates(view, _state(_column("TITLE"), kind="snowflake_view")) == []


def test_a_name_in_another_case_is_written_as_the_table_has_it():
    module = _module(_column("title", "The title."))
    (update,) = comments.updates(module, _state(_column("TITLE")))
    assert update.columns == (("TITLE", "The title."),)
    # Two live columns differ only in case: neither is guessed.
    assert comments.updates(module, _state(_column("TITLE"), _column("Title"))) == []


def test_text_and_names_cannot_leave_their_quotes():
    hostile = "x'); DROP TABLE t; --\\"
    module = _module(_column('a"b', hostile))
    (update,) = comments.updates(module, _state(_column('a"b')))
    assert comments.statement(update).endswith(
        "ALTER (COLUMN \"a\"\"b\" COMMENT 'x''); DROP TABLE t; --\\\\')"
    )


def test_a_template_sequence_is_compared_and_written_as_the_table_reads_it():
    """The module doubles ``${`` for OpenTofu; the live comment holds it once."""
    module = _module(_column("TITLE", "Costs $${price}."))
    assert comments.updates(module, _state(_column("TITLE", "Costs ${price}."))) == []
    (update,) = comments.updates(module, _state(_column("TITLE", "Old.")))
    assert update.columns == (("TITLE", "Costs ${price}."),)
    executes = comments.document(module, [update])["resource"]["snowflake_execute"]
    ((_, body),) = executes.items()
    assert "$${price}" in body["execute"]


def test_an_iceberg_table_takes_its_own_statement():
    module = _module(_column("TITLE", "New."), kind="snowflake_iceberg_table")
    (update,) = comments.updates(module, _state(_column("TITLE"), kind="snowflake_iceberg_table"))
    assert comments.statement(update).startswith('ALTER ICEBERG TABLE "SHELF"."CORE"."BOOKS" ALTER')


def test_the_throwaway_module_holds_the_providers_and_the_statements_only():
    module = _module(_column("TITLE", "New."))
    (update,) = comments.updates(module, _state(_column("TITLE", "Old secret.")))
    document = comments.document(module, [update])
    assert sorted(document) == ["provider", "resource", "terraform"]
    assert list(document["resource"]) == ["snowflake_execute"]
    assert "Old secret." not in str(document)
