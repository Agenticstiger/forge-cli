# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt build into a governed BigQuery table gets its row access policies and policy tags back.

dbt-bigquery builds a ``table`` model, and an ``incremental`` one under ``--full-refresh``,
with CREATE OR REPLACE TABLE, which BigQuery documents drops every row access policy of the
table; the new table takes its schema from the SELECT, so the column policy tags go too.
``fluid apply --mode amend-and-build`` / ``replace-and-build`` on the OpenTofu engine
therefore applies the module a second time after such a build, with the data-loss gate on.

The first tests need neither dbt nor ``tofu``. The last runs the real ``tofu`` against the
in-process BigQuery stand-in (``tests/iac/_fake_bigquery.py``): after the table loses its
policies the way a dbt rebuild loses them, the second apply creates them again and leaves
the table in place.
"""

from __future__ import annotations

import argparse
import json
import logging
import time
import types
from pathlib import Path
from typing import Any, Dict, Tuple

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import runner
from tests.iac.test_iac_gcp_governance_plan import (  # noqa: F401  (fake, tofu_env: fixtures)
    PROJECT,
    ROW_POLICIES,
    TABLE,
    _actions,
    _addresses,
    _apply,
    _live,
    _plan,
    _row_filtered,
    fake,
    tofu_env,
)

pytestmark = pytest.mark.unit

ANALYSTS = "group:analysts@company.example"


def _contract(
    *, governed: bool = True, engine_name: str = "dbt-bigquery", **build: Any
) -> Dict[str, Any]:
    exposure: Dict[str, Any] = {
        "exposeId": "orders",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {"project": "garden-demo-001", "dataset": "sales", "table": "orders"},
        },
        "contract": {
            "schema": [
                {"name": "order_id", "type": "string", "required": True},
                {"name": "consent", "type": "boolean"},
            ]
        },
    }
    if governed:
        exposure["policy"] = {
            "authz": {
                "rowFilters": [
                    {"principal": ANALYSTS, "name": "consented", "where": "consent = true"}
                ]
            }
        }
    return {
        "fluidVersion": "0.7.7",
        "id": "garden.orders",
        "exposes": [exposure],
        "builds": [{"id": "orders", "engine": engine_name, "properties": {}, **build}],
    }


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """The builds return ``build_rc``, the post-build hook does nothing, and every second
    apply is recorded in ``applied`` and returns ``again_rc`` instead of running."""
    state = types.SimpleNamespace(applied=[], kwargs=[], build_rc=0, again_rc=0, refuse=None)
    monkeypatch.setattr(engine, "after_builds", lambda *a, **k: None)
    monkeypatch.setattr(
        "fluid_build.build_runners.run_builds_from_args", lambda *a, **k: state.build_rc
    )

    def _apply_again(args: Any, logger: Any, contract: Any = None, **kwargs: Any) -> int:
        state.applied.append(args)
        state.kwargs.append(kwargs)
        if state.refuse:
            raise CLIError(1, "opentofu_data_loss_gate", {"error": state.refuse})
        return state.again_rc

    monkeypatch.setattr(engine, "apply_via_opentofu", _apply_again)
    return state


def _run(document: Dict[str, Any], **options: Any) -> int:
    args = argparse.Namespace(
        **{"dry_run": False, "build_id": None, "allow_data_loss": True, **options}
    )
    return engine.build_after_apply(args, logging.getLogger("test"), document, {})


def test_a_dbt_build_into_a_governed_table_applies_again_with_the_gate_on(ran) -> None:
    assert _run(_contract()) == 0
    assert len(ran.applied) == 1
    assert ran.applied[0].allow_data_loss is False
    assert ran.kwargs == [{"redeclare": True}]


@pytest.mark.parametrize(
    "contract",
    [
        _contract(governed=False),
        _contract(engine_name="python"),
        # Inline SQL runs as forge's own build, whose BigQuery load keeps the policies.
        _contract(pattern="embedded-logic", properties={"sql": "SELECT TRUE AS consent"}),
        _contract(execution={"runtime": {"platform": "databricks"}}),
    ],
    ids=["ungoverned-table", "not-dbt", "inline-sql", "databricks-job"],
)
def test_nothing_is_applied_again_without_a_dbt_build_into_a_governed_table(
    ran, contract: Dict[str, Any]
) -> None:
    assert _run(contract) == 0
    assert ran.applied == []


def _expiring(**location: Any) -> Dict[str, Any]:
    contract = _contract(governed=False)
    [exposure] = contract["exposes"]
    exposure["contract"]["schema"].append({"name": "ordered_on", "type": "date"})
    exposure["binding"]["location"].update(location)
    exposure["lifecycle"] = {"retention": "P30D", "expire": True}
    return contract


def test_a_dbt_build_into_a_table_that_expires_applies_again(ran, capsys) -> None:
    """The generated project names no expiry, so the table that dbt made again has none."""
    assert _run(_expiring(partitionBy=["ordered_on"])) == 0
    assert ran.kwargs == [{"redeclare": True}] and ran.applied[0].allow_data_loss is False
    said = capsys.readouterr().out
    assert "partition expiry" in said and "row access policies" not in said


@pytest.mark.parametrize("change", ["no-expire", "a-view", "refused"])
def test_a_table_that_does_not_expire_is_not_applied_again(ran, change: str) -> None:
    contract = _expiring(partitionBy=["ordered_on"])
    [exposure] = contract["exposes"]
    if change == "no-expire":
        exposure["lifecycle"]["expire"] = False
    elif change == "a-view":
        exposure["binding"]["format"] = "bigquery_view"
    else:
        exposure["binding"]["location"]["partitionBy"] = ["consent"]
    assert _run(contract) == 0
    assert ran.applied == []


def test_a_refused_second_apply_says_that_the_old_rows_do_not_expire(ran) -> None:
    ran.refuse = "1 resource would be removed; `tofu` said more"
    with pytest.raises(CLIError) as refused:
        _run(_expiring(partitionBy=["ordered_on"]))
    error = str(refused.value.context["error"])
    assert "old rows do not expire" in error and "partition_by" in error
    assert "policies" not in error


def test_a_build_the_runner_reads_as_written_counts_as_written(
    ran, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner dispatches a contract's builds as written: a platform template that
    resolves to Databricks still runs dbt here, so the policies are declared again."""
    monkeypatch.setenv("GARDEN_RUNTIME", "databricks")
    assert _run(_contract(execution={"runtime": {"platform": "{{ env.GARDEN_RUNTIME }}"}})) == 0
    assert len(ran.applied) == 1


def _built_by_dbt(monkeypatch: pytest.MonkeyPatch, workspace: Path, model: Dict[str, Any]) -> str:
    """A contract file whose dbt project (``repository: ./``) a build writes ``target/
    manifest.json`` into, as dbt does, with ``model`` building ``garden-demo-001.sales.orders``.
    Returns the contract file's path."""
    (workspace / "dbt_project.yml").write_text("name: garden\n", encoding="utf-8")
    node = {
        "resource_type": "model",
        "name": "orders",
        "database": "garden-demo-001",
        "schema": "sales",
        "alias": "orders",
        "original_file_path": "models/marts/orders.sql",
        "config": {"materialized": "table"},
        "columns": {},
        **model,
    }

    def build(*_a: Any, **_k: Any) -> int:
        (workspace / "target").mkdir(exist_ok=True)
        manifest = {"nodes": {"model.garden.orders": node}}
        results = {"results": [{"unique_id": "model.garden.orders", "status": "success"}]}
        (workspace / "target" / "manifest.json").write_text(json.dumps(manifest), "utf-8")
        (workspace / "target" / "run_results.json").write_text(json.dumps(results), "utf-8")
        return 0

    monkeypatch.setattr("fluid_build.build_runners.run_builds_from_args", build)
    path = workspace / "contract.fluid.yaml"
    path.write_text("id: garden.orders\n", encoding="utf-8")
    return str(path)


def test_a_model_that_leaves_required_columns_nullable_is_named(
    ran, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _built_by_dbt(monkeypatch, tmp_path, {})
    assert _run(_contract(), contract=path) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "dbt model orders (models/marts/orders.sql)" in out
    assert "garden-demo-001.sales.orders (expose orders)" in out
    assert "no enforced contract" in out and "order_id NULLABLE" in out
    assert len(ran.applied) == 1


@pytest.mark.parametrize(
    ("mode", "named"), [("amend-and-build", False), ("replace-and-build", True)]
)
def test_an_incremental_model_is_named_only_under_a_full_refresh(
    ran,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    named: bool,
) -> None:
    """dbt merges into an incremental model's table, which keeps its schema and policies;
    only ``--full-refresh`` (``--mode replace-and-build``) rebuilds it."""
    path = _built_by_dbt(monkeypatch, tmp_path, {"config": {"materialized": "incremental"}})
    assert _run(_contract(), contract=path, mode=mode) == 0
    assert ("dbt model orders" in capsys.readouterr().out) is named


def test_a_contracted_model_is_not_named(
    ran, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    held = {
        "config": {"materialized": "table", "contract": {"enforced": True}},
        "columns": {"order_id": {"constraints": [{"type": "not_null"}]}},
    }
    path = _built_by_dbt(monkeypatch, tmp_path, held)
    assert _run(_contract(), contract=path) == 0
    assert "dbt model" not in capsys.readouterr().out


def test_a_manifest_older_than_the_build_is_not_read(
    ran, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _built_by_dbt(monkeypatch, tmp_path, {})
    monkeypatch.setattr("fluid_build.build_runners.run_builds_from_args", lambda *a, **k: 0)
    (tmp_path / "target").mkdir()
    (tmp_path / "target" / "manifest.json").write_text(
        json.dumps({"nodes": {"model.garden.orders": {"resource_type": "model"}}}), "utf-8"
    )
    earlier = time.time() - 3600
    import os

    os.utime(tmp_path / "target" / "manifest.json", (earlier, earlier))
    assert _run(_contract(), contract=path) == 0
    assert "dbt model" not in capsys.readouterr().out


def test_a_dry_run_applies_nothing_again(ran) -> None:
    _run(_contract(), dry_run=True)
    assert ran.applied == []


@pytest.mark.parametrize(
    ("added", "options"),
    [
        ({"builds": {"id": "load", "engine": "python", "properties": {}}}, {"build_id": "load"}),
        # Only the GCP module declares the BigQuery table's policies.
        (
            {"exposes": {"exposeId": "orders_copy", "binding": {"platform": "snowflake"}}},
            {"provider": "snowflake"},
        ),
    ],
    ids=["build-id-names-another-build", "another-clouds-module"],
)
def test_a_run_of_another_build_or_cloud_applies_nothing_again(
    ran, added: Dict[str, Any], options: Dict[str, Any]
) -> None:
    contract = _contract()
    for key, entry in added.items():
        contract[key].append(entry)
    assert _run(contract, **options) == 0
    assert ran.applied == []


def test_a_failed_build_is_still_followed_by_the_second_apply(ran) -> None:
    ran.build_rc = 1
    assert _run(_contract()) == 1
    assert len(ran.applied) == 1


def test_a_failed_second_apply_fails_the_run(ran) -> None:
    ran.again_rc = 3
    assert _run(_contract()) == 3


def test_a_refused_second_apply_says_the_table_is_ungoverned_and_why(ran) -> None:
    ran.refuse = (
        "plan destroys 1 resource(s); `tofu` does not snapshot data, re-run with "
        "--allow-data-loss to proceed"
    )
    with pytest.raises(CLIError) as raised:
        _run(_contract())
    assert raised.value.event == "apply_governance_after_build_refused"
    message = raised.value.context["error"]
    assert "plan destroys 1 resource(s)" in message
    assert "--allow-data-loss does not apply to this step" in message
    assert "re-run with" not in message


class _Stop(Exception):
    """Stops the engine once it is opened."""


@pytest.mark.parametrize("redeclare", [False, True])
def test_a_redeclaration_plans_afresh_and_reports_nothing(
    monkeypatch: pytest.MonkeyPatch, redeclare: bool
) -> None:
    calls: Dict[str, Any] = {"bound": 0}

    def _bound(*_: Any) -> None:
        calls["bound"] += 1

    def _open(*_: Any, **kwargs: Any) -> None:
        calls["open"] = kwargs
        raise _Stop

    monkeypatch.setattr(engine, "_verify_plan_binding_for_opentofu", lambda *a: None)
    monkeypatch.setattr(engine, "_name_planned_env", lambda *a: None)
    monkeypatch.setattr(engine, "_name_planned_project", lambda *a: None)
    monkeypatch.setattr(engine, "_bound_tofu_plan", _bound)
    monkeypatch.setattr(engine, "_open_engine", _open)
    with pytest.raises(_Stop):
        engine._apply_via_opentofu(
            argparse.Namespace(), logging.getLogger("test"), {}, None, redeclare
        )
    assert calls["bound"] == (0 if redeclare else 1)
    first = not redeclare
    assert calls["open"] == {"bound": None, "with_report": first, "check_placement": first}


def _rebuilt(tmp_path, fake, tofu_env) -> Tuple[str, str, str]:
    """Apply the governed table, then leave it as CREATE OR REPLACE TABLE does: the same
    table, with no row access policy. Returns the table's key in the stand-in."""
    _live(_row_filtered(), tmp_path, fake, tofu_env)
    key = (PROJECT, "sales", "orders")
    assert sorted(fake.row_policies[key]) == ["analysts_consented", "fluid_all_rows"]
    fake.row_policies[key].clear()
    return key


@pytest.mark.integration
@pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH")
def test_the_second_apply_creates_the_row_access_policies_a_rebuild_dropped(
    tmp_path, fake, tofu_env
) -> None:
    key = _rebuilt(tmp_path, fake, tofu_env)

    plan = _plan(tmp_path, tofu_env)
    created = {address: _actions(plan, address) for address in _addresses(plan, ROW_POLICIES)}
    assert (_actions(plan, TABLE), list(created.values())) == (["no-op"], [["create"]] * 2)
    assert not engine._data_loss_blocked(plan["summary"], allow_data_loss=False)

    _apply(tmp_path, tofu_env)
    assert sorted(fake.row_policies[key]) == ["analysts_consented", "fluid_all_rows"]


@pytest.mark.integration
@pytest.mark.skipif(runner.tofu_path() is None, reason="needs `tofu` on PATH")
def test_a_rebuild_that_relaxes_a_required_column_is_refused_by_the_gate(
    tmp_path, fake, tofu_env
) -> None:
    """A CTAS's columns are NULLABLE: the contract's REQUIRED ``id`` cannot be put back in
    place, so the second apply plans the table's replacement, which the gate refuses."""
    key = _rebuilt(tmp_path, fake, tofu_env)
    for field in fake.tables[key]["schema"]["fields"]:
        field["mode"] = "NULLABLE"

    plan = _plan(tmp_path, tofu_env)
    assert _actions(plan, TABLE) == ["delete", "create"]
    assert engine._data_loss_blocked(plan["summary"], allow_data_loss=False)
