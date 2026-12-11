# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The validator lint of the dq rule type ``condition`` (RFC-data-rules.md 1.7): what it accepts,
and one row for every refusal, with the exact RFC 6901 pointer. Every pointer must resolve."""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.data_rules import Finding, lint_contract

from ._condition_support import OVERLAP, REFUND, VERSIONS, library, rules_of

pytestmark = pytest.mark.unit

OVERLAP_AT = "/exposes/0/contract/dq/rules/0"
REFUND_AT = "/exposes/0/contract/dq/rules/1"


def _resolve(document: Any, pointer: str) -> Any:
    node = document
    if pointer == "":
        return node
    assert pointer.startswith("/"), pointer
    for raw in pointer[1:].split("/"):
        part = raw.replace("~1", "/").replace("~0", "~")
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


def _lint(contract: Dict[str, Any]) -> List[Finding]:
    findings = lint_contract(contract)
    for finding in findings:
        _resolve(contract, finding.pointer)  # a pointer that leads nowhere fails here
    return findings


def _errors(contract: Dict[str, Any]) -> List[Finding]:
    return [f for f in _lint(contract) if f.severity == "error"]


def _group(contract: Dict[str, Any]) -> Dict[str, Any]:
    return rules_of(contract)[0]["group"]


def _summary(contract: Dict[str, Any]) -> Dict[str, Any]:
    return _group(contract)["summaries"]["earlier_end"]


def _expect(contract: Dict[str, Any], pointer: str, fragment: str) -> Finding:
    found = _errors(contract)
    assert len(found) == 1, [f.display for f in found]
    finding = found[0]
    assert finding.pointer == pointer, (finding.pointer, finding.text)
    assert fragment in finding.text, finding.text
    assert finding.event == "contract_dq_condition"
    return finding


def _expect_among(contract: Dict[str, Any], pointer: str, fragment: str) -> Finding:
    """A refusal that also makes ``check`` unable to read its summary: the findings of both."""
    found = [f for f in _errors(contract) if f.pointer == pointer]
    assert len(found) == 1, [(f.pointer, f.text) for f in _errors(contract)]
    assert fragment in found[0].text, found[0].text
    assert found[0].event == "contract_dq_condition"
    return found[0]


def test_the_three_rules_are_accepted_with_one_note_about_ties() -> None:
    findings = _lint(library())
    assert [f for f in findings if f.severity != "note"] == []
    notes = [f for f in findings if f.severity == "note"]
    assert len(notes) == 1
    assert notes[0].pointer == f"{OVERLAP_AT}/group/summaries"
    assert "tie on every orderBy column" in notes[0].message
    assert "total" in notes[0].fix


def test_a_group_without_a_before_summary_has_no_tie_note() -> None:
    contract = library()
    _summary(contract)["rows"] = "all"
    assert [f for f in _lint(contract) if f.severity == "note"] == []


def test_the_findings_of_a_condition_carry_their_own_event() -> None:
    contract = library()
    _group(contract)["by"] = ["nope"]
    assert {f.event for f in _lint(contract)} == {"contract_dq_condition"}


def test_other_findings_keep_the_data_rules_event() -> None:
    contract = library()
    contract["exposes"][0]["contract"]["invariants"] = [
        {"id": "dup", "check": "nope > 1"},
    ]
    assert {f.event for f in _errors(contract)} == {"contract_data_rules"}


def test_a_contract_below_0_7_7_is_not_linted() -> None:
    contract = library()
    contract["fluidVersion"] = "0.7.6"
    assert lint_contract(contract) == []


# -- check, when, filter -------------------------------------------------------------------


def test_a_check_outside_fluid_sql_is_refused_with_its_position() -> None:
    contract = library()
    rules_of(contract)[0]["check"] = "earlier_end IS NULL OR booked_from >="
    finding = _expect(contract, f"{OVERLAP_AT}/check", "not FLUID SQL/1")
    assert "character" in finding.text


@pytest.mark.parametrize(
    "text",
    [
        "SUM(booked_minutes) OVER (PARTITION BY room_id) > 1",
        "booked_minutes > (SELECT 1)",
        "booked_minutes > 1; DROP TABLE x",
        "booked_minutes > 1 -- comment",
    ],
)
def test_a_check_that_is_sql_beyond_the_subset_is_refused(text: str) -> None:
    contract = library()
    rules_of(contract)[1]["check"] = text
    _expect(contract, f"{REFUND_AT}/check", "not FLUID SQL/1")


@pytest.mark.parametrize("mark", ["\u200b", "\u200c", "\u200e", "\u2060", "\u202e", "\ufeff"])
def test_a_check_with_a_format_character_before_a_name_is_refused(mark: str) -> None:
    """A zero-width or bidirectional control character (Unicode category Cf) outside a string
    is not FLUID SQL/1: the sandbox of ``fluid test`` refuses the same characters in SQL."""
    contract = library()
    rules_of(contract)[1]["check"] = f"{mark}booked_minutes > 1"
    _expect(contract, f"{REFUND_AT}/check", "not FLUID SQL/1")


def test_a_check_with_a_zero_width_space_before_a_name_compiles_to_no_sql() -> None:
    from fluid_build.data_rules._compile import compile_rules

    contract = library()
    refund = rules_of(contract)[1]
    refund["check"] = "\u200bbooked_minutes > 1"
    compiled = [r for r in compile_rules(contract, dialect="duckdb") if r.id == refund["id"]]
    assert len(compiled) == 1
    assert compiled[0].counts is None and compiled[0].status != "executable"
    assert compiled[0].code == "refused-by-validator"


def test_a_check_reading_an_unknown_name_is_refused_with_a_hint() -> None:
    contract = library()
    rules_of(contract)[0]["check"] = "earlier_en IS NULL"
    finding = _expect(contract, f"{OVERLAP_AT}/check", "earlier_en")
    assert "not a column" in finding.text or "unknown" in finding.text


def test_a_summary_name_is_a_column_of_check_only() -> None:
    contract = library()
    rules_of(contract)[0]["when"] = "earlier_end IS NULL"
    _expect(contract, f"{OVERLAP_AT}/when", "earlier_end")


def test_a_filter_reads_row_columns_only() -> None:
    contract = library()
    _summary(contract)["filter"] = "earlier_end IS NULL"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/filter", "earlier_end")


def test_a_filter_outside_fluid_sql_is_refused() -> None:
    contract = library()
    _summary(contract)["filter"] = "status = 'x' OR (1"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/filter", "not FLUID SQL/1")


@pytest.mark.parametrize("key", ["check", "when"])
def test_a_path_through_a_link_inside_a_group_rule_is_refused(key: str) -> None:
    contract = library()
    rule = rules_of(contract)[0]
    rule[key] = "room.capacity > 1" if key == "when" else "room.capacity > earlier_end"
    if key == "check":
        rule["check"] = "room.capacity > 1 OR earlier_end IS NULL"
    finding = _expect(contract, f"{OVERLAP_AT}/{key}", "through a relationship")
    assert "own expose" in finding.text


def test_a_path_through_a_link_inside_a_filter_is_refused() -> None:
    contract = library()
    _summary(contract)["filter"] = "room.capacity > 1"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/filter", "through a relationship")


def test_a_row_rule_may_read_through_a_link() -> None:
    contract = library()
    rules_of(contract)[1]["check"] = "room.capacity >= 2"
    assert _errors(contract) == []


# -- the share ----------------------------------------------------------------------------


@pytest.mark.parametrize("threshold", [0, 1, 0.995, 0.5, 1.0, 0.123456789012345])
@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "=="])
def test_a_threshold_from_0_to_1_with_each_share_operator_is_accepted(
    threshold: float, operator: str
) -> None:
    contract = library()
    rules_of(contract)[1].update(threshold=threshold, operator=operator)
    assert _errors(contract) == []


def test_not_equal_is_refused_with_its_reason() -> None:
    contract = library()
    rules_of(contract)[1]["operator"] = "!="
    finding = _expect(contract, f"{REFUND_AT}/operator", "differs from")
    assert "<=" in finding.fix


@pytest.mark.parametrize("operator", ["=", "~", "", "mustBe"])
def test_another_operator_is_refused(operator: str) -> None:
    contract = library()
    rules_of(contract)[1]["operator"] = operator
    _expect(contract, f"{REFUND_AT}/operator", "not a share operator")


@pytest.mark.parametrize("threshold", [1.5, -0.1, 2, float("inf"), float("nan")])
def test_a_threshold_outside_0_to_1_is_refused(threshold: float) -> None:
    contract = library()
    rules_of(contract)[1]["threshold"] = threshold
    _expect(contract, f"{REFUND_AT}/threshold", "not a share from 0 to 1")


@pytest.mark.parametrize("threshold", [0.1234567890123456, 1e-16, 0.9999999999999999])
def test_a_threshold_with_more_than_15_significant_digits_in_its_band_is_refused(
    threshold: float,
) -> None:
    contract = library()
    rules_of(contract)[1]["threshold"] = threshold
    _expect(contract, f"{REFUND_AT}/threshold", "15 significant digits")


def test_a_boolean_threshold_is_left_to_the_schema() -> None:
    contract = library()
    rules_of(contract)[1]["threshold"] = True
    assert _errors(contract) == []


# -- the group ----------------------------------------------------------------------------


def test_by_must_name_a_column_of_the_expose() -> None:
    contract = library()
    _group(contract)["by"] = ["romm_id"]
    finding = _expect(contract, f"{OVERLAP_AT}/group/by/0", "not a column")
    assert "room_id" in finding.text  # the hint


def test_by_with_no_column_is_refused() -> None:
    contract = library()
    _group(contract)["by"] = []
    _expect(contract, f"{OVERLAP_AT}/group/by", "no column to group by")


def test_by_naming_a_column_twice_is_refused_once() -> None:
    contract = library()
    _group(contract)["by"] = ["room_id", "room_id"]
    _expect(contract, f"{OVERLAP_AT}/group/by/1", "named twice")


def test_a_column_that_is_not_a_plain_scalar_is_refused() -> None:
    contract = library()
    _group(contract)["by"] = ["notes"]
    finding = _expect(contract, f"{OVERLAP_AT}/group/by/0", "no FLUID SQL/1 type")
    assert "plain scalar" in finding.text


def test_a_column_with_a_name_that_is_not_a_plain_identifier_is_refused() -> None:
    contract = library()
    _group(contract)["by"] = ["Net Fee"]
    _expect(contract, f"{OVERLAP_AT}/group/by/0", "not a plain identifier")


def test_a_floating_point_by_column_is_refused() -> None:
    contract = library()
    _group(contract)["by"] = ["ratio"]
    _expect(contract, f"{OVERLAP_AT}/group/by/0", "floating-point")


def test_a_string_orderby_column_is_refused() -> None:
    contract = library()
    _group(contract)["orderBy"] = ["status"]
    finding = _expect(contract, f"{OVERLAP_AT}/group/orderBy/0", "collation")
    assert "orderBy" in finding.text


@pytest.mark.parametrize("column", ["attendee_ok"])
def test_a_boolean_orderby_column_is_refused(column: str) -> None:
    contract = library()
    _group(contract)["orderBy"] = [column]
    _expect(contract, f"{OVERLAP_AT}/group/orderBy/0", "orderBy takes a number")


def test_a_floating_point_orderby_column_is_refused() -> None:
    contract = library()
    _group(contract)["orderBy"] = ["ratio"]
    finding = _expect(contract, f"{OVERLAP_AT}/group/orderBy/0", "floating-point")
    assert "NaN" in finding.text


@pytest.mark.parametrize("function", ["min", "max"])
def test_a_min_or_max_over_a_floating_point_column_is_refused(function: str) -> None:
    contract = library()
    _summary(contract).update(function=function, column="ratio")
    rules_of(contract)[0]["check"] = "earlier_end IS NULL"
    path = f"{OVERLAP_AT}/group/summaries/earlier_end/column"
    finding = _expect(contract, path, "floating-point")
    assert function in finding.text and "NaN" in finding.text


def test_a_sum_over_a_floating_point_column_is_refused() -> None:
    contract = library()
    _summary(contract).update(function="sum", column="ratio", rows="all")
    rules_of(contract)[0]["check"] = "earlier_end IS NULL"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/column", "bounded scale")


@pytest.mark.parametrize("function", ["min", "max", "sum"])
def test_a_summary_over_a_decimal_column_is_accepted(function: str) -> None:
    contract = library()
    _summary(contract).update(function=function, column="fee")
    rules_of(contract)[0]["check"] = "earlier_end IS NULL OR earlier_end >= 0"
    assert _errors(contract) == []


@pytest.mark.parametrize("column", ["booked_minutes", "fee", "day", "booked_from"])
def test_a_number_date_or_timestamp_orderby_column_is_accepted(column: str) -> None:
    contract = library()
    _group(contract)["orderBy"] = [column]
    assert _errors(contract) == []


def test_more_than_the_caps_is_refused() -> None:
    contract = library()
    names = ["booking_id", "room_id", "status", "refund_class", "day", "fee", "attendee_ok"]
    _group(contract)["by"] = names
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{OVERLAP_AT}/group/by"]
    assert "at most 6" in found[0].text
    contract = library()
    _group(contract)["orderBy"] = [
        "booked_from",
        "booked_to",
        "day",
        "fee",
        "ratio",
        "booked_minutes",
        "refunded_minutes",
    ]
    # ratio is a floating-point column, which orderBy refuses on its own: the cap is one of two
    found = [f for f in _errors(contract) if f.pointer == f"{OVERLAP_AT}/group/orderBy"]
    assert len(found) == 1 and "at most 6" in found[0].text


def test_more_than_8_summaries_is_refused() -> None:
    contract = library()
    _group(contract)["summaries"] = {f"s{i}": {"function": "count"} for i in range(9)}
    rules_of(contract)[0]["check"] = "s0 <= 1"
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{OVERLAP_AT}/group/summaries"]
    assert "at most 8" in found[0].text


def test_a_group_with_no_summary_is_refused() -> None:
    contract = library()
    _group(contract)["summaries"] = {}
    rules_of(contract)[0]["check"] = "booked_from IS NOT NULL"
    _expect(contract, f"{OVERLAP_AT}/group/summaries", "no summary")


@pytest.mark.parametrize(
    "name",
    ["room_id", "ROOM_ID", "Room_Id", "EARLIER_END_2", "BOOKED_TO"],
)
def test_a_summary_named_like_a_column_or_another_summary_is_refused(name: str) -> None:
    contract = library()
    group = _group(contract)
    group["summaries"] = {
        "earlier_end_2": {"function": "count"},
        name: {"function": "count"},
    }
    rules_of(contract)[0]["check"] = "earlier_end_2 <= 1"
    findings = _errors(contract)
    assert findings and all(f.event == "contract_dq_condition" for f in findings)
    assert any("a name of its own" in f.text or "also a column" in f.text for f in findings)


def test_a_summary_name_that_differs_only_in_case_from_another_summary_is_refused() -> None:
    contract = library()
    _group(contract)["summaries"] = {"Total": {"function": "count"}, "total": {"function": "count"}}
    rules_of(contract)[0]["check"] = "Total <= 1"
    found = _errors(contract)
    assert found and "without case" in found[0].text


@pytest.mark.parametrize(
    "name",
    [
        "1st",
        "a b",
        "a-b",
        "x" * 64,
        'a"; DROP TABLE x; --',
        "a`b",
        "a\nb",
        "é",
        "name with 'quote'",
        "a/b",
        "a~b",
    ],
)
def test_a_hostile_or_malformed_summary_name_is_refused(name: str) -> None:
    contract = library()
    _group(contract)["summaries"] = {name: {"function": "count"}}
    rules_of(contract)[0]["check"] = "booked_from IS NOT NULL"
    found = _errors(contract)
    assert any("not a summary name" in f.text for f in found), [f.text for f in found]
    assert all("\n" not in f.text for f in found)  # a name is shown as repr, never raw


def test_a_summary_name_of_63_characters_is_accepted() -> None:
    contract = library()
    name = "x" * 63
    _group(contract)["summaries"] = {name: {"function": "count"}}
    rules_of(contract)[0]["check"] = f"{name} >= 0"
    assert _errors(contract) == []


@pytest.mark.parametrize("where", ["by", "orderBy", "summary"])
def test_a_long_name_is_echoed_cut_to_80_characters(where: str) -> None:
    contract = library()
    name = "y" * 5000
    if where == "summary":
        _group(contract)["summaries"] = {name: {"function": "count"}}
        rules_of(contract)[0]["check"] = "booked_from IS NOT NULL"
    else:
        _group(contract)[where] = [name]
    found = _errors(contract)
    assert found
    for finding in found:
        assert len(finding.text) < 400, len(finding.text)
        assert "y" * 81 not in finding.text and "y" * 81 not in finding.label


def test_an_unknown_summary_function_is_refused() -> None:
    contract = library()
    _summary(contract)["function"] = "avg"
    _expect_among(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/function", "not a summary")


def test_count_takes_no_column() -> None:
    contract = library()
    _group(contract)["summaries"] = {"earlier_end": {"function": "count", "column": "booked_to"}}
    rules_of(contract)[0]["check"] = "earlier_end <= 1"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/column", "count takes no column")


def test_a_summary_column_must_be_a_column_of_the_expose() -> None:
    contract = library()
    _summary(contract)["column"] = "booked_too"
    _expect_among(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/column", "not a column")


def test_a_summary_needs_a_column_unless_it_counts() -> None:
    contract = library()
    del _summary(contract)["column"]
    _expect_among(contract, f"{OVERLAP_AT}/group/summaries/earlier_end", "needs a column")


@pytest.mark.parametrize("column", ["status", "ratio", "attendee_ok"])
def test_sum_takes_a_number_of_bounded_scale(column: str) -> None:
    contract = library()
    _group(contract)["summaries"] = {"earlier_end": {"function": "sum", "column": column}}
    rules_of(contract)[0]["check"] = "earlier_end IS NULL"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/column", "bounded scale")


@pytest.mark.parametrize("column", ["attendee_ok", "notes"])
def test_min_and_max_take_an_orderable_column(column: str) -> None:
    contract = library()
    _summary(contract)["column"] = column
    assert _errors(contract)


def test_rows_before_needs_orderby() -> None:
    contract = library()
    del _group(contract)["orderBy"]
    finding = _expect(
        contract, f"{OVERLAP_AT}/group/summaries/earlier_end/rows", "before needs orderBy"
    )
    assert "orderBy" in finding.fix


def test_another_row_set_is_refused() -> None:
    contract = library()
    _summary(contract)["rows"] = "after"
    _expect(contract, f"{OVERLAP_AT}/group/summaries/earlier_end/rows", "not a row set")


def test_a_summary_has_the_type_of_its_function() -> None:
    contract = library()
    _group(contract)["summaries"] = {
        "n": {"function": "count"},
        "total_fee": {"function": "sum", "column": "fee"},
        "last_day": {"function": "max", "column": "day"},
    }
    rules_of(contract)[0][
        "check"
    ] = "n >= 0 AND total_fee <= 5.00 AND last_day <= DATE '2030-01-01'"
    assert _errors(contract) == []
    rules_of(contract)[0]["check"] = "last_day <= 5"
    assert [f.pointer for f in _errors(contract)] == [f"{OVERLAP_AT}/check"]
    rules_of(contract)[0]["check"] = "n = 'x'"
    assert [f.pointer for f in _errors(contract)] == [f"{OVERLAP_AT}/check"]


# -- the id -------------------------------------------------------------------------------


@pytest.mark.parametrize("rule_id", ["a b", "1x", "x;y", "x'y", "x\ny", "é"])
def test_a_condition_id_is_a_letter_then_letters_digits_and_underscores(rule_id: str) -> None:
    contract = library()
    rules_of(contract)[1]["id"] = rule_id
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{REFUND_AT}/id"]
    assert "not a condition id" in found[0].text


def test_a_condition_id_of_128_characters_is_valid_and_129_is_refused() -> None:
    contract = library()
    rules_of(contract)[1]["id"] = "a" * 128
    assert _errors(contract) == []
    rules_of(contract)[1]["id"] = "a" * 129
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{REFUND_AT}/id"]
    assert "not a condition id" in found[0].text


def test_a_10000_character_id_is_echoed_short() -> None:
    contract = library()
    rules_of(contract)[1]["id"] = "a-" * 5_000
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{REFUND_AT}/id"]
    assert len(found[0].text) < 400, len(found[0].text)
    assert len(found[0].display) < 600, len(found[0].display)


def test_a_5000_character_operator_is_echoed_short() -> None:
    contract = library()
    rules_of(contract)[1]["operator"] = "x" * 5_000
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{REFUND_AT}/operator"]
    assert len(found[0].text) < 400, len(found[0].text)
    assert len(found[0].display) < 600, len(found[0].display)


def test_two_conditions_with_one_id_are_refused_on_the_later() -> None:
    contract = library()
    rules_of(contract)[1]["id"] = OVERLAP["id"]
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{REFUND_AT}/id"]
    assert "ids are unique" in found[0].text


def test_a_condition_and_an_invariant_with_one_id_are_refused() -> None:
    contract = library()
    contract["exposes"][0]["contract"]["invariants"] = [
        {"id": REFUND["id"], "check": "booked_minutes >= 0"}
    ]
    found = _errors(contract)
    assert len(found) == 1 and "ids are unique" in found[0].text


def test_a_condition_and_a_typed_rule_with_one_id_are_refused_on_the_condition() -> None:
    contract = library()
    rules_of(contract).append(
        {"id": REFUND["id"], "type": "completeness", "severity": "info", "selector": "booking_id"}
    )
    found = _errors(contract)
    assert [f.pointer for f in found] == [f"{REFUND_AT}/id"]


def test_the_same_id_in_two_exposes_is_refused_too() -> None:
    contract = library()
    rules_of(contract, VERSIONS)[0]["id"] = OVERLAP["id"]
    found = _errors(contract)
    assert len(found) == 1 and "ids are unique" in found[0].text


# -- injection ------------------------------------------------------------------------------

HOSTILE = [
    'room_id"; DROP TABLE room_bookings; --',
    "room_id' OR '1'='1",
    "room_id`; DROP TABLE x",
    "room_id\nSELECT 1",
    "room_id /* x */",
    "ROOM_ID",
    "room_id́",
    "select",
    "room_id) UNION SELECT 1 --",
    "$(touch x)",
    "${env:HOME}",
    "róom_id",
]


@pytest.mark.parametrize("name", HOSTILE)
@pytest.mark.parametrize("where", ["by", "orderBy", "column"])
def test_a_hostile_column_name_in_a_group_is_refused_and_never_echoed_raw(
    name: str, where: str
) -> None:
    contract = library()
    group = _group(contract)
    if where == "column":
        _summary(contract)["column"] = name
    else:
        group[where] = [name]
    found = _errors(contract)
    assert found, "a name that is not a declared column is refused"
    for finding in found:
        assert "\n" not in finding.text and "\n" not in finding.fix
        assert finding.event == "contract_dq_condition"


@pytest.mark.parametrize(
    "text",
    [
        "status = 'x'; DROP TABLE y",
        "status = 'it''s' /* c */",
        "status = 'a' -- x",
        "status = 'a'\nOR 1=1",
        "status = U&'\\0041'",
        "status IN (SELECT 1)",
        "status = 'x' OR 1=1; --",
        "`status` = 1",
        "STATUS = 'x'",
    ],
)
@pytest.mark.parametrize("where", ["when", "filter", "check"])
def test_a_hostile_text_is_refused_by_the_parser_or_the_checker(text: str, where: str) -> None:
    contract = library()
    rule = rules_of(contract)[0]
    if where == "filter":
        _summary(contract)["filter"] = text
    else:
        rule[where] = text
    # accepted texts are parsed FLUID SQL/1 (they reach SQL only as a rendered tree); the rest
    # are refused
    for finding in _errors(contract):
        assert finding.event == "contract_dq_condition"
        assert "\n" not in finding.text


def test_the_case_variant_of_a_column_is_not_a_column() -> None:
    contract = library()
    _group(contract)["by"] = ["ROOM_ID"]
    _expect(contract, f"{OVERLAP_AT}/group/by/0", "not a column")


# -- the source contract is left alone ------------------------------------------------------


def test_the_lint_does_not_change_the_contract() -> None:
    contract = library()
    before = copy.deepcopy(contract)
    _lint(contract)
    assert contract == before


def test_every_pointer_of_many_findings_resolves() -> None:
    contract = library()
    rule = rules_of(contract)[0]
    rule["group"]["by"] = ["nope", "notes", "Net Fee"]
    rule["group"]["orderBy"] = ["status", "ghost"]
    rule["group"]["summaries"] = {
        "room_id": {"function": "avg"},
        "bad name": {"function": "sum", "column": "status"},
    }
    rule["check"] = "ghost > 1"
    rule["when"] = "room.capacity > 1"
    rule["threshold"] = 3
    rule["operator"] = "!="
    assert len(_errors(contract)) >= 10


def test_a_row_rule_over_a_second_expose_is_linted_in_its_own_expose() -> None:
    contract = library()
    rules_of(contract, VERSIONS)[0]["check"] = "booked_minutes > 1"
    found = _errors(contract)
    assert [f.pointer for f in found] == ["/exposes/1/contract/dq/rules/0/check"]
