# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A rule's error never prints the engine's own text: it can quote the data the engine choked
on. The message names the rule, the engine and the error's class."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.contract_validation import ContractValidator
from fluid_build.providers import quality_engine as qe

COLUMNS = [{"name": "bed_id"}, {"name": "height_cm"}]
QUOTED_VALUE = "tulip-0042"


class _EngineDown(Exception):
    pass


def _rule(rule_type: str = "completeness", **extra: Any) -> Dict[str, Any]:
    return {
        "id": "r",
        "type": rule_type,
        "selector": "bed_id",
        "threshold": 1.0,
        "operator": ">=",
        "severity": "error",
        **extra,
    }


def _raising(text: str):
    def run(sql: str) -> List[tuple]:
        raise _EngineDown(text)

    return run


@pytest.mark.parametrize("dialect", ["ansi", "bigquery", "databricks", "snowflake"])
def test_an_engine_error_names_rule_engine_and_class_for_every_dialect(dialect: str) -> None:
    (result,) = qe.execute_quality_checks(
        [_rule()], "t", _raising(f"bad value '{QUOTED_VALUE}'"), dialect=dialect, columns=COLUMNS
    )
    engine = qe.ENGINE_NAMES[dialect]
    assert result.passed is False and result.actual == "not executed"
    assert result.severity == "error"
    assert "Rule 'r'" in result.message and engine in result.message
    assert "_EngineDown" in result.message
    assert QUOTED_VALUE not in result.message and "bad value" not in result.message


def test_a_rule_forge_cannot_write_keeps_its_own_message() -> None:
    (result,) = qe.execute_quality_checks(
        [{"id": "r", "type": "valid_values", "selector": "cc"}],
        "t",
        lambda sql: [(0,)],
        dialect="oracle",
        columns=[
            {"name": "cc", "validationRules": [{"type": "regex", "constraint": "^[A-Z]{2}$"}]}
        ],
    )
    assert result.passed is False
    assert "no regular-expression test for SQL dialect 'oracle'" in result.message


def test_a_forge_side_failure_over_the_rows_names_only_its_class() -> None:
    # The count comes back as text that is not a number: the exception text would quote it.
    (result,) = qe.execute_quality_checks(
        [_rule()], "t", lambda sql: [(f"{QUOTED_VALUE}", 1)], dialect="ansi", columns=COLUMNS
    )
    assert result.passed is False
    assert QUOTED_VALUE not in result.message


def test_a_statement_stopped_at_its_deadline_says_so() -> None:
    def slow(sql: str) -> List[tuple]:
        raise qe.QueryTimeout(60)

    (result,) = qe.execute_quality_checks([_rule()], "t", slow, dialect="ansi", columns=COLUMNS)
    assert "QueryTimeout" in result.message and "stopped after 60 seconds" in result.message


def test_the_report_names_a_provider_exception_by_class_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers.local_validation import LocalValidationProvider

    def boom(self: Any, spec: Any, rules: Any) -> Any:
        raise RuntimeError(f"connection to host with token '{QUOTED_VALUE}' refused")

    monkeypatch.setattr(LocalValidationProvider, "run_quality_checks", boom)
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.beds",
        "name": "Beds",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "beds",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "beds.parquet"},
                },
                "contract": {
                    "schema": [{"name": "bed_id", "type": "STRING"}],
                    "dq": {"rules": [dict(_rule(), type="completeness")]},
                },
            }
        ],
    }
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    report = ContractValidator(path, use_cache=False, track_history=False).validate()
    messages = " ".join(i.message for i in report.issues)
    assert "RuntimeError" in messages
    assert QUOTED_VALUE not in messages and "refused" not in messages
