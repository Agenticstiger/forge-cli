# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build on Snowflake gets the table's grants, masks, row filter and tags back.

A dbt build or an embedded-SQL build that recreates a table with CREATE OR REPLACE drops what
``fluid apply`` attached to it. ``fluid apply --mode amend-and-build`` / ``replace-and-build``
on the OpenTofu engine therefore applies the Snowflake module a second time after a build that
ran on Snowflake, with the data-loss gate on. Neither the builds nor ``tofu`` run here; the live
proof is ``tests/iac/test_snowflake_governance_after_build_live.py``.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from tests.cli.test_apply_dbt_keeps_bigquery_governance import _run, ran  # noqa: F401  (ran)

pytestmark = pytest.mark.unit

READERS = "role:LIBRARY_READERS"


def _contract(**build: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "id": "library.loans",
        "accessPolicy": {"grants": [{"principal": READERS, "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "LIBRARY", "schema": "LENDING", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
        "builds": [{"id": "loans", **build}],
    }


def _sql(platform: str = "snowflake") -> Dict[str, Any]:
    return {
        "engine": "sql",
        "pattern": "embedded-logic",
        "properties": {"sql": "CREATE OR REPLACE TABLE LIBRARY.LENDING.LOANS AS SELECT 1 AS X"},
        "execution": {"runtime": {"platform": platform}},
    }


@pytest.mark.parametrize(
    "build",
    [
        _sql(),
        {"engine": "dbt-snowflake", "properties": {"model": "loans"}},
        {"engine": "dbt", "repository": "./transform"},
        {"engine": "dbt-core", "execution": {"runtime": {"platform": "snowflake"}}},
        {"engine": "python", "properties": {"script": "load.py"}},
        {"engine": "python", "execution": {"runtime": {"platform": "Snowflake"}}},
        # The engine names the adapter; the project's own profiles.yml may target Snowflake.
        {"engine": "dbt-snowflake", "execution": {"runtime": {"platform": "local"}}},
    ],
    ids=[
        "embedded-sql",
        "dbt-snowflake",
        "dbt",
        "dbt-core-on-snowflake",
        "script",
        "script-on-sf",
        "dbt-snowflake-local",
    ],
)
def test_a_build_on_snowflake_applies_the_module_again_with_the_gate_on(
    ran, build: Dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_contract(**build)) == 0
    assert len(ran.applied) == 1
    assert ran.applied[0].allow_data_loss is False
    assert ran.kwargs == [{"redeclare": True}]
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "grants, masking policies, row access policy, tags and data metric functions: applying them again"
        in out
    )


@pytest.mark.parametrize(
    "build",
    [
        # Inline SQL with no platform, or a local one, runs this machine's DuckDB.
        _sql(platform=""),
        _sql(platform="duckdb"),
        {"engine": "dbt-duckdb", "execution": {"runtime": {"platform": "duckdb"}}},
        {"engine": "dbt-bigquery", "properties": {}},
        # A declared platform says where the build runs, whatever its engine.
        {"engine": "dbt", "execution": {"runtime": {"platform": "gcp"}}},
        {"engine": "dbt", "execution": {"runtime": {"platform": "databricks"}}},
        {"engine": "python", "execution": {"runtime": {"platform": "local"}}},
        {"engine": "glue", "execution": {"runtime": {"platform": "aws"}}},
        {"engine": "flink", "properties": {}},
        {"engine": "kafka-connect", "pattern": "acquisition", "properties": {}},
    ],
    ids=[
        "inline-sql-local",
        "inline-sql-duckdb",
        "dbt-duckdb",
        "dbt-bigquery",
        "dbt-on-gcp",
        "databricks-job",
        "script-local",
        "glue-on-aws",
        "flink",
        "kafka-connect",
    ],
)
def test_nothing_is_applied_again_without_a_build_on_snowflake(ran, build: Dict[str, Any]) -> None:
    assert _run(_contract(**build)) == 0
    assert ran.applied == []


def test_only_the_selected_build_counts(ran) -> None:
    document = _contract(**_sql(platform="duckdb"))
    document["builds"].append({"id": "rebuild", **_sql()})
    assert _run(document, build_id="loans") == 0
    assert ran.applied == []
    assert _run(document, build_id="rebuild") == 0
    assert len(ran.applied) == 1


def test_a_platform_template_counts_as_it_resolves(ran, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner may read a contract's builds resolved (a plan's): an inline SQL build whose
    platform resolves to Snowflake ran there."""
    monkeypatch.setenv("LIBRARY_RUNTIME", "snowflake")
    assert _run(_contract(**_sql(platform="{{ env.LIBRARY_RUNTIME }}"))) == 0
    assert len(ran.applied) == 1


@pytest.mark.parametrize("build", [_sql(), {"engine": "dbt"}], ids=["inline-sql", "dbt"])
def test_a_platform_template_that_resolves_elsewhere_does_not_count(
    ran, monkeypatch: pytest.MonkeyPatch, build: Dict[str, Any]
) -> None:
    """The platform as written is a template, not Snowflake: it counts only as it resolves."""
    monkeypatch.setenv("LIBRARY_RUNTIME", "duckdb")
    build = {**build, "execution": {"runtime": {"platform": "{{ env.LIBRARY_RUNTIME }}"}}}
    assert _run(_contract(**build)) == 0
    assert ran.applied == []


def test_a_contract_on_another_cloud_is_not_applied_again_here(ran) -> None:
    document = _contract(engine="dbt", repository="./transform")
    document["exposes"][0]["binding"] = {
        "platform": "aws",
        "format": "parquet",
        "location": {"bucket": "library-loans", "path": "loans/"},
    }
    assert _run(document) == 0
    assert ran.applied == []


@pytest.mark.parametrize(("platform", "again"), [("snowflake", 1), ("aws", 0)])
def test_a_contract_that_cannot_be_read_again_is_judged_by_its_bindings(
    ran, monkeypatch: pytest.MonkeyPatch, platform: str, again: int
) -> None:
    """When the contract cannot be resolved again, a contract bound to Snowflake is applied
    again, and one bound elsewhere is not."""

    def _unreadable(*_a: Any, **_k: Any) -> Dict[str, Any]:
        raise OSError("the contract file is gone")

    monkeypatch.setattr(engine, "_load_contract", _unreadable)
    document = _contract(engine="dbt", repository="./transform")
    document["exposes"][0]["binding"]["platform"] = platform
    assert _run(document) == 0
    assert len(ran.applied) == again


def test_a_failed_build_still_applies_again_and_keeps_its_exit_code(ran) -> None:
    """A build that failed part way may already have recreated the table."""
    ran.build_rc = 1
    assert _run(_contract(**_sql())) == 1
    assert len(ran.applied) == 1


def test_the_second_apply_decides_the_exit_code_after_a_good_build(ran) -> None:
    ran.again_rc = 1
    assert _run(_contract(**_sql())) == 1


def test_a_dry_run_applies_nothing_again(ran) -> None:
    assert _run(_contract(**_sql()), dry_run=True) == 0
    assert ran.applied == []


def test_a_replacement_the_gate_refuses_is_reported_as_this_step(ran) -> None:
    ran.refuse = "the plan replaces snowflake_table.loans; `tofu` would drop its rows"
    with pytest.raises(CLIError) as raised:
        _run(_contract(**_sql()))
    assert raised.value.event == "apply_governance_after_build_refused"
    error = " ".join(raised.value.context["error"].split())
    assert "the plan replaces snowflake_table.loans" in error
    assert "`tofu` would drop" not in error
    assert "--allow-data-loss does not apply to this step" in error
    assert "the same columns and types" in error


def test_another_failure_of_the_second_apply_is_raised_as_it_is(
    ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fails(*_a: Any, **_k: Any) -> int:
        raise CLIError(1, "opentofu_apply_failed", {"error": "the warehouse is suspended"})

    monkeypatch.setattr(engine, "apply_via_opentofu", _fails)
    with pytest.raises(CLIError) as raised:
        _run(_contract(**_sql()))
    assert raised.value.event == "opentofu_apply_failed"
