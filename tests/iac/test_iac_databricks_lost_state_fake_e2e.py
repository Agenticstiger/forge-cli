# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An apply whose earlier state is gone, through the real ``fluid`` CLI, ``tofu`` and provider,
against ``_fake_databricks.FakeDatabricks`` (issue #1601): the dbt job and the owner alert are the
same two objects afterwards, and no test of a removed rule is left to run."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

from fluid_build.iac import runner

from ._databricks_cli import (
    apply_contract,
    isolate_workspace,
    make_contract,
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

NAME = "fluid dbx.fake.orders dbt_daily (main.sales)"


@pytest.fixture
def fake() -> Iterator[FakeDatabricks]:
    server = FakeDatabricks().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def workspace(
    monkeypatch, tmp_path: Path, fake: FakeDatabricks, tofu_plugin_cache: Optional[Path]
) -> Path:
    isolate_workspace(
        monkeypatch,
        tmp_path,
        host=fake.endpoint,
        warehouse_id=fake.warehouse_id,
        plugin_cache=str(tofu_plugin_cache or tmp_path / "tofu-cache"),
    )
    (tmp_path / "dbt" / "models").mkdir(parents=True)
    (tmp_path / "dbt" / "dbt_project.yml").write_text("name: orders\nprofile: orders\n")
    (tmp_path / "dbt" / "models" / "orders.sql").write_text("select 1 as id\n")
    return tmp_path


def _contract(rules: int) -> Dict[str, Any]:
    """A monitored table with an owner to tell, and the dbt job that runs its first ``rules``
    completeness rules."""
    contract = make_contract()
    contract["metadata"]["owner"]["email"] = "curator@library.example.org"
    expose = contract["exposes"][0]
    expose["qos"] = {"freshnessSLO": "PT1H"}
    names = [column["name"] for column in expose["contract"]["schema"]]
    expose["contract"]["dq"] = {
        "rules": [
            {
                "id": f"filled_{index}",
                "type": "completeness",
                "selector": names[index],
                "threshold": 1.0,
                "operator": ">=",
                "severity": "error",
            }
            for index in range(rules)
        ]
    }
    contract["builds"] = [
        {
            "id": "dbt_daily",
            "engine": "dbt",
            "pattern": "hybrid-reference",
            "repository": "./dbt",
            "properties": {"model": "orders"},
            "outputs": ["orders"],
            "execution": {"runtime": {"platform": "databricks"}, "trigger": {"type": "manual"}},
        }
    ]
    return contract


def _tests(fake: FakeDatabricks) -> List[str]:
    return sorted(
        path.split("/fluid_dq/")[1] for path in fake.workspace_files if "/fluid_dq/" in path
    )


@pytest.fixture
def lost(workspace: Path, fake: FakeDatabricks, capfd) -> str:
    """A product applied with two rules, whose state is then gone and whose second rule too."""
    path = write_contract(workspace, _contract(rules=2))
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert len(fake.jobs) == len(fake.alerts) == 1
    assert _tests(fake) == ["orders/filled_0.sql", "orders/filled_1.sql"]
    shutil.rmtree(workspace / ".fluid" / "iac")
    write_contract(workspace, _contract(rules=1))
    fake.requests.clear()
    return path


def test_the_job_and_the_alert_are_taken_over_and_the_old_test_goes(lost, fake, capfd) -> None:
    jobs, alerts = set(fake.jobs), set(fake.alerts)

    rc, out = apply_contract(capfd, lost)

    assert rc == 0, out
    assert (set(fake.jobs), set(fake.alerts)) == (jobs, alerts)
    assert f"found again: job '{NAME}' (id {min(jobs)})" in out
    assert "found again: alert 'fluid main.sales.orders data quality'" in out
    assert _tests(fake) == ["orders/filled_0.sql"]
    assert "old tests: tests/fluid_dq/orders/filled_1.sql" in out
    assert "-0" in out  # nothing is destroyed on the way
    assert run_fluid(capfd, "verify", lost)[0] == 0
    fake.requests.clear()
    rc, out = apply_contract(capfd, lost)
    assert rc == 0 and "tofu plan: +0 ~0 -0" in out, out
    assert "found again" not in out and "old tests" not in out
    assert not [r for r in fake.requests if r[1].startswith("/api/2.2/jobs/list")]
    assert fake.unknown == []


def test_a_dry_run_finds_them_and_changes_nothing(lost, fake, capfd) -> None:
    before = (dict(fake.jobs), dict(fake.alerts), _tests(fake))

    rc, out = apply_contract(capfd, lost, "--mode", "dry-run")

    assert rc == 0, out
    assert "found again: job" in out and "goes with fluid apply" in out
    assert (dict(fake.jobs), dict(fake.alerts), _tests(fake)) == before
    assert [r for r in fake.requests if r[0] != "GET"] == []


def test_a_saved_plan_takes_them_over_too(lost, fake, capfd) -> None:
    jobs, alerts = set(fake.jobs), set(fake.alerts)
    rc, out = run_fluid(capfd, "plan", lost, "--tofu", "--out", "plan.json")
    assert rc == 0, out
    rc, out = run_fluid(capfd, "apply", "plan.json", "--yes")
    assert rc == 0, out
    assert (set(fake.jobs), set(fake.alerts)) == (jobs, alerts)
    assert _tests(fake) == ["orders/filled_0.sql"]


def _refused(lost: str, fake: FakeDatabricks, capfd, kind: str) -> str:
    before = (dict(fake.jobs), dict(fake.alerts), dict(fake.workspace_files))
    rc, out = apply_contract(capfd, lost)
    assert rc == 1, out
    assert f"kind: {kind}" in out, out
    assert (dict(fake.jobs), dict(fake.alerts), dict(fake.workspace_files)) == before
    assert [r for r in fake.requests if r[0] != "GET"] == []
    return out


def test_two_jobs_of_the_name_stop_the_run_before_it_changes_anything(lost, fake, capfd) -> None:
    [first] = fake.jobs
    second = fake.add_job(fake.job_settings(first))
    out = _refused(lost, fake, capfd, "databricks-job-several")
    assert f"(ids {first}, {second})" in out


def test_a_job_somebody_made_by_hand_stops_the_run(lost, fake, capfd) -> None:
    [job] = fake.jobs
    fake.jobs[job]["settings"].pop("tags")
    _refused(lost, fake, capfd, "databricks-job-of-another")


def test_the_alert_of_another_product_on_the_table_is_left_alone(lost, workspace, fake, capfd):
    """Two products may watch one table, and the alert's name says only the table."""
    second = _contract(rules=1)
    second["id"] = "dbx.fake.orders2"
    second["metadata"]["owner"]["email"] = "other@library.example.org"
    second.pop("builds")
    path = write_contract(workspace / "second", second)
    out = _refused(path, fake, capfd, "databricks-alert-of-another")
    assert "'dbx.fake.orders'" in out and "curator@library.example.org" not in out


@pytest.mark.parametrize("what", ["job", "alert"])
def test_what_another_identity_made_stops_the_run(what, lost, fake, capfd) -> None:
    [job], [alert] = fake.jobs, fake.alerts
    if what == "job":
        fake.jobs[job]["creator_user_name"] = "other@example.test"
    else:
        fake.alerts[alert]["owner_user_name"] = "other@example.test"
    out = _refused(lost, fake, capfd, f"databricks-{what}-of-another-identity")
    assert "of other@example.test" in out


def test_a_workspace_that_does_not_answer_stops_the_run(lost, fake, capfd) -> None:
    fake.fail_route("GET", "/api/2.2/jobs/list", 403, "no permission to list")
    out = _refused(lost, fake, capfd, "databricks-lookup-failed")
    assert "no permission to list" in out
