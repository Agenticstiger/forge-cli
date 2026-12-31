# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The quality rules of a contract of FLUID 0.8.0, read as that version defines them, and every
older contract read as it was.

The generated rules are judged by :func:`_expected`, a reading of the words of ``$defs.dqRule``
written here on plain Python rows. It shares no code with the product."""

from __future__ import annotations

import random
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli.contract_validation import CheckOutcome, ValidationReport
from fluid_build.data_rules import lint_contract
from fluid_build.data_rules._coverage import render_table
from fluid_build.engines.dbt import _test_mapping as tm
from fluid_build.exporters.dbt_tests import render_project_tests
from fluid_build.exporters.sodacl import render_sodacl_document
from fluid_build.iac.providers.snowflake_quality import plan_quality
from fluid_build.providers.odcs.mappers.quality import _validation_rule_to_quality
from fluid_build.providers.odcs.provider import OdcsProvider
from fluid_build.providers.quality_engine import (
    execute_quality_checks,
    quality_results_to_issues,
    rule_not_checked,
)
from fluid_build.util.dq_checks import read_rules, reading_of

pytestmark = pytest.mark.unit

duckdb = pytest.importorskip("duckdb")

NEW = "0.8.0-preview.1"
OLD = "0.7.6"

COLUMNS: List[Dict[str, Any]] = [
    {
        "name": "a",
        "type": "string",
        "validationRules": [{"type": "enum", "constraint": "x | y"}],
    },
    {"name": "b", "type": "enum('x','z')"},
    {"name": "c", "type": "string"},
    {"name": "n", "type": "double"},
    {"name": "t", "type": "timestamp"},
]
ALLOWED = {"a": ("x", "y"), "b": ("x", "z")}


def _table(con: Any, name: str, rows: List[Dict[str, Any]]) -> None:
    """A table of ``rows``; ``t`` holds an age in days, written as that long before now."""
    con.execute(f"CREATE TABLE {name} (a VARCHAR, b VARCHAR, c VARCHAR, n DOUBLE, t TIMESTAMP)")
    for row in rows:
        age = row["t"]
        time = "NULL" if age is None else f"CAST(now() AS TIMESTAMP) - INTERVAL {age} DAY"
        con.execute(
            f"INSERT INTO {name} VALUES (?, ?, ?, ?, {time})",
            [row["a"], row["b"], row["c"], row["n"]],
        )


def _run(con: Any, name: str, rules: List[Dict[str, Any]], version: str) -> List[Any]:
    return execute_quality_checks(
        rules,
        name,
        lambda sql: con.execute(sql).fetchall(),
        columns=COLUMNS,
        fluid_version=version,
    )


def _state(result: Any) -> str:
    if result.not_checked:
        return "not checked"
    if result.nothing_to_measure:
        return "nothing to measure"
    return "pass" if result.passed else "fail"


# ── a reading of the words ────────────────────────────────────────────────────


def _holds(measured: float, operator: str, limit: float) -> bool:
    return {
        ">=": measured >= limit,
        ">": measured > limit,
        "<=": measured <= limit,
        "<": measured < limit,
        "==": measured == limit,
        "!=": measured != limit,
    }[operator]


#: Windows with a fixed length, in seconds.
_LENGTH = {"PT1H": 3600, "P1D": 86400, "P7D": 604800}


def _expected(rule: Dict[str, Any], rows: List[Dict[str, Any]]) -> str:
    """What ``$defs.dqRule`` says of ``rule`` over ``rows``."""
    kind, threshold, window = rule["type"], rule.get("threshold"), rule.get("window")
    selector = rule.get("selector")
    names = [] if selector in (None, "*") else selector.split(",")

    # "accuracy ... A tool reports a rule that it cannot check as not checked": forge reads no
    # description, keeps no earlier data, and the engine compares no columns.
    if kind in ("accuracy", "drift_detection", "schema"):
        return "not checked"

    if kind in ("completeness", "uniqueness", "valid_values"):
        if window is not None or not names:
            return "not checked"
        if threshold is not None and not 0 <= threshold <= 1:
            return "not checked"

        def share_holds(part: int, whole: int) -> bool:
            if threshold is None:  # "Without it, the share has to be 1."
                return part == whole
            return _holds(part / whole, rule.get("operator", ">="), threshold)

        if kind == "completeness":
            if not rows:  # "An output without rows leaves most rules nothing to measure."
                return "nothing to measure"
            return (
                "pass"
                if all(share_holds(sum(r[c] is not None for r in rows), len(rows)) for c in names)
                else "fail"
            )
        if kind == "uniqueness":
            if len(set(names)) != len(names):
                return "not checked"
            keys = [tuple(r[c] for c in names) for r in rows]
            keys = [k for k in keys if None not in k]
            if not keys:
                return "nothing to measure"
            return "pass" if share_holds(len(set(keys)), len(keys)) else "fail"
        if not any(c in ALLOWED for c in names):
            return "not checked"
        found = set()
        for column in names:  # "completeness and valid_values hold for each column"
            if column not in ALLOWED:
                found.add("not checked")
                continue
            values = [r[column] for r in rows if r[column] is not None]
            if not values:
                found.add("nothing to measure")
            elif share_holds(sum(v in ALLOWED[column] for v in values), len(values)):
                found.add("pass")
            else:
                found.add("fail")
        return next(s for s in ("fail", "not checked", "nothing to measure", "pass") if s in found)

    if kind == "freshness":
        if len(names) != 1 or window not in _LENGTH:
            return "not checked"
        ages = [r["t"] for r in rows if r["t"] is not None]
        if not ages:
            return "nothing to measure"
        # The newest value is a few seconds older than its whole days.
        age = min(ages) * 86400 + 2
        return "pass" if _holds(age, rule.get("operator", "<="), _LENGTH[window]) else "fail"

    assert kind == "anomaly_detection"
    if window is not None or selector is None:
        return "not checked"
    if selector == "*":
        if threshold is None:  # forge's one method without a limit: no rows is unusual
            return "fail" if not rows else "not checked"
        return "pass" if _holds(len(rows), rule.get("operator", ">="), threshold) else "fail"
    if len(names) != 1 or names[0] != "n" or threshold is None:
        return "not checked"
    values = [r["n"] for r in rows if r["n"] is not None]
    if not values:
        return "nothing to measure"
    return (
        "pass" if all(_holds(v, rule.get("operator", ">="), threshold) for v in values) else "fail"
    )


def _rule(rng: random.Random, number: int) -> Dict[str, Any]:
    kind = rng.choice(
        ["completeness", "uniqueness", "valid_values"] * 4
        + ["freshness", "anomaly_detection"] * 3
        + ["accuracy", "drift_detection", "schema"]
    )
    rule: Dict[str, Any] = {"id": f"r{number}", "type": kind, "severity": "error"}
    selectors: List[Optional[str]] = ["a", "b", "c", "a,b", "a,c", None, "*"]
    if kind == "uniqueness":
        selectors += ["n", "a,a"]
    if kind == "freshness":
        selectors = ["t", "t", "t", "a,t", None]
    if kind == "anomaly_detection":
        selectors = ["*", "*", "n", "n", "a", "n,c", None]
    selector = rng.choice(selectors)
    if selector is not None:
        rule["selector"] = selector
    thresholds: List[Any] = [None, None, 0, 0.5, 2 / 3, 0.75, 1, 1.5]
    if kind == "anomaly_detection":
        thresholds = [None, 0, 1, 2, 3.5]
    if kind == "freshness":
        thresholds = [None]
    threshold = rng.choice(thresholds)
    if threshold is not None:
        rule["threshold"] = threshold
    if rng.random() < 0.55:
        rule["operator"] = rng.choice([">=", ">", "<=", "<", "==", "!="])
    if kind == "freshness":
        window = rng.choice(["PT1H", "P1D", "P7D", "PT1H", "P7D", "P1M", None])
    else:
        window = "P7D" if rng.random() < 0.08 else None
    if window is not None:
        rule["window"] = window
    return rule


def _rows(rng: random.Random) -> List[Dict[str, Any]]:
    empty = {name for name in "abcnt" if rng.random() < 0.15}

    def value(name: str, choices: List[Any]) -> Any:
        return None if name in empty else rng.choice(choices)

    return [
        {
            "a": value("a", ["x", "y", "z", "x", None]),
            "b": value("b", ["x", "z", "y", "x", None]),
            "c": value("c", ["x", "y", None]),
            "n": value("n", [0.0, 1.0, 2.0, 3.5, None]),
            "t": value("t", [0, 3, 10, None]),
        }
        for _ in range(rng.choice([0, 1, 2, 3, 3, 4, 4, 6]))
    ]


class TestGeneratedRules:
    def test_ten_thousand_rules_read_as_the_words_say(self) -> None:
        rng = random.Random(20261230)
        con = duckdb.connect()
        tables = [_rows(rng) for _ in range(250)]
        for index, rows in enumerate(tables):
            _table(con, f"d{index}", rows)
        wrong, seen = [], set()
        for number in range(10_000):
            rule = _rule(rng, number)
            index = rng.randrange(len(tables))
            (result,) = _run(con, f"d{index}", [rule], NEW)
            want, got = _expected(rule, tables[index]), _state(result)
            seen.add((rule["type"], got))
            if want != got:
                wrong.append((rule, tables[index], want, got, result.message))
        con.close()
        assert wrong[:5] == []
        # The run reached every result of the types that have several.
        for kind in ("completeness", "uniqueness", "valid_values", "freshness"):
            assert {s for k, s in seen if k == kind} >= {
                "pass",
                "fail",
                "not checked",
                "nothing to measure",
            }


# ── the five cases, by version ────────────────────────────────────────────────

PAID = [{"type": "enum", "constraint": "x | y"}]


def _five(version: str) -> Dict[str, str]:
    """Each of the five cases as the state ``fluid test``'s engine gives it."""
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE sales AS SELECT i AS sale_id, CAST(1 AS DOUBLE) AS turnover, "
        "CASE WHEN i = 7 THEN 'z' ELSE 'x' END AS a, CAST(now() AS TIMESTAMP) - INTERVAL 10 DAY "
        "AS sold_at, CAST(NULL AS VARCHAR) AS coupon FROM range(1000) r(i)"
    )
    con.execute("CREATE TABLE returns (return_id INTEGER, reason VARCHAR)")
    columns = [
        {"name": "sale_id", "type": "integer"},
        {"name": "turnover", "type": "double"},
        {"name": "a", "type": "string", "validationRules": PAID},
        {"name": "sold_at", "type": "timestamp"},
        {"name": "coupon", "type": "string", "validationRules": PAID},
        {"name": "return_id", "type": "integer"},
        {"name": "reason", "type": "string"},
    ]

    def one(table: str, type_: str, selector: str, **more: Any) -> str:
        rule = {"id": "r", "type": type_, "selector": selector, "severity": "error", **more}
        (result,) = execute_quality_checks(
            [rule],
            table,
            lambda sql: con.execute(sql).fetchall(),
            columns=columns,
            fluid_version=version,
        )
        return _state(result)

    return {
        "accuracy": one("sales", "accuracy", "turnover", threshold=0.999),
        "no rows, completeness": one("returns", "completeness", "reason"),
        "no rows, uniqueness": one("returns", "uniqueness", "return_id"),
        "999 of 1000": one("sales", "valid_values", "a", threshold=0.99),
        "freshness >=": one("sales", "freshness", "sold_at", window="P7D", operator=">="),
        "a column without any value": one("sales", "valid_values", "coupon"),
    }


class TestByVersion:
    @pytest.mark.parametrize("version", [OLD, "0.7.7", None])
    def test_an_older_contract_reads_as_before(self, version: Any) -> None:
        assert _five(version) == {
            "accuracy": "pass",  # every value is at least 0.999
            "no rows, completeness": "fail",
            "no rows, uniqueness": "pass",
            "999 of 1000": "pass",
            "freshness >=": "fail",
            "a column without any value": "pass",
        }

    @pytest.mark.parametrize("version", [NEW, "0.8.0", "0.8.1"])
    def test_a_contract_of_0_8_0_reads_as_it_defines(self, version: str) -> None:
        assert _five(version) == {
            "accuracy": "not checked",
            "no rows, completeness": "nothing to measure",
            "no rows, uniqueness": "nothing to measure",
            "999 of 1000": "pass",
            "freshness >=": "pass",
            "a column without any value": "nothing to measure",
        }

    def test_neither_result_is_a_pass_or_an_issue(self) -> None:
        con = duckdb.connect()
        _table(con, "d", [])
        rules = [
            {"id": "empty", "type": "completeness", "selector": "a", "severity": "error"},
            {"id": "words", "type": "accuracy", "selector": "n", "severity": "critical"},
        ]
        results = _run(con, "d", rules, NEW)
        assert [r.passed for r in results] == [False, False]
        assert quality_results_to_issues(results) == []
        assert "nothing to measure" in results[0].message
        assert "validationRules" in results[1].message

    def test_a_report_counts_each_result_apart(self) -> None:
        report = ValidationReport("c.yaml", "gold.shop.sales_v1", "1", None, 0.0)
        report.record_check(CheckOutcome("a", "quality", False, "error", "m", not_checked=True))
        report.record_check(
            CheckOutcome("b", "quality", False, "error", "m", nothing_to_measure=True)
        )
        assert (report.checks_passed, report.checks_failed) == (0, 0)
        assert (report.checks_not_checked, report.checks_nothing_to_measure) == (1, 1)
        assert "1 not checked, 1 nothing to measure" in report.get_summary()

    def test_validate_reads_the_reason_from_the_version(self) -> None:
        rule = {"id": "r", "type": "accuracy", "selector": "n", "threshold": 1}
        assert rule_not_checked(rule, COLUMNS, OLD) is None
        assert rule_not_checked(rule, COLUMNS, NEW) is not None


# ── the other readers ─────────────────────────────────────────────────────────


def _contract(version: str, rules: List[Dict[str, Any]], platform: str = "local") -> Dict[str, Any]:
    location = {"table": "orders"}
    if platform == "snowflake":
        location.update(database="SHOP", schema="PUBLIC")
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "gold.shop.orders_v1",
        "name": "Orders",
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {"platform": platform, "location": location},
                "contract": {"schema": COLUMNS, "dq": {"rules": rules}},
            }
        ],
    }


def _one(type_: str, selector: str, **more: Any) -> Dict[str, Any]:
    return {"id": "r", "type": type_, "selector": selector, "severity": "error", **more}


NOT_CHECKABLE = [
    _one("accuracy", "n", threshold=0.999),
    _one("completeness", "a", window="P7D"),
    _one("uniqueness", "c", window="P7D"),
    _one("freshness", "t"),
    _one("drift_detection", "n"),
    _one("anomaly_detection", "n"),
    _one("valid_values", "c"),
    _one("completeness", "a", threshold=99),
]


class TestExportsOfARuleNotChecked:
    @pytest.mark.parametrize("rule", NOT_CHECKABLE, ids=lambda r: f"{r['type']}-{r['selector']}")
    def test_every_export_leaves_it_out(self, rule: Dict[str, Any]) -> None:
        by_column, model_tests = tm.partition_rules([rule], schema_cols=COLUMNS, fluid_version=NEW)
        assert (by_column, model_tests) == ({}, [])

        soda = render_sodacl_document(_contract(NEW, [rule]))
        assert soda.mapped == []
        assert [u.not_checked for u in soda.unmapped] == [True]

        read = read_rules(_contract(NEW, [rule]), _contract(NEW, [rule])["exposes"])
        assert (read.checks, read.refusals) == ([], [])
        assert len(read.not_checked) == 1

        (table,) = plan_quality(_contract(NEW, [rule], "snowflake")).tables
        assert table.associations == []
        assert table.unmapped

    def test_an_older_contract_keeps_its_exports(self) -> None:
        rules = [_one("accuracy", "n", threshold=0.999)]
        by_column, _ = tm.partition_rules(rules, schema_cols=COLUMNS, fluid_version=OLD)
        assert by_column == {"n": [{"dbt_utils.expression_is_true": {"expression": ">= 0.999"}}]}
        assert render_sodacl_document(_contract(OLD, rules)).mapped == ["orders.r"]


class TestExportsOfARuleChecked:
    def test_odcs_names_the_allowed_values_of_the_column(self) -> None:
        contract = _contract(NEW, [_one("valid_values", "a"), _one("accuracy", "n")])
        contract["exposes"][0]["contract"]["dq"]["rules"][1]["id"] = "words"
        ((_, document),) = OdcsProvider().render_all_ports(contract)
        checks = {
            check["id"]: check
            for output in document["schema"]
            for column in output["properties"]
            for check in column.get("quality", [])
        }
        assert checks["r"]["arguments"] == {"validValues": ["x", "y"]}
        assert "words" not in checks

    @pytest.mark.parametrize("operator", ["<=", "<", ">=", ">", "==", "!="])
    def test_freshness_uses_the_operator_or_is_left_out(self, operator: str) -> None:
        rule = _one("freshness", "t", window="PT36H", operator=operator)
        _, model_tests = tm.partition_rules([rule], schema_cols=COLUMNS, fluid_version=NEW)
        soda = render_sodacl_document(_contract(NEW, [rule]))
        (check,) = read_rules(_contract(NEW, [rule]), _contract(NEW, [rule])["exposes"]).checks
        assert check.age_operator == operator
        if operator in ("<=", "<"):
            recency = {"field": "t", "datepart": "hour", "interval": 36}
            assert model_tests == [{"dbt_utils.recency": recency}]
            assert soda.mapped == ["orders.r"]
        else:
            assert model_tests == []
            assert soda.mapped == []
        assert reading_of(rule, COLUMNS, NEW).operator == operator

    def test_valid_values_without_values_take_the_columns(self) -> None:
        by_column, _ = tm.partition_rules(
            [_one("valid_values", "a,b")], schema_cols=COLUMNS, fluid_version=NEW
        )
        assert by_column == {
            "a": [{"accepted_values": {"values": ["x", "y"]}}],
            "b": [{"accepted_values": {"values": ["x", "z"]}}],
        }

    @pytest.mark.parametrize(
        "operator, bounds",
        [
            (">=", {"min_value": 3}),
            ("<=", {"max_value": 3}),
            (">", {"min_value": 3, "strictly": True}),
        ],
    )
    def test_a_rule_about_the_number_of_rows(self, operator: str, bounds: Dict[str, Any]) -> None:
        rule = _one("anomaly_detection", "*", threshold=3, operator=operator)
        _, model_tests = tm.partition_rules([rule], schema_cols=COLUMNS, fluid_version=NEW)
        assert model_tests == [{"dbt_expectations.expect_table_row_count_to_be_between": bounds}]


# ── two gaps, for every version ───────────────────────────────────────────────


class TestColumnListsAreReadAsFluidTestReadsThem:
    COLUMN = {
        "name": "a",
        "type": "string",
        "validationRules": [{"type": "enum", "constraint": "GOOD | SUSPECT"}],
    }

    def test_a_bar_separates_values_in_dbt_and_odcs(self) -> None:
        assert tm.column_enum_values(self.COLUMN) == ["GOOD", "SUSPECT"]
        check = _validation_rule_to_quality(self.COLUMN["validationRules"][0], "a")
        assert check["arguments"] == {"validValues": ["GOOD", "SUSPECT"]}

    @pytest.mark.parametrize("version", [OLD, NEW])
    def test_a_rule_without_values_names_a_test_dbt_has(self, version: str) -> None:
        contract = _contract(version, [_one("valid_values", "a")])
        contract["exposes"][0]["contract"]["schema"] = [self.COLUMN]
        text = render_project_tests(contract).yaml
        assert "fluid_valid_values" not in text
        assert "SUSPECT" in text

    @pytest.mark.parametrize("version", [OLD, NEW])
    def test_a_column_that_declares_a_pattern_gets_no_list(self, version: str) -> None:
        column = {
            "name": "a",
            "type": "string",
            "validationRules": [{"type": "regex", "constraint": "^[A-Z]+$"}],
        }
        by_column, model_tests = tm.partition_rules(
            [_one("valid_values", "a")], schema_cols=[column], fluid_version=version
        )
        assert (by_column, model_tests) == ({}, [])


# ── no hint names a field a 0.8.0 contract cannot declare ─────────────────────


class TestHints:
    @pytest.mark.parametrize("version, hinted", [("0.7.7", True), (NEW, False)])
    def test_an_invariant_is_suggested_only_where_one_can_be_declared(
        self, version: str, hinted: bool
    ) -> None:
        contract = _contract(version, [])
        orders = contract["exposes"][0]
        orders["contract"]["quality"] = [{"rule": "positive", "expression": "n > 0"}]
        orders["semantics"] = {
            "relationships": [
                {"name": "buyer", "to": "buyers", "fromColumns": ["a"], "toColumns": ["a"]}
            ]
        }
        contract["exposes"].append(
            {"exposeId": "buyers", "contract": {"schema": COLUMNS}, "semantics": {}}
        )
        notes = [f for f in lint_contract(contract) if f.severity == "note"]
        assert notes
        assert any("invariant" in f"{f.message} {f.fix}" for f in notes) is hinted
        assert ("invariants[]" in render_table([], version)) is hinted

    def test_a_column_without_a_list_is_told_what_to_declare(self) -> None:
        soda = render_sodacl_document(_contract(NEW, [_one("valid_values", "a,c")]))
        (unmapped,) = soda.unmapped
        assert "column 'c'" in unmapped.reason
        assert "validValues" not in unmapped.reason
