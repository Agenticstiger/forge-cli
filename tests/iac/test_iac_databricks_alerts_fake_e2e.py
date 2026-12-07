# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Owner breach alerts through the real ``fluid`` CLI, ``tofu`` and provider, against a stand-in.

What real ``tofu`` and ``databricks/databricks`` 1.140.0 do with the ``databricks_alert_v2``
the module emits (``iac/providers/databricks_alerts.py``): the alert is created with the owner
subscribed, a second plan is empty, removing the SLO deletes only the alert and is not gated,
and an ``onBreach`` channel the contract cannot route stops ``fluid validate`` and the apply.

An alert someone moved to the workspace trash is still read as present by the provider, and
it refuses to change or delete it there. ``fluid apply`` and ``fluid plan --tofu`` drop it from
the state first, so the plan creates it again; a dry run says so and writes no state.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from fluid_build.iac import runner

from ._databricks_cli import (  # noqa: F401 (plugin_cache is a fixture)
    apply_contract,
    isolate_workspace,
    make_contract,
    plugin_cache,
    run_fluid,
    write_contract,
)
from ._fake_databricks import FakeDatabricks

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.databricks,
    pytest.mark.skipif(runner.tofu_path() is None, reason="tofu binary not installed"),
]

OWNER = "curator@library.example.org"


@pytest.fixture
def fake() -> Iterator[FakeDatabricks]:
    server = FakeDatabricks().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def workspace(monkeypatch, tmp_path: Path, fake: FakeDatabricks, plugin_cache: str) -> Path:
    isolate_workspace(
        monkeypatch,
        tmp_path,
        host=fake.endpoint,
        warehouse_id=fake.warehouse_id,
        plugin_cache=plugin_cache,
    )
    return tmp_path


def _watched() -> Dict[str, Any]:
    contract = make_contract()
    contract["metadata"]["owner"]["email"] = OWNER
    contract["exposes"][0]["qos"] = {"freshnessSLO": "PT1H"}
    return contract


def _only_alert(fake: FakeDatabricks) -> Dict[str, Any]:
    [alert] = fake.alerts.values()
    return alert


def test_an_owner_and_an_slo_create_an_alert_that_emails_the_owner(workspace, fake, capfd):
    path = write_contract(workspace, _watched())
    rc, out = run_fluid(capfd, "generate", "iac", path, "--out", "iac", "--validate")
    assert rc == 0, out

    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    alert = _only_alert(fake)
    assert alert["display_name"] == "fluid dbx.fake.orders: orders data quality"
    assert alert["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]
    assert "FROM system.data_quality_monitoring.table_results" in alert["query_text"]
    assert alert["schedule"]["pause_status"] == "UNPAUSED"
    assert "owner breach alerts for orders" in out and OWNER not in out
    assert fake.unknown == []

    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0, out
    assert "tofu plan: +0 ~0 -0" in out


def test_removing_the_slo_deletes_only_the_alert_and_is_not_gated(workspace, fake, capfd):
    contract = _watched()
    path = write_contract(workspace, contract)
    assert apply_contract(capfd, path)[0] == 0
    [alert_id] = fake.alerts

    contract["exposes"][0].pop("qos")
    write_contract(workspace, contract)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert fake.alerts == {} and alert_id in fake.trashed_alerts
    assert "main.sales.orders" in fake.tables
    assert fake.unknown == []


def test_a_job_without_notifications_emails_the_owner_on_failure(workspace, fake, capfd):
    contract = _watched()
    contract["builds"] = [
        {
            "id": "dbt_daily",
            "engine": "dbt",
            "pattern": "hybrid-reference",
            "repository": "https://github.com/o/r?tag=v1.2.0",
            "properties": {"model": "orders"},
            "outputs": ["orders"],
            "execution": {"runtime": {"platform": "databricks"}},
        }
    ]
    path = write_contract(workspace, contract)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    [job] = fake.jobs.values()
    assert job["settings"]["email_notifications"] == {"on_failure": [OWNER]}


def test_an_on_breach_channel_stops_validate_and_the_apply_with_the_way_out(workspace, fake, capfd):
    contract = _watched()
    contract["exposes"][0]["observability"] = {
        "onBreach": [{"type": "slack", "channel": "#circulation", "severity": "warning"}]
    }
    path = write_contract(workspace, contract)
    rc, out = run_fluid(capfd, "validate", path)
    assert rc != 0
    assert "observability.onBreach[0] is a slack alert" in out
    assert "Remove the entry; the owner alert needs no onBreach entry." in out

    rc, out = apply_contract(capfd, path)
    assert rc != 0 and "observability.onBreach[0] is a slack alert" in out
    assert fake.alerts == {}


def _alert_address(workspace: Path) -> str:
    [module] = workspace.glob(".fluid/iac/databricks/*/main.tf.json")
    [name] = json.loads(module.read_text(encoding="utf-8"))["resource"]["databricks_alert_v2"]
    return f"databricks_alert_v2.{name}"


def _state_addresses(workspace: Path) -> List[str]:
    [state] = workspace.glob(".fluid/iac/databricks/*/terraform.tfstate")
    doc = json.loads(state.read_text(encoding="utf-8"))
    return [
        f"{r['type']}.{r['name']}" for r in doc.get("resources") or [] if r["mode"] == "managed"
    ]


def _applied_then_trashed(
    workspace: Path, fake: FakeDatabricks, capfd, contract: Dict[str, Any]
) -> Tuple[str, str, str]:
    """Apply ``contract``, then trash its alert as a workspace user would: ``(path, the trashed
    alert's id, its address)``."""
    path = write_contract(workspace, contract)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    [alert_id] = fake.alerts
    fake.trash_alert(alert_id)
    return path, alert_id, _alert_address(workspace)


def test_an_alert_moved_to_the_trash_is_created_again(workspace, fake, capfd):
    path, trashed, address = _applied_then_trashed(workspace, fake, capfd, _watched())

    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0, out
    assert f"trashed: {address} is in the trash: fluid apply drops it from the state" in out
    assert "a dry run writes no state" in out and "tofu plan: +0 ~0 -0" in out
    assert address in _state_addresses(workspace)

    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert f"trashed: {address} is in the trash: dropped from the state, so this plan " in out
    assert "tofu plan: +1 ~0 -0" in out and OWNER not in out
    [(alert_id, alert)] = fake.alerts.items()
    assert alert_id != trashed and fake.trashed_alerts[trashed]["lifecycle_state"] == "DELETED"
    assert alert["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]

    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0, out
    assert "tofu plan: +0 ~0 -0" in out and "is in the trash" not in out
    assert fake.unknown == []


def test_an_alert_changed_while_in_the_trash_is_created_again_with_the_change(
    workspace, fake, capfd
):
    contract = _watched()
    path, trashed, address = _applied_then_trashed(workspace, fake, capfd, contract)

    contract["metadata"]["owner"]["email"] = "keeper@library.example.org"
    write_contract(workspace, contract)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert "in trash folder" not in out and "tofu plan: +1 ~0 -0" in out
    [alert] = fake.alerts.values()
    assert alert["evaluation"]["notification"]["subscriptions"] == [
        {"user_email": "keeper@library.example.org"}
    ]
    # The trashed one is left as it was, in the trash.
    left = fake.trashed_alerts[trashed]
    assert left["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]
    assert f"trashed: {address} is in the trash: dropped from the state, so this plan " in out


def test_dropping_the_slo_of_an_alert_in_the_trash_applies_cleanly(workspace, fake, capfd):
    contract = _watched()
    path, trashed, address = _applied_then_trashed(workspace, fake, capfd, contract)

    contract["exposes"][0].pop("qos")
    write_contract(workspace, contract)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert f"trashed: {address} is in the trash: dropped from the state; the contract " in out
    assert "already trashed" not in out
    assert address not in _state_addresses(workspace)
    # Left in the trash, as it was: forge-cli never deletes it for good.
    assert fake.alerts == {} and fake.trashed_alerts[trashed]["lifecycle_state"] == "DELETED"
    assert "main.sales.orders" in fake.tables


def test_a_saved_plan_creates_again_an_alert_moved_to_the_trash(workspace, fake, capfd):
    path, trashed, address = _applied_then_trashed(workspace, fake, capfd, _watched())

    plan = str(workspace / "plan.json")
    rc, out = run_fluid(capfd, "plan", path, "--tofu", "--out", plan)
    assert rc == 0, out
    assert f"trashed: {address} is in the trash: dropped from the state, so this plan " in out
    assert "tofu plan: +1 ~0 -0" in out

    rc, out = run_fluid(capfd, "apply", plan, "--yes")
    assert rc == 0, out
    # The saved plan is applied as it was made: no second check, no second drop.
    assert "trashed:" not in out and "tofu apply complete: +1 ~0 -0" in out
    [(alert_id, alert)] = fake.alerts.items()
    assert alert_id != trashed and address in _state_addresses(workspace)
    assert alert["evaluation"]["notification"]["subscriptions"] == [{"user_email": OWNER}]

    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0 and "tofu plan: +0 ~0 -0" in out, out


def _refused_drop(workspace: Path, fake: FakeDatabricks, capfd, verb: str, *rest: str) -> str:
    """Run ``fluid <verb> <contract> <rest>`` over a contract whose alert is in the trash and whose state the
    backend refuses to write; its output, once it stopped with the way out and nothing changed:
    the state as it was, the trash as it was."""
    path, trashed, address = _applied_then_trashed(workspace, fake, capfd, _watched())
    [state] = workspace.glob(".fluid/iac/databricks/*/terraform.tfstate")
    before = state.read_bytes()
    state.chmod(0o444)  # the backend refuses the write
    try:
        rc, out = run_fluid(capfd, verb, path, *rest)
    finally:
        state.chmod(0o644)

    assert rc != 0
    assert "opentofu_trashed_not_dropped" in out
    assert f"tofu -chdir={state.parent.relative_to(workspace)} state rm {address}" in out
    assert OWNER not in out and "tofu plan:" not in out
    assert state.read_bytes() == before
    assert fake.alerts == {} and list(fake.trashed_alerts) == [trashed]
    assert sorted(p.name for p in state.parent.glob("*tfstate*")) == ["terraform.tfstate"]
    return out


_NEEDS_A_USER = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes a read-only state file"
)


@_NEEDS_A_USER
def test_a_state_that_refuses_the_drop_stops_the_run_with_the_command(workspace, fake, capfd):
    out = _refused_drop(workspace, fake, capfd, "apply", "--yes")
    assert "Error acquiring the state lock" in out and "permission denied" in out
    assert "\x1b" not in out and "\\x1b" not in out


@_NEEDS_A_USER
def test_a_plan_over_a_state_that_refuses_the_drop_stops_and_writes_nothing(workspace, fake, capfd):
    out = _refused_drop(
        workspace, fake, capfd, "plan", "--tofu", "--out", str(workspace / "plan.json")
    )
    assert "a role that may write the state" in " ".join(out.split())
    assert not (workspace / "plan.json").exists()
