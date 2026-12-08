# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two environments of one contract, one workspace directory, through the real ``fluid`` CLI.

Both environments kept one OpenTofu state (``.fluid/iac/<provider>/<id>``), so applying the
second planned against the first one's resources: it updated the first one's job in place,
removed what its own module did not declare (an alert the first one's service level asked
for), and a table that moved to another schema was refused as a loss. Each environment has its
own state now, and these runs prove it end to end with real ``tofu`` and ``databricks/databricks``
against a stand-in workspace: the second apply leaves the first one's table, job and alert as they
were, an unchanged environment plans nothing, and state kept before environments had a location of
their own is asked about, copied on the answer, and not copied a second time for another
environment.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
import yaml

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
#: Environments that move the table into a schema of their own, and one that changes nothing.
MOVED = ("dev", "prod")
UNCHANGED = "stage"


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
    project = tmp_path / "dbt"
    (project / "models").mkdir(parents=True)
    (project / "dbt_project.yml").write_text("name: orders\nversion: '1.0'\nprofile: orders\n")
    (project / "models" / "orders.sql").write_text("select 1 as id\n")
    return tmp_path


@pytest.fixture
def contract(workspace: Path) -> str:
    """One contract with an owner alert and a dbt job, and an overlay per environment."""
    document: Dict[str, Any] = make_contract()
    document["metadata"]["owner"]["email"] = OWNER
    document["exposes"][0]["qos"] = {"freshnessSLO": "PT1H"}
    document["builds"] = [
        {
            "id": "dbt_daily",
            "engine": "dbt",
            "pattern": "hybrid-reference",
            "repository": "./dbt",
            "properties": {"model": "orders", "select": "orders+"},
            "outputs": ["orders"],
            "execution": {
                "trigger": {"type": "schedule", "cron": "0 2 * * *"},
                "runtime": {"platform": "databricks"},
            },
        }
    ]
    path = write_contract(workspace, document)
    (workspace / "overlays").mkdir()
    for env in MOVED:
        overlay = {"exposes": [{"exposeId": "orders", "binding": {"location": {"schema": env}}}]}
        (workspace / "overlays" / f"{env}.yaml").write_text(yaml.safe_dump(overlay))
    (workspace / "overlays" / f"{UNCHANGED}.yaml").write_text("{}\n")
    return path


def _states(workspace: Path, pattern: str) -> list:
    return sorted(
        p.relative_to(workspace).as_posix()
        for p in workspace.glob(f".fluid/iac/databricks/*/{pattern}terraform.tfstate")
    )


def _snapshot(fake: FakeDatabricks) -> Dict[str, Any]:
    return {
        "jobs": copy.deepcopy(fake.jobs),
        "alerts": copy.deepcopy(fake.alerts),
        "tables": sorted(fake.tables),
    }


def _untouched(fake: FakeDatabricks, before: Dict[str, Any]) -> None:
    """Everything ``before`` saw is still there, exactly as it was."""
    for job_id, job in before["jobs"].items():
        assert fake.jobs[job_id] == job
    for alert_id, alert in before["alerts"].items():
        assert fake.alerts[alert_id] == alert and alert_id not in fake.trashed_alerts
    assert set(before["tables"]) <= set(fake.tables)


def test_the_second_environment_leaves_the_first_one_s_table_job_and_alert_alone(
    workspace, contract, fake, capfd
):
    rc, out = apply_contract(capfd, contract, "--env", "prod")
    assert rc == 0, out
    assert "main.prod.orders" in fake.tables
    before = _snapshot(fake)

    rc, out = apply_contract(capfd, contract, "--env", "dev")
    assert rc == 0, out

    _untouched(fake, before)
    assert {"main.prod.orders", "main.dev.orders"} <= set(fake.tables)
    assert len(fake.jobs) == 2 and len(fake.alerts) == 2  # dev made its own
    assert fake.unknown == []
    assert _states(workspace, "prod/") and _states(workspace, "dev/")
    assert _states(workspace, "") == []  # nothing kept without an environment

    # Each environment plans nothing against its own state.
    for env in ("prod", "dev"):
        rc, out = apply_contract(capfd, contract, "--env", env, "--mode", "dry-run")
        assert rc == 0, out
        assert "tofu plan: +0 ~0 -0" in out, out


def _apply_without_an_environment(workspace, capfd, contract):
    rc, out = apply_contract(capfd, contract)
    assert rc == 0, out
    assert _states(workspace, "") and not _states(workspace, f"{UNCHANGED}/")


def test_state_kept_without_an_environment_is_asked_about_then_copied_once(
    workspace, contract, fake, capfd
):
    _apply_without_an_environment(workspace, capfd, contract)
    before = _snapshot(fake)
    old = _states(workspace, "")[0]
    old_bytes = (workspace / old).read_bytes()
    stage = ("--env", UNCHANGED)
    answer = ("--state-owner-env", UNCHANGED)

    # No answer: stopped before anything is planned or written, with the fix named.
    rc, out = apply_contract(capfd, contract, *stage)
    assert rc != 0
    assert "does not say which environment it belongs to" in out
    assert f"--state-owner-env {UNCHANGED}" in out
    assert "never put --state-owner-env in a pipeline" in out
    assert not _states(workspace, f"{UNCHANGED}/")

    # The drift gate fails while the question is open, instead of passing as "not run".
    rc, out = run_fluid(capfd, "diff", contract, *stage, "--exit-on-drift", "--out", "diff.json")
    assert rc != 0, out
    assert "does not say which environment it belongs to" in out, out

    # A dry run with the answer plans against the old state and writes nothing.
    rc, out = apply_contract(capfd, contract, *stage, *answer, "--mode", "dry-run")
    assert rc == 0, out
    assert "state move: read from" in out and "tofu plan:" in out, out
    assert not _states(workspace, f"{UNCHANGED}/")

    # The answer copies it and the old file stays. The same objects are still the ones in the
    # workspace (nothing is created again); the run only adds the environment's own tag.
    rc, out = apply_contract(capfd, contract, *stage, *answer)
    assert rc == 0, out
    assert "state move: moved" in out and "the old object is left in place" in out
    assert _states(workspace, f"{UNCHANGED}/")
    assert (workspace / old).read_bytes() == old_bytes
    assert set(fake.jobs) == set(before["jobs"]) and set(fake.alerts) == set(before["alerts"])
    assert set(before["tables"]) <= set(fake.tables)
    rc, out = apply_contract(capfd, contract, *stage, "--mode", "dry-run")
    assert "tofu plan: +0 ~0 -0" in out, out
    before = _snapshot(fake)

    # dev, with no answer: the copy is stage's already, so dev starts empty and is not asked.
    rc, out = apply_contract(capfd, contract, "--env", "dev")
    assert rc == 0, out
    assert f"was already copied to {UNCHANGED}" in out and "dev starts empty" in out
    _untouched(fake, before)
    assert len(fake.jobs) == 2 and len(fake.alerts) == 2

    # Another environment claiming the same state for itself is refused: one state cannot
    # belong to two environments.
    rc, out = apply_contract(capfd, contract, "--env", "prod", "--state-owner-env", "prod")
    assert rc != 0
    assert "one state cannot belong to two environments" in out
    assert not _states(workspace, "prod/")


def test_an_answer_for_another_environment_starts_this_one_empty(workspace, contract, fake, capfd):
    _apply_without_an_environment(workspace, capfd, contract)
    before = _snapshot(fake)

    rc, out = apply_contract(capfd, contract, "--env", "dev", "--state-owner-env", "default")
    assert rc == 0, out
    assert "--state-owner-env default: not dev's); dev starts empty" in out
    _untouched(fake, before)
    assert len(fake.jobs) == 2 and len(fake.alerts) == 2
    assert _states(workspace, "dev/") and _states(workspace, "")


def test_an_answer_nothing_needed_is_said_so_and_never_blocks(workspace, contract, fake, capfd):
    rc, out = apply_contract(capfd, contract, "--env", "prod", "--state-owner-env", "prod")
    assert rc == 0, out
    assert "--state-owner-env was not needed" in out


@pytest.mark.parametrize("tofu_plan", [(), ("--tofu",)], ids=["plan", "plan-tofu"])
def test_a_saved_plan_applies_into_the_environment_it_was_made_for(
    workspace, contract, fake, capfd, tofu_plan
):
    """``apply plan.json`` names no environment: the plan's own keys the state."""
    rc, out = run_fluid(capfd, "plan", contract, "--env", "prod", *tofu_plan, "--out", "plan.json")
    assert rc == 0, out
    rc, out = apply_contract(capfd, "plan.json")
    assert rc == 0, out
    assert _states(workspace, "prod/") and _states(workspace, "") == []
    assert len(fake.jobs) == 1 and "main.prod.orders" in fake.tables


def test_a_plan_keeps_the_answer_for_its_apply_and_every_later_run(
    workspace, contract, fake, capfd
):
    """A "leave" answer given to `plan --tofu` deploys nothing and is not asked again."""
    _apply_without_an_environment(workspace, capfd, contract)
    before = _snapshot(fake)
    answer = ("--env", "dev", "--tofu", "--state-owner-env", "default")
    rc, out = run_fluid(capfd, "plan", contract, *answer, "--out", "plan.json")
    assert rc == 0, out
    _untouched(fake, before)
    assert len(fake.jobs) == 1  # the plan deployed nothing

    # A pipeline's drift gate before the environment's first apply: nothing applied, no failure.
    rc, out = run_fluid(
        capfd, "diff", contract, "--env", "dev", "--exit-on-drift", "--out", "diff.json"
    )
    assert rc == 0, out

    rc, out = apply_contract(capfd, "plan.json", "--state-owner-env", "default")
    assert rc != 0 and "cannot be given when applying a saved plan" in out, out

    rc, out = apply_contract(capfd, "plan.json")
    assert rc == 0, out
    assert _states(workspace, "dev/")
    _untouched(fake, before)

    rc, out = apply_contract(capfd, contract, "--env", "dev", "--mode", "dry-run")
    assert rc == 0, out
    assert "tofu plan: +0 ~0 -0" in out, out
