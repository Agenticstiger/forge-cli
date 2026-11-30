# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Owner breach alerts through the real ``fluid`` CLI, ``tofu`` and provider, against a stand-in.

What real ``tofu`` and ``databricks/databricks`` 1.140.0 do with the ``databricks_alert_v2``
the module emits (``iac/providers/databricks_alerts.py``): the alert is created with the owner
subscribed, a second plan is empty, removing the SLO deletes only the alert and is not gated,
and an ``onBreach`` channel the contract cannot route stops ``fluid validate`` and the apply.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator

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
