# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A plan that stopped at the column guard gets one clean refusal.

The guard (``test_snowflake_column_guard.py``) fails the plan with a postcondition whose message
names the table and the statements that rename its columns. ``tofu plan -json`` carries that
message in the ``detail`` of an error diagnostic; the plugin's plan-failure chain turns it into a
refusal that holds the statements, when the guard is the only error of the plan.
"""

from __future__ import annotations

import json
import textwrap
from typing import Any, Dict, Optional

import pytest

from fluid_build.attribution import keys
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_columns, snowflake_governance
from tests._growth_support import assert_linear_growth

from .test_snowflake_column_guard import _contract, _message, _only_guard, _plugin

pytestmark = [pytest.mark.unit, pytest.mark.provider, pytest.mark.snowflake]

_REGION_ERROR = (
    "The contract declares binding.location.region AWS_EU_CENTRAL_1, but the Snowflake account "
    "is in AWS_US_EAST_1. The plan stops here."
)


@pytest.fixture(autouse=True)
def _scope():
    with keys.use_environment("prod"):
        yield


def _json_plan(*details: str) -> str:
    """``tofu plan -json`` output of a plan that failed with one error per ``details``."""
    lines = [json.dumps({"@level": "info", "@message": "OpenTofu 1.11.0", "type": "version"})]
    for detail in details:
        lines.append(
            json.dumps(
                {
                    "@level": "error",
                    "@message": "Error: Data source postcondition failed",
                    "type": "diagnostic",
                    "diagnostic": {
                        "severity": "error",
                        "summary": "Data source postcondition failed",
                        "detail": detail,
                    },
                }
            )
        )
    return "\n".join(lines) + "\n"


def _human_plan(detail: str) -> str:
    """The same failure as a human ``tofu plan`` prints it, one frame character per line."""
    body = ["Error: Data source postcondition failed", "", *detail.splitlines()]
    return "╷\n" + "\n".join(f"│ {line}" for line in body) + "\n╵\n"


def _guard_message(table: str = "LOANS", names=("book_id", "member_email", "branch")) -> str:
    return _message(_only_guard(_contract(names=names, table=table)))


def _statements(message: str) -> list:
    return [line for line in message.splitlines() if line.startswith("ALTER ")]


# ---------------------------------------------------------------------------- the guard alone


def test_a_plan_that_stopped_at_the_guard_names_the_table_and_the_statements() -> None:
    message = _guard_message()
    refusal = snowflake_columns.explain_guard_failure(_json_plan(message))
    assert isinstance(refusal, UnsupportedBindingError)
    assert refusal.kind == "snowflake-column-guard"
    text = str(refusal)
    assert '"LIBRARY_DB"."CIRC"."LOANS"' in text
    assert "book_id, member_email, branch" in text
    assert text.endswith("The module never renames a column. Nothing was applied.")
    assert list(refusal.remediation[1:]) == _statements(message)
    assert len(refusal.remediation) == 4
    assert "run the apply again" in refusal.remediation[0]


def test_the_statements_rename_each_column_to_its_upper_case_form() -> None:
    refusal = snowflake_columns.explain_guard_failure(_json_plan(_guard_message()))
    assert refusal is not None
    assert refusal.remediation[1:] == (
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "book_id" TO "BOOK_ID";',
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "member_email" TO "MEMBER_EMAIL";',
        'ALTER TABLE "LIBRARY_DB"."CIRC"."LOANS" RENAME COLUMN "branch" TO "BRANCH";',
    )


def test_human_output_with_whole_lines_gives_the_same_refusal() -> None:
    message = _guard_message()
    human = snowflake_columns.explain_guard_failure(_human_plan(message))
    assert human is not None
    assert str(human) == str(snowflake_columns.explain_guard_failure(_json_plan(message)))
    assert human.remediation[1:] == tuple(_statements(message))


def test_human_output_that_wrapped_a_statement_is_left_to_show_as_it_is() -> None:
    wrapped = "\n".join(textwrap.fill(line, width=50) for line in _guard_message().splitlines())
    assert snowflake_columns.explain_guard_failure(_human_plan(wrapped)) is None


def test_a_single_wrapped_statement_is_left_to_show_as_it_is() -> None:
    message = _guard_message()
    first = _statements(message)[0]
    broken = message.replace(first, first.replace(" RENAME COLUMN ", " RENAME\nCOLUMN ", 1))
    assert broken != message
    assert snowflake_columns.explain_guard_failure(_human_plan(broken)) is None
    assert snowflake_columns.explain_guard_failure(_json_plan(broken)) is None


def test_two_tables_in_one_plan_are_one_refusal() -> None:
    loans = _guard_message("LOANS", ("book_id", "member_email", "branch"))
    holds = _guard_message("HOLDS", ("hold_id", "member_email", "branch"))
    refusal = snowflake_columns.explain_guard_failure(_json_plan(loans, holds))
    assert refusal is not None
    text = str(refusal)
    assert text.startswith("2 tables hold columns the module now writes in upper case")
    assert '"LIBRARY_DB"."CIRC"."LOANS" (book_id, member_email, branch)' in text
    assert '"LIBRARY_DB"."CIRC"."HOLDS" (hold_id, member_email, branch)' in text
    assert list(refusal.remediation[1:]) == _statements(loans) + _statements(holds)


def test_a_table_name_with_a_quote_is_read_back_whole() -> None:
    contract = _contract(table='LOA"NS')
    refusal = snowflake_columns.explain_guard_failure(_json_plan(_message(_only_guard(contract))))
    assert refusal is not None
    assert '"LIBRARY_DB"."CIRC"."LOA""NS" holds columns' in str(refusal)


# ---------------------------------------------------------------------------- not the guard's


@pytest.mark.parametrize(
    "output",
    [
        "",
        "not a plan at all",
        _json_plan(),
        _json_plan("Error acquiring the state lock"),
        _json_plan(_REGION_ERROR),
    ],
)
def test_any_other_output_is_not_explained(output: str) -> None:
    assert snowflake_columns.explain_guard_failure(output) is None


def test_a_guard_next_to_another_error_is_shown_with_everything_else() -> None:
    output = _json_plan(_guard_message(), "Error acquiring the state lock")
    assert snowflake_columns.explain_guard_failure(output) is None


def test_a_human_error_printed_next_to_the_json_guard_error_is_shown_with_everything_else() -> None:
    # The engine reads the plan's stdout and stderr together.
    output = _json_plan(_guard_message()) + "╷\n│ Error: Failed to read the state\n╵\n"
    assert snowflake_columns.explain_guard_failure(output) is None


def test_text_before_the_table_name_on_its_line_is_not_taken_for_the_guards() -> None:
    assert snowflake_columns.explain_guard_failure(_json_plan("Oops: " + _guard_message())) is None


@pytest.mark.parametrize("hostile", ["x", "a "], ids=["no-lead", "spaces-then-lead"])
def test_a_very_long_error_line_is_answered_at_once(hostile: str) -> None:
    # The cost may grow with the length of the line, not faster. A ratio, not a time, so a busy
    # machine that slows both runs alike does not fail it.
    lead = snowflake_columns._GUARD_LEAD
    tail = lead if hostile == "a " else ""

    def build(size: int) -> str:
        return _json_plan(hostile * size + tail)

    assert snowflake_columns.explain_guard_failure(build(800)) is None
    assert_linear_growth(build, snowflake_columns.explain_guard_failure, small=800, rounds=2)


# ---------------------------------------------------------------------------- the cost of a long plan


#: What a long plan output can hold without an error in it: lines of nothing but blanks or the
#: frame characters a human ``tofu plan`` draws.
_LINE_UNITS = {
    "blank": "\n",
    "indented": "   \n",
    "frame": "│\n",
    "frame-and-indent": "│   \n",
    "frame-pairs": "╷\n╵\n",
}
_EACH_LINE_UNIT = pytest.mark.parametrize("unit", list(_LINE_UNITS.values()), ids=list(_LINE_UNITS))


@_EACH_LINE_UNIT
def test_a_long_run_of_blank_or_frame_lines_costs_in_proportion_to_its_length(unit: str) -> None:
    assert_linear_growth(
        lambda lines: unit * lines, snowflake_columns.explain_guard_failure, small=2_000
    )


def test_a_guard_followed_by_a_long_run_of_frame_lines_is_explained_in_proportion_to_its_length() -> (
    None
):
    message = _guard_message()

    def build(lines: int) -> str:
        return _human_plan(message) + "│\n" * lines

    assert snowflake_columns.explain_guard_failure(build(10)) is not None
    assert_linear_growth(build, snowflake_columns.explain_guard_failure, small=2_000)


def test_blank_and_frame_lines_around_a_human_error_do_not_change_the_refusal() -> None:
    message = _guard_message()
    expected = str(snowflake_columns.explain_guard_failure(_human_plan(message)))
    padded = "\n\n│\n   \n╷\n" + _human_plan(message) + "\n│\n\n   \n"
    refusal = snowflake_columns.explain_guard_failure(padded)
    assert refusal is not None
    assert str(refusal) == expected
    assert refusal.remediation[1:] == tuple(_statements(message))


@pytest.mark.parametrize("lead", ["", " ", "│ ", "  │ │ ", "\t╷ ", "\n\n│\n", "│\n   "])
def test_a_human_error_is_found_behind_any_run_of_blank_and_frame_characters(lead: str) -> None:
    output = _human_plan(_guard_message()) + lead + "Error: Failed to read the state\n"
    assert snowflake_columns.explain_guard_failure(output) is None


def test_a_word_before_error_on_its_line_is_not_an_error_line() -> None:
    output = _human_plan(_guard_message()) + "Warning: Error: not a heading\n"
    assert snowflake_columns.explain_guard_failure(output) is not None


def test_a_warning_is_not_an_error() -> None:
    warning = json.dumps(
        {
            "@level": "warn",
            "type": "diagnostic",
            "diagnostic": {"severity": "warning", "summary": "Deprecated", "detail": "x"},
        }
    )
    refusal = snowflake_columns.explain_guard_failure(warning + "\n" + _json_plan(_guard_message()))
    assert refusal is not None


# ---------------------------------------------------------------------------- the plugin's chain


def _explain(output: str, contract: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    return _plugin().explain_plan_failure(output, contract or _contract(), [])


def test_the_plugin_explains_a_guard_failure() -> None:
    refusal = _explain(_json_plan(_guard_message()))
    assert refusal is not None and refusal.kind == "snowflake-column-guard"


def test_the_plugin_still_explains_a_region_failure() -> None:
    refusal = _explain(_json_plan(_REGION_ERROR))
    assert refusal is not None and refusal.kind == "snowflake-region"


def test_the_plugin_explains_neither_when_both_checks_failed() -> None:
    assert _explain(_json_plan(_guard_message(), _REGION_ERROR)) is None


def _role_failed(role: str = "KEEPER_GONE") -> str:
    """One line of ``tofu plan -json`` output: the role check of the module failed."""
    return json.dumps(
        {
            "@level": "error",
            "type": "diagnostic",
            "diagnostic": {
                "severity": "error",
                "summary": "Data source postcondition failed",
                "detail": f"the Snowflake role {role}, and {snowflake_governance.ROLE_NOT_FOUND}",
                "snippet": {"context": f"data.snowflake_account_roles.library_loans_role_{role}"},
            },
        }
    )


def test_the_plugin_still_explains_a_role_failure() -> None:
    refusal = _explain(_role_failed() + "\n")
    assert refusal is not None and refusal.kind == "snowflake-role-missing"


def test_the_plugin_explains_neither_when_the_guard_and_a_role_check_both_failed() -> None:
    assert _explain(_json_plan(_guard_message()) + _role_failed() + "\n") is None
    assert _explain(_role_failed() + "\n" + _json_plan(_guard_message())) is None


# ---------------------------------------------------------------------------- the whole chain


@_EACH_LINE_UNIT
def test_the_chain_costs_in_proportion_to_a_long_run_of_blank_or_frame_lines(unit: str) -> None:
    plugin, contract = _plugin(), _contract()
    assert_linear_growth(
        lambda lines: unit * lines,
        lambda output: plugin.explain_plan_failure(output, contract, []),
        small=2_000,
    )


@pytest.mark.parametrize("lead", ["", " ", "│ ", "  │ │ ", "\n\n│\n", "│\n   "])
def test_each_check_counts_a_human_error_behind_blank_and_frame_characters(lead: str) -> None:
    other = lead + "Error: Failed to read the state\n"
    region = _json_plan(_REGION_ERROR)
    role = _role_failed() + "\n"
    assert _explain(region) is not None and _explain(role) is not None
    assert _explain(region + other) is None
    assert _explain(role + other) is None
