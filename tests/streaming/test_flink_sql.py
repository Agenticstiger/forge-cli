# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The subset of FLUID SQL/1 a managed Flink job prints, and the regular expressions it reads."""

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.streaming.flink_sql import (
    Unsupported,
    check_regex,
    column_model,
    parse_predicate,
    print_predicate,
)
from fluid_build.streaming.types import parse_fields

from ._subset_vectors import subset_vectors

FIELDS = parse_fields(
    [
        {"name": "title", "type": "string"},
        {"name": "shelf", "type": "string"},
        {"name": "copies", "type": "int"},
        {"name": "pages", "type": "long"},
        {"name": "fine", "type": "decimal(8,2)"},
        {"name": "returned", "type": "date"},
        {"name": "lent", "type": "boolean"},
        {"name": "score", "type": "double"},
        {"name": "seen_at", "type": "timestamp_ltz(3)"},
        {"name": "tags", "type": "array", "element": {"type": "string"}},
    ]
)
MODEL = column_model(FIELDS)


def sql_of(text: str) -> str:
    return print_predicate(parse_predicate(text, MODEL), MODEL)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("copies > 0", "COALESCE((`copies` > 0), FALSE)"),
        ("copies BETWEEN 1 AND 9", "COALESCE((`copies` BETWEEN 1 AND 9), FALSE)"),
        ("copies NOT BETWEEN 1 AND 9", "COALESCE((`copies` NOT BETWEEN 1 AND 9), FALSE)"),
        ("shelf IN ('a', 'b')", "COALESCE((`shelf` IN ('a', 'b')), FALSE)"),
        ("shelf NOT IN ('a')", "COALESCE((`shelf` NOT IN ('a')), FALSE)"),
        ("shelf IS NULL", "(`shelf` IS NULL)"),
        ("shelf IS NOT NULL", "(`shelf` IS NOT NULL)"),
        ("lent", "COALESCE(`lent`, FALSE)"),
        ("NOT lent", "NOT (COALESCE(`lent`, FALSE))"),
        ("fine >= 0.50", "COALESCE((`fine` >= 0.50), FALSE)"),
        ("pages > -5", "COALESCE((`pages` > (-5)), FALSE)"),
        ("returned > DATE '2020-01-31'", "COALESCE((`returned` > DATE '2020-01-31'), FALSE)"),
        (
            "copies > 0 AND shelf = 'a' OR lent",
            "((COALESCE((`copies` > 0), FALSE) AND COALESCE((`shelf` = 'a'), FALSE)) "
            "OR COALESCE(`lent`, FALSE))",
        ),
    ],
)
def test_each_node_of_the_subset_prints_two_valued(text, expected):
    assert sql_of(text) == expected


def test_a_quote_in_a_literal_is_doubled_and_nothing_else_reaches_the_sql():
    printed = sql_of("title = 'it''s; DROP TABLE x --'")
    assert printed == "COALESCE((`title` = 'it''s; DROP TABLE x --'), FALSE)"
    assert sql_of("title = '\\'") == "COALESCE((`title` = '\\'), FALSE)"  # a backslash is itself


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("score > 1", "no FLUID SQL/1 type"),  # no exact value
        ("seen_at IS NULL", "no FLUID SQL/1 type"),  # the text of a time depends on the zone
        ("tags IS NULL", "no FLUID SQL/1 type"),
        ("COALESCE(title, 'x') = 'x'", "Coalesce is outside the subset"),
        ("ROUND(fine, 1) > 1", "Round is outside the subset"),
        ("copies + 1 > 2", "Arith is outside the subset"),
        ("title IS DISTINCT FROM shelf", "DistinctFrom is outside the subset"),
        ("copies > 1234567890123456789", "more than 18 digits"),
        ("missing > 0", "not a FLUID SQL/1 predicate"),
        ("copies >", "not a FLUID SQL/1 predicate"),
        ("copies", "not a FLUID SQL/1 predicate"),  # a number is not a predicate
    ],
)
def test_what_is_outside_the_subset_is_refused_with_the_reason(text, why):
    with pytest.raises(Unsupported, match=why):
        sql_of(text)


def test_a_column_name_that_is_not_an_identifier_is_refused_not_printed():
    model = fs.Model(
        name="x",
        columns={"a b": fs.Column(name="a b", declared="int", type=fs.column_type("int"))},
    )
    with pytest.raises(Unsupported, match="plain identifier"):
        print_predicate(fs.parse('"a b" > 0'), model)


@pytest.mark.parametrize(
    "pattern",
    [
        r"^[A-Z]{2}$",
        r"^evt-\d+$",
        r"(ab|cd)+x",
        r"a.*?b",
        r"[a-z0-9_.-]+@[a-z]+\.example",
        r"^(?:\d{3}-)?\d{4}$",
        r"(\d{3})+",
        r"[\w.]+",
        r"a|b",
        r"\.\*",
    ],
)
def test_a_pattern_in_the_safe_subset_is_read(pattern):
    check_regex(pattern)


@pytest.mark.parametrize(
    ("pattern", "why"),
    [
        (r"(?=a)", "group option"),
        (r"(?<name>a)", "group option"),
        (r"(?i)a", "group option"),
        (r"\1", "escape"),
        (r"\bword", "escape"),
        (r"\p{L}", "escape"),
        (r"\Qa\E", "escape"),
        (r"a++", "possessive"),
        (r"a*+", "possessive"),
        (r"(a+)+", "repeated group"),
        (r"(a*)*b", "repeated group"),
        (r"(a{1,3})+", "repeated group"),
        (r"a**", "repeat of a repeat"),
        (r"*a", "nothing to repeat"),
        (r"^*", "after an anchor"),
        (r"a{2,1}", "n above m"),
        (r"a{1001}", "above 1000"),
        (r"a{,3}", "malformed"),
        (r"a{", "malformed"),
        (r"[a-", "unclosed"),
        (r"[z-a]", "backwards"),
        (r"[\d-z]", "starts or ends at a class"),
        (r"[[:alpha:]]", "nested class"),
        (r"[a&&b]", "intersection"),
        (r"[]a]", "nested class"),
        (r"a)", "unmatched"),
        (r"(a", "unclosed group"),
        (r"a]", "unmatched"),
        ("a\x00", "control character"),
        ("", "empty"),
        ("a" * 513, "longer than"),
        ("(" * 9 + "a" + ")" * 9, "nested deeper"),
    ],
)
def test_a_pattern_outside_the_safe_subset_is_refused_with_the_reason(pattern, why):
    with pytest.raises(Unsupported, match=why):
        check_regex(pattern)


def test_a_pattern_is_printed_as_a_two_valued_search_anywhere_match():
    from fluid_build.fluid_sql import _nodes as n
    from fluid_build.streaming.flink_sql import RegexMatch

    node = RegexMatch(column=n.Column(name="title"), pattern=r"^it's\d+$")
    assert (
        print_predicate(node, MODEL) == "COALESCE(REGEXP(`title`, '^it''s\\d+$'), FALSE)"
    )  # the quote is doubled, the backslash is not
    with pytest.raises(Unsupported, match="needs a string column"):
        print_predicate(RegexMatch(column=n.Column(name="copies"), pattern="a"), MODEL)
    with pytest.raises(Unsupported, match="group option"):
        print_predicate(RegexMatch(column=n.Column(name="title"), pattern="(?=a)"), MODEL)


def test_the_subset_vectors_are_most_of_the_predicate_vectors_and_all_print():
    found = subset_vectors()
    assert len(found) >= 40 and sum(len(v.cases) for v in found) >= 90
    for vector in found:
        assert vector.sql
        assert "COALESCE" in vector.sql or "IS" in vector.sql or vector.sql in ("TRUE", "FALSE")


def test_a_vector_whose_construct_the_printer_refuses_leaves_the_subset(monkeypatch):
    """A vector that differs on Flink is fixed by narrowing the printer; it then drops out."""
    from fluid_build.streaming import flink_sql

    before = {v.id for v in subset_vectors()}
    from fluid_build.fluid_sql import _nodes as n

    target = next(v for v in subset_vectors() if "BETWEEN" in v.text.upper())
    real = flink_sql.print_predicate

    def narrowed(node, model):
        if any(isinstance(part, n.Between) for part in flink_sql._walk(node)):
            raise Unsupported("narrowed for the test")
        return real(node, model)

    monkeypatch.setattr(flink_sql, "print_predicate", narrowed)
    after = {v.id for v in subset_vectors()}
    assert target.id in before and target.id not in after and after < before
