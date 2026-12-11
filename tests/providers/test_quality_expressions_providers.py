# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``contract.quality[]`` expressions on each platform: BigQuery and Databricks run them with a
cost cap and a timeout (fake-backed), AWS lists every rule as not executed, Snowflake reports
the hold, and a platform with no live check never reads green."""

from __future__ import annotations

import types
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import contract_validation
from fluid_build.cli.contract_validation import ContractValidator
from fluid_build.providers import quality_expressions as qe
from fluid_build.providers.aws_validation import AWSValidationProvider
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider
from fluid_build.providers.databricks_validation import DatabricksValidationProvider

SCHEMA = [
    {"name": "bed_id", "type": "STRING"},
    {"name": "height_cm", "type": "INTEGER"},
]
EXPRESSION = {
    "id": "positive",
    "type": "expression",
    "selector": "",
    "expression": "height_cm > 0",
    "severity": "error",
}
DQ = {
    "id": "bed_known",
    "type": "completeness",
    "selector": "bed_id",
    "threshold": 1.0,
    "operator": ">=",
    "severity": "warning",
}


# -- BigQuery ------------------------------------------------------------------------------


class _Row:
    def __init__(self, *values: Any) -> None:
        self._values = values

    def values(self) -> tuple:
        return self._values


class _Job:
    def __init__(self, rows: List[_Row]) -> None:
        self._rows = rows
        self.result_timeout: Any = None

    def result(self, timeout: Any = None) -> List[_Row]:
        self.result_timeout = timeout
        return self._rows


class _BigQueryClient:
    def __init__(self) -> None:
        self.queries: List[Dict[str, Any]] = []

    def query(self, sql: str, job_config: Any = None) -> _Job:
        job = _Job([_Row(7, 2)] if "IS NOT TRUE" in sql else [_Row(1.0)])
        self.queries.append({"sql": sql, "job_config": job_config, "job": job})
        return job


@pytest.fixture()
def bigquery_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.providers import bigquery_validation as module

    stub = types.SimpleNamespace(QueryJobConfig=lambda **kwargs: types.SimpleNamespace(**kwargs))
    monkeypatch.setattr(module, "bigquery", stub, raising=False)


def test_bigquery_runs_an_expression_with_a_byte_cap_and_a_timeout(
    bigquery_stub: None,
) -> None:
    provider = BigQueryValidationProvider({"project_id": "garden-demo-001"})
    client = _BigQueryClient()
    provider._client = client
    spec = {
        "exposeId": "beds",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "properties": {"project": "garden-demo-001", "dataset": "plots", "table": "beds"}
            },
        },
        "contract": {"schema": SCHEMA},
    }
    issues = provider.run_quality_checks(spec, [EXPRESSION])
    expression_queries = [q for q in client.queries if "IS NOT TRUE" in q["sql"]]
    assert len(expression_queries) == 1
    config = expression_queries[0]["job_config"]
    assert config.maximum_bytes_billed == qe.MAX_BYTES_BILLED
    assert config.job_timeout_ms == int(qe.STATEMENT_TIMEOUT_SECONDS * 1000)
    assert expression_queries[0]["job"].result_timeout == qe.STATEMENT_TIMEOUT_SECONDS
    (issue,) = issues
    assert issue.path.endswith("positive") and "2 of 7" in issue.message
    assert "`height_cm` > 0" in expression_queries[0]["sql"]


def test_bigquery_dq_queries_keep_today_s_job_settings(bigquery_stub: None) -> None:
    provider = BigQueryValidationProvider({"project_id": "garden-demo-001"})
    client = _BigQueryClient()
    provider._client = client
    spec = {
        "exposeId": "beds",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "properties": {"project": "garden-demo-001", "dataset": "plots", "table": "beds"}
            },
        },
        "contract": {"schema": SCHEMA},
    }
    provider.run_quality_checks(spec, [DQ])
    assert client.queries and all(q["job_config"] is None for q in client.queries)


# -- Databricks ----------------------------------------------------------------------------


class _Api:
    def __init__(self) -> None:
        self.statements: List[Dict[str, Any]] = []

    def do(self, method: str, path: str, query: Any = None, body: Any = None, **kw: Any) -> Any:
        if method == "GET" and path.startswith("/api/2.1/unity-catalog/tables/"):
            return {
                "name": "beds",
                "table_type": "MANAGED",
                "columns": [
                    {"name": "bed_id", "type_text": "string", "type_name": "STRING"},
                    {"name": "height_cm", "type_text": "int", "type_name": "INT"},
                ],
            }
        assert method == "POST" and path.rstrip("/") == "/api/2.0/sql/statements", (method, path)
        self.statements.append(body)
        data = [["7", "2"]] if "IS NOT TRUE" in body["statement"] else [["1.0"]]
        columns = [{"name": "a", "type_name": "LONG"}, {"name": "b", "type_name": "LONG"}]
        return {
            "statement_id": "s",
            "status": {"state": "SUCCEEDED"},
            "manifest": {"schema": {"columns": columns[: len(data[0])]}},
            "result": {"data_array": data},
        }


def test_databricks_runs_an_expression_on_a_runner_with_a_statement_timeout() -> None:
    api = _Api()
    provider = DatabricksValidationProvider(
        {
            "client_factory": lambda: types.SimpleNamespace(api_client=api),
            "warehouse_id": "w",
        }
    )
    spec = {
        "exposeId": "beds",
        "binding": {
            "platform": "databricks",
            "location": {"database": "main", "schema": "plots", "table": "beds"},
        },
        "contract": {"schema": SCHEMA},
    }
    (result,) = provider.run_quality_results(spec, [EXPRESSION])
    assert result.passed is False and result.actual == "2 of 7 row(s) fail"
    assert result.severity == "error"
    statement = api.statements[0]["statement"]
    assert "FROM `main`.`plots`.`beds`" in statement and "IS NOT TRUE" in statement
    assert provider._expression_runner._sql._timeout == qe.STATEMENT_TIMEOUT_SECONDS


# -- AWS -----------------------------------------------------------------------------------


def test_aws_lists_every_rule_one_by_one_as_not_executed_at_its_severity() -> None:
    provider = AWSValidationProvider({"region": "eu-west-1"})
    results = provider.run_quality_results({"exposeId": "beds"}, [DQ, EXPRESSION])
    assert [(r.rule_id, r.severity, r.passed, r.actual) for r in results] == [
        ("bed_known", "warning", False, "not executed"),
        ("positive", "error", False, "not executed"),
    ]
    issues = provider.run_quality_checks({"exposeId": "beds"}, [DQ, EXPRESSION])
    assert [i.path.rsplit(".", 1)[-1] for i in issues] == ["bed_known", "positive"]
    assert all("not executed" in i.message for i in issues)


def test_aws_never_prints_an_exception_text(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AWSValidationProvider({"region": "eu-west-1"})
    text = " ".join(
        i.message for i in provider.run_quality_checks({"exposeId": "beds"}, [EXPRESSION])
    )
    assert "Failed to run quality checks" not in text


# -- the gathering layer -------------------------------------------------------------------


def _contract(platform: str) -> Dict[str, Any]:
    binding: Dict[str, Any] = {"platform": platform, "format": "parquet", "location": {"path": "x"}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Beds",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "beds",
                "kind": "table",
                "binding": binding,
                "contract": {
                    "schema": SCHEMA,
                    "quality": [
                        {"rule": "positive", "expression": "height_cm > 0", "severity": "error"},
                        {"rule": "tidy", "expression": "bed_id IS NOT NULL", "severity": "info"},
                    ],
                },
            }
        ],
    }


def _run(tmp_path: Path, contract: Dict[str, Any]):
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return ContractValidator(path, use_cache=False, track_history=False).validate()


def test_snowflake_reports_every_expression_not_executed_naming_the_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(contract_validation, "SNOWFLAKE_VALIDATION_AVAILABLE", False)
    report = _run(tmp_path, _contract("snowflake"))
    checks = {c.rule_id: c for c in report.checks if c.category == "quality"}
    assert set(checks) == {"positive", "tidy"}
    for check in checks.values():
        assert check.passed is False and check.actual == "not executed"
        assert "on hold" in check.message
    assert checks["positive"].severity == "error" and checks["tidy"].severity == "info"
    assert report.is_valid() is False


def test_a_platform_with_no_live_check_does_not_read_green(tmp_path: Path) -> None:
    report = _run(tmp_path, _contract("postgres"))
    checks = {c.rule_id: c for c in report.checks if c.category == "quality"}
    assert set(checks) == {"positive", "tidy"}
    assert all(not c.passed and c.actual == "not executed" for c in checks.values())
    assert "postgres" in checks["positive"].message


def test_no_data_runs_and_lists_nothing(tmp_path: Path) -> None:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract("local")), encoding="utf-8")
    report = ContractValidator(
        path, use_cache=False, track_history=False, check_data=False
    ).validate()
    assert [c for c in report.checks if c.category == "quality"] == []
