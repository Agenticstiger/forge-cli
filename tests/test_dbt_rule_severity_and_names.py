# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A rule's severity and its column name on the way into a dbt test, on both writers.

The exporter (``exporters/dbt_tests.py``) and the engine's schema writer
(``engines/dbt/schema_yml.py``) share ``_test_mapping``, so each case runs on both.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.exporters.dbt_tests import render_dbt_tests
from tests.test_dbt_rule_test_identity import _engine as engine
from tests.test_dbt_rule_test_identity import _exported as exported

pytestmark = pytest.mark.unit

COLUMNS: List[Dict[str, Any]] = [
    {"name": "member_id", "type": "INTEGER"},
    {"name": "plan", "type": "STRING"},
    {"name": "joined_at", "type": "TIMESTAMP"},
]
WARN = {"severity": "warn"}


def _on(writer: Any) -> Any:
    """``writer`` on this file's columns unless the case names its own."""
    return lambda rules, columns=COLUMNS: writer(rules, columns)


SURFACES = pytest.mark.parametrize(
    "surface", [_on(exported), _on(engine)], ids=["exporter", "engine"]
)


def _rule(kind: str, selector: str, severity: str = "error", **fields: Any) -> Dict[str, Any]:
    return dict(fields, id=f"{kind}_1", type=kind, selector=selector, severity=severity)


@SURFACES
@pytest.mark.parametrize("severity", ["warn", "info"])
@pytest.mark.parametrize(
    "rule, body",
    [
        (_rule("completeness", "plan"), {"not_null": {}}),
        (_rule("uniqueness", "plan"), {"unique": {}}),
        (
            _rule("valid_values", "plan", values=["day", "year"]),
            {"accepted_values": {"values": ["day", "year"]}},
        ),
        (
            _rule("accuracy", "member_id", threshold=0, operator=">="),
            {"dbt_utils.expression_is_true": {"expression": ">= 0"}},
        ),
    ],
    ids=["completeness", "uniqueness", "valid_values", "accuracy"],
)
def test_a_rule_that_warns_gives_a_test_that_warns(
    surface: Any, severity: str, rule: Dict[str, Any], body: Dict[str, Any]
) -> None:
    by_column, _ = surface([{**rule, "severity": severity}])

    ((name, arguments),) = body.items()
    assert by_column[rule["selector"]] == [{name: {**arguments, "config": WARN}}]


@SURFACES
def test_a_model_level_rule_that_warns_gives_a_test_that_warns(surface: Any) -> None:
    rules = [
        _rule("freshness", "joined_at", "warn", window="PT6H"),
        _rule("anomaly_detection", "*", "warn", threshold=5),
        _rule("uniqueness", "member_id,plan", "warn"),
    ]

    _, model_tests = surface(rules)

    assert len(model_tests) == 3
    assert [next(iter(t.values()))["config"] for t in model_tests] == [WARN] * 3


@SURFACES
@pytest.mark.parametrize("severity", ["error", "critical"])
def test_a_rule_that_fails_keeps_the_level_dbt_has_by_default(surface: Any, severity: str) -> None:
    by_column, model_tests = surface(
        [
            _rule("completeness", "plan", severity),
            _rule("freshness", "joined_at", severity, window="PT6H"),
        ]
    )

    assert by_column["plan"] == ["not_null"]
    assert model_tests == [
        {"dbt_utils.recency": {"field": "joined_at", "datepart": "hour", "interval": 6}}
    ]


@SURFACES
def test_a_rule_with_no_dbt_test_fails_whatever_its_severity(surface: Any) -> None:
    by_column, _ = surface([_rule("valid_values", "plan", "warn")])

    assert by_column["plan"] == ["fluid_valid_values_plan"]


@SURFACES
@pytest.mark.parametrize("order", [("warn", "error"), ("error", "warn")])
def test_of_two_rules_with_one_test_the_stricter_level_stays(surface: Any, order: tuple) -> None:
    by_column, _ = surface([_rule("completeness", "plan", severity) for severity in order])

    assert by_column["plan"] == ["not_null"]


@SURFACES
def test_a_rule_that_warns_does_not_soften_a_required_column(surface: Any) -> None:
    columns = [{"name": "plan", "type": "STRING", "required": True}]

    by_column, _ = surface([_rule("completeness", "plan", "warn")], columns)

    assert by_column["plan"] == ["not_null"]


@SURFACES
def test_a_rule_that_warns_does_not_replace_the_columns_own_value_list(surface: Any) -> None:
    columns = [{"name": "plan", "type": "STRING", "enum": ["day", "month", "year"]}]

    by_column, _ = surface([_rule("valid_values", "plan", "warn", values=["day"])], columns)

    assert by_column["plan"] == [
        {"accepted_values": {"values": ["day"], "config": WARN}},
        {"accepted_values": {"values": ["day", "month", "year"]}},
    ]


def test_a_placeholder_exemption_keeps_the_rules_severity() -> None:
    columns = [{"name": "plan", "type": "STRING", "placeholders": {"values": ["n/a"]}}]

    by_column, _ = exported([_rule("valid_values", "plan", "warn", values=["day"])], columns)

    config = by_column["plan"][0]["accepted_values"]["config"]
    assert config["severity"] == "warn"
    assert "n/a" in config["where"]


UNSAFE = [
    "first name",
    # Quoted, it is a column on DuckDB and a text that is never NULL on BigQuery.
    '"first name"',
    "`first name`",
    'plan"',
    "plan'",
    "plan`",
    "plan) or (1=1",
    "plan;",
    "plan--",
    "1plan",
    "plan.",
    "{{ plan }}",
    "plan\nx",
    "a-b",
]


@SURFACES
@pytest.mark.parametrize("name", UNSAFE)
@pytest.mark.parametrize(
    "kind, fields",
    [
        ("completeness", {}),
        ("uniqueness", {}),
        ("valid_values", {"values": ["day"]}),
        ("accuracy", {"threshold": 0}),
        ("freshness", {"window": "PT6H"}),
    ],
)
def test_a_name_that_is_not_a_plain_column_never_reaches_a_test(
    surface: Any, name: str, kind: str, fields: Dict[str, Any]
) -> None:
    by_column, model_tests = surface([_rule(kind, name, **fields)])

    assert model_tests == [f"fluid_{kind}_column_name_{kind}_1"]
    assert set(by_column) == {c["name"] for c in COLUMNS}
    assert not any(by_column.values())


@SURFACES
@pytest.mark.parametrize("name", ["plan", "_plan", "Plan2", "größe", "sys$id", "address.city"])
def test_a_plain_column_name_is_kept_as_written(surface: Any, name: str) -> None:
    by_column, model_tests = surface([_rule("completeness", name)])

    assert by_column[name] == ["not_null"]
    assert model_tests == []


@SURFACES
def test_a_list_of_columns_gives_each_column_its_test(surface: Any) -> None:
    by_column, model_tests = surface(
        [
            _rule("completeness", "member_id, plan"),
            _rule("valid_values", "plan,tier", values=["day"]),
        ]
    )

    accepted = {"accepted_values": {"values": ["day"]}}
    assert by_column["member_id"] == ["not_null"]
    assert by_column["plan"] == ["not_null", accepted]
    assert by_column["tier"] == [accepted]
    assert not [name for name in by_column if "," in name]
    assert model_tests == []


@SURFACES
def test_one_unsafe_name_in_a_list_refuses_the_whole_rule(surface: Any) -> None:
    by_column, model_tests = surface([_rule("completeness", "plan,first name")])

    assert by_column["plan"] == []
    assert model_tests == ["fluid_completeness_column_name_completeness_1"]


@SURFACES
def test_a_list_with_no_name_in_it_is_refused(surface: Any) -> None:
    _, model_tests = surface([_rule("completeness", ",")])

    assert model_tests == ["fluid_completeness_column_name_completeness_1"]


@SURFACES
def test_a_table_wide_freshness_rule_checks_the_column_it_falls_back_to(surface: Any) -> None:
    columns = [{"name": "joined at", "type": "TIMESTAMP"}]

    _, model_tests = surface([_rule("freshness", "*", window="PT6H")], columns)

    assert model_tests == ["fluid_freshness_column_name_freshness_1"]


def test_merge_tests_keeps_a_softer_rule_test_beside_the_constraint_it_differs_from() -> None:
    soft = {"t": {"x": 1, "config": WARN}}

    assert tm.merge_tests([soft], [{"t": {"x": 2}}]) == [soft, {"t": {"x": 2}}]
    assert tm.merge_tests([soft], [{"t": {"x": 1}}]) == [{"t": {"x": 1}}]


#: Rules with no severity, ``error`` and ``critical``, over every kind of dbt test.
_NOTHING_WARNS = """
fluidVersion: "0.7.6"
kind: DataProduct
id: garden.beds
name: beds
exposes:
  - exposeId: beds
    kind: table
    binding: {platform: local, format: parquet, location: {path: beds.parquet}}
    contract:
      schema:
        - {name: bed_id, type: integer, required: true, unique: true}
        - {name: zone, type: string, validationRules: [{type: enum, constraint: "herb, fruit"}]}
        - {name: area_m2, type: number, validationRules: [{type: range, constraint: ">= 0"}]}
        - {name: watered_at, type: timestamp}
      dq:
        rules:
          - {id: zone_filled, type: completeness, selector: zone}
          - {id: watered_filled, type: completeness, selector: watered_at, severity: error, threshold: 1.0}
          - {id: zone_known, type: valid_values, selector: zone, severity: critical, description: "zone valid values: herb."}
          - {id: area_positive, type: accuracy, selector: area_m2, operator: ">", threshold: 0, severity: error}
          - {id: watered_daily, type: freshness, selector: watered_at, window: P1D, severity: critical}
          - {id: some_beds, type: anomaly_detection, selector: "*", threshold: 3, severity: error}
          - {id: one_bed, type: uniqueness, selector: "bed_id,zone"}
          - {id: shape, type: schema, selector: "*", severity: error}
"""

#: What 0.54.0 wrote for it, below the two comment lines.
_WRITTEN_BEFORE = """\
version: 2
models:
- name: beds
  description: ''
  tests:
  - dbt_utils.recency:
      field: watered_at
      datepart: day
      interval: 1
  - dbt_expectations.expect_table_row_count_to_be_between:
      min_value: 3
  - fluid_unique_combination:
      key_columns:
      - bed_id
      - zone
  - fluid_schema_table_level_shape
  columns:
  - name: bed_id
    tests:
    - not_null
    - unique
  - name: zone
    tests:
    - not_null
    - accepted_values:
        values:
        - herb
  - name: area_m2
    tests:
    - dbt_utils.expression_is_true:
        expression: '> 0'
    - dbt_expectations.expect_column_values_to_be_between:
        min_value: 0
  - name: watered_at
    tests:
    - not_null
"""


def test_a_contract_where_nothing_warns_is_written_byte_for_byte_as_before() -> None:
    text = render_dbt_tests(yaml.safe_load(_NOTHING_WARNS))

    assert text.split("\n", 2)[2] == _WRITTEN_BEFORE
