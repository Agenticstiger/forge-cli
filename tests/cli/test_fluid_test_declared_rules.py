# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` runs every declared rule: ``contract.quality[]`` expressions and
``contract.invariants[]``, on local DuckDB, and lists the ones it cannot run as not executed
at their severity, so a rule that protects nothing never reads green."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli.contract_validation import ContractValidator  # noqa: E402

ROWS_OK = [("b1", "2026-03-01 08:00:00", "2026-03-01"), ("b2", "2026-03-02 09:30:00", "2026-03-02")]
ROWS_SHIFTED = [
    ("b1", "2026-03-01 08:00:00", "2026-03-02"),
    ("b2", "2026-03-02 09:30:00", "2026-03-03"),
]


def _write_beds(path: Path, rows: List[tuple]) -> None:
    con = duckdb.connect()
    con.execute("CREATE TABLE beds (bed_id VARCHAR, planted_at TIMESTAMP, bloom_date DATE)")
    for row in rows:
        con.execute("INSERT INTO beds VALUES (?, CAST(? AS TIMESTAMP), CAST(? AS DATE))", row)
    con.execute(f"COPY beds TO '{path}' (FORMAT PARQUET)")
    con.close()


def _contract(
    *,
    quality: Optional[List[Dict[str, Any]]] = None,
    invariants: Optional[List[Dict[str, Any]]] = None,
    platform: str = "local",
) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "schema": [
            {"name": "bed_id", "type": "STRING", "required": True},
            {"name": "planted_at", "type": "TIMESTAMP", "required": True},
            {"name": "bloom_date", "type": "DATE", "required": True},
        ],
        "dq": {
            "rules": [
                {
                    "id": "bed_key_unique",
                    "type": "uniqueness",
                    "selector": "bed_id",
                    "threshold": 1.0,
                    "operator": ">=",
                    "severity": "critical",
                }
            ]
        },
    }
    if quality is not None:
        contract["quality"] = quality
    if invariants is not None:
        contract["invariants"] = invariants
    binding: Dict[str, Any] = {
        "platform": platform,
        "format": "parquet",
        "location": {"path": "beds.parquet"},
    }
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Beds",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {"exposeId": "beds", "kind": "table", "binding": binding, "contract": contract}
        ],
    }


def _validate(tmp_path: Path, contract: Dict[str, Any], rows: List[tuple]):
    _write_beds(tmp_path / "beds.parquet", rows)
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return ContractValidator(path, use_cache=False, track_history=False, check_data=True).validate()


def _checks(report) -> Dict[str, Any]:
    return {c.rule_id: c for c in report.checks if c.category == "quality"}


DATE_OF_TS = {
    "rule": "bloom_is_date_of_planting",
    "expression": "bloom_date = CAST(planted_at AS DATE)",
    "severity": "error",
}


def test_a_failing_quality_expression_is_run_and_fails_the_report(tmp_path: Path) -> None:
    report = _validate(tmp_path, _contract(quality=[DATE_OF_TS]), ROWS_SHIFTED)
    checks = _checks(report)
    assert set(checks) == {"bed_key_unique", "bloom_is_date_of_planting"}
    failed = checks["bloom_is_date_of_planting"]
    assert failed.passed is False
    assert failed.severity == "error"
    assert "2 of 2" in str(failed.actual)
    assert report.is_valid() is False
    assert report.get_summary()  # still renders


def test_a_passing_quality_expression_is_counted_as_passed(tmp_path: Path) -> None:
    report = _validate(tmp_path, _contract(quality=[DATE_OF_TS]), ROWS_OK)
    checks = _checks(report)
    assert checks["bloom_is_date_of_planting"].passed is True
    assert report.is_valid() is True


def test_a_null_row_fails_the_expression(tmp_path: Path) -> None:
    contract = _contract(
        quality=[
            {
                "rule": "height_known",
                "expression": "bloom_date > DATE '2000-01-01'",
                "severity": "error",
            }
        ]
    )
    path = tmp_path / "beds.parquet"
    con = duckdb.connect()
    con.execute("CREATE TABLE beds (bed_id VARCHAR, planted_at TIMESTAMP, bloom_date DATE)")
    con.execute("INSERT INTO beds VALUES ('b1', NULL, DATE '2026-03-01'), ('b2', NULL, NULL)")
    con.execute(f"COPY beds TO '{path}' (FORMAT PARQUET)")
    con.close()
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    report = ContractValidator(
        tmp_path / "contract.fluid.yaml", use_cache=False, track_history=False
    ).validate()
    check = _checks(report)["height_known"]
    assert check.passed is False
    assert "1 of 2" in str(check.actual)


def test_a_warning_expression_that_fails_is_recorded_without_failing_the_report(
    tmp_path: Path,
) -> None:
    contract = _contract(quality=[dict(DATE_OF_TS, severity="warning")])
    report = _validate(tmp_path, contract, ROWS_SHIFTED)
    check = _checks(report)["bloom_is_date_of_planting"]
    assert check.passed is False and check.severity == "warning"
    assert report.is_valid() is True


def test_a_refused_expression_is_not_executed_at_its_severity(tmp_path: Path) -> None:
    contract = _contract(
        quality=[
            {"rule": "has_total", "expression": "count(*) > 0", "severity": "error"},
            {"rule": "ends", "expression": "bed_id = 'x'; DROP TABLE beds", "severity": "info"},
        ]
    )
    report = _validate(tmp_path, contract, ROWS_OK)
    checks = _checks(report)
    for rule, severity in (("has_total", "error"), ("ends", "info")):
        assert checks[rule].passed is False
        assert checks[rule].actual == "not executed"
        assert checks[rule].severity == severity
    assert report.is_valid() is False  # the error-severity rule never read green


def test_an_engine_error_names_the_rule_engine_and_class_never_the_engine_text(
    tmp_path: Path,
) -> None:
    contract = _contract(
        quality=[
            {
                "rule": "bad_cast",
                "expression": "CAST(bed_id AS INTEGER) = 1",
                "severity": "error",
            }
        ]
    )
    report = _validate(tmp_path, contract, ROWS_OK)
    check = _checks(report)["bad_cast"]
    assert check.passed is False and check.actual == "not executed"
    assert "bad_cast" in check.message and "duckdb" in check.message.lower()
    assert "ConversionException" in check.message
    assert "b1" not in check.message  # DuckDB's own text quotes the offending value
    assert "Conversion Error" not in check.message


def test_the_checks_listing_keeps_one_entry_per_rule_id(tmp_path: Path) -> None:
    report = _validate(tmp_path, _contract(quality=[DATE_OF_TS]), ROWS_OK)
    ids = [c.rule_id for c in report.checks if c.category == "quality"]
    assert ids.count("bloom_is_date_of_planting") == 1
    assert ids.count("bed_key_unique") == 1
