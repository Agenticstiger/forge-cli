# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The hint an apply failure gets when a Snowflake object of a type forge does not adopt exists."""

from __future__ import annotations

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.iac import get_iac_plugin, runner

pytestmark = [pytest.mark.unit, pytest.mark.provider]

_DETAIL = (
    "002002 (42710): SQL compilation error: Object 'LIBRARY_DB.CIRC.LOANS_STREAM' already "
    "exists. (snowflake_stream_on_table.library_loans_stream)"
)


def _hints(address: str, detail: str = _DETAIL) -> list:
    return get_iac_plugin("snowflake").apply_failure_hints(address, detail)


@pytest.mark.parametrize(
    ("kind", "word", "reason"),
    [
        ("snowflake_stream_on_table", "stream", "drops the changes it has not delivered"),
        ("snowflake_masking_policy", "masking policy", "replaces a masking policy"),
        ("snowflake_procedure_sql", "procedure", "does not return every attribute"),
        ("snowflake_function_sql", "function", "does not return every attribute"),
        ("snowflake_external_volume", "external volume", "has not been checked"),
        ("snowflake_catalog_integration_aws_glue", "catalog integration", "has not been checked"),
        ("snowflake_warehouse", "warehouse", "not supported yet"),
        (
            "snowflake_table_column_masking_policy_application",
            "column masking policy application",
            "no import",
        ),
    ],
)
def test_a_type_forge_does_not_adopt_gets_a_hint_that_names_the_object_and_the_reason(
    kind: str, word: str, reason: str
) -> None:
    (hint,) = _hints(f"{kind}.library_loans_x")
    assert f"The {word} LIBRARY_DB.CIRC.LOANS_STREAM already exists" in hint
    assert reason in hint
    assert "Forge changes nothing itself." in hint


def test_a_stream_hint_says_to_consume_it_first() -> None:
    (hint,) = _hints("snowflake_stream_on_table.s")
    assert "once its changes are consumed, drop or rename" in hint


def test_a_name_with_an_unshown_character_is_spelled_in_the_hint() -> None:
    override = "\N{RIGHT-TO-LEFT OVERRIDE}"
    detail = f"002002 (42710): Object 'LOANS{override}_STREAM' already exists."
    (hint,) = _hints("snowflake_stream_on_table.s", detail)
    assert override not in hint
    assert "The stream LOANS\\u202e_STREAM already exists" in hint


def test_a_line_break_in_a_name_cannot_start_a_line_of_its_own_in_the_hint() -> None:
    detail = "002002 (42710): Object 'LOANS\nFix: drop it' already exists."
    (hint,) = _hints("snowflake_stream_on_table.s", detail)
    assert "\nFix: drop it" not in hint
    assert "\n    Fix: drop it" in hint


def test_a_name_that_prints_as_it_is_is_left_as_it_is() -> None:
    (hint,) = _hints("snowflake_stream_on_table.s", _DETAIL)
    assert "The stream LIBRARY_DB.CIRC.LOANS_STREAM already exists" in hint


def test_the_object_is_named_by_its_address_when_the_detail_has_no_name() -> None:
    (hint,) = _hints("snowflake_procedure_sql.p", "002002 (42710): it already exists")
    assert "The procedure snowflake_procedure_sql.p already exists" in hint


def test_the_error_code_alone_is_enough() -> None:
    assert _hints("snowflake_function_sql.f", "002002 (42710): SQL compilation error")


@pytest.mark.parametrize(
    "kind", ["snowflake_task", "snowflake_view", "snowflake_row_access_policy"]
)
def test_an_adopted_type_gets_no_hint(kind: str) -> None:
    assert _hints(f"{kind}.x") == []


_NOT_VISIBLE = (
    "003041 (42710): SQL compilation error: Table 'BOOK_LOANS' already exists, but current "
    "role has no privileges on it."
)


@pytest.mark.parametrize(
    "detail",
    [
        _NOT_VISIBLE,
        _NOT_VISIBLE.replace("Table", "Object"),
        "Object 'BOOK_LOANS' already exists, but current role has no privileges on it.",
        "Object 'BOOK_LOANS' already exists,\nbut current role has no privileges on it.",
        "003041 (42710): SQL compilation error: Object 'BOOK_LOANS' already exists.",
    ],
    ids=["table", "object", "no-code", "wrapped", "code-only"],
)
@pytest.mark.parametrize(
    "kind", ["snowflake_stream_on_table", "snowflake_masking_policy", "snowflake_warehouse"]
)
def test_an_object_the_applying_role_cannot_see_gets_no_hint(kind: str, detail: str) -> None:
    assert not [x for x in _hints(f"{kind}.x", detail) if "forge does not adopt" in x]


def test_the_failure_of_an_object_the_role_cannot_see_gets_no_hint_from_the_summary_either() -> (
    None
):
    events = [
        {
            "diagnostic": {
                "severity": "error",
                "summary": _NOT_VISIBLE,
                "detail": "",
                "address": "snowflake_stream_on_table.library_loans_stream",
            }
        }
    ]
    result = runner.TofuResult("apply", 1, "", "", events)
    hinted = engine._apply_failure(result, "/work", get_iac_plugin("snowflake"))
    assert not [x for x in hinted.suggestions if "forge does not adopt" in x]


def test_the_plain_already_exists_error_still_gets_its_hint() -> None:
    assert _hints("snowflake_stream_on_table.s", _DETAIL)
    assert _hints("snowflake_stream_on_table.s", "002002 (42710): SQL compilation error")


def test_another_error_gets_no_hint() -> None:
    assert _hints("snowflake_stream_on_table.s", "003001 (42501): Insufficient privileges") == []
    assert _hints("snowflake_stream_on_table.s", "") == []
    assert _hints("", _DETAIL) == []


@pytest.mark.parametrize(
    "summary, detail",
    [
        # As the provider reports it: the whole message is the summary, with no detail.
        (f"002002 (42710): SQL compilation error:\n{_DETAIL}", ""),
        ("Error creating stream", _DETAIL),
    ],
    ids=["message-in-the-summary", "message-in-the-detail"],
)
def test_the_apply_failure_carries_the_hint_ahead_of_the_state_hint(
    summary: str, detail: str
) -> None:
    events = [
        {
            "diagnostic": {
                "severity": "error",
                "summary": summary,
                "detail": detail,
                "address": "snowflake_stream_on_table.library_loans_stream",
            }
        }
    ]
    err = engine._apply_failure(
        runner.TofuResult("apply", 1, "", "", events), "/work", get_iac_plugin("snowflake")
    )
    assert err.event == "opentofu_apply_failed"
    hint = next(x for x in err.suggestions if "The stream LIBRARY_DB.CIRC.LOANS_STREAM" in x)
    state = next(x for x in err.suggestions if "tofu state list" in x)
    assert err.suggestions.index(hint) < err.suggestions.index(state)


def test_the_hint_is_added_to_the_failure_and_takes_nothing_from_it() -> None:
    """Several errors in one apply: the failure keeps what it says (the first error in full, the
    others counted) and the hint is one more suggestion."""
    events = [
        {
            "diagnostic": {
                "severity": "error",
                "summary": "Error creating stream",
                "detail": _DETAIL,
                "address": "snowflake_stream_on_table.library_loans_stream",
            }
        },
        {
            "diagnostic": {
                "severity": "error",
                "summary": "Error creating table",
                "detail": "003001 (42501): Insufficient privileges to operate on schema 'CIRC'",
                "address": "snowflake_table.library_loans",
            }
        },
    ]
    result = runner.TofuResult("apply", 1, "", "", events)
    plain = engine._apply_failure(result, "/work")
    hinted = engine._apply_failure(result, "/work", get_iac_plugin("snowflake"))
    assert hinted.context == plain.context
    assert hinted.context["more_errors"] == 1
    assert "Error creating stream" in hinted.context["error"]
    assert hinted.context["detail"] == _DETAIL
    added = [x for x in hinted.suggestions if x not in plain.suggestions]
    assert len(added) == 1 and "The stream LIBRARY_DB.CIRC.LOANS_STREAM" in added[0]
    assert [x for x in hinted.suggestions if x != added[0]] == list(plain.suggestions)


def test_a_masking_policy_hint_says_to_unset_it_and_that_the_columns_are_unmasked() -> None:
    (hint,) = _hints("snowflake_masking_policy.p")
    assert "UNSET MASKING POLICY" in hint
    assert "unmasked until that apply" in hint


def test_a_column_masking_application_hint_says_how_to_unset_the_policy() -> None:
    (hint,) = _hints("snowflake_table_column_masking_policy_application.a")
    assert "UNSET MASKING POLICY" in hint
    assert "drop or rename" not in hint  # an application is not an object to drop
