# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every consumer that lists the dq rule types, with a row for ``type: condition``: the typed
quality engine and its callers skip it (a rule is reported once, never as an unknown type), the
ODCS export writes it once as a sql rule and the typed mapper leaves it, the dbt bridge writes one
test and the typed dbt mapping none, the SodaCL exporter lists it as not mapped, the Databricks
lowerings that have no check for it say so, and a stream refuses it."""

from __future__ import annotations

import copy
import logging
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.exporters.dbt_tests import render_project_tests
from fluid_build.providers.odcs import validation
from fluid_build.providers.odcs.mappers.data_rules import is_generated
from fluid_build.providers.odcs.provider import OdcsProvider
from fluid_build.providers.quality_engine import execute_quality_checks, rule_not_executed

from ._condition_support import (
    BOOKINGS,
    ONE_CURRENT,
    OVERLAP,
    REFUND,
    VERSIONS,
    library,
    rules_of,
)

pytestmark = pytest.mark.unit


# -- the typed dq engine ------------------------------------------------------------------------


def test_the_typed_engine_skips_a_condition_and_runs_the_rest() -> None:
    seen: List[str] = []

    def execute(sql: str) -> List[tuple]:
        seen.append(sql)
        return [(10, 0)]

    rules = [
        copy.deepcopy(OVERLAP),
        {"id": "ids_set", "type": "completeness", "severity": "warn", "selector": "booking_id"},
    ]
    results = execute_quality_checks(rules, '"room_bookings"', execute)
    assert [r.rule_id for r in results] == ["ids_set"]
    assert all("OVER" not in sql for sql in seen)


def test_a_contract_of_conditions_only_reaches_the_engine_with_nothing() -> None:
    assert (
        execute_quality_checks([copy.deepcopy(OVERLAP), copy.deepcopy(REFUND)], "t", lambda s: [])
        == []
    )


def test_a_condition_is_not_a_rule_the_engine_reports_as_not_executed() -> None:
    assert rule_not_executed(copy.deepcopy(OVERLAP), []) is None
    assert rule_not_executed(copy.deepcopy(REFUND), []) is None


def test_validate_does_not_warn_that_a_condition_is_not_executed() -> None:
    from fluid_build.schema_manager import FluidSchemaManager

    result = FluidSchemaManager().validate_contract(
        library(), schema_version="0.7.7", offline_only=True
    )
    assert result.is_valid, result.errors
    assert not any("not executed" in w for w in result.warnings + result.notes)


# -- ODCS ---------------------------------------------------------------------------------------


def _odcs(contract: Dict[str, Any], expose_id: str = BOOKINGS) -> Dict[str, Any]:
    return OdcsProvider().render(copy.deepcopy(contract), fmt=None, expose_id=expose_id)


def _quality(odcs: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for obj in odcs["schema"]:
        out += obj.get("quality") or []
        for prop in obj.get("properties") or []:
            out += prop.get("quality") or []
    return out


def test_a_condition_is_exported_once_as_a_marked_sql_rule(
    caplog: pytest.LogCaptureFixture,
) -> None:
    contract = library("snowflake")
    rules_of(contract)[1].update(threshold=0.995, severity="warn")
    with caplog.at_level(logging.WARNING):
        odcs = _odcs(contract)
    rules = [q for q in _quality(odcs) if q.get("name") in (OVERLAP["id"], REFUND["id"])]
    assert sorted(r["name"] for r in rules) == [OVERLAP["id"], REFUND["id"]]
    for rule in rules:
        assert rule["type"] == "sql" and is_generated(rule)
    overlap = next(r for r in rules if r["name"] == OVERLAP["id"])
    assert overlap["mustBeLessOrEqualTo"] == 0 and overlap["unit"] == "percent"
    assert overlap["severity"] == "error" and "OVER (PARTITION BY" in overlap["query"]
    assert "FROM (SELECT" in overlap["query"] and "${table}" in overlap["query"]
    refund = next(r for r in rules if r["name"] == REFUND["id"])
    assert refund["mustBeLessOrEqualTo"] == 0.5 and refund["severity"] == "warning"
    assert not [r for r in caplog.records if "no ODCS v3.1.0 quality form" in r.getMessage()]


_ODCS_BANDS = {
    "mustBe": lambda value, bound: value == bound,
    "mustBeLessThan": lambda value, bound: value < bound,
    "mustBeLessOrEqualTo": lambda value, bound: value <= bound,
    "mustBeGreaterThan": lambda value, bound: value > bound,
    "mustBeGreaterOrEqualTo": lambda value, bound: value >= bound,
}


@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "=="])
@pytest.mark.parametrize("threshold", [0, 0.5, 0.995, 1.0])
def test_an_odcs_reader_judges_a_table_with_no_covered_row_as_the_rule_does(
    operator: str, threshold: float
) -> None:
    """The exported query's value, compared with the exported bound, is the verdict
    ``fluid test`` reaches: a rule that covers no row holds, whatever its share."""
    from decimal import Decimal

    from fluid_build import fluid_sql as fs

    from ._condition_support import duck

    rule = {**copy.deepcopy(REFUND), "operator": operator, "threshold": threshold}
    contract = library(rules={BOOKINGS: [rule]})
    [exported] = [q for q in _quality(_odcs(contract)) if q["name"] == rule["id"]]
    bound_key = next(k for k in _ODCS_BANDS if k in exported)
    query = exported["query"].replace("${table}", '"room_bookings"')
    good = {"booking_id": "b1", "booked_minutes": 5, "refunded_minutes": 0, "refund_class": "NONE"}
    for rows in (
        [],
        [good],
        [{**good, "refunded_minutes": 9}],
        [good, {**good, "booking_id": "b2"}],
    ):
        con = duck(bookings=rows)
        value = Decimal(str(con.execute(query).fetchone()[0]))
        reader = _ODCS_BANDS[bound_key](value, Decimal(repr(exported[bound_key])))
        judged = fs.judge_rules(con, contract, dialect="duckdb")[rule["id"]]["holds"]
        assert reader is judged, (len(rows), value)


def test_the_odcs_description_of_a_rule_with_a_when_has_no_double_punctuation() -> None:
    rule = {
        **copy.deepcopy(ONE_CURRENT),
        "description": "At most one approved current version of a document per key.",
    }
    contract = library(rules={VERSIONS: [rule]})
    [exported] = [q for q in _quality(_odcs(contract, VERSIONS)) if q["name"] == rule["id"]]
    assert exported["description"].startswith(
        "At most one approved current version of a document per key, "
        "on rows where status = 'APPROVED' AND is_current. "
    )
    assert ".," not in exported["description"] and ".." not in exported["description"]


def test_the_odcs_description_of_a_condition_says_what_an_empty_table_returns() -> None:
    """One sentence: the query of a table with no covered row returns a value that meets the
    band, which can lie outside 0 to 100."""
    sentence = (
        "A table with no covered row returns a value that meets the band exactly as fluid test "
        "does, which can lie outside 0 to 100 (for example -1 or the bound plus 1)."
    )
    contract = library()
    rules = {q["name"]: q for q in _quality(_odcs(contract))}
    assert rules[OVERLAP["id"]]["description"].endswith(sentence)
    assert rules[REFUND["id"]]["description"].endswith(sentence)
    # the rule with a when, too
    versions = {q["name"]: q for q in _quality(_odcs(contract, VERSIONS))}
    assert versions[ONE_CURRENT["id"]]["description"].endswith(sentence)


def test_the_typed_odcs_mapper_has_no_quality_form_for_a_condition_and_does_not_say_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        _odcs(library("snowflake"))
    messages = [r.getMessage() for r in caplog.records]
    assert not any("condition" in m and "no ODCS" in m for m in messages)


def test_the_export_validates_against_the_odcs_schema() -> None:
    odcs = _odcs(library("snowflake"))
    assert validation.collect_errors(odcs, validation.load_schema()) == []


def test_a_condition_with_no_exact_sql_is_a_text_rule() -> None:
    contract = library("aws")
    contract["exposes"][0]["binding"]["format"] = "s3_object"
    rules = {q.get("name"): q for q in _quality(_odcs(contract))}
    assert rules[OVERLAP["id"]]["type"] == "text"
    assert "Not executable here" in rules[OVERLAP["id"]]["description"]


def test_a_condition_survives_an_odcs_round_trip() -> None:
    contract = library("snowflake")
    provider = OdcsProvider()
    back = provider.import_contract(copy.deepcopy(_odcs(contract)))
    bookings = next(e for e in back["exposes"] if e["exposeId"] == BOOKINGS)
    ids = {r["id"] for r in bookings["contract"]["dq"]["rules"]}
    assert {OVERLAP["id"], REFUND["id"]} <= ids
    imported = next(r for r in bookings["contract"]["dq"]["rules"] if r["id"] == OVERLAP["id"])
    assert imported == OVERLAP


# -- dbt ------------------------------------------------------------------------------------------


def test_the_dbt_bridge_writes_one_fluid_rule_test_for_each_condition() -> None:
    rendered = render_project_tests(library())
    assert rendered.uses_fluid_rule is True and rendered.skipped == []
    doc = yaml.safe_load(rendered.yaml)
    tests = {m["name"]: m.get("tests") or m.get("data_tests") or [] for m in doc["models"]}
    names = {
        t["fluid_rule"]["name"] for model in tests.values() for t in model if "fluid_rule" in t
    }
    assert names == {
        "fluid_bookings_do_not_overlap",
        "fluid_refund_within_booking",
        "fluid_one_approved_current_per_key",
    }
    assert len(tests[BOOKINGS]) == 2 and len(tests[VERSIONS]) == 1


def test_the_dbt_test_carries_the_window_sql_per_adapter_and_the_dq_severity_word() -> None:
    contract = library()
    rules_of(contract)[0]["severity"] = "warn"
    rules_of(contract)[1]["severity"] = "critical"
    doc = yaml.safe_load(render_project_tests(contract).yaml)
    model = next(m for m in doc["models"] if m["name"] == BOOKINGS)
    bodies = {t["fluid_rule"]["name"]: t["fluid_rule"] for t in model.get("tests", [])}
    overlap = bodies["fluid_bookings_do_not_overlap"]
    assert overlap["config"] == {"severity": "warn"}
    assert bodies["fluid_refund_within_booking"]["config"] == {"severity": "error"}
    assert set(overlap["sql"]) >= {"duckdb", "bigquery", "databricks", "snowflake", "postgres"}
    assert "OVER (PARTITION BY" in overlap["sql"]["duckdb"]


def test_the_typed_dbt_mapping_writes_no_second_test_and_no_sentinel() -> None:
    text = render_project_tests(library()).yaml
    assert "unmapped_condition" not in text and "fluid_unmapped" not in text
    doc = yaml.safe_load(text)
    for model in doc["models"]:
        for column in model.get("columns", []):
            assert column["name"], "a column entry for the empty selector"
            assert not (column.get("tests") or column.get("data_tests"))


def test_the_engine_dbt_path_leaves_a_condition_out() -> None:
    from fluid_build.engines.dbt import _test_mapping as tm

    by_column, model_tests = tm.partition_rules([copy.deepcopy(OVERLAP), copy.deepcopy(REFUND)])
    assert by_column == {} and model_tests == []


def test_the_typed_rules_beside_a_condition_are_still_mapped() -> None:
    contract = library()
    rules_of(contract).append(
        {"id": "ids_set", "type": "completeness", "severity": "warn", "selector": "booking_id"}
    )
    doc = yaml.safe_load(render_project_tests(contract).yaml)
    model = next(m for m in doc["models"] if m["name"] == BOOKINGS)
    column = next(c for c in model["columns"] if c["name"] == "booking_id")
    assert {"not_null": {"config": {"severity": "warn"}}} in (
        column.get("tests") or column.get("data_tests")
    )


# -- SodaCL -------------------------------------------------------------------------------------


def test_the_sodacl_exporter_lists_a_condition_as_not_mapped() -> None:
    from fluid_build.exporters.sodacl import render_sodacl_document

    rendering = render_sodacl_document(library())
    assert {(u.rule_id, u.rule_type) for u in rendering.unmapped} == {
        (OVERLAP["id"], "condition"),
        (REFUND["id"], "condition"),
        (ONE_CURRENT["id"], "condition"),
    }
    assert rendering.mapped == [] and rendering.has_checks is False


# -- the Databricks lowerings of dq rules -----------------------------------------------------------


def test_the_check_reader_refuses_a_condition_and_names_where_it_runs() -> None:
    from fluid_build.util.dq_checks import has_rules, read_rules

    contract = library("databricks")
    exposes = [contract["exposes"][0]]
    assert has_rules(exposes) is True
    read = read_rules(contract, exposes)
    assert read.checks == []
    assert {r.rule_id for r in read.refusals} == {OVERLAP["id"], REFUND["id"]}
    assert all(r.rule_type == "condition" and not r.needs_history for r in read.refusals)
    assert "fluid test" in read.refusals[0].fix and "dbt test" in read.refusals[0].fix


def test_the_monitoring_lowering_reads_no_condition() -> None:
    from fluid_build.iac.providers.databricks_quality import monitoring_request

    expose = library("databricks")["exposes"][0]
    assert monitoring_request(expose) == ()


# -- streams ----------------------------------------------------------------------------------------


def test_a_stream_refuses_a_condition_rather_than_leaving_it_unenforced() -> None:
    from fluid_build.streaming import rules as stream_rules

    declared = stream_rules.DeclaredRule(
        "exposes[0].contract.dq.rules[0]", "condition", "error", "dq", copy.deepcopy(REFUND), None
    )
    from fluid_build.streaming import flink_sql

    with pytest.raises(flink_sql.Unsupported):
        stream_rules._dq_predicate(declared.item, flink_sql.column_model([]), [])


# -- one reading of the type ---------------------------------------------------------------------

#: A type the schema refuses, spelled as the compiler reads it (it strips and lower-cases).
_TYPE_SPELLINGS = ["Condition", " condition ", "CONDITION", "\tCondition\n"]


def _respelled(rule: Dict[str, Any], spelling: str) -> Dict[str, Any]:
    return {**copy.deepcopy(rule), "type": spelling}


@pytest.mark.parametrize("spelling", _TYPE_SPELLINGS)
def test_every_consumer_reads_a_respelled_condition_type_as_a_condition(
    spelling: str, caplog: pytest.LogCaptureFixture
) -> None:
    from fluid_build.engines.dbt import _test_mapping as tm
    from fluid_build.exporters.sodacl import render_sodacl_document
    from fluid_build.util.dq_checks import read_rules

    rule = _respelled(REFUND, spelling)
    # the typed engine and its not-executed note
    assert execute_quality_checks([rule], "t", lambda s: []) == []
    assert rule_not_executed(rule, []) is None
    # the typed dbt mapping
    assert tm.partition_rules([rule]) == ({}, [])
    # the ODCS export: one sql rule, and the typed mapper says nothing about it
    contract = library("snowflake", rules={BOOKINGS: [rule]})
    with caplog.at_level(logging.WARNING):
        odcs = _odcs(contract)
    named = [q for q in _quality(odcs) if q.get("name") == rule["id"]]
    assert [q["type"] for q in named] == ["sql"]
    assert not [r for r in caplog.records if "no ODCS v3.1.0 quality form" in r.getMessage()]
    # SodaCL
    rendering = render_sodacl_document(library(rules={BOOKINGS: [rule]}))
    assert [(u.rule_id, u.rule_type) for u in rendering.unmapped] == [(rule["id"], "condition")]
    # the check reader
    databricks = library("databricks", rules={BOOKINGS: [rule]})
    read = read_rules(databricks, [databricks["exposes"][0]])
    assert [(r.rule_id, r.rule_type) for r in read.refusals] == [(rule["id"], "condition")]
