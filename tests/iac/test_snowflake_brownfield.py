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


_ATTACHED = (
    "003531 (23001): SQL compilation error: Policy BRANCH_ONLY cannot be dropped/replaced as it "
    "is associated with one or more entities."
)
_POLICY = "snowflake_row_access_policy.library_loans_rowaccess_p"
_OVERRIDE = "\N{RIGHT-TO-LEFT OVERRIDE}"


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
        ("snowflake_view", "view", "re-creates a view after an import"),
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


def test_a_view_hint_says_what_a_re_creation_drops_and_what_to_check_first() -> None:
    (hint,) = _hints("snowflake_view.library_loans_view_x")
    for part in (
        "a tag, a row access policy or a grant set on it outside forge",
        "make sure it is not another product's",
        "check it for those, then drop or rename it",
        "a view holds no data of its own, and the apply creates it",
        "a view that selects from it fails until then",
    ):
        assert part in hint


def test_a_stream_hint_says_to_consume_it_first() -> None:
    (hint,) = _hints("snowflake_stream_on_table.s")
    assert "once its changes are consumed, drop or rename" in hint


@pytest.mark.parametrize(
    "address, detail, spelled",
    [
        (
            "snowflake_stream_on_table.s",
            f"002002 (42710): Object 'LOANS{_OVERRIDE}_STREAM' already exists.",
            "The stream LOANS\\u202e_STREAM already exists",
        ),
        (
            _POLICY,
            f"003531 (23001): Policy BRANCH{_OVERRIDE}ONLY cannot be dropped/replaced as it is\nassociated",
            "The row access policy BRANCH\\u202eONLY cannot be dropped or replaced",
        ),
    ],
    ids=["already-exists", "attached-policy-over-a-line-break"],
)
def test_a_name_with_an_unshown_character_is_spelled_in_the_hint(
    address: str, detail: str, spelled: str
) -> None:
    (hint,) = _hints(address, detail)
    assert _OVERRIDE not in hint
    assert spelled in hint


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


@pytest.mark.parametrize("kind", ["snowflake_task", "snowflake_row_access_policy"])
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


_STREAM = "snowflake_stream_on_table.library_loans_stream"
_STREAM_NAMED = "The stream LIBRARY_DB.CIRC.LOANS_STREAM"
_POLICY_NAMED = "The row access policy BRANCH_ONLY"


@pytest.mark.parametrize(
    "summary, detail, address, named",
    [
        # As the provider reports it: the whole message is the summary, with no detail.
        (f"002002 (42710): SQL compilation error:\n{_DETAIL}", "", _STREAM, _STREAM_NAMED),
        ("Error creating stream", _DETAIL, _STREAM, _STREAM_NAMED),
        (_ATTACHED, "", _POLICY, _POLICY_NAMED),
        ("Error replacing policy", _ATTACHED, _POLICY, _POLICY_NAMED),
        # The drop that starts a replace: no address, and the whole message is the summary.
        (_ATTACHED, "", "", "The policy BRANCH_ONLY"),
    ],
    ids=[
        "message-in-the-summary",
        "message-in-the-detail",
        "attached-policy-in-the-summary",
        "attached-policy-in-the-detail",
        "attached-policy-of-a-delete-with-no-address",
    ],
)
def test_the_apply_failure_carries_the_hint_ahead_of_the_state_hint(
    summary: str, detail: str, address: str, named: str
) -> None:
    events = [
        {
            "diagnostic": {
                "severity": "error",
                "summary": summary,
                "detail": detail,
                "address": address,
            }
        }
    ]
    err = engine._apply_failure(
        runner.TofuResult("apply", 1, "", "", events), "/work", get_iac_plugin("snowflake")
    )
    assert err.event == "opentofu_apply_failed"
    hint = next(x for x in err.suggestions if named in x)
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


@pytest.mark.parametrize(
    "address, word",
    [(_POLICY, "row access policy"), ("", "policy")],
    ids=["a-row-access-policy", "the-drop-of-a-replace-has-no-address"],
)
def test_a_policy_the_provider_cannot_replace_gets_a_hint_with_the_way_on(
    address: str, word: str
) -> None:
    (hint,) = _hints(address, _ATTACHED)
    for part in (
        f"The {word} BRANCH_ONLY cannot be dropped or replaced",
        "a table or a view uses it",
        "another signature than the one that exists",
        "declare the existing signature in the contract",
        "An apply makes each table match the contract",
        "forge changes nothing itself",
    ):
        assert part in hint
    # it never advises another name (that does not settle), nor to take the policy off its
    # table or to drop it
    lowered = hint.lower()
    assert "another name" not in lowered
    assert not any(word in lowered for word in ("detach", "drop it", "unset", "drop or rename"))


@pytest.mark.parametrize(
    "address",
    ["snowflake_masking_policy.p", "snowflake_stream_on_table.s", "snowflake_table.t"],
)
def test_the_attached_policy_error_on_another_type_gets_no_hint(address: str) -> None:
    assert _hints(address, _ATTACHED) == []


def test_an_attached_policy_error_that_names_no_policy_and_has_no_address_gets_no_hint() -> None:
    assert _hints("", "003531 (23001): SQL compilation error: something else") == []


@pytest.mark.parametrize(
    "detail",
    [
        _DETAIL,
        "003001 (42501): Insufficient privileges to operate on schema 'CIRC'",
        "",
    ],
    ids=["already-exists", "privileges", "empty"],
)
def test_another_error_on_a_row_access_policy_gets_no_hint(detail: str) -> None:
    assert _hints(_POLICY, detail) == []


def test_a_row_access_policy_the_role_cannot_see_gets_the_ownership_hint_alone() -> None:
    (hint,) = _hints(_POLICY, _NOT_VISIBLE)
    assert "cannot see it" in hint
    assert "cannot be dropped" not in hint and "forge does not adopt" not in hint
