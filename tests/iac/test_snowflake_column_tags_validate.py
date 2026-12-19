# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column tag that cannot be applied is refused: by ``fluid validate`` and by ``plan``, with
the same words, naming the expose and the column."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_tags
from fluid_build.iac.providers.snowflake_tags import validate_snowflake_tags

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]


def _contract(*columns: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.members",
        "name": "Gym Members",
        "version": "1.0.0",
        "exposes": [
            {
                "exposeId": "members",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "GYM_DB", "schema": "CLUB", "table": "MEMBERS"},
                },
                "contract": {"schema": list(columns) or [{"name": "MEMBER_ID", "type": "string"}]},
            }
        ],
    }
    contract.update(extra)
    return contract


def _errors(contract: Dict[str, Any]) -> list[str]:
    return validate_snowflake_tags(contract)[0]


def _plan_refusal(contract: Dict[str, Any]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as caught:
        snowflake_tags.plan(contract)
    assert caught.value.remediation
    return caught.value


def _column(name: Any = "MEMBER_ID", **fields: Any) -> Dict[str, Any]:
    return {"name": name, "type": "string", **fields}


def test_a_plain_tagged_column_has_nothing_to_report() -> None:
    contract = _contract(_column(sensitivity="pii", labels={"pii-kind": "id"}, tags=["key"]))
    assert validate_snowflake_tags(contract) == ([], [])
    assert snowflake_tags.plan(contract).columns


@pytest.mark.parametrize(
    "name",
    ['say "hi"', "line\nbreak", "tab\there", "nul\x00", "del\x7f", "X" * 256, "", None, 7],
)
def test_a_tagged_column_with_a_name_that_cannot_be_an_identifier_is_refused(name: Any) -> None:
    contract = _contract(_column(name, sensitivity="pii"))
    refusal = _plan_refusal(contract)
    assert refusal.kind == "snowflake-tag-column-invalid"
    assert "expose members column" in str(refusal)
    errors = _errors(contract)
    assert len(errors) == 1 and "expose members column" in errors[0]


def test_a_column_name_of_255_characters_is_fine() -> None:
    assert _errors(_contract(_column("x" * 255, sensitivity="pii"))) == []


@pytest.mark.parametrize("name", ['say "hi"', "x" * 256, "line\nbreak"])
def test_the_same_name_is_fine_while_the_column_carries_no_tag(name: str) -> None:
    contract = _contract(_column(name), _column("MEMBER_ID", sensitivity="pii"))
    assert _errors(contract) == []
    snowflake_tags.plan(contract)


def test_a_label_key_that_cannot_become_a_tag_name_is_refused() -> None:
    for key in ("käse", "k" * 64):
        refusal = _plan_refusal(_contract(_column(labels={key: "x"})))
        assert refusal.kind == "snowflake-tag-key-invalid", key
        assert "expose members column MEMBER_ID" in str(refusal)


def test_a_column_label_or_sensitivity_that_is_not_text_is_refused() -> None:
    for column in (
        _column(labels={"pii-kind": {"a": 1}}),
        _column(labels={"pii-kind": ["a"]}),
        _column(sensitivity={"level": "pii"}),
        _column(sensitivity=["pii"]),
    ):
        refusal = _plan_refusal(_contract(column))
        assert refusal.kind == "snowflake-tag-value-invalid"
        assert "MEMBER_ID" in str(refusal)


def test_two_labels_of_one_column_that_meet_at_one_tag_name_are_refused() -> None:
    refusal = _plan_refusal(_contract(_column(labels={"pii-kind": "a", "pii_kind": "b"})))
    assert refusal.kind == "snowflake-tag-collision"
    assert "PII_KIND" in str(refusal) and "MEMBER_ID" in str(refusal)


def test_a_column_label_that_meets_a_tag_the_module_writes_is_refused() -> None:
    for label in ("fluid-sensitivity", "fluid-tags", "fluid_layer", "fluid_env"):
        refusal = _plan_refusal(_contract(_column(labels={label: "x"})))
        assert refusal.kind == "snowflake-tag-collision", label


def test_a_table_label_that_becomes_the_sensitivity_tag_is_now_refused() -> None:
    refusal = _plan_refusal(_contract(labels={"fluid-sensitivity": "x"}))
    assert refusal.kind == "snowflake-tag-collision"
    assert "FLUID_SENSITIVITY" in str(refusal)
    expose_level = _contract()
    expose_level["exposes"][0]["labels"] = {"fluid_sensitivity": "x"}
    assert _plan_refusal(expose_level).kind == "snowflake-tag-collision"


def test_a_column_value_over_256_characters_is_refused_and_256_is_not() -> None:
    refusal = _plan_refusal(_contract(_column(sensitivity="x" * 257)))
    assert refusal.kind == "snowflake-tag-value-too-long"
    assert "256" in str(refusal) and "MEMBER_ID" in str(refusal)
    assert _errors(_contract(_column(sensitivity="x" * 256, labels={"a": "y" * 256}))) == []
    assert _plan_refusal(_contract(_column(labels={"note": "x" * 257}))).kind == (
        "snowflake-tag-value-too-long"
    )


def test_a_column_holds_more_than_fifty_tags_without_a_refusal() -> None:
    labels = {f"label-{i:02d}": "v" for i in range(60)}
    assert _errors(_contract(_column(sensitivity="pii", labels=labels, tags=["a"]))) == []
    snowflake_tags.plan(_contract(_column(labels=labels)))


def test_a_problem_on_each_of_two_columns_is_reported_for_each() -> None:
    contract = _contract(
        _column("FIRST", labels={"pii-kind": {"a": 1}}),
        _column("SECOND", labels={"pii-kind": {"a": 1}}),
    )
    errors = _errors(contract)
    assert len(errors) == 2
    assert "FIRST" in errors[0] and "SECOND" in errors[1]


def test_plan_and_validate_give_the_same_findings() -> None:
    contract = _contract(
        _column('a"b', sensitivity="pii"), _column("OK", labels={"pii_kind": "a", "pii-kind": "b"})
    )
    planned = snowflake_tags.plan_all(contract)
    assert [f"{f.message} {f.remediation}".strip() for f in planned.findings] == _errors(contract)
    refusal = _plan_refusal(contract)
    assert refusal.kind == "snowflake-tag-column-invalid"
    assert "1 more tag problem" in str(refusal)


def test_emit_raises_the_refusal_plan_raises() -> None:
    contract = _contract(_column('say "hi"', sensitivity="pii"))
    with pytest.raises(UnsupportedBindingError) as caught:
        get_iac_plugin("snowflake").emit(contract, [])
    assert caught.value.kind == "snowflake-tag-column-invalid"


def test_the_columns_of_a_view_are_not_refused_because_they_are_not_applied() -> None:
    contract = _contract(_column('a"b', sensitivity="pii"))
    binding = contract["exposes"][0]["binding"]
    binding["format"] = "snowflake_view"
    binding["location"] = {
        "database": "GYM_DB",
        "schema": "CLUB",
        "view": "MEMBERS",
        "query": "SELECT 1 AS MEMBER_ID",
    }
    assert _errors(contract) == []


def test_a_contract_with_columns_that_are_not_mappings_never_raises() -> None:
    contract = _contract()
    contract["exposes"][0]["contract"]["schema"] = ["text", 5, None, {"name": "ok"}]
    assert validate_snowflake_tags(contract) == ([], [])
    contract["exposes"][0]["contract"]["schema"] = "text"
    assert validate_snowflake_tags(contract) == ([], [])


_WARNING = (
    "expose members: the columns member_id declare a sensitivity, labels or tags and are not "
    "tagged. Snowflake reads an unquoted name as upper case, so a build creates MEMBER_ID and "
    "a tag set on the name as written would fail the apply that follows the build. Write the "
    "column names in upper case in the contract to have them tagged."
)


def test_a_lower_case_plain_tagged_column_is_a_plan_notice_and_no_validate_message() -> None:
    """Strict validation (``fluid ship`` runs it) must not stop a contract that applies: the
    column is left untagged, and the plan says so."""
    contract = _contract(_column("member_id", sensitivity="pii"))
    assert validate_snowflake_tags(contract) == ([], [])
    assert snowflake_tags.plan(contract).columns == [{}]
    assert snowflake_tags.plan(contract).unapplied == [["member_id"]]
    assert get_iac_plugin("snowflake").plan_notices(contract) == [_WARNING]


def test_an_upper_case_or_quoted_only_name_gives_no_notice() -> None:
    for name in ("MEMBER_ID", "A$B", "member id", "member.id"):
        contract = _contract(_column(name, sensitivity="pii"))
        assert validate_snowflake_tags(contract) == ([], [])
        assert get_iac_plugin("snowflake").plan_notices(contract) == []


def test_a_lower_case_plain_column_is_not_judged_for_what_it_declares() -> None:
    """Nothing it declares is applied, so a label, a value or a tag count that could not become
    a tag is not refused: the author only reads the plan's notice."""
    for column in (
        _column("member_id", labels={"x": "v" * 300}),
        _column("member_id", labels={"données": "v"}),
        _column("member_id", sensitivity="x" * 257),
        _column("member_id", tags=[f"tag-number-{i:02d}" for i in range(30)]),
        _column("member_id", labels={"k" * 64: "x"}),
    ):
        contract = _contract(column)
        assert validate_snowflake_tags(contract) == ([], []), column
        assert get_iac_plugin("snowflake").plan_notices(contract) == [_WARNING], column
        snowflake_tags.plan(contract)  # no refusal


def test_the_same_declarations_on_an_upper_case_column_are_refused() -> None:
    assert _plan_refusal(_contract(_column("MEMBER_ID", labels={"k" * 64: "x"}))).kind == (
        "snowflake-tag-key-invalid"
    )
    assert _plan_refusal(_contract(_column("MEMBER_ID", sensitivity="x" * 257))).kind == (
        "snowflake-tag-value-too-long"
    )


def test_a_lower_case_name_with_a_double_quote_is_refused_for_its_name() -> None:
    contract = _contract(_column('mem"ber', sensitivity="pii"))
    assert _plan_refusal(contract).kind == "snowflake-tag-column-invalid"


def test_the_refusal_reads_as_a_sentence() -> None:
    refusal = _plan_refusal(_contract(_column('say "hi"', sensitivity="pii")))
    assert "the column name contains a double quote, so its tags cannot be set on it by name." in (
        str(refusal)
    )


def test_the_bundled_snowflake_example_validates_clean_and_its_plan_names_the_untagged_column() -> (
    None
):
    """The example declares a lower-case column with a sensitivity. ``fluid ship`` validates
    strictly, so validation says nothing about it (the strict example test runs the whole
    validation); the plan names it."""
    path = (
        Path(__file__).resolve().parents[2]
        / "examples"
        / "sovereignty-platform-swap"
        / "contract.snowflake.yaml"
    )
    contract = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert validate_snowflake_tags(contract) == ([], [])
    notices = get_iac_plugin("snowflake").plan_notices(contract)
    assert any("customer_id" in notice and "not tagged" in notice for notice in notices), notices
