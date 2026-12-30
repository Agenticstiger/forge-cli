# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An ``anomaly_detection`` rule that names a ``window`` is reported as not executed.

A volume check ("hold a load whose row count moves more than 20 percent from its 30-day average")
is written as ``anomaly_detection`` over ``*`` with a ``window``. ``fluid test`` ran it as
``COUNT(*) > 0``, or against a fixed ``threshold``, and never read the window, so the rule passed
on any non-empty table and said "Anomaly detection OK". A window means the load is judged against
earlier loads, and forge keeps no record of them: the rule is now ``passed=False`` with
``actual="not executed"`` at its own severity, ``fluid validate`` says so (a warning for a blocking
severity, so ``--strict`` and ``fluid ship`` stop, a note otherwise), and the Soda engine lists it
as unmapped. A rule without a window reads as before.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import duckdb
import pytest
import yaml

from fluid_build.build_runners.soda.runner import SodaResult
from fluid_build.cli.test import _run_soda_engine
from fluid_build.engines.dbt import _test_mapping as dbt_mapping
from fluid_build.exporters.sodacl import render_sodacl_document
from fluid_build.providers import quality_engine as qe
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

SCHEMA = [
    {"name": "run_row_id", "type": "string"},
    {"name": "loans", "type": "integer"},
]

# The reporter's rule, in library names.
VOLUME = {
    "id": "runs_volume",
    "type": "anomaly_detection",
    "selector": "*",
    "window": "P30D",
    "severity": "error",
    "description": "A load whose row count moves more than 20 percent from its 30-day average "
    "is held.",
}


def _run(rules: List[Dict[str, Any]], rows: int = 100) -> List[qe.QualityCheckResult]:
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE runs AS SELECT 'run-' || i AS run_row_id, i AS loans FROM range(?) t(i)",
        [rows],
    )
    return qe.execute_quality_checks(
        rules, '"runs"', lambda sql: con.execute(sql).fetchall(), "ansi", SCHEMA
    )


def _one(rule: Dict[str, Any], **kw: Any) -> qe.QualityCheckResult:
    (result,) = _run([rule], **kw)
    return result


# ── fluid test ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("rows", [100, 100_000])
def test_the_reporters_volume_rule_is_not_executed_whatever_the_row_count(rows: int):
    result = _one(VOLUME, rows=rows)
    assert result.passed is False
    assert result.actual == "not executed"
    assert result.severity == "error"
    assert "P30D" in result.message and "earlier loads" in result.message
    assert "Anomaly detection OK" not in result.message
    assert "P30D" in result.expected


@pytest.mark.parametrize(
    "rule",
    [
        {**VOLUME, "threshold": 50, "operator": ">="},
        {**VOLUME, "selector": "loans", "threshold": 0, "operator": ">="},
        {**VOLUME, "severity": "warn"},
    ],
    ids=["star-with-threshold", "numeric-column", "warn-severity"],
)
def test_any_anomaly_rule_that_names_a_window_is_not_executed_at_its_severity(
    rule: Dict[str, Any],
):
    result = _one(rule)
    assert (result.passed, result.actual) == (False, "not executed")
    assert result.severity == rule["severity"]
    assert "remove window" in result.message.lower()


def test_a_rule_without_a_window_reads_as_before():
    count, bound, positive = _run(
        [
            {"id": "a", "type": "anomaly_detection", "selector": "*", "threshold": 50},
            {"id": "b", "type": "anomaly_detection", "selector": "loans", "threshold": 0},
            {"id": "c", "type": "anomaly_detection", "selector": "*"},
        ]
    )
    assert count.passed and count.actual == "100" and count.expected == ">= 50"
    assert bound.passed and bound.rule_type == "anomaly_detection"
    # Without a threshold nothing is asked of a table that has rows.
    assert positive.not_checked and not positive.passed and positive.actual == "100"


@pytest.mark.parametrize("window", [None, "", "   "])
def test_an_empty_or_blank_window_is_no_window(window: Any):
    result = _one({**VOLUME, "window": window})
    assert result.not_checked and result.actual == "100"


def test_the_window_is_named_as_written_and_no_value_of_the_data_is(tmp_path: Path):
    result = _one({**VOLUME, "window": "P7D"})
    texts = " ".join([result.message, result.expected, result.actual])
    assert "P7D" in texts and "run-1" not in texts


# ── fluid validate, by severity ───────────────────────────────────────────


def _contract(*rules: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.runs",
        "name": "Runs",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "library-team"}},
        "exposes": [
            {
                "exposeId": "runs",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/runs.parquet"},
                },
                "contract": {"schema": SCHEMA, "dq": {"rules": list(rules)}},
            }
        ],
    }


def _findings(contract: Dict[str, Any]) -> Dict[str, List[Any]]:
    result = FluidSchemaManager().validate_contract(contract, offline_only=True)
    assert result.is_valid is True, result.errors
    found: Dict[str, List[Any]] = {"warning": [], "note": []}
    for level, messages in (("warning", result.warnings), ("note", result.notes)):
        for message in messages:
            event, pointer, _fix = result.issue_meta[message]
            if event == "contract_dq_rule_not_executed":
                found[level].append((pointer, message))
    return found


@pytest.mark.parametrize(
    "severity,level",
    [("critical", "warning"), ("error", "warning"), ("warn", "note"), ("info", "note")],
)
@pytest.mark.parametrize("selector", ["*", "loans"])
def test_validate_says_the_window_is_not_applied(severity: str, level: str, selector: str):
    found = _findings(_contract({**VOLUME, "selector": selector, "severity": severity}))
    other = "note" if level == "warning" else "warning"
    assert found[other] == [] and len(found[level]) == 1, found
    pointer, message = found[level][0]
    assert pointer == "/exposes/0/contract/dq/rules/0"
    assert "rule 'runs_volume'" in message and "P30D" in message
    assert "not executed" in message


def test_validate_says_nothing_of_an_anomaly_rule_without_a_window():
    rules = [
        {"id": "a", "type": "anomaly_detection", "selector": "*", "severity": "error"},
        {"id": "b", "type": "anomaly_detection", "selector": "*", "threshold": 1},
        {"id": "c", "type": "anomaly_detection", "selector": "loans", "threshold": 0},
    ]
    rules = [{"severity": "error", **rule} for rule in rules]
    assert _findings(_contract(*rules)) == {"warning": [], "note": []}


_NOT_INHERITED = ("FLUID_LOG_LEVEL", "FLUID_DEBUG", "FLUID_SHOW_REGISTRATION")


def _fluid(cwd: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.endswith("_API_KEY") and k not in _NOT_INHERITED
    }
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env,
    )


def test_the_reported_contract_end_to_end(tmp_path: Path):
    """The reported contract, end to end: ``fluid test`` reports the rule as not executed and exits 1
    for an ``error`` rule, and ``fluid validate --strict`` stops on it."""
    (tmp_path / "out").mkdir()
    duckdb.sql(
        "COPY (SELECT 'r' || i AS run_row_id, i AS loans FROM range(100) t(i)) "
        f"TO '{tmp_path / 'out' / 'runs.parquet'}' (FORMAT PARQUET)"
    )
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(VOLUME), sort_keys=False), encoding="utf-8"
    )

    test = _fluid(tmp_path, "test", "contract.fluid.yaml", "--output", "json")
    payload = test.stdout[test.stdout.index("{") :]
    results = json.loads(payload)
    (volume,) = [r for r in _rule_results(results) if r["name"].endswith("runs_volume")]
    assert volume["passed"] is False, volume
    assert volume["actual"] == "not executed", volume
    assert test.returncode == 1, test.stdout + test.stderr

    plain = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline")
    strict = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline", "--strict")
    assert plain.returncode == 0, plain.stdout + plain.stderr
    assert strict.returncode == 1, strict.stdout + strict.stderr
    assert "P30D" in strict.stdout + strict.stderr


def _rule_results(payload: Any) -> List[Dict[str, Any]]:
    """Every result object of ``fluid test --output json``, wherever the report nests it."""
    found: List[Dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "name" in node and "passed" in node:
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(payload)
    return found


# ── the Soda engine ───────────────────────────────────────────────────────


def _soda_contract(tmp_path: Path, *rules: Dict[str, Any]) -> Path:
    contract = _contract(*rules)
    contract["exposes"][0]["binding"] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "DB", "schema": "SCH", "table": "RUNS"},
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return path


@pytest.mark.parametrize("selector", ["*", "loans"])
def test_the_soda_export_lists_a_windowed_rule_as_unmapped_never_as_row_count_above_zero(
    selector: str,
):
    rendering = render_sodacl_document(_contract({**VOLUME, "selector": selector}))
    assert "row_count > 0" not in rendering.text
    (unmapped,) = rendering.unmapped
    assert unmapped.rule_id == "runs_volume" and "P30D" in unmapped.reason


def test_soda_exits_one_for_a_windowed_rule(tmp_path: Path):
    sound = {"id": "sound", "type": "anomaly_detection", "selector": "*", "threshold": 1}
    path = _soda_contract(tmp_path, sound, VOLUME)
    scan = SodaResult(return_code=0, raw_stdout="", raw_stderr="", checks_passed=1)
    args = argparse.Namespace(
        contract=str(path),
        engine="soda",
        datasource="sf",
        soda_config=None,
        env=None,
        output="text",
        output_file=None,
    )
    with (
        patch("fluid_build.build_runners.soda.resolve_soda_executable", return_value="/fake/soda"),
        patch("fluid_build.build_runners.soda.run_soda_scan", return_value=scan) as run,
    ):
        code = _run_soda_engine(args, path, logging.getLogger("test"))
    assert run.called  # the rule without a window is still scanned
    assert code == 1


@pytest.mark.parametrize("severity", ["warn", "info"])
def test_soda_exits_one_for_a_windowed_rule_whatever_its_severity(tmp_path: Path, severity: str):
    """As for any rule the Soda engine cannot map: the upgrade note says so."""
    path = _soda_contract(tmp_path, {**VOLUME, "severity": severity})
    scan = SodaResult(return_code=0, raw_stdout="", raw_stderr="", checks_passed=0)
    args = argparse.Namespace(
        contract=str(path),
        engine="soda",
        datasource="sf",
        soda_config=None,
        env=None,
        output="text",
        output_file=None,
    )
    with (
        patch("fluid_build.build_runners.soda.resolve_soda_executable", return_value="/fake/soda"),
        patch("fluid_build.build_runners.soda.run_soda_scan", return_value=scan),
    ):
        assert _run_soda_engine(args, path, logging.getLogger("test")) == 1


# ── the dbt tests forge writes ────────────────────────────────────────────


@pytest.mark.parametrize("selector", ["*", "loans"])
def test_a_windowed_rule_is_a_failing_dbt_sentinel_never_a_row_count_or_bound_test(selector: str):
    rule = {**VOLUME, "selector": selector, "threshold": 1, "operator": ">="}
    by_column, model_tests = dbt_mapping.partition_rules([rule], schema_cols=SCHEMA)
    assert by_column == {}
    assert model_tests == ["fluid_anomaly_detection_window_runs_volume"]


def test_a_dbt_row_count_test_without_a_window_is_unchanged():
    rule = {"id": "a", "type": "anomaly_detection", "selector": "*", "threshold": 50}
    _, model_tests = dbt_mapping.partition_rules([rule], schema_cols=SCHEMA)
    assert model_tests == [dbt_mapping.row_count_test(50)]


# ── one reason on every surface ───────────────────────────────────────────


@pytest.mark.parametrize("selector", ["run_row_id,loans", "run_row_id"])
def test_a_window_is_the_reason_given_first_by_test_and_validate_alike(selector: str):
    """A column list, or a text column, cannot be a bound either: both surfaces name the window
    first, so the hint that validate gives is the one fluid test gives."""
    rule = {**VOLUME, "selector": selector}
    result = _one(rule)
    assert result.actual == "not executed" and "names a window" in result.message
    found = _findings(_contract(rule))
    ((_pointer, message),) = found["warning"]
    assert "names a window" in message


# ── Databricks data quality monitoring ────────────────────────────────────


def _databricks(rule: Dict[str, Any], **dq: Any) -> Dict[str, Any]:
    contract = _contract(rule)
    expose = contract["exposes"][0]
    expose["binding"] = {
        "platform": "databricks",
        "format": "delta_table",
        "location": {"database": "main", "schema": "library", "table": "runs"},
    }
    expose["contract"]["dq"].update(dq)
    return contract


def test_validate_leaves_a_windowed_rule_to_databricks_monitoring_on_a_watched_expose():
    """The monitor judges the table against its own history (its learned bounds, not the
    window): the rule is not unchecked there, and the Databricks dbt job skips it too."""
    assert _findings(_databricks(VOLUME)) == {"warning": [], "note": []}


def test_validate_still_warns_when_the_expose_turns_monitoring_off():
    found = _findings(_databricks(VOLUME, monitoring={"enabled": False}))
    ((_pointer, message),) = found["warning"]
    assert "names a window" in message


def test_a_watched_expose_still_hears_of_another_reason_a_rule_cannot_run():
    found = _findings(_databricks({**VOLUME, "selector": "run_row_id,loans"}))
    ((_pointer, message),) = found["warning"]
    assert "names a window" not in message and "column list" in message


@pytest.mark.parametrize("selector", ["", " * "])
def test_no_selector_or_a_padded_star_is_judged_as_the_row_count(selector: str):
    problem, fix = qe.window_not_applied("anomaly_detection", selector, "P1D")
    assert "row count" in problem and "row count" in fix


class TestAHintThatIsFollowedChecksTheRule:
    """A hint of an ``anomaly_detection`` rule, followed word for word, ends in a check: never in
    "not checked", which a row count without a threshold is."""

    ASKS = 'threshold: 0 with operator ">"'

    @pytest.mark.parametrize("rows, passed", [(3, True), (0, False)])
    def test_the_window_hint_of_a_row_count(self, rows: int, passed: bool):
        rule = {key: value for key, value in VOLUME.items() if key != "window"}
        assert self.ASKS in _one(VOLUME).message
        result = _one({**rule, "threshold": 0, "operator": ">"}, rows=rows)
        assert (result.passed, result.not_checked) == (passed, False)

    def test_the_hint_of_a_column_list(self):
        rule = {"id": "runs_order", "type": "anomaly_detection", "selector": "run_row_id,loans"}
        assert "with a threshold and an operator" in _one(rule).message
        result = _one({**rule, "selector": "*", "threshold": 0, "operator": ">"})
        assert (result.passed, result.not_checked) == (True, False)

    def test_the_catalog_says_the_same(self):
        from fluid_build._error_catalog import suggestions_for

        said = " ".join(suggestions_for("contract_dq_rule_not_executed"))
        assert self.ASKS in said and "with a threshold and an operator" in said
