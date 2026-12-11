# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Schema fields row of the text report: a type accepted with a note is a note on that
column, not an extra column in the table."""

from __future__ import annotations

from datetime import datetime
from typing import Tuple

import pytest

from fluid_build.cli.contract_validation import ValidationReport
from fluid_build.cli.test import _PASS, _WARN, _build_check_rows

pytestmark = pytest.mark.unit


def _row(*issues: Tuple[str, str, str]) -> tuple:
    """The Schema fields row for ``(severity, category, path)`` issues."""
    report = ValidationReport("c.yaml", "p", "1", datetime.now(), 0.0)
    report.exposes_validated = 1
    for severity, category, path in issues:
        report.add_issue(severity, category, f"message for {path}", path)
    (row,) = [r for r in _build_check_rows(report) if r[1] == "Schema fields"]
    return row


def _note(column: str) -> Tuple[str, str, str]:
    return ("info", "type_mismatch", f"fields.{column}.type")


def test_no_issue_reads_as_every_field_matching():
    assert _row() == (_PASS, "Schema fields", "All fields match")


def test_extra_columns_are_counted_as_before():
    row = _row(*[("info", "extra_field", f"fields.c{n}") for n in range(3)])
    assert row == (
        _PASS,
        "Schema fields",
        "All contract fields match (3 extra column(s) in the table)",
    )


def test_a_type_note_names_its_column_and_is_not_an_extra_column():
    row = _row(_note("price"), _note("qty"), _note("total"))
    assert row == (
        _PASS,
        "Schema fields",
        "All contract fields match (3 type note(s): price, qty, total)",
    )
    assert "extra" not in row[2]


def test_extra_columns_and_type_notes_are_told_apart():
    row = _row(("info", "extra_field", "fields.audit"), _note("price"), _note("qty"))
    assert row[2] == (
        "All contract fields match (1 extra column(s) in the table; 2 type note(s): price, qty)"
    )


def test_a_column_name_with_dots_is_named_whole():
    assert "a.b.c" in _row(_note("a.b.c"))[2]


def test_a_long_list_of_noted_columns_is_cut_short():
    detail = _row(*[_note(f"c{n}") for n in range(9)])[2]
    assert "c0, c1, c2, c3, c4, c5" in detail and "and 3 more" in detail and "c8" not in detail


def test_a_type_warning_is_still_a_warning_row():
    assert _row(("warning", "type_mismatch", "fields.price.type")) == (
        _WARN,
        "Schema fields",
        "1 warning(s)",
    )
