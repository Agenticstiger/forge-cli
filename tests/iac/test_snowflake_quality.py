# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake table's quality rules as data metric functions the module attaches.

Each rule a system data metric function measures the way ``fluid test`` judges it becomes an
association with an expectation; the rest are named in the plan and stay dbt tests and
``fluid test`` rules. A ``terraform_data`` holding the table's ``created_on`` replaces the
associations when a build creates the table again, which drops them.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import render_tofu_json
from fluid_build.iac.providers import snowflake_quality as sq
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

pytestmark = [pytest.mark.unit, pytest.mark.provider]

TABLE_KEY = "library_loans_quality_v1_SHELF_DB_LENDING_LOANS"
RELATION = '"SHELF_DB"."LENDING"."LOANS"'
BIDI = chr(0x202E)
NEWLINE = chr(10)
BACKSLASH = chr(92)


def _schema() -> List[Dict[str, Any]]:
    return [
        {"name": "LOAN_ID", "type": "integer", "required": True},
        {"name": "BRANCH_ID", "type": "integer", "required": True},
        {"name": "MEMBER_ID", "type": "integer"},
        {"name": "STATUS", "type": "string"},
        {"name": "DUE_ON", "type": "date"},
        {"name": "RETURNED_AT", "type": "timestamp_ltz"},
        {"name": "LOGGED_AT", "type": "timestamp"},
    ]


def _contract(*rules: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    """A library product with one Snowflake table and ``rules`` as its contract.dq.rules."""
    dq: Dict[str, Any] = {"rules": list(rules)}
    if "monitoring" in overrides:
        dq["monitoring"] = overrides.pop("monitoring")
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": overrides.pop("format", "snowflake_table"),
            "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
        },
        "contract": {"schema": overrides.pop("schema", _schema()), "dq": dq},
    }
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans.quality_v1",
        "name": "Library loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [expose],
    }
    contract.update(overrides)
    return contract


def _rule(rule_type: str, selector: Any = None, **fields: Any) -> Dict[str, Any]:
    rule: Dict[str, Any] = {"id": fields.pop("id", f"{rule_type}_rule"), "type": rule_type}
    rule["severity"] = fields.pop("severity", "error")
    if selector is not None:
        rule["selector"] = selector
    rule.update(fields)
    return rule


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return SnowflakeIacPlugin().emit(contract)


def _executes(resources: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        k: v for k, v in (resources.get("snowflake_execute") or {}).items() if sq.ADDRESS_MARK in k
    }


def _adds(resources: Dict[str, Any]) -> List[str]:
    return sorted(
        body["execute"]
        for key, body in _executes(resources).items()
        if not key.endswith(f"{sq.ADDRESS_MARK}schedule")
    )


def _table(contract: Dict[str, Any]) -> sq.TableQuality:
    (table,) = sq.plan_quality(contract).tables
    return table


def _add(clause: str, expectations: str) -> str:
    """The ADD statement; ``expectations`` written ``NAME (VALUE ...)``, quoted here."""
    quoted = re.sub(r"\b([A-Z][A-Z0-9_]*) \(VALUE", r'"\1" (VALUE', expectations)
    return f"ALTER TABLE {RELATION} ADD DATA METRIC FUNCTION {clause} EXPECTATION {quoted}"


# ------------------------------------------------------------------------------ completeness


def test_completeness_without_threshold_is_null_count_zero() -> None:
    resources = _emit(_contract(_rule("completeness", "MEMBER_ID", id="member_known")))
    assert _adds(resources) == [
        _add('SNOWFLAKE.CORE.NULL_COUNT ON ("MEMBER_ID")', "MEMBER_KNOWN (VALUE = 0)")
    ]


@pytest.mark.parametrize(
    ("threshold", "operator", "condition"),
    [
        (0.99, ">=", "VALUE <= 1"),
        (0.95, ">", "VALUE < 5"),
        (0.5, "<=", "VALUE >= 50"),
        (0.25, "<", "VALUE > 75"),
        (0.8, "==", "VALUE = 20"),
        (0.8, "!=", "VALUE != 20"),
        (0.999, ">=", "VALUE <= 0.1"),
        (0, ">=", "VALUE <= 100"),
    ],
)
def test_completeness_threshold_is_the_share_of_nulls(
    threshold: float, operator: str, condition: str
) -> None:
    rule = _rule("completeness", "MEMBER_ID", threshold=threshold, operator=operator)
    resources = _emit(_contract(rule))
    assert _adds(resources) == [
        _add('SNOWFLAKE.CORE.NULL_PERCENT ON ("MEMBER_ID")', f"COMPLETENESS_RULE ({condition})")
    ]


@pytest.mark.parametrize("operator", [">=", "=="])
def test_completeness_of_every_row_is_null_count_zero(operator: str) -> None:
    rule = _rule("completeness", "MEMBER_ID", threshold=1, operator=operator)
    assert _adds(_emit(_contract(rule))) == [
        _add('SNOWFLAKE.CORE.NULL_COUNT ON ("MEMBER_ID")', "COMPLETENESS_RULE (VALUE = 0)")
    ]


def test_completeness_default_operator_is_at_least() -> None:
    rule = _rule("completeness", "MEMBER_ID", threshold=0.9)
    assert "(VALUE <= 10)" in _adds(_emit(_contract(rule)))[0]


def test_completeness_over_several_columns_attaches_one_per_column() -> None:
    rule = _rule("completeness", "MEMBER_ID, STATUS", id="known")
    assert _adds(_emit(_contract(rule))) == [
        _add('SNOWFLAKE.CORE.NULL_COUNT ON ("MEMBER_ID")', "KNOWN (VALUE = 0)"),
        _add('SNOWFLAKE.CORE.NULL_COUNT ON ("STATUS")', "KNOWN__2 (VALUE = 0)"),
    ]


@pytest.mark.parametrize("operator", [[">="], {"op": ">="}, 5, "=>"])
def test_completeness_with_an_operator_fluid_test_does_not_read_is_not_attached(
    operator: Any,
) -> None:
    table = _table(_contract(_rule("completeness", "MEMBER_ID", threshold=0.5, operator=operator)))
    assert not table.associations
    assert table.unmapped == [("completeness_rule", "its operator is not one fluid test reads")]


def test_completeness_with_a_threshold_that_is_not_a_number_is_not_attached() -> None:
    table = _table(_contract(_rule("completeness", "MEMBER_ID", threshold=True)))
    assert not table.associations
    assert table.unmapped == [("completeness_rule", "its threshold is not a number")]


# -------------------------------------------------------------------------------- uniqueness


def test_uniqueness_of_one_column_is_duplicate_percent_zero() -> None:
    """DUPLICATE_PERCENT leaves NULLs out, as fluid test does; DUPLICATE_COUNT counts them."""
    assert _adds(_emit(_contract(_rule("uniqueness", "MEMBER_ID", id="one_card")))) == [
        _add('SNOWFLAKE.CORE.DUPLICATE_PERCENT ON ("MEMBER_ID")', "ONE_CARD (VALUE = 0)")
    ]


def test_uniqueness_of_a_required_key_is_duplicate_count_zero() -> None:
    rule = _rule("uniqueness", "LOAN_ID,BRANCH_ID", id="loan_key", threshold=1)
    assert _adds(_emit(_contract(rule))) == [
        _add('SNOWFLAKE.CORE.DUPLICATE_COUNT ON ("BRANCH_ID", "LOAN_ID")', "LOAN_KEY (VALUE = 0)")
    ]


def test_one_key_in_two_orders_is_one_association() -> None:
    """The order of a key does not change what repeats, and Snowflake holds one per columns."""
    first = _rule("uniqueness", "LOAN_ID,BRANCH_ID", id="a")
    second = _rule("uniqueness", "BRANCH_ID,LOAN_ID", id="b")
    (association,) = _table(_contract(first, second)).associations
    assert association.columns == ("BRANCH_ID", "LOAN_ID")
    assert [e.name for e in association.expectations] == ["A", "B"]


def test_uniqueness_of_a_key_with_an_optional_column_is_not_attached() -> None:
    table = _table(_contract(_rule("uniqueness", "LOAN_ID,MEMBER_ID")))
    assert not table.associations
    (entry,) = table.unmapped
    assert "counts NULL as a value" in entry[1]


@pytest.mark.parametrize(("threshold", "operator"), [(0.9, ">="), (1, ">"), (1, "<=")])
def test_uniqueness_that_allows_repeats_is_not_attached(threshold: float, operator: str) -> None:
    rule = _rule("uniqueness", "MEMBER_ID", threshold=threshold, operator=operator)
    table = _table(_contract(rule))
    assert not table.associations
    assert "allows repeated values" in table.unmapped[0][1]


def test_uniqueness_key_with_an_undeclared_column_says_why() -> None:
    table = _table(_contract(_rule("uniqueness", "LOAN_ID,SHELF")))
    assert not table.associations
    assert table.unmapped == [("uniqueness_rule", "its selector is not a key fluid test reads")]


# ------------------------------------------------------------------------------ valid values


def test_valid_values_from_the_description_are_accepted_values() -> None:
    rule = _rule("valid_values", "STATUS", description="STATUS valid values: OUT, BACK.")
    assert _adds(_emit(_contract(rule))) == [
        _add(
            "SNOWFLAKE.CORE.ACCEPTED_VALUES ON "
            '("STATUS", "STATUS" -> "STATUS" IS NULL OR "STATUS" IN (\'OUT\', \'BACK\'))',
            "VALID_VALUES_RULE (VALUE = 0)",
        )
    ]


def test_valid_values_from_the_columns_enum() -> None:
    schema = _schema()
    schema[3]["validationRules"] = [{"type": "enum", "constraint": "OUT | BACK | LOST"}]
    resources = _emit(_contract(_rule("valid_values", "STATUS"), schema=schema))
    assert "IN ('OUT', 'BACK', 'LOST')" in _adds(resources)[0]


def test_valid_values_with_a_pattern_too_is_not_attached() -> None:
    schema = _schema()
    schema[3]["validationRules"] = [
        {"type": "enum", "constraint": "OUT | BACK"},
        {"type": "regex", "constraint": "^[A-Z]+$"},
    ]
    table = _table(_contract(_rule("valid_values", "STATUS"), schema=schema))
    assert not table.associations
    assert "pattern, a range or a reference" in table.unmapped[0][1]


def test_valid_values_that_list_nothing_are_not_attached() -> None:
    table = _table(_contract(_rule("valid_values", "STATUS")))
    assert table.unmapped == [("valid_values_rule", "it lists no values")]


def test_two_value_lists_for_one_column_attach_the_first() -> None:
    first = _rule("valid_values", "STATUS", id="a", description="STATUS valid values: OUT.")
    second = _rule("valid_values", "STATUS", id="b", description="STATUS valid values: BACK.")
    table = _table(_contract(first, second))
    assert len(table.associations) == 1
    assert table.unmapped[0][0] == "b"
    assert "one ACCEPTED_VALUES per column" in table.unmapped[0][1]


# ------------------------------------------------------------------------------ column types


def _typed(column_type: str) -> List[Dict[str, Any]]:
    """The schema and a required ``FLAG`` column of ``column_type`` with values listed."""
    values = [{"type": "enum", "constraint": "a | b"}]
    flag = {"name": "FLAG", "type": column_type, "required": True, "validationRules": values}
    return _schema() + [flag]


@pytest.mark.parametrize(
    "column_type",
    ["boolean", "variant", "time", "binary", "array", "object", "geography", "geometry"],
)
@pytest.mark.parametrize(
    ("rule", "function"),
    [
        (_rule("completeness", "FLAG", id="r"), "NULL_COUNT"),
        (_rule("completeness", "FLAG", id="r", threshold=0.5), "NULL_PERCENT"),
        (_rule("uniqueness", "FLAG", id="r"), "DUPLICATE_PERCENT"),
        (_rule("uniqueness", "LOAN_ID,FLAG", id="r"), "DUPLICATE_COUNT"),
        (_rule("valid_values", "FLAG", id="r"), "ACCEPTED_VALUES"),
    ],
    ids=["null-count", "null-percent", "duplicate-percent", "duplicate-count", "accepted-values"],
)
def test_a_rule_over_a_type_the_function_does_not_take_is_named_and_not_attached(
    rule: Dict[str, Any], function: str, column_type: str
) -> None:
    """Snowflake refuses the function on such a column, so the apply would fail at its step."""
    contract = _contract(rule, schema=_typed(column_type))
    assert not _executes(_emit(contract))
    notes = SnowflakeIacPlugin().plan_notices(contract)
    assert any(
        "rule r is not attached as a data metric function" in note
        and f"Snowflake's {function} takes a DATE, FLOAT, NUMBER" in note
        for note in notes
    ), notes


@pytest.mark.parametrize(
    "column_type",
    [
        "string",
        "integer",
        "decimal(10,2)",
        "float",
        "date",
        "timestamp",
        "timestamp_ltz",
        "timestamp_tz",
    ],
)
def test_a_rule_over_a_type_the_function_takes_is_attached(column_type: str) -> None:
    contract = _contract(_rule("completeness", "FLAG", id="r"), schema=_typed(column_type))
    assert _adds(_emit(contract)) == [
        _add('SNOWFLAKE.CORE.NULL_COUNT ON ("FLAG")', "R (VALUE = 0)")
    ]


def test_the_columns_a_function_takes_are_still_attached_beside_one_it_does_not() -> None:
    rule = _rule("completeness", "MEMBER_ID,FLAG", id="known")
    table = _table(_contract(rule, schema=_typed("boolean")))
    assert [a.columns for a in table.associations] == [("MEMBER_ID",)]
    assert "BOOLEAN" in table.unmapped[0][1]


# --------------------------------------------------------------------------------- freshness


@pytest.mark.parametrize(
    ("column", "window", "seconds"), [("RETURNED_AT", "PT6H", 21600), ("DUE_ON", "P2D", 172800)]
)
def test_freshness_with_a_window_is_freshness_in_seconds(
    column: str, window: str, seconds: int
) -> None:
    rule = _rule("freshness", column, id="fresh", window=window)
    assert _adds(_emit(_contract(rule))) == [
        _add(f'SNOWFLAKE.CORE.FRESHNESS ON ("{column}")', f"FRESH (VALUE <= {seconds})")
    ]


def test_freshness_of_the_table_measures_its_last_change() -> None:
    rule = _rule("freshness", "*", id="fresh", window="PT1H")
    assert _adds(_emit(_contract(rule))) == [
        _add("SNOWFLAKE.CORE.FRESHNESS ON ()", "FRESH (VALUE <= 3600)")
    ]


def test_freshness_on_a_timestamp_ntz_column_is_not_attached() -> None:
    """Snowflake refuses FRESHNESS on TIMESTAMP_NTZ, which a plain ``timestamp`` becomes."""
    table = _table(_contract(_rule("freshness", "LOGGED_AT", window="PT1H")))
    assert not table.associations
    assert "TIMESTAMP_NTZ" in table.unmapped[0][1]


def test_freshness_without_a_window_is_not_attached() -> None:
    table = _table(_contract(_rule("freshness", "RETURNED_AT")))
    assert not table.associations
    assert "no window" in table.unmapped[0][1]


@pytest.mark.parametrize("rule_type", ["accuracy", "schema", "anomaly_detection", "condition"])
def test_rules_no_data_metric_function_measures_are_named(rule_type: str) -> None:
    contract = _contract(_rule(rule_type, "MEMBER_ID", id="other"))
    assert not _executes(_emit(contract))
    notes = SnowflakeIacPlugin().plan_notices(contract)
    assert any(
        "rule other is not attached as a data metric function (no data metric function "
        "measures a rule of its type); it runs as a dbt test and in fluid test" in n
        for n in notes
    )


def test_a_rule_on_an_undeclared_column_is_not_attached() -> None:
    table = _table(_contract(_rule("completeness", "SHELF")))
    assert table.unmapped == [
        ("completeness_rule", "its selector names a column contract.schema does not declare")
    ]


# ------------------------------------------------------------------- one association per DMF


def test_rules_on_one_function_and_column_share_an_association() -> None:
    """Snowflake holds one association of a DMF on a column, with several expectations."""
    first = _rule("completeness", "MEMBER_ID", id="most", threshold=0.9)
    second = _rule("completeness", "MEMBER_ID", id="most", threshold=0.5, operator=">")
    assert _adds(_emit(_contract(first, second))) == [
        _add(
            'SNOWFLAKE.CORE.NULL_PERCENT ON ("MEMBER_ID")',
            "MOST (VALUE <= 10), MOST_2 (VALUE < 50)",
        )
    ]


@pytest.mark.parametrize(
    ("rule_id", "name"),
    [
        ("loans-ok.v2", "LOANS_OK_V2"),
        ("2nd", "R_2ND"),
        ("", "RULE"),
        ("x" + BIDI + "y", "X_Y"),
        ("select", "SELECT"),
    ],
)
def test_expectation_names_are_plain_identifiers(rule_id: str, name: str) -> None:
    """Quoted, so a reserved word (``select``) is a name too: unquoted it fails (measured)."""
    rule = _rule("completeness", "MEMBER_ID", id=rule_id)
    assert f'EXPECTATION "{name}" (VALUE = 0)' in _adds(_emit(_contract(rule)))[0]


def test_expectation_names_that_meet_after_the_mapping_are_told_apart() -> None:
    rules = [
        _rule("completeness", "MEMBER_ID", id="a_b_2"),
        _rule("completeness", "MEMBER_ID", id="a-b"),
        _rule("completeness", "MEMBER_ID", id="a_b"),
        _rule("completeness", "MEMBER_ID", id="A.B"),
        _rule("completeness", "MEMBER_ID", id="!!"),
        _rule("completeness", "MEMBER_ID", id="??"),
    ]
    (association,) = _table(_contract(*rules)).associations
    names = [e.name for e in association.expectations]
    assert names == ["A_B_2", "A_B", "A_B_3", "A_B_4", "RULE", "RULE_2"]
    assert len(set(names)) == len(names)


def test_the_resource_key_holds_across_a_changed_value_list() -> None:
    """A changed list replaces the one resource, drop before add, never two at once."""
    before = _emit(
        _contract(_rule("valid_values", "STATUS", description="STATUS valid values: A."))
    )
    after = _emit(_contract(_rule("valid_values", "STATUS", description="STATUS valid values: B.")))
    assert set(_executes(before)) == set(_executes(after))
    assert _adds(before) != _adds(after)


# ---------------------------------------------------------------------- escaping (contract text)


def _nasty() -> str:
    return "O'Brien" + BACKSLASH + "x" + NEWLINE + BIDI + "z${path.root}%{x}"


def test_the_value_list_is_read_back_as_written() -> None:
    rule = _rule("valid_values", "STATUS", description="STATUS valid values: OUT, BACK.")
    (association,) = _table(_contract(rule)).associations
    assert association.values_text == "\"STATUS\" IS NULL OR \"STATUS\" IN ('OUT', 'BACK')"
    completeness = _table(_contract(_rule("completeness", "MEMBER_ID"))).associations[0]
    assert completeness.values_text == ""


def test_a_value_is_one_snowflake_literal_with_no_raw_control_or_direction_mark() -> None:
    assert sq.literal(_nasty()) == (
        "'O''Brien" + BACKSLASH * 2 + "x" + BACKSLASH + "u000A" + BACKSLASH + "u202Ez${path.root}"
        "%{x}'"
    )


def test_a_value_past_four_hex_digits_is_its_surrogate_pair() -> None:
    assert sq.literal(chr(0x1F4DA)) == "'" + BACKSLASH + "uD83D" + BACKSLASH + "uDCDA'"


def test_values_reach_the_module_escaped_for_sql_and_for_tofu() -> None:
    rule = _rule("valid_values", "STATUS", validValues=[_nasty()])
    text = render_tofu_json({"resource": _emit(_contract(rule))})
    assert BIDI not in text and NEWLINE + "z" not in text
    assert "u202E" in text
    assert "$${path.root}" in text and "%%{x}" in text
    assert "${path.root}" not in text.replace("$${path.root}", "")


@pytest.mark.parametrize(
    "name", ['ST"ATUS', "STA" + NEWLINE + "TUS", "STA" + BIDI + "TUS", "STA" + BACKSLASH + "T"]
)
def test_a_column_name_sql_cannot_hold_is_refused_or_quoted(name: str) -> None:
    schema = _schema()
    schema[3]["name"] = name
    contract = _contract(_rule("completeness", name), schema=schema)
    table = _table(contract)
    if BACKSLASH in name:  # legal inside a quoted identifier, and quoted
        assert _adds(_emit(contract)) == [
            _add(f'SNOWFLAKE.CORE.NULL_COUNT ON ("{name}")', "COMPLETENESS_RULE (VALUE = 0)")
        ]
        return
    assert not table.associations
    assert "cannot be named in SQL" in table.unmapped[0][1]


def test_a_rule_id_is_shown_in_the_plan_without_its_direction_mark() -> None:
    contract = _contract(_rule("accuracy", "MEMBER_ID", id="a" + BIDI + "b"))
    notes = SnowflakeIacPlugin().plan_notices(contract)
    assert not any(BIDI in n for n in notes)
    assert any("rule a?b is not attached" in n for n in notes)


# ------------------------------------------------------------------------------- the schedule


def test_without_a_window_the_schedule_is_set_only_where_the_table_has_none() -> None:
    resources = _emit(_contract(_rule("completeness", "MEMBER_ID")))
    schedule = _executes(resources)[f"{TABLE_KEY}_dmf_schedule"]
    assert "IN TABLE " + RELATION in schedule["execute"]
    assert "IF (level IS NULL OR level <> 'TABLE')" in schedule["execute"]
    assert "SET DATA_METRIC_SCHEDULE = 'TRIGGER_ON_CHANGES'" in schedule["execute"]
    assert "UNSET" not in schedule["revert"] and "ALTER" not in schedule["revert"]


def test_a_window_is_not_read_as_a_schedule() -> None:
    """``contract.dq.monitoring.window`` is not described as when checks run: no schedule from it."""
    contract = _contract(_rule("completeness", "MEMBER_ID"), monitoring={"window": "PT1H"})
    schedule = _executes(_emit(contract))[f"{TABLE_KEY}_dmf_schedule"]
    assert "'TRIGGER_ON_CHANGES'" in schedule["execute"] and "MINUTE" not in schedule["execute"]


def test_monitoring_turned_off_attaches_nothing() -> None:
    contract = _contract(_rule("completeness", "MEMBER_ID"), monitoring={"enabled": False})
    resources = _emit(contract)
    assert not _executes(resources)
    assert not (resources.get("terraform_data") or {})
    assert not sq.notices(contract)


# ---------------------------------------------------------------- a table created again


def test_a_table_created_again_replaces_every_execute() -> None:
    resources = _emit(_contract(_rule("completeness", "MEMBER_ID")))
    trigger = f"{TABLE_KEY}_dmf_table"
    assert resources["terraform_data"][trigger] == {
        "input": f"${{snowflake_table.{TABLE_KEY}.show_output[0].created_on}}"
    }
    executes = _executes(resources)
    assert len(executes) == 2
    for body in executes.values():
        assert body["lifecycle"] == {"replace_triggered_by": [f"terraform_data.{trigger}"]}


def test_a_drop_of_an_association_a_new_table_lacks_or_of_a_gone_table_is_not_an_error() -> None:
    resources = _emit(_contract(_rule("completeness", "MEMBER_ID")))
    (association,) = [
        body for key, body in _executes(resources).items() if key.endswith("schedule") is False
    ]
    assert association["revert"] == (
        f"BEGIN ALTER TABLE {RELATION} DROP DATA METRIC FUNCTION "
        "SNOWFLAKE.CORE.NULL_COUNT ON (\"MEMBER_ID\"); RETURN 'dropped'; "
        "EXCEPTION WHEN STATEMENT_ERROR THEN IF (SQLCODE IN (510110, 2003)) THEN "
        "RETURN 'nothing to drop'; END IF; RAISE; END;"
    )
    assert association["depends_on"] == [f"snowflake_execute.{TABLE_KEY}_dmf_schedule"]


# ------------------------------------------------------------ what gets none, and the plan


def test_a_view_gets_none_and_the_plan_says_so() -> None:
    contract = _contract(_rule("completeness", "MEMBER_ID"), format="snowflake_view")
    contract["exposes"][0]["binding"]["location"] = {
        "database": "SHELF_DB",
        "schema": "LENDING",
        "view": "LOANS_V",
    }
    assert not _executes(_emit(contract))
    assert sq.notices(contract) == [
        "exposes[0] (loans): a view, so its quality rules are not attached as data metric "
        "functions; they run as dbt tests and in fluid test"
    ]


def test_an_iceberg_table_gets_none() -> None:
    contract = _contract(_rule("completeness", "MEMBER_ID"), format="iceberg")
    plan = sq.plan_quality(contract)
    assert not plan.tables
    assert plan.skipped == [("exposes[0] (loans)", "an Iceberg table")]


def test_the_plan_names_the_serverless_compute_and_the_empty_table() -> None:
    contract = _contract(
        _rule("completeness", "MEMBER_ID"), _rule("uniqueness", "MEMBER_ID", id="u")
    )
    (note,) = sq.notices(contract)
    assert note == (
        "exposes[0] (loans): 2 quality rule expectation(s) attached as Snowflake data metric "
        "functions, run on every change to the table (unless it has a schedule of its own) as "
        "serverless compute billed to the account. An empty table violates none of them"
    )


def test_two_exposes_of_one_table_share_one_set() -> None:
    contract = _contract(_rule("completeness", "MEMBER_ID"))
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "loans_again"
    second["contract"]["dq"]["rules"] = [_rule("uniqueness", "MEMBER_ID", id="u")]
    contract["exposes"].append(second)
    resources = _emit(contract)
    assert len(_adds(resources)) == 2
    assert len(resources["terraform_data"]) == 1


def test_two_tables_that_fold_to_one_key_are_refused() -> None:
    """``LO-ANS`` and ``LO_ANS`` fold to one resource key: the module held one of them, and the
    other had no data metric function step."""
    contract = _contract(_rule("completeness", "MEMBER_ID"))
    contract["exposes"][0]["binding"]["location"]["table"] = "LO-ANS"
    second = copy.deepcopy(contract["exposes"][0])
    second["exposeId"] = "loans_underscore"
    second["binding"]["location"]["table"] = "LO_ANS"
    contract["exposes"].append(second)
    with pytest.raises(UnsupportedBindingError, match="LO-ANS and .*LO_ANS both resolve"):
        _emit(contract)


def test_masks_and_row_filters_are_named_beside_the_checks() -> None:
    contract = _contract(_rule("completeness", "MEMBER_ID"))
    assert not any("owner role" in n for n in sq.notices(contract))
    contract["exposes"][0]["policy"] = {
        "authz": {"rowFilters": [{"principal": "role:READERS", "where": "BRANCH_ID = 1"}]}
    }
    assert any(
        "runs data metric functions as the table's owner role" in n for n in sq.notices(contract)
    )


def test_freshness_tells_when_snowflake_measures_it() -> None:
    contract = _contract(
        _rule("freshness", "RETURNED_AT", id="fresh", window="PT6H"),
        _rule("freshness", None, id="table_fresh", window="PT1H"),
    )
    notes = sq.notices(contract)
    assert any("Snowflake measures freshness when the table changes" in n for n in notes)
    assert any("checked against the table's last change (FRESHNESS ON ())" in n for n in notes)


@pytest.mark.parametrize("part", ["schema", "table"])
def test_a_location_part_written_as_a_number_is_a_table_too(part: str) -> None:
    """A YAML number in the location is read as its text, as the emitter writes it."""
    contract = _contract(_rule("completeness", "MEMBER_ID"))
    contract["exposes"][0]["binding"]["location"][part] = 2024
    resources = _emit(contract)
    assert _adds(resources) and all('"2024"' in add for add in _adds(resources))


def test_a_product_without_rules_emits_nothing_new() -> None:
    contract = _contract()
    resources = _emit(contract)
    assert not _executes(resources)
    assert "terraform_data" not in resources
    assert not sq.notices(contract)


# ------------------------------------------------------------------ apply failure hints

#: Snowflake's own words, measured on the test account (database and table names neutral).
_ANOTHER = (
    "510151 (55000): SQL compilation error: Table LOANS already has the data metric function "
    "NULL_COUNT on the same column(s). To add properties please use the ALTER [TABLE|VIEW] ... "
    "MODIFY DATA METRIC FUNCTION ... command."
)
_NOT_OWNER_ADD = (
    "003001 (42501): SQL access control error: Insufficient privileges to operate on TABLE "
    "'SHELF_DB.LENDING.LOANS'. Your primary role LIBRARIAN must have OWNERSHIP granted on TABLE "
    "SHELF_DB.LENDING.LOANS."
)
_NOT_OWNER_SCHEDULE = (
    "Uncaught exception of type 'STATEMENT_ERROR' on line 1 at position 6 : SQL access control "
    "error: Insufficient privileges to operate on table 'LOANS'."
)
_FRESHNESS_TYPE = (
    "002003 (02000): SQL compilation error: Function 'FRESHNESS$V1' does not exist or not "
    "authorized."
)


def _diagnostic(address: str, detail: str = "", summary: str = "") -> Dict[str, str]:
    return {"address": address, "summary": summary, "detail": detail}


_STEP = f"snowflake_execute.{TABLE_KEY}_dmf_null_count_0123456789ab"


@pytest.mark.parametrize(
    ("address", "detail", "words"),
    [
        (_STEP, _ANOTHER, "something else attached"),
        (_STEP, _NOT_OWNER_ADD, "OWNERSHIP of it"),
        (f"snowflake_execute.{TABLE_KEY}_dmf_schedule", _NOT_OWNER_SCHEDULE, "resources.role"),
        (f"snowflake_execute.{TABLE_KEY}_dmf_freshness_0123456789ab", _FRESHNESS_TYPE, "LTZ"),
    ],
)
def test_a_failed_step_gets_its_way_on_and_is_named(address: str, detail: str, words: str) -> None:
    hint = sq.apply_failure_hint(_diagnostic(address, detail))
    assert hint is not None and words in hint
    assert hint.startswith(f"{address}: ")


class TestTheFreshnessTypeHintIsNotHalfFollowed:
    def test_it_asks_for_the_rule_to_go_and_not_its_window(self) -> None:
        """A freshness rule without a window is not checked by ``fluid test``."""
        address = f"snowflake_execute.{TABLE_KEY}_dmf_freshness_0123456789ab"
        hint = sq.apply_failure_hint(_diagnostic(address, _FRESHNESS_TYPE))
        assert hint is not None and hint.endswith(", or remove the freshness rule")


def test_a_code_in_the_summary_alone_is_read() -> None:
    """The provider puts some codes in the summary only."""
    hint = sq.apply_failure_hint(_diagnostic(_STEP, summary=_ANOTHER))
    assert hint is not None and "something else attached" in hint


@pytest.mark.parametrize(
    ("address", "detail"),
    [
        # The same code on a resource this module does not write: no hint from here.
        (f"snowflake_table.{TABLE_KEY}", _NOT_OWNER_ADD),
        (f"snowflake_table_column_masking_policy_application.{TABLE_KEY}", _NOT_OWNER_ADD),
        (f"snowflake_execute.{TABLE_KEY}_cleanup", _NOT_OWNER_ADD),
        # A delete's diagnostic carries no address: nothing to tell it is this module's.
        ("", _ANOTHER),
        # A text not measured (the edition's), or no text: no hint.
        (f"snowflake_execute.{TABLE_KEY}_dmf_schedule", "Unsupported feature 'DATA METRIC'."),
        (f"snowflake_execute.{TABLE_KEY}_dmf_schedule", "a network error"),
    ],
)
def test_anything_else_gets_no_hint_from_here(address: str, detail: str) -> None:
    assert sq.apply_failure_hint(_diagnostic(address, detail)) is None


# ------------------------------------------------------------------------- the data-loss gate


def test_replacing_the_steps_after_a_rebuild_is_not_data_loss() -> None:
    """A table created again replaces the trigger, the schedule step and each association: the
    apply after the build must not stop on the data-loss gate for them."""
    from fluid_build.cli._apply_opentofu_engine import _data_bearing_changes

    resources = _emit(_contract(_rule("completeness", "MEMBER_ID")))
    removals = [(f"snowflake_execute.{key}", "snowflake_execute") for key in _executes(resources)]
    removals += [(f"terraform_data.{key}", "terraform_data") for key in resources["terraform_data"]]
    counted, _revoked = _data_bearing_changes(
        {"add": 3, "change": 1, "remove": len(removals)}, removals, SnowflakeIacPlugin()
    )
    assert counted["remove"] == 0


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        # A name of this module's shape on another type still counts.
        ("snowflake_table.loans_dmf_table", "snowflake_table"),
        ("snowflake_table.loans_dmf_null_count_0123456789ab", "snowflake_table"),
        ("snowflake_schema.loans_dmf_schedule", "snowflake_schema"),
        # Near misses on this module's types still count.
        ("snowflake_execute.loans_dmf_null_count_0123456789a", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_null_count_0123456789abc", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_null_count_0123456789AB", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_row_count_0123456789ab", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_schedules", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_table", "snowflake_execute"),
        ("terraform_data.loans_dmf_schedule", "terraform_data"),
        ("terraform_data.loans_dmf_table_x", "terraform_data"),
        ("terraform_data.loans_partitioning", "terraform_data"),
        ("snowflake_execute.loans_cleanup", "snowflake_execute"),
        ("module.x.snowflake_execute.loans_dmf_schedule", "snowflake_execute"),
        # The type the plan names must be the address's own.
        ("snowflake_table.loans_dmf_schedule", "snowflake_execute"),
    ],
)
def test_nothing_else_is_spared_the_gate(address: str, kind: str) -> None:
    assert SnowflakeIacPlugin().retired_definitions([(address, kind)]) == []


@pytest.mark.parametrize(
    ("address", "kind"),
    [
        ("terraform_data.loans_dmf_table", "terraform_data"),
        ("snowflake_execute.loans_dmf_schedule", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_null_count_0123456789ab", "snowflake_execute"),
        ("snowflake_execute.loans_dmf_accepted_values_0123456789ab", "snowflake_execute"),
    ],
)
def test_this_modules_steps_are_spared_each_once(address: str, kind: str) -> None:
    assert SnowflakeIacPlugin().retired_definitions([(address, kind), (address, kind)]) == [address]


class _Labelled:
    def __init__(self, label: Any) -> None:
        self.retired_definitions_label = label


_STEPS = "Snowflake data metric function steps that a rebuilt table replaces"
_BUILD = "what a removed build ran with (its artifacts, role, log group and job)"


@pytest.mark.parametrize(
    ("plugin", "kinds"),
    [
        (SnowflakeIacPlugin(), _STEPS),
        (get_iac_plugin("aws"), _BUILD),
        (object(), _BUILD),
        (_Labelled(""), _BUILD),
        (_Labelled(None), _BUILD),
        (_Labelled(3), _BUILD),
    ],
)
def test_the_steps_the_gate_spares_are_named_by_the_plugin(plugin: Any, kinds: str) -> None:
    """The plugin says what its spared removals are; without a label of its own (blank or not
    text) they are named as what a removed build ran with."""
    from fluid_build.cli._apply_opentofu_engine import _no_data_line

    addresses = [f"snowflake_execute.{TABLE_KEY}_dmf_schedule", "aws_glue_job.loans_build"]
    assert _no_data_line(plugin, addresses) == (
        f"  Not gated: 2 resource(s) that hold no data: {kinds}: " + ", ".join(addresses)
    )


def test_a_rule_left_out_moves_no_other_rules_name() -> None:
    """A rule that still names a placeholder is left out, and named; the rule after it keeps
    the expectation name it has when the placeholder is filled in."""
    filled = _contract(
        _rule("completeness", "MEMBER_ID", id="known"), _rule("completeness", "STATUS", id="known")
    )
    unfilled = copy.deepcopy(filled)
    unfilled["exposes"][0]["contract"]["dq"]["rules"][0]["selector"] = "{{ env.LIBRARY_COLUMN }}"
    names = [e.name for a in _table(filled).associations for e in a.expectations]
    assert names == ["KNOWN", "KNOWN_2"]
    table = _table(unfilled)
    assert [e.name for a in table.associations for e in a.expectations] == ["KNOWN_2"]
    assert table.unfilled == [("known", ("LIBRARY_COLUMN",))]
    assert any(
        "rule known is not attached as a data metric function (it names "
        "{{ env.LIBRARY_COLUMN }}, which is not filled in here)" in n
        for n in sq.notices(unfilled)
    )
