# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One product deployed twice into one workspace, through the real ``fluid`` CLI, ``tofu`` and
provider, against a stand-in.

Two deployments of a contract (an overlay per team, each with its own schema) must not meet in
the workspace: each gets its own owner alert, its own job and its own upload folder, so the second
apply neither fails on the alert's name nor overwrites the first one's models, and ``fluid
verify`` finds each by what it serves. The state of an apply is per product id
(``.fluid/iac/<provider>/<id>``), so deployments that live side by side keep one workdir each
(``--workspace-dir``), as two teams' CI jobs do.

An older forge-cli named all three after the product alone. From state it wrote, the next apply
renames the alert and the job in place and replaces the upload folder (the provider's ``path`` is
ForceNew); none of that deletes table data, so the data-loss gate stays out of it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.iac import runner
from fluid_build.iac.naming import digest_ident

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
PRODUCT = "dbx.fake.orders"
HOME = "/Users/fake-user@example.test/.fluid"
TEAMS = ("team_a", "team_b")


@pytest.fixture
def fake(request: pytest.FixtureRequest) -> FakeDatabricks:
    server = FakeDatabricks().start()
    request.addfinalizer(server.stop)
    return server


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


def _contract_with_two_overlays(root: Path) -> str:
    """One contract that asks for an owner alert and runs a dbt build as a job, and an overlay
    per team that moves its table into the team's own schema."""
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
    path = write_contract(root, document)
    (root / "overlays").mkdir()
    for team in TEAMS:
        overlay = {
            "exposes": [
                {
                    "exposeId": "orders",
                    "binding": {"location": {"schema": team}},
                }
            ]
        }
        (root / "overlays" / f"{team}.yaml").write_text(yaml.safe_dump(overlay), encoding="utf-8")
    return path


def _deploy(capfd, path: str, team: str, *extra: str):
    """``fluid apply`` of the team's overlay, with the team's own state."""
    return apply_contract(
        capfd, path, "--env", team, "--workspace-dir", str(Path(path).parent / team), *extra
    )


def _folder(team: str, build: str = "dbt_daily") -> str:
    return (
        f"{HOME}/{digest_ident(PRODUCT)}/{digest_ident(f'main.{team}')}/{digest_ident(build)}/files"
    )


def _job_names(fake: FakeDatabricks) -> List[str]:
    return sorted(job["settings"]["name"] for job in fake.jobs.values())


def _alert_names(fake: FakeDatabricks) -> List[str]:
    return sorted(alert["display_name"] for alert in fake.alerts.values())


def test_two_deployments_of_one_contract_each_get_their_own_alert_job_and_folder(
    workspace, fake, capfd
):
    path = _contract_with_two_overlays(workspace)
    rc, out = run_fluid(capfd, "generate", "iac", path, "--env", "team_a", "--out", "iac")
    assert rc == 0, out

    for team in TEAMS:
        rc, out = _deploy(capfd, path, team)
        assert rc == 0, f"{team}: {out}"

    assert _alert_names(fake) == [
        "fluid main.team_a.orders data quality",
        "fluid main.team_b.orders data quality",
    ]
    assert _job_names(fake) == [
        f"fluid {PRODUCT} dbt_daily (main.team_a)",
        f"fluid {PRODUCT} dbt_daily (main.team_b)",
    ]
    # Two upload folders, each holding the whole project, and no file outside them.
    assert sorted(fake.workspace_files) == sorted(
        f"{_folder(team)}/{name}"
        for team in TEAMS
        for name in ("dbt_project.yml", "models/orders.sql")
    )
    directories = {
        job["settings"]["tasks"][0]["dbt_task"]["project_directory"] for job in fake.jobs.values()
    }
    assert directories == {f"/Workspace{_folder(team)}" for team in TEAMS}
    assert fake.unknown == []

    for team in TEAMS:
        rc, out = _deploy(capfd, path, team, "--mode", "dry-run")
        assert rc == 0, out
        assert "tofu plan: +0 ~0 -0" in out, f"{team}: {out}"


def test_verify_finds_each_deployment_s_alert_and_job_by_what_it_serves(workspace, fake, capfd):
    path = _contract_with_two_overlays(workspace)
    for team in TEAMS:
        assert _deploy(capfd, path, team)[0] == 0
    for team in TEAMS:
        report = workspace / f"verify_{team}.json"
        rc, out = run_fluid(capfd, "verify", path, "--env", team, "--out", str(report))
        assert rc == 0, f"{team}: {out}"
        dimensions = json.loads(report.read_text())["results"]["orders"]["dimensions"]
        [alert] = dimensions["owner_alerts"]["alerts"]
        assert alert["name"] == f"fluid main.{team}.orders data quality"
        assert alert["found"] == 1
        [job] = dimensions["jobs"]["jobs"]
        assert job["name"] == f"fluid {PRODUCT} dbt_daily (main.{team})"
        assert job["found"] == 1


def _as_an_older_forge_cli(patches) -> None:
    """The names an older forge-cli gave: the product alone (with the expose or the build), and
    one upload folder per product and build."""
    from fluid_build.iac.providers import databricks_names as names
    from fluid_build.iac.providers.databricks_alerts import OwnerAlert

    patches.setattr(
        names, "build_name", lambda product, build_id, target: f"fluid {product} {build_id}"
    )
    patches.setattr(
        names,
        "upload_root",
        lambda product, build_id, target, leaf: (
            f"/.fluid/{digest_ident(product)}/{digest_ident(build_id)}/{leaf}"
        ),
    )
    patches.setattr(
        OwnerAlert,
        "display_name",
        property(lambda self: f"fluid {self.product}: {self.expose_id} data quality"),
    )


def test_state_with_the_older_names_renames_in_place_replaces_the_folder_and_loses_no_data(
    workspace, fake, capfd, monkeypatch
):
    path = _contract_with_two_overlays(workspace)
    with monkeypatch.context() as older:
        _as_an_older_forge_cli(older)
        rc, out = _deploy(capfd, path, "team_a")
        assert rc == 0, out
    [alert_id] = fake.alerts
    [job_id] = fake.jobs
    older_folder = f"{HOME}/{digest_ident(PRODUCT)}/{digest_ident('dbt_daily')}/files"
    assert fake.alerts[alert_id]["display_name"] == "fluid dbx.fake.orders: orders data quality"
    assert fake.jobs[job_id]["settings"]["name"] == "fluid dbx.fake.orders dbt_daily"
    assert sorted(fake.workspace_files) == [
        f"{older_folder}/dbt_project.yml",
        f"{older_folder}/models/orders.sql",
    ]
    marker = fake.tables["main.team_a.orders"]["marker"]

    # The next apply, with no --allow-data-loss: the alert and the job are renamed where they
    # are (the provider updates a display name and a job name in place), the folder and its
    # files are replaced (a path is ForceNew), and the table is the one it was.
    rc, out = _deploy(capfd, path, "team_a")
    assert rc == 0, out
    assert "no table data lost; not gated" in out
    assert list(fake.alerts) == [alert_id] and list(fake.jobs) == [job_id]
    assert fake.alerts[alert_id]["display_name"] == "fluid main.team_a.orders data quality"
    assert fake.jobs[job_id]["settings"]["name"] == f"fluid {PRODUCT} dbt_daily (main.team_a)"
    assert sorted(fake.workspace_files) == [
        f"{_folder('team_a')}/dbt_project.yml",
        f"{_folder('team_a')}/models/orders.sql",
    ]
    assert fake.jobs[job_id]["settings"]["tasks"][0]["dbt_task"]["project_directory"] == (
        f"/Workspace{_folder('team_a')}"
    )
    assert fake.tables["main.team_a.orders"]["marker"] == marker
    assert fake.unknown == []

    rc, out = _deploy(capfd, path, "team_a", "--mode", "dry-run")
    assert rc == 0 and "tofu plan: +0 ~0 -0" in out, out
