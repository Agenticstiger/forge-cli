# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``accuracy`` and ``anomaly_detection`` read as a numeric bound, or as not executed.

An ``anomaly_detection`` rule over a column list has no meaning as a bound (a sequence per key
needs an order column the contract cannot declare), and a bound over a text, date, timestamp or
boolean column compares something that is not a number. Both used to fail healthy data with a
message that echoed values; they are now ``passed=False`` with ``actual="not executed"`` at the
rule's severity, on every surface that reads a rule, decided by ``bound_rule_columns``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import duckdb
import pytest
import yaml

from fluid_build.build_runners.soda.runner import SodaResult
from fluid_build.cli.test import _run_soda_engine
from fluid_build.providers import quality_engine as qe
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

SCHEMA = [
    {"name": "plot_id", "type": "string"},
    {"name": "read_at", "type": "timestamp"},
    {"name": "water_liters", "type": "decimal(10,2)"},
    {"name": "zone", "type": "STRING"},
    {"name": "height_cm", "type": "DECIMAL"},
    {"name": "leaf_cm2", "type": "INTEGER"},
]
GARDEN_ROWS = (
    "('P-001', TIMESTAMP '2026-06-01 00:00:00', 10.0, 'herb', 5.0, 2),"
    "('P-001', TIMESTAMP '2026-06-02 00:00:00', 12.0, 'herb', 6.0, 3),"
    "('P-002', TIMESTAMP '2026-06-01 00:00:00', 3.0, 'shrub', NULL, NULL)"
)
GARDEN_COLUMNS = "plot_id, read_at, water_liters, zone, height_cm, leaf_cm2"

# The reporter's rules, in garden names.
NEVER_FALLS = {
    "id": "water_never_falls",
    "type": "anomaly_detection",
    "selector": "plot_id,read_at,water_liters",
    "threshold": 1.0,
    "operator": ">=",
    "severity": "warn",
    "description": "water_liters must not fall between consecutive readings of one plot_id.",
}
ZONE_BOUND = {
    "id": "zone_bound",
    "type": "accuracy",
    "selector": "zone,height_cm,leaf_cm2",
    "threshold": 1.0,
    "operator": ">=",
    "severity": "error",
}


def _rule(rule_type: str, selector: str, **extra: Any) -> Dict[str, Any]:
    return {
        "id": "r",
        "type": rule_type,
        "selector": selector,
        "threshold": 0,
        "operator": ">=",
        "severity": "error",
        **extra,
    }


def _run(
    rules: List[Dict[str, Any]],
    columns: Any = SCHEMA,
    rows: str = GARDEN_ROWS,
    names: str = GARDEN_COLUMNS,
) -> List[qe.QualityCheckResult]:
    con = duckdb.connect()
    con.execute(f"CREATE TABLE plots AS SELECT * FROM (VALUES {rows}) AS t({names})")
    return qe.execute_quality_checks(
        rules, '"plots"', lambda sql: con.execute(sql).fetchall(), "ansi", columns
    )


def _one(rule: Dict[str, Any], **kw: Any) -> qe.QualityCheckResult:
    (result,) = _run([rule], **kw)
    return result


# ── the declared type, three-valued ───────────────────────────────────────


@pytest.mark.parametrize(
    "declared,kind",
    [
        ("DECIMAL", "numeric"),
        ("decimal(12,2)", "numeric"),
        ("INTEGER", "numeric"),
        ("FLOAT", "numeric"),
        ("double precision", "numeric"),
        ("bigint", "numeric"),
        ("string", "text"),
        ("VARCHAR(255)", "text"),
        ("char(3)", "text"),
        ("text", "text"),
        ("enum(a, b)", "text"),
        ("date", "date"),
        ("time", "time"),
        ("timestamp", "timestamp"),
        ("TIMESTAMP_NTZ", "timestamp"),
        ("timestamp  with time zone", "timestamp"),
        ("boolean", "boolean"),
        ("bool", "boolean"),
        ("binary", "binary"),
        ("bytes", "binary"),
        (None, None),
        ("", None),
        ("   ", None),
        ("MYSTERY", None),
        ("variant", None),
        ("interval", None),
        (12, None),
    ],
)
def test_a_declared_type_is_numeric_non_numeric_or_unknown(declared: Any, kind: Optional[str]):
    assert qe.declared_type_kind(declared) == kind


# ── one helper, every surface ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "rule_type,selector,expected",
    [
        ("anomaly_detection", "*", ()),
        ("anomaly_detection", "", ()),
        ("anomaly_detection", None, ()),
        ("accuracy", "*", ()),
        ("anomaly_detection", "water_liters", ("water_liters",)),
        ("accuracy", "water_liters", ("water_liters",)),
        ("accuracy", "water_liters, height_cm", ("water_liters", "height_cm")),
        ("accuracy", "undeclared_one,undeclared_two", ("undeclared_one", "undeclared_two")),
        ("completeness", "plot_id,zone", ("plot_id", "zone")),
    ],
)
def test_the_columns_a_bound_reads(rule_type: str, selector: Any, expected: Any):
    assert qe.bound_rule_columns(rule_type, selector, SCHEMA) == expected


@pytest.mark.parametrize(
    "rule_type,selector,needle",
    [
        ("anomaly_detection", "plot_id,read_at,water_liters", "column list"),
        ("anomaly_detection", "water_liters,height_cm", "column list"),  # numeric: refused too
        ("anomaly_detection", "water_liters,", "column list"),  # "a," is a list
        ("anomaly_detection", "zone", "'zone' (text)"),
        ("anomaly_detection", "read_at", "'read_at' (timestamp)"),
        ("accuracy", "zone", "'zone' (text), which is not numeric"),
        ("accuracy", "zone,height_cm", "'zone' (text), which is not numeric"),
        ("accuracy", "zone,read_at", "'zone' (text), 'read_at' (timestamp), which are not"),
        ("accuracy", "ZONE", "'ZONE' (text)"),  # names match without case
        ("accuracy", "height_cm,", "empty column name"),  # as a uniqueness key refuses it
        ("accuracy", ",height_cm", "empty column name"),
        ("accuracy", "height_cm,,leaf_cm2", "empty column name"),
    ],
)
def test_a_selector_that_is_not_a_bound_is_refused_with_the_fix(
    rule_type: str, selector: str, needle: str
):
    with pytest.raises(qe.BoundRuleError) as raised:
        qe.bound_rule_columns(rule_type, selector, SCHEMA)
    assert needle in str(raised.value)
    assert raised.value.problem and raised.value.fix
    assert qe.rule_not_executed(_rule(rule_type, selector), SCHEMA) == (
        raised.value.problem,
        raised.value.fix,
    )


@pytest.mark.parametrize(
    "part", ['a"b', "x}}", "{%", "a b", "a.b", "a;b", "a\x00b", "1st", "a-b", "a`b"]
)
def test_a_part_of_an_accuracy_list_that_is_not_a_plain_name_is_refused(part: str):
    with pytest.raises(qe.BoundRuleError) as raised:
        qe.bound_rule_columns("accuracy", f"height_cm,{part}", SCHEMA)
    assert "not a plain column name" in str(raised.value)
    assert qe.rule_not_executed(_rule("accuracy", f"height_cm,{part}"), SCHEMA) is not None


# ── the native engine, on real DuckDB ─────────────────────────────────────


def test_the_reporters_rule_is_not_executed_not_failed_on_healthy_data():
    result = _one(NEVER_FALLS)
    assert result.passed is False and result.actual == "not executed"
    assert result.severity == "warn" and result.rule_type == "anomaly_detection"
    assert "column list" in result.message and "nothing was checked" in result.message
    assert "water_liters" in result.message
    # the old message echoed values of the data
    assert "P-001" not in result.message and "2026-06-01" not in result.message


def test_the_accuracy_follow_up_names_the_column_and_its_type_never_a_value():
    result = _one(ZONE_BOUND)
    assert result.passed is False and result.actual == "not executed"
    assert result.severity == "error" and result.rule_type == "accuracy"
    assert "'zone' (text)" in result.message and "herb" not in result.message
    assert "'height_cm'" not in result.message  # the numeric columns are not the problem


@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "==", "!="])
def test_every_operator_on_a_declared_text_column_is_decided_by_its_type(operator: str):
    result = _one(_rule("accuracy", "zone", threshold=1.0, operator=operator))
    assert result.actual == "not executed" and "'zone' (text)" in result.message


@pytest.mark.parametrize(
    "sql_type,values,family",
    [
        ("VARCHAR", "('12'), ('7')", "text"),  # its MIN is the alphabetical one
        ("DATE", "(DATE '2026-06-01')", "date"),
        ("TIMESTAMP", "(TIMESTAMP '2026-06-01 10:00:00')", "timestamp"),
        ("TIME", "(TIME '10:00:00')", "time"),
        ("BOOLEAN", "(true), (false)", "boolean"),
    ],
)
@pytest.mark.parametrize("operator", [">=", "<="])
def test_a_column_whose_minimum_or_maximum_is_not_a_number_is_not_executed(
    sql_type: str, values: str, family: str, operator: str
):
    rows = f"CREATE TABLE plots AS SELECT * FROM (VALUES {values}) AS t(x)"
    con = duckdb.connect()
    con.execute(rows.replace("SELECT *", f"SELECT CAST(x AS {sql_type}) AS x"))
    (result,) = qe.execute_quality_checks(
        [_rule("accuracy", "x", threshold=0, operator=operator)],
        '"plots"',
        lambda sql: con.execute(sql).fetchall(),
    )
    assert result.passed is False and result.actual == "not executed"
    assert f"'x' ({family})" in result.message
    assert "12" not in result.message and "2026" not in result.message


@pytest.mark.parametrize("sql_type", ["INTEGER", "BIGINT", "DOUBLE", "DECIMAL(10,2)", "HUGEINT"])
def test_numbers_of_every_kind_are_still_a_bound(sql_type: str):
    con = duckdb.connect()
    con.execute(f"CREATE TABLE plots AS SELECT CAST(x AS {sql_type}) AS x FROM range(1, 4) t(x)")
    run = lambda sql: con.execute(sql).fetchall()  # noqa: E731 (one-line test double)
    rules = [
        _rule("accuracy", "x", threshold=1),
        _rule("accuracy", "x", threshold=2),
        _rule("accuracy", "x", threshold=3, operator="<="),
        _rule("accuracy", "x", threshold=1, operator="!="),
    ]
    results = qe.execute_quality_checks(rules, '"plots"', run)
    assert [r.passed for r in results] == [True, False, True, False]
    assert all(r.actual != "not executed" for r in results)


def test_one_text_column_makes_the_whole_rule_not_executed_never_a_partial_verdict():
    # undeclared: only the data tells. The numeric columns alone would pass.
    result = _one(ZONE_BOUND, columns=None)
    assert result.actual == "not executed" and "'zone' (text)" in result.message
    assert "'height_cm' (" not in result.message and "'leaf_cm2' (" not in result.message


def test_a_column_with_no_values_still_reads_no_data():
    result = _one(_rule("accuracy", "height_cm"), rows="(NULL), (NULL)", names="height_cm")
    assert result.passed is False and "No data" in result.message
    assert result.actual != "not executed"


@pytest.mark.parametrize("operator", ["==", "!="])
def test_an_equality_bound_on_an_undeclared_text_column_is_not_executed_without_its_values(
    operator: str,
):
    # no MIN to inspect: the violation count raises, one MIN read finds the text column
    rule = _rule("accuracy", "zone,height_cm", threshold=1.0, operator=operator)
    result = _one(rule, columns=None)
    assert result.actual == "not executed" and "'zone' (text)" in result.message
    assert "herb" not in result.message and "shrub" not in result.message
    single = _one(_rule("accuracy", "zone", threshold=1.0, operator=operator), columns=None)
    assert single.actual == "not executed" and "herb" not in single.message


def test_an_equality_bound_on_numbers_is_decided_by_counting_as_before():
    result = _one(_rule("accuracy", "height_cm", threshold=5.0, operator="=="), columns=None)
    assert result.passed is False and result.actual == "1 violating row(s)"


def test_an_engine_error_names_its_class_and_never_its_text():
    def broken(sql: str) -> list:
        raise RuntimeError("warehouse unavailable for tulip-0042")

    (result,) = qe.execute_quality_checks(
        [_rule("accuracy", "x", threshold=1, operator="==")], "t", broken
    )
    assert result.passed is False and result.actual == "not executed"
    assert "Rule 'r' was not executed" in result.message and "RuntimeError" in result.message
    assert "warehouse unavailable" not in result.message and "tulip-0042" not in result.message


def test_a_bound_that_reads_numbers_and_the_row_count_rule_are_unchanged():
    a, b, c = _run(
        [
            _rule("accuracy", "height_cm,leaf_cm2", threshold=0),
            _rule("anomaly_detection", "water_liters", threshold=1.0),
            _rule("anomaly_detection", "*", threshold=3),
        ]
    )
    assert a.passed and a.message == "Accuracy OK for all 2 columns"
    assert b.passed and b.rule_type == "anomaly_detection" and b.actual == "3.0"
    assert c.passed and c.actual == "3" and c.expected == ">= 3"


def test_a_threshold_less_bound_is_still_not_executed_for_its_own_reason():
    result = _one({"id": "r", "type": "accuracy", "selector": "height_cm", "severity": "error"})
    assert result.actual == "not executed" and "no threshold" in result.message


# ── a value of the data never reaches a message ───────────────────────────

SECRET_SHAPED = "AKIAIOSFODNN7EXAMPLE"  # pragma: allowlist secret
SECRET_ROWS = f"('{SECRET_SHAPED}', 5.0), ('{SECRET_SHAPED}-2', 6.0)"


def _texts(result: qe.QualityCheckResult) -> List[str]:
    return [str(result.message), str(result.expected), str(result.actual)]


@pytest.mark.parametrize("declared", [True, False], ids=["declared-text", "undeclared"])
@pytest.mark.parametrize("operator", [">=", ">", "<=", "<", "==", "!="])
@pytest.mark.parametrize("selector", ["token_text", "token_text,height_cm"])
def test_a_value_of_the_data_is_in_no_message_of_a_rule_that_cannot_run(
    selector: str, operator: str, declared: bool
):
    columns = (
        [{"name": "token_text", "type": "string"}, {"name": "height_cm", "type": "double"}]
        if declared
        else None
    )
    rule = _rule("accuracy", selector, threshold=1.0, operator=operator)
    (result,) = _run([rule], columns=columns, rows=SECRET_ROWS, names="token_text, height_cm")
    assert result.passed is False and result.actual == "not executed"
    assert "'token_text' (text)" in result.message
    for text in _texts(result):
        assert SECRET_SHAPED not in text
    for issue in qe.quality_results_to_issues([result]):
        assert SECRET_SHAPED not in " ".join(str(v) for v in vars(issue).values())


def test_a_value_of_the_data_is_not_in_the_json_of_fluid_test(tmp_path: Path):
    # the column is declared with a type the engine does not classify, so the data decides
    (tmp_path / "runtime" / "out").mkdir(parents=True)
    con = duckdb.connect()
    con.execute(
        f"COPY (SELECT * FROM (VALUES {SECRET_ROWS}) AS t(token_text, height_cm)) "
        f"TO '{tmp_path / 'runtime' / 'out' / 'readings.parquet'}' (FORMAT PARQUET)"
    )
    schema = [{"name": "token_text", "type": "json"}, {"name": "height_cm", "type": "double"}]
    rule = _rule("accuracy", "token_text,height_cm", threshold=1.0, id="token_bound")
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(rule, schema=schema)), encoding="utf-8"
    )
    run = _fluid(tmp_path, "test", "contract.fluid.yaml", "--output", "json")
    text = run.stdout + run.stderr
    assert "not executed" in text and "'token_text' (text)" in text, text[-600:]
    assert SECRET_SHAPED not in text


# ── fluid validate, by severity ───────────────────────────────────────────


def _contract(*rules: Dict[str, Any], schema: Any = SCHEMA) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.garden_readings_v1",
        "name": "Garden readings",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "greenhouse-team"}},
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/readings.parquet"},
                },
                "contract": {"schema": schema, "dq": {"rules": list(rules)}},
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
    [
        ("critical", "warning"),
        ("error", "warning"),
        ("warn", "note"),
        ("info", "note"),
    ],
)
@pytest.mark.parametrize(
    "rule",
    [
        {"id": "r", "type": "anomaly_detection", "selector": "plot_id,read_at,water_liters"},
        {"id": "r", "type": "accuracy", "selector": "zone,height_cm", "threshold": 1},
        {"id": "r", "type": "uniqueness", "selector": "plot_id,plot_id"},  # 0.46.0's case
        {"id": "r", "type": "freshness", "selector": "read_at,plot_id", "window": "P1D"},
    ],
    ids=["anomaly-list", "accuracy-text", "uniqueness-repeat", "freshness-list"],
)
def test_a_rule_that_can_never_run_is_a_warning_for_a_blocking_severity_else_a_note(
    rule: Dict[str, Any], severity: str, level: str
):
    rule = {**rule, "severity": severity}
    found = _findings(_contract(rule))
    other = "note" if level == "warning" else "warning"
    assert found[other] == [] and len(found[level]) == 1, found
    pointer, message = found[level][0]
    assert pointer == "/exposes/0/contract/dq/rules/0"
    assert "not executed" in message and "rule 'r'" in message


@pytest.mark.parametrize("severity", [True, 5, ["error"]])
def test_a_severity_that_is_not_text_is_the_schemas_error_not_a_crash(severity: Any):
    rule = {**NEVER_FALLS, "severity": severity}
    result = FluidSchemaManager().validate_contract(_contract(rule), offline_only=True)
    assert any("severity" in error for error in result.errors), result.errors
    assert not any("attribute" in error for error in result.errors), result.errors


def test_the_reporters_contract_validates_clean_when_the_rules_can_run():
    ok = [
        _rule("accuracy", "height_cm,leaf_cm2", id="a"),
        _rule("anomaly_detection", "water_liters", id="b", threshold=1),
        _rule("anomaly_detection", "*", id="c", threshold=1),
        _rule("accuracy", "mystery", id="d"),  # undeclared column: the data decides
    ]
    assert _findings(_contract(*ok)) == {"warning": [], "note": []}


def test_a_rule_that_declares_too_little_stays_silent_at_validate():
    bare = {"id": "r", "type": "anomaly_detection", "severity": "error"}  # no selector
    assert qe.rule_not_executed(bare, SCHEMA) is None
    assert _findings(_contract(bare)) == {"warning": [], "note": []}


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


@pytest.mark.parametrize(
    "severity,strict_exit",
    [("warn", 0), ("info", 0), ("error", 1), ("critical", 1)],
)
def test_strict_validate_and_so_ship_stage_two_stop_only_for_a_blocking_rule(
    tmp_path: Path, severity: str, strict_exit: int
):
    rule = {**NEVER_FALLS, "severity": severity}
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract(rule)), encoding="utf-8")
    plain = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline")
    strict = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline", "--strict")
    assert plain.returncode == 0, plain.stdout + plain.stderr
    assert strict.returncode == strict_exit, strict.stdout + strict.stderr
    text = strict.stdout + strict.stderr
    assert "not executed" in text
    assert ("Validation Notes" in text) is (severity in ("warn", "info"))


@pytest.mark.parametrize(
    "severity,level",
    [("warn", "notes"), ("info", "notes"), ("error", "warnings"), ("critical", "warnings")],
)
def test_the_library_api_and_the_json_of_validate_carry_the_same_finding(
    tmp_path: Path, severity: str, level: str
):
    # An in-process caller reads the result of validate_contract and never runs the CLI module;
    # the JSON of `fluid validate` must hold the same text, under the same list.
    contract = _contract({**NEVER_FALLS, "severity": severity})
    api = FluidSchemaManager().validate_contract(contract)
    ours = {
        name: [
            m
            for m in getattr(api, name)
            if api.issue_meta.get(m, ("",))[0] == "contract_dq_rule_not_executed"
        ]
        for name in ("warnings", "notes")
    }
    other = "warnings" if level == "notes" else "notes"
    assert len(ours[level]) == 1 and ours[other] == []
    text = ours[level][0]
    assert "rule 'water_never_falls' is an anomaly_detection rule over a column list" in text
    assert "P-001" not in text and "2026" not in text  # nothing of the data

    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    run = _fluid(tmp_path, "validate", "contract.fluid.yaml", "--offline", "--format", "json")
    doc = json.loads(run.stdout[run.stdout.index("{") :])
    assert text in doc[level]
    assert text not in doc.get(other, [])


def test_fluid_ship_validates_with_strict_by_default():
    from fluid_build.cli import _ship_stages as stages

    options = stages.ShipOptions(contract="contract.fluid.yaml")
    assert options.strict is True
    action = argparse.Namespace(argv=None)
    stages._validate(action, options, None)
    assert action.argv[0] == "validate" and "--strict" in action.argv


# ── fluid test --engine soda: an unmapped rule is always fatal ─────────────


def _soda_contract(tmp_path: Path, rules: List[Dict[str, Any]], schema: Any) -> Path:
    contract = _contract(*rules, schema=schema)
    contract["exposes"][0]["binding"] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "DB", "schema": "SCH", "table": "READINGS"},
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return path


def _soda_args(path: Path) -> argparse.Namespace:
    return argparse.Namespace(
        contract=str(path),
        engine="soda",
        datasource="sf",
        soda_config=None,
        env=None,
        output="text",
        output_file=None,
    )


@pytest.mark.parametrize(
    "rule,mapped",
    [
        (NEVER_FALLS, False),  # lowered to a minimum per column before; unmapped now
        (ZONE_BOUND, False),
        (_rule("accuracy", "height_cm,leaf_cm2", id="ok"), True),
    ],
    ids=["anomaly-list", "accuracy-text", "accuracy-numeric"],
)
def test_soda_exits_one_for_a_rule_that_cannot_be_mapped_and_zero_for_one_that_can(
    tmp_path: Path, rule: Dict[str, Any], mapped: bool
):
    sound = _rule("accuracy", "height_cm", id="sound")
    path = _soda_contract(tmp_path, [sound, rule], SCHEMA)
    scan = SodaResult(return_code=0, raw_stdout="", raw_stderr="", checks_passed=3)
    with (
        patch("fluid_build.build_runners.soda.resolve_soda_executable", return_value="/fake/soda"),
        patch("fluid_build.build_runners.soda.run_soda_scan", return_value=scan) as run,
    ):
        code = _run_soda_engine(_soda_args(path), path, logging.getLogger("test"))
    assert run.called  # the mappable rule is still scanned
    assert code == (0 if mapped else 1)
