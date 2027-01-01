# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Edge cases of the declared-rules run: odd shapes, counting, and what a report prints."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import contract_validation  # noqa: E402
from fluid_build.cli._test_cases import _RULE_PATH  # noqa: E402
from fluid_build.cli.contract_validation import (  # noqa: E402
    CheckOutcome,
    ContractValidator,
    ValidationReport,
)
from fluid_build.cli.test import _PASS, _build_check_rows  # noqa: E402
from fluid_build.providers import quality_expressions as qe  # noqa: E402
from fluid_build.providers.local_validation import LocalValidationProvider  # noqa: E402
from tests.cli.test_fluid_test_invariants import _write_files, garden  # noqa: E402


@pytest.mark.parametrize(
    "path",
    [
        "exposes[0].contract.dq.rules.r1",
        "exposes[0].contract.quality.r1",
        "exposes[0].contract.quality.bed.height",
        "contract.invariants.bed_is_tall",
    ],
)
def test_a_rule_issue_is_told_from_a_structural_one_for_every_rule_kind(path: str) -> None:
    assert _RULE_PATH.search(path)
    assert not _RULE_PATH.search("exposes[0].contract.schema")


def _report(*checks: CheckOutcome) -> ValidationReport:
    from datetime import datetime

    report = ValidationReport("c.yaml", "garden", "0.7.7", datetime.now(), 0.0)
    for check in checks:
        report.record_check(check)
        if not check.passed:
            report.add_issue(check.severity, "quality", check.message, "p")
    return report


def _outcome(passed: bool, severity: str, actual: Any = None) -> CheckOutcome:
    return CheckOutcome(
        name="e.r",
        category="quality",
        passed=passed,
        severity=severity,
        message="m",
        actual=actual,
        rule_id="r",
    )


def test_an_info_rule_that_did_not_run_is_never_a_pass_in_the_table() -> None:
    rows = _build_check_rows(
        _report(_outcome(True, "error"), _outcome(False, "info", "not executed"))
    )
    (row,) = [r for r in rows if r[1] == "Quality tests"]
    assert row[0] != _PASS
    assert "not executed" in row[2] and "1 passed" in row[2]


def test_a_table_of_only_passes_still_reads_as_passed() -> None:
    rows = _build_check_rows(_report(_outcome(True, "error")))
    (row,) = [r for r in rows if r[1] == "Quality tests"]
    assert "1 rule(s) passed" in row[2]


def _validate(tmp_path: Path, contract: Dict[str, Any]):
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return ContractValidator(path, use_cache=False, track_history=False).validate()


def test_an_invariants_only_contract_is_not_told_it_declares_no_rules(tmp_path: Path) -> None:
    _write_files(tmp_path)
    report = _validate(tmp_path, garden())
    assert not any("No data-quality rules declared" in i.message for i in report.issues)


def test_a_provider_failure_still_lists_each_quality_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Any, spec: Any, rules: Any) -> Any:
        raise RuntimeError("down")

    monkeypatch.setattr(LocalValidationProvider, "run_quality_results", boom)
    monkeypatch.setattr(LocalValidationProvider, "run_quality_checks", boom)
    contract = garden()
    contract["exposes"][1]["contract"]["quality"] = [
        {"rule": "p", "expression": "plot_id IS NOT NULL", "severity": "info"}
    ]
    _write_files(tmp_path)
    report = _validate(tmp_path, contract)
    check = next(c for c in report.checks if c.rule_id == "p")
    assert check.passed is False and check.actual == "not executed" and check.severity == "info"


def test_one_odd_expose_gives_only_itself_no_view(tmp_path: Path) -> None:
    _write_files(tmp_path)
    contract = garden()
    extra = {
        "exposeId": "odd",
        "kind": "table",
        "binding": {"platform": "local", "format": "parquet", "location": None},
        "contract": {"schema": [{"name": "x", "type": "STRING"}]},
    }
    unset = {
        "exposeId": "unset",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": "{{ env.NO_SUCH_DIR_FOR_TEST }}/t.csv"},
        },
        "contract": {"schema": [{"name": "x", "type": "STRING"}]},
    }
    long_path = {
        "exposeId": "long",
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": "a" * 5000 + ".csv"},
        },
        "contract": {"schema": [{"name": "x", "type": "STRING"}]},
    }
    empty_id = dict(extra, exposeId="")
    contract["exposes"] += [extra, unset, long_path, empty_id]
    results = LocalValidationProvider({"base_dir": str(tmp_path)}).run_invariants(contract)
    by_id = {r.rule_id: r for r in results}
    assert by_id["bed_is_tall"].actual == "2 violating of 3 covered"
    assert by_id["plot_named"].passed is True


def test_a_condition_nested_too_deeply_to_print_is_not_executed_not_a_crash() -> None:
    result = qe.check_expression(
        {"id": "deep", "severity": "error", "expression": "a" + " IS NOT NULL" * 150},
        "t",
        lambda sql: [(1, 0)],
        "databricks",
        [{"name": "a"}],
    )
    assert result.passed is False and result.actual == "not executed"
    assert "nests too deeply to be checked" in result.message


def test_the_reason_is_the_same_wherever_the_stack_gives_out() -> None:
    """In parsing the text, in printing it, or in reading back what was printed: that depends on
    how deep the caller stands."""
    rule = {"id": "deep", "severity": "error", "expression": "a" + " IS NOT NULL" * 110}

    def from_depth(calls: int) -> Any:
        if calls:
            return from_depth(calls - 1)
        return qe.check_expression(rule, "t", lambda sql: [(1, 0)], "databricks", [{"name": "a"}])

    said = {from_depth(calls).message for calls in range(0, 600, 15)}
    refused = [message for message in said if "not executed" in message or "deep" in message]
    assert refused and all("nests too deeply to be checked" in message for message in refused), said


class TestAConditionTooDeepToPrint:
    def test_the_refusal_says_the_engine_could_not_read_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sqlglot import expressions as exp

        real = exp.Expression.sql

        def too_deep(self: Any, *args: Any, **kwargs: Any) -> str:
            if kwargs.get("identify"):
                raise RecursionError
            return real(self, *args, **kwargs)

        monkeypatch.setattr(exp.Expression, "sql", too_deep)

        with pytest.raises(qe.ExpressionRefused) as caught:
            qe.guard_expression("height_cm > 0", dialect="databricks", declared={"height_cm"})

        assert caught.value.reason == (
            "the expression nests too deeply to be checked as the engine will read it"
        )


def test_bigquery_skips_a_malformed_location_without_losing_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers import bigquery_validation as module

    monkeypatch.setattr(
        module,
        "bigquery",
        types.SimpleNamespace(QueryJobConfig=types.SimpleNamespace),
        raising=False,
    )
    contract = garden("gcp")
    contract["exposes"][0]["binding"]["location"] = None
    provider = module.BigQueryValidationProvider({"project_id": "garden-demo-001"})

    class Client:
        def query(self, sql: str, job_config: Any = None) -> Any:
            return types.SimpleNamespace(
                result=lambda timeout=None: [types.SimpleNamespace(values=lambda: (3, 2, 0))]
            )

    provider._client = Client()
    by_id = {r.rule_id: r for r in provider.run_invariants(contract)}
    assert by_id["bed_is_tall"].actual == "not executed"
    assert by_id["plot_named"].actual != "not executed"


def test_each_databricks_expression_gets_its_own_runner() -> None:
    from fluid_build.providers.databricks_validation import DatabricksValidationProvider

    provider = DatabricksValidationProvider(
        {"client_factory": lambda: types.SimpleNamespace(api_client=None), "warehouse_id": "w"}
    )
    first = provider._expression_sql()
    second = provider._expression_sql()
    assert first is not second


def test_the_snowflake_hold_names_only_what_is_held() -> None:
    reason, _fix = contract_validation.ContractValidator._EXPRESSIONS_HELD["snowflake"]
    assert "quality[] expression or invariant" in reason


@pytest.mark.parametrize("dialect", ["ansi", "bigquery", "databricks"])
def test_an_identifier_or_string_that_spells_an_operator_is_not_one(dialect: str) -> None:
    for text in ("similarity_score > 0.5", "sep <> '~'", "name <> 'SIMILARLY'"):
        guarded = qe.guard_expression(
            text, dialect=dialect, declared=["similarity_score", "sep", "name"]
        )
        assert guarded.sql


def test_a_local_expose_with_another_format_is_still_a_candidate_for_a_reference() -> None:
    from fluid_build.build_runners._reference_files import unreadable_reason

    expose = {
        "exposeId": "a",
        "binding": {
            "platform": "local",
            "format": "iceberg",
            "location": {"path": "out/a.parquet"},
        },
    }
    assert unreadable_reason(expose) is None


def test_each_failing_rule_is_counted_once_in_junit_the_checks_and_the_results_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """A failed quality[] rule, a failed invariant and a failed dq rule are each one test case
    and one results row, with no second roll-up case for the same failure."""
    import xml.etree.ElementTree as ET

    from fluid_build.cli import test as test_cmd
    from fluid_build.cli._test_results_databricks import results_rows
    from tests.cli.test_fluid_test_declared_rules import (
        DATE_OF_TS,
        ROWS_SHIFTED,
        _contract,
        _write_beds,
    )

    contract = _contract(quality=[DATE_OF_TS])
    contract["exposes"][0]["contract"]["invariants"] = [
        {"id": "bloom_not_before_2030", "check": "bloom_date > DATE '2030-01-01'"}
    ]
    contract["exposes"][0]["contract"]["dq"]["rules"].append(
        {
            "id": "bed_height_known",
            "type": "completeness",
            "selector": "bloom_date",
            "threshold": 2.0,
            "operator": ">=",
            "severity": "warn",
        }
    )
    _write_beds(tmp_path / "beds.parquet", ROWS_SHIFTED)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    report = ContractValidator(path, use_cache=False, track_history=False).validate()
    failed = {c.rule_id for c in report.checks if not c.passed}
    assert failed == {"bloom_is_date_of_planting", "bloom_not_before_2030", "bed_height_known"}

    out = tmp_path / "out.xml"
    test_cmd._output_junit(report, str(out))
    cases = ET.parse(out).getroot().iter("testcase")
    names = [c.get("name") for c in cases if c.find("failure") is not None]
    for rule in failed:
        assert sum(1 for n in names if n.endswith(rule)) == 1, (rule, names)
    assert not any(n == "quality" for n in names)  # no roll-up for a failure a rule carries

    rows = results_rows(report, contract, run_id="run-1", fluid_version="0.7.7")
    for rule in failed:
        assert sum(1 for r in rows if r["rule_id"] == rule and not r["passed"]) == 1, rule
    # the one structural roll-up row of the category must not repeat a failure a rule carries
    assert not any(r["rule_type"] == "structure" and r["rule_id"] == "quality" for r in rows)
    assert sum(1 for c in report.checks if not c.passed) == len(failed)


def test_a_rule_the_provider_returned_no_result_for_is_listed_not_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.cli.contract_validation import ContractValidator as V
    from fluid_build.providers.local_validation import LocalValidationProvider as P

    original = P.run_quality_results

    def fewer(self: Any, spec: Any, rules: Any) -> Any:
        got = original(self, spec, rules)
        return [r for r in got if r.rule_id != "bloom_is_date_of_planting"]

    monkeypatch.setattr(P, "run_quality_results", fewer)
    from tests.cli.test_fluid_test_declared_rules import (
        DATE_OF_TS,
        ROWS_OK,
        _contract,
        _write_beds,
    )

    _write_beds(tmp_path / "beds.parquet", ROWS_OK)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(quality=[DATE_OF_TS])), encoding="utf-8")
    report = V(path, use_cache=False, track_history=False).validate()
    check = next(c for c in report.checks if c.rule_id == "bloom_is_date_of_planting")
    assert check.passed is False and check.actual == "not executed"


def test_a_generic_issue_is_not_read_as_a_rule_named_rules_or_location(tmp_path: Path) -> None:
    """The provider's generic issue paths end in ``rules`` and ``location``; a rule with such an id
    must not take the issue and leave its neighbours recorded as passed."""
    from tests.cli.test_fluid_test_declared_rules import _contract

    contract = _contract(
        quality=[
            {"rule": "rules", "expression": "bed_id IS NOT NULL", "severity": "error"},
            {"rule": "location", "expression": "bed_id IS NOT NULL", "severity": "error"},
            {"rule": "amount_pos", "expression": "bed_id IS NOT NULL", "severity": "error"},
        ]
    )
    contract["exposes"][0]["binding"]["location"]["path"] = "missing.parquet"
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    report = ContractValidator(path, use_cache=False, track_history=False).validate()
    checks = {c.rule_id: c for c in report.checks if c.category == "quality"}
    for rule in ("rules", "location", "amount_pos"):
        assert checks[rule].passed is False and checks[rule].actual == "not executed", rule
