# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dq rule of ``type: condition`` in a Databricks dbt job and a Lakeflow pipeline.

The job writes it as one singular dbt test, like an invariant, with the dq severity word mapped
to dbt's two levels; the check reader that the Lakeflow lowering uses has no check for it, so it
refuses the rule by name rather than leave it unenforced; the data quality monitoring lowering
reads no condition."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac.providers import databricks_dbt_tests as dq

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

sys.path.insert(0, str(Path(__file__).parent))
import test_iac_databricks_dbt_tests as base  # noqa: E402


def _contract(**rule: Any) -> Dict[str, Any]:
    contract = base._contract(rules=[])
    contract["fluidVersion"] = "0.7.7"
    orders = contract["exposes"][0]
    orders["contract"]["dq"]["rules"] = [
        {
            "id": "amount_per_status",
            "type": "condition",
            "severity": "warn",
            "group": {
                "by": ["status"],
                "summaries": {"in_status": {"function": "count"}},
            },
            "check": "in_status >= 1 AND amount >= 0",
            "threshold": 0.9,
        },
        {"id": "loaded_after_id", "type": "condition", "severity": "critical", "check": "id >= 0"},
        *([{"type": "condition", **rule}] if rule else []),
    ]
    return contract


def test_each_condition_is_a_test_file_of_the_job_with_its_severity_mapped(
    tmp_path: Path,
) -> None:
    base._project(tmp_path)
    compiled = base._compile(_contract(), tmp_path)
    assert not compiled.refusals, base._kinds(compiled)
    uploaded = base._uploaded(compiled)
    tests = sorted(p for p in uploaded if p.startswith("tests/fluid_dq/orders/"))
    assert tests == [
        "tests/fluid_dq/orders/fluid_dq_amount_per_status.sql",
        "tests/fluid_dq/orders/fluid_dq_loaded_after_id.sql",
    ]
    sql, configs, _ = base._render(uploaded["tests/fluid_dq/orders/fluid_dq_amount_per_status.sql"])
    assert configs["severity"] == "warn" and configs["tags"] == [dq.TAG]
    assert "PARTITION BY `t`.`status`" in sql
    assert "100 * `violating` <= 10.0 * `covered`" in sql or "<= 10 * `covered`" in sql
    _, critical, _ = base._render(uploaded["tests/fluid_dq/orders/fluid_dq_loaded_after_id.sql"])
    assert critical["severity"] == "error"
    (job,) = compiled.jobs
    assert set(job.tests) == {"fluid_dq_amount_per_status", "fluid_dq_loaded_after_id"}


def test_the_expected_tests_name_the_conditions() -> None:
    contract = _contract()
    build = contract["builds"][0]
    names = {c.name for c in dq.expected_tests(contract, build)}
    assert {"fluid_dq_amount_per_status", "fluid_dq_loaded_after_id"} <= names


def test_a_condition_with_no_databricks_sql_is_refused_by_name(tmp_path: Path) -> None:
    base._project(tmp_path)
    compiled = base._compile(
        _contract(id="bad", check="amount LIKE 'x'", severity="error"), tmp_path
    )
    assert "databricks-job-dq-rule" in base._kinds(compiled)
    assert any("'bad'" in str(r) for r in compiled.refusals)


def test_a_condition_is_no_refusal_of_the_typed_checks_of_the_job(tmp_path: Path) -> None:
    base._project(tmp_path)
    compiled = base._compile(_contract(), tmp_path)
    assert not any("is not a type a check can run" in str(r) for r in compiled.refusals)
    assert not any("is a condition" in str(r) for r in compiled.refusals)


def test_the_lakeflow_check_reader_names_the_condition_it_cannot_lower() -> None:
    from fluid_build.util.dq_checks import read_rules

    contract = _contract()
    read = read_rules(contract, contract["exposes"])
    assert read.checks == []
    assert {r.rule_id for r in read.refusals} == {"amount_per_status", "loaded_after_id"}
    assert all("is a condition" in r.message for r in read.refusals)


def test_a_lakeflow_pipeline_refuses_a_condition_by_name(tmp_path: Path) -> None:
    import test_iac_databricks_lakeflow as lakeflow

    contract = lakeflow._contract()
    contract["exposes"][0]["contract"]["dq"]["rules"].append(
        {
            "id": "no_overlap",
            "type": "condition",
            "severity": "error",
            "check": "site_id IS NOT NULL",
        }
    )
    compiled = lakeflow._compile(contract, tmp_path)
    kinds = lakeflow._kinds(compiled)
    assert "databricks-lakeflow-rule-unexpressible" in kinds, kinds
    assert any("no_overlap" in str(r) and "is a condition" in str(r) for r in compiled.refusals)
