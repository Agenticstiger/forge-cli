# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A rule that states nothing to compare the data with is "not checked", never "passed".

A ``freshness`` rule without a ``window``, an ``anomaly_detection`` rule on ``*`` without a
``threshold`` and a ``schema`` rule on an expose with no column each counted as passed. They are
now a third result: no issue, no change of the exit code, and left out of the count of passed
rules on every report.
"""

from __future__ import annotations

import json
import logging
import random
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import duckdb
import pytest
import yaml

from fluid_build.cli import _test_results_databricks as results_table
from fluid_build.cli import test as fluid_test
from fluid_build.cli.contract_validation import ContractValidator, ValidationReport
from fluid_build.providers import quality_engine as qe
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

COLUMNS = [{"name": "id", "type": "integer"}, {"name": "seen", "type": "timestamp"}]
FRESH = {"id": "fresh", "type": "freshness", "selector": "seen", "severity": "error"}
ODD = {"id": "odd", "type": "anomaly_detection", "selector": "*", "severity": "error"}
FILLED = {"id": "filled", "type": "completeness", "selector": "id", "severity": "error"}


def _execute(rules: List[Dict[str, Any]], rows: List[tuple]) -> List[qe.QualityCheckResult]:
    con = duckdb.connect()
    con.execute("CREATE TABLE stock (id INTEGER, seen TIMESTAMP)")
    if rows:
        con.executemany("INSERT INTO stock VALUES (?, ?)", rows)
    return qe.execute_quality_checks(
        rules, "stock", lambda sql: con.execute(sql).fetchall(), "ansi", COLUMNS
    )


def _contract(*rules: Dict[str, Any], columns: Optional[list] = None) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "garden.stock",
        "name": "Stock",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "stock",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/stock.parquet"},
                },
                "contract": {
                    "schema": COLUMNS if columns is None else columns,
                    "dq": {"rules": list(rules)},
                },
            }
        ],
    }


def _report(tmp_path, monkeypatch, contract: Dict[str, Any]) -> ValidationReport:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir(exist_ok=True)
    duckdb.connect().execute(
        "COPY (SELECT 1 AS id, TIMESTAMP '2001-01-01' AS seen) TO 'out/stock.parquet'"
    )
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return ContractValidator(
        contract_path=path, track_history=False, logger=logging.getLogger(__name__)
    ).validate()


class TestTheEngine:
    @pytest.mark.parametrize("rule", [FRESH, ODD], ids=["freshness", "row-count"])
    def test_over_data_it_is_not_checked_and_raises_no_issue(self, rule):
        (result,) = _execute([rule], [(1, datetime(2001, 1, 1))])
        assert (result.passed, result.not_checked) == (False, True)
        assert qe.quality_results_to_issues([result]) == []

    @pytest.mark.parametrize("rule", [FRESH, ODD], ids=["freshness", "row-count"])
    def test_over_an_empty_table_it_still_fails(self, rule):
        (result,) = _execute([rule], [])
        assert (result.passed, result.not_checked) == (False, False)
        assert len(qe.quality_results_to_issues([result])) == 1

    @pytest.mark.parametrize(
        "rule",
        [
            {**FRESH, "window": "PT24H"},
            {**ODD, "threshold": 1},
            {**ODD, "threshold": 0},
            FILLED,
        ],
        ids=["window", "threshold", "threshold-zero", "completeness"],
    )
    def test_a_rule_that_states_a_limit_is_judged(self, rule):
        (result,) = _execute([rule], [(1, datetime(2001, 1, 1))])
        assert result.not_checked is False

    def test_generated_rules_change_only_from_passed_to_not_checked(self):
        """Every rule type over small tables, with and without the limit: the only results that
        differ from a run without ``rule_not_checked`` are passes of a rule that states none."""
        pick = random.Random(7)
        types = sorted(qe._IMPLEMENTED_RULE_TYPES | qe._UNIMPLEMENTED_RULE_TYPES)
        changed = set()
        for case in range(600):
            rows = [
                (
                    pick.choice([None, 1, 2, 3]),
                    pick.choice([None, datetime(2001, 1, 1), datetime(2090, 1, 1)]),
                )
                for _ in range(pick.randrange(4))
            ]
            rule = {
                "id": f"r{case}",
                "type": pick.choice(types),
                "selector": pick.choice(["id", "seen", "*", "id,seen", "gone", ""]),
                "severity": pick.choice(["error", "warn", "info"]),
            }
            for key, values in (
                ("threshold", [0, 1, 0.5]),
                ("operator", [">=", "<=", "==", "!="]),
                ("window", ["PT1H", "soon", ""]),
                ("validValues", [["1", "2"]]),
            ):
                if pick.random() < 0.3:
                    rule[key] = pick.choice(values)
            (now,) = _execute([rule], rows)
            with patch.object(qe, "rule_not_checked", lambda *_: None):
                (before,) = _execute([rule], rows)
            if now.not_checked:
                assert before.passed and not now.passed, rule
                assert qe.rule_not_checked(rule) is not None, rule
                changed.add(rule["type"])
            else:
                assert (now.passed, now.severity) == (before.passed, before.severity), rule
                assert not (now.passed and qe.rule_not_checked(rule)), rule
        assert changed == {"freshness", "anomaly_detection"}


class TestTheReports:
    def test_it_is_counted_neither_passed_nor_failed(self, tmp_path, monkeypatch):
        report = _report(tmp_path, monkeypatch, _contract(FRESH, ODD, FILLED))
        assert (report.checks_passed, report.checks_failed, report.checks_not_checked) == (1, 0, 2)
        assert report.is_valid() and not report.get_warnings()
        (row,) = [r for r in fluid_test._build_check_rows(report) if r[1] == "Quality tests"]
        assert row[0] == fluid_test._PASS
        assert row[2] == "1 rule(s) passed, 2 not checked (fresh, odd)"
        assert fluid_test._rules_line(report.checks) == "1 passed, 2 not checked"

    def test_nothing_passed_is_no_green_row(self, tmp_path, monkeypatch):
        report = _report(tmp_path, monkeypatch, _contract(FRESH, ODD))
        (row,) = [r for r in fluid_test._build_check_rows(report) if r[1] == "Quality tests"]
        assert row[0] == fluid_test._SKIP

    def test_json_and_junit(self, tmp_path, monkeypatch, capsys):
        report = _report(tmp_path, monkeypatch, _contract(FRESH, FILLED))
        capsys.readouterr()
        fluid_test._output_json(report)
        data = json.loads(capsys.readouterr().out)
        assert data["summary"]["checks_passed"] == 1
        assert data["summary"]["checks_not_checked"] == 1
        fresh, filled = data["checks"]
        assert (fresh["passed"], fresh["not_checked"]) == (False, True)
        assert filled["passed"] is True and "not_checked" not in filled

        fluid_test._output_junit(report, str(tmp_path / "junit.xml"))
        suite = ET.parse(tmp_path / "junit.xml").getroot()
        assert (suite.get("failures"), suite.get("skipped")) == ("0", "1")
        assert suite.find("testcase[@name='stock.fresh']/skipped") is not None

    def test_a_run_with_every_rule_checked_has_no_new_field(self, tmp_path, monkeypatch, capsys):
        report = _report(tmp_path, monkeypatch, _contract(FILLED))
        capsys.readouterr()
        fluid_test._output_json(report)
        assert "not_checked" not in capsys.readouterr().out
        assert fluid_test._rules_line(report.checks) == "1/1 passed"

    def test_the_results_table_gets_no_row_a_dashboard_would_count(self, tmp_path, monkeypatch):
        contract = _contract(FRESH, FILLED)
        report = _report(tmp_path, monkeypatch, contract)
        report.validation_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
        rows = results_table.results_rows(report, contract, run_id="r", fluid_version="0")
        assert [r["rule_id"] for r in rows if r["rule_type"] != "structure"] == ["filled"]
        assert all(r["passed"] for r in rows)

    def test_a_provider_that_reports_failures_only(self):
        """No issue for a rule reads as passed there, so the rule is asked as well."""
        validator = ContractValidator.__new__(ContractValidator)
        validator.report = ValidationReport("c", "p", "1", datetime(2026, 1, 1), 0.0)
        validator._record_quality_outcomes("stock", [FRESH, ODD, FILLED], [])
        assert [(c.passed, c.not_checked) for c in validator.report.checks] == [
            (False, True),
            (False, True),
            (True, False),
        ]
        assert validator.report.checks_passed == 1

    @pytest.mark.parametrize("columns", [[], COLUMNS], ids=["no-column", "columns"])
    def test_a_schema_rule_with_no_column_compares_nothing(self, tmp_path, monkeypatch, columns):
        rule = {"id": "shape", "type": "schema", "selector": "*", "severity": "error"}
        report = _report(tmp_path, monkeypatch, _contract(rule, columns=columns))
        (check,) = report.checks
        assert (check.passed, check.not_checked) == (bool(columns), not columns)


class TestValidate:
    @pytest.mark.parametrize("severity", ["critical", "error", "warn", "info"])
    def test_the_rule_is_named_in_a_note_never_a_warning(self, severity):
        contract = _contract({**FRESH, "severity": severity}, {**ODD, "severity": severity})
        result = FluidSchemaManager().validate_contract(contract, offline_only=True)
        notes = [n for n in result.notes if "not checked" in n]
        assert len(notes) == 2
        assert not [w for w in result.warnings if "not checked" in w]

    def test_a_rule_that_states_a_limit_has_no_note(self):
        contract = _contract({**FRESH, "window": "PT24H"}, {**ODD, "threshold": 1}, FILLED)
        result = FluidSchemaManager().validate_contract(contract, offline_only=True)
        assert not [n for n in result.notes if "not checked" in n]


HINT = 'Write it in quotes, such as "NO"'


class TestABooleanWhereATextIsWanted:
    @pytest.mark.parametrize(
        "schema",
        [
            {"type": "string"},
            {"type": ["string", "null"]},
            {"const": "on"},
            {"enum": ["NO", "SE"]},
            {"anyOf": [{"type": "string"}, {"type": "object"}]},
        ],
        ids=["type", "type-list", "const", "enum", "any-of"],
    )
    def test_the_message_says_to_quote_it(self, schema):
        from jsonschema import Draft202012Validator

        from fluid_build.schema_manager import format_schema_error

        (error,) = Draft202012Validator(schema).iter_errors(False)
        assert format_schema_error(error) == f"{error.message}. {HINT}"

    @pytest.mark.parametrize(
        "schema,value",
        [({"type": "integer"}, False), ({"type": "string"}, 4), ({"enum": [1, 2]}, True)],
    )
    def test_other_messages_stay(self, schema, value):
        from jsonschema import Draft202012Validator

        from fluid_build.schema_manager import format_schema_error

        (error,) = Draft202012Validator(schema).iter_errors(value)
        assert format_schema_error(error) == error.message

    def test_validate_of_an_unquoted_country_code(self):
        contract = _contract()
        contract["sovereignty"] = {"jurisdiction": False}
        result = FluidSchemaManager().validate_contract(contract, offline_only=True)
        assert any(HINT in e for e in result.errors)
