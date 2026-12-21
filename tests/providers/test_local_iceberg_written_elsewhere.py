# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A local Iceberg table another engine writes is reported as not checked.

The local provider lands the rows of an Iceberg expose it writes as one Parquet file and
publishes that file into the table. A Spark build on ``runtime: local`` writes its table
through a catalog, so there is no such file: ``fluid test`` and ``fluid verify`` name the
table as not checked and never look for ``<path>.parquet``. An expose the local writer
publishes is read from its landed Parquet file.
"""

from __future__ import annotations

import argparse
import copy
import logging
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli import build_parser
from fluid_build.cli import verify as verify_mod
from fluid_build.cli.contract_validation import ContractValidator
from fluid_build.providers.local_validation import LocalValidationProvider

pytestmark = pytest.mark.unit

SPARK_BUILD: Dict[str, Any] = {
    "id": "stream_loans",
    "engine": "spark",
    "properties": {"sql": "SELECT 1", "parameters": {"spark": {"runtime": "local"}}},
}
SQL_BUILD: Dict[str, Any] = {
    "id": "load_loans",
    "pattern": "embedded-logic",
    "engine": "sql",
    "properties": {"sql": "SELECT 1 AS loan_id, 'a' AS member"},
}


def _elsewhere(contract: Dict[str, Any], expose: Dict[str, Any]) -> str:
    from fluid_build.providers.local.planner import local_iceberg_written_elsewhere

    return local_iceberg_written_elsewhere(contract, expose)


WHY = "written by the Spark build through its catalog; forge reads no schema from it"


CONTRACT_TEXT = """
fluidVersion: 0.7.6
kind: DataProduct
id: example.library_loans_v1
name: Library loans
domain: library
metadata:
  layer: Bronze
  owner: {team: circulation-team}
exposes:
  - exposeId: loans
    kind: table
    binding:
      platform: local
      format: iceberg
      location:
        path: WAREHOUSE_PATH
        catalog: rest
        uri: http://localhost:8181/catalog
        warehouse: demo
        database: iceberg
        schema: library
        table: loans
    contract:
      schema:
        - {name: loan_id, type: integer}
"""


def _contract(builds: List[Dict[str, Any]], path: str = "warehouse/loans") -> Dict[str, Any]:
    loaded = yaml.safe_load(CONTRACT_TEXT.replace("WAREHOUSE_PATH", path))
    return {**loaded, "builds": copy.deepcopy(builds)}


def _loans_table(path: str = "warehouse/loans") -> Dict[str, Any]:
    return _contract([], path)["exposes"][0]


def _written(tmp_path: Path, contract: Dict[str, Any]) -> Path:
    target = tmp_path / "contract.fluid.yaml"
    with target.open("w", encoding="utf-8") as handle:
        yaml.safe_dump(contract, handle)
    return target


def test_the_reason_names_the_spark_build_and_its_catalog() -> None:
    contract = _contract([SPARK_BUILD])

    assert _elsewhere(contract, contract["exposes"][0]) == WHY


def test_the_reason_is_empty_for_an_expose_the_local_writer_publishes() -> None:
    contract = _contract([SQL_BUILD])

    assert _elsewhere(contract, contract["exposes"][0]) == ""


def test_the_reason_is_empty_for_a_binding_that_is_not_a_local_iceberg_table() -> None:
    contract = _contract([SPARK_BUILD])
    expose = {"exposeId": "loans", "binding": {"platform": "local", "format": "csv"}}

    assert _elsewhere(contract, expose) == ""


def test_the_reason_is_empty_for_an_expose_no_build_writes() -> None:
    contract = _contract([])

    assert _elsewhere(contract, contract["exposes"][0]) == ""


def test_the_reason_names_the_engine_of_a_build_that_is_not_a_catalog_writer() -> None:
    flink = {"id": "flink_loans", "engine": "flink", "properties": {"sql": "SELECT 1"}}
    contract = _contract([flink])

    assert _elsewhere(contract, contract["exposes"][0]) == (
        "written by the flink build outside the local writer; forge reads no schema from it"
    )


def test_the_reason_is_empty_when_only_builds_the_local_writer_runs_name_no_outputs() -> None:
    contract = _contract([SQL_BUILD])
    contract["exposes"].append({**copy.deepcopy(contract["exposes"][0]), "exposeId": "members"})

    assert _elsewhere(contract, contract["exposes"][0]) == ""


def test_the_reason_is_empty_for_a_contract_the_schema_refuses() -> None:
    contract = _contract([{**SQL_BUILD, "outputs": [{"nested": ["loans"]}]}, SPARK_BUILD])

    assert isinstance(_elsewhere(contract, contract["exposes"][0]), str)


def test_the_provider_reads_the_declared_path_of_a_table_another_engine_writes(
    tmp_path: Path,
) -> None:
    contract = _contract([SPARK_BUILD])
    provider = LocalValidationProvider({"base_dir": str(tmp_path), "contract": contract})

    assert provider._resolve_path(contract["exposes"][0]) == str(tmp_path / "warehouse" / "loans")


def test_the_provider_lands_the_table_the_local_writer_publishes_as_parquet(
    tmp_path: Path,
) -> None:
    contract = _contract([SQL_BUILD])
    provider = LocalValidationProvider({"base_dir": str(tmp_path), "contract": contract})

    assert provider._resolve_path(contract["exposes"][0]) == str(
        tmp_path / "warehouse" / "loans.parquet"
    )


def test_the_provider_with_no_contract_decides_by_the_binding_alone(tmp_path: Path) -> None:
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})

    assert provider._resolve_path(_loans_table()) == str(tmp_path / "warehouse" / "loans.parquet")


def test_test_reports_the_table_as_not_checked_and_never_as_missing(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    (tmp_path / "warehouse" / "loans").mkdir(parents=True)
    validator = ContractValidator(
        _written(tmp_path, _contract([SPARK_BUILD])),
        provider_name="local",
        check_data=True,
        track_history=False,
    )

    report = validator.validate()

    messages = [issue.message for issue in report.issues]
    assert f"Table not checked: loans is {WHY}" in messages
    assert not any("does not exist" in message for message in messages)
    assert not any(issue.category == "missing_resource" for issue in report.issues)
    assert not report.resources_compared


def test_test_reads_the_landing_file_of_a_table_the_local_writer_publishes(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    validator = ContractValidator(
        _written(tmp_path, _contract([SQL_BUILD])),
        provider_name="local",
        check_data=True,
        track_history=False,
    )

    report = validator.validate()

    messages = [issue.message for issue in report.issues]
    assert not any("not checked" in message for message in messages)
    assert any("loans.parquet" in message and "does not exist" in message for message in messages)


def test_test_reads_a_published_table_whose_expose_carries_only_the_id_alias(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    contract = _contract([SQL_BUILD])
    contract["exposes"][0]["id"] = contract["exposes"][0].pop("exposeId")

    report = ContractValidator(
        _written(tmp_path, contract),
        provider_name="local",
        check_data=True,
        track_history=False,
    ).validate()

    messages = [issue.message for issue in report.issues]
    assert not any("not checked" in message for message in messages)
    assert any("loans.parquet" in message and "does not exist" in message for message in messages)


def test_test_says_quality_checks_are_not_run_for_a_table_another_engine_writes(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    contract = _contract([SPARK_BUILD])
    rules = [{"id": "ids", "type": "completeness", "selector": "loan_id"}]
    contract["exposes"][0]["contract"]["dq"] = {"rules": rules}

    report = ContractValidator(
        _written(tmp_path, contract),
        provider_name="local",
        check_data=True,
        track_history=False,
    ).validate()

    messages = [issue.message for issue in report.issues]
    assert f"Quality checks not run: the table is {WHY}" in messages
    assert not any("quality checks:" in message for message in messages)
    assert not any("loans.parquet" in message for message in messages)


def test_test_reads_no_file_for_a_table_another_engine_writes_when_judging_rules(
    tmp_path: Path,
) -> None:
    pytest.importorskip("duckdb")
    (tmp_path / "warehouse").mkdir()
    (tmp_path / "warehouse" / "loans.json").write_text('{"loan_id": 5}\n', encoding="utf-8")
    contract = _contract([SPARK_BUILD], "warehouse/loans.json")
    contract["fluidVersion"] = "0.7.7"
    rule = {"id": "positive", "type": "condition", "check": "loan_id > 0"}
    contract["exposes"][0]["contract"]["dq"] = {"rules": [rule]}

    report = ContractValidator(
        _written(tmp_path, contract),
        provider_name="local",
        check_data=True,
        track_history=False,
    ).validate()

    assert [
        check.name for check in report.checks if check.passed and "positive" in check.name
    ] == []


def _verify(contract: Path, *flags: str) -> int:
    args: argparse.Namespace = build_parser().parse_args(["verify", str(contract), *flags])
    return verify_mod.run(args, logging.getLogger("t"))


def test_verify_names_the_table_as_not_verified_with_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _written(tmp_path, _contract([SPARK_BUILD]))

    code = _verify(contract, "--require-every-port")

    out = capsys.readouterr()
    text = " ".join((out.out + out.err).split())
    assert code == 1
    assert f"Not checked: loans is {WHY}" in text
    assert "--require-every-port: 1 expose(s) were not verified: loans" in text
    assert "loans.parquet" not in text
