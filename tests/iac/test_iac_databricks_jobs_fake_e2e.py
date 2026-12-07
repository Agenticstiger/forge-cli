# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Databricks dbt jobs through the real ``fluid`` CLI, ``tofu`` and provider, against a stand-in.

Every command is the real ``fluid`` entry point, run in-process, against
``_fake_databricks.FakeDatabricks``: no Databricks account or credential.

Pinned (Stage 1: real ``tofu``, stand-in workspace): a dbt build that runs on
Databricks becomes one serverless job with a ``dbt_task``, and its local project
the workspace files dbt reads (never ``profiles.yml``, ``target/`` or a hidden
file); ``fluid plan`` lists the job; a second plan is empty; a changed model
updates one file in place; a GIT build runs from its tag on a continuous trigger
and uploads nothing; removing the job does not need ``--allow-data-loss`` and is
said; the table a dbt build writes keeps what dbt's CREATE OR REPLACE made of it,
and the apply reports that drift instead of failing on it.

Not proven here: that Databricks accepts and runs the job (the serverless
environment version, the dbt adapter range, the commands, a WORKSPACE
``project_directory`` under ``/Workspace``), or that the jobs API echoes no
server default that would make a second plan non-empty (``performance_target``
was one candidate): that is the manual live tier.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

import pytest

from fluid_build.attribution.keys import tags_for
from fluid_build.iac import runner
from fluid_build.iac.naming import digest_ident

from ._databricks_cli import (  # noqa: F401 — plugin_cache is a fixture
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

TABLE = "main.sales.orders"
ROOT = (
    "/Users/fake-user@example.test/.fluid/"
    f"{digest_ident('dbx.fake.orders')}/{digest_ident('main.sales')}/{digest_ident('dbt_daily')}/files"
)
GIT = "https://github.com/example-org/orders-dbt"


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
    (project / "target").mkdir()
    (project / "dbt_project.yml").write_text("name: orders\nversion: '1.0'\nprofile: orders\n")
    (project / "models" / "orders.sql").write_text("select 1 as id\n")
    # dbt reads none of these from the workspace: never uploaded.
    (project / "profiles.yml").write_text("orders:\n  target: dev\n")
    (project / "target" / "manifest.json").write_text("{}")
    (project / "models" / ".scratch.sql").write_text("select 2\n")
    return tmp_path


def job_contract(
    *,
    repository: str = "./dbt",
    trigger: Optional[Dict[str, Any]] = None,
    platform: Optional[str] = "databricks",
) -> Dict[str, Any]:
    document = make_contract()
    execution: Dict[str, Any] = {"trigger": trigger or {"type": "schedule", "cron": "0 2 * * *"}}
    if platform:
        execution["runtime"] = {"platform": platform}
    document["builds"] = [
        {
            "id": "dbt_daily",
            "engine": "dbt",
            "pattern": "hybrid-reference",
            "repository": repository,
            "properties": {"model": "orders", "select": "orders+"},
            "outputs": ["orders"],
            "execution": execution,
        }
    ]
    return document


def _only_job(fake: FakeDatabricks) -> Dict[str, Any]:
    [job] = fake.jobs.values()
    return job


def test_a_dbt_build_runs_as_a_serverless_job_with_its_project_uploaded(workspace, fake, capfd):
    path = write_contract(workspace, job_contract())

    rc, out = run_fluid(capfd, "plan", path, "--out", "plan.json")
    assert rc == 0, out
    plan = json.loads((workspace / "plan.json").read_text())
    scheduled = [
        action
        for action in plan.get("actions") or []
        if action.get("action_type") == "scheduleTask"
    ]
    assert [action["params"]["buildId"] for action in scheduled] == ["dbt_daily"], scheduled

    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert "also need USE CATALOG on catalog main" in out
    settings = _only_job(fake)["settings"]
    [task] = settings["tasks"]
    assert task["dbt_task"] == {
        "source": "WORKSPACE",
        "project_directory": f"/Workspace{ROOT}",
        "commands": ["dbt deps", "dbt build --select orders+"],
        "warehouse_id": fake.warehouse_id,
        "catalog": "main",
        "schema": "sales",
    }
    assert settings["schedule"] == {
        "quartz_cron_expression": "0 0 2 * * ?",
        "timezone_id": "UTC",
        "pause_status": "UNPAUSED",
    }
    [environment] = settings["environments"]
    assert environment["spec"] == {
        "environment_version": "2",
        "dependencies": ["dbt-databricks>=1.8.0,<2.0.0"],
    }
    assert settings["tags"] == {
        "fluid_product": "dbx.fake.orders",
        "fluid_build": "dbt_daily",
        **tags_for("databricks", {"id": "dbx.fake.orders"}, legacy=False),
    }
    assert sorted(fake.workspace_files) == [f"{ROOT}/dbt_project.yml", f"{ROOT}/models/orders.sql"]
    assert fake.file_content(f"{ROOT}/models/orders.sql") == b"select 1 as id\n"
    # Every folder existed before a file went into it: the provider's own fallback for
    # a missing parent races between parallel uploads.
    assert {ROOT, f"{ROOT}/models"} <= fake.workspace_dirs
    assert fake.missing_parent_uploads == []

    assert "tofu plan: +0 ~0 -0" in apply_contract(capfd, path, "--mode", "dry-run")[1]


def test_a_model_edited_after_the_plan_is_refused_and_not_uploaded(workspace, fake, capfd):
    path = write_contract(workspace, job_contract())
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    rc, out = run_fluid(capfd, "plan", path, "--out", "plan.json")
    assert rc == 0, out
    plan = json.loads((workspace / "plan.json").read_text())
    recorded = plan["dbtProjects"]
    assert sorted(recorded["dbt_daily"]["files"]) == ["dbt_project.yml", "models/orders.sql"]
    # The plan carries the attribution keys on the job as well; the check still sees the edit.
    jobs = [r for r in plan["attribution"]["resources"] if r["provider"] == "databricks"]
    assert jobs and all("fluid_product_id" in r["tags"] for r in jobs), plan["attribution"]

    (workspace / "dbt" / "models" / "orders.sql").write_text("select 2 as id\n")
    rc, out = run_fluid(capfd, "apply", "plan.json", "--yes")
    assert rc != 0
    assert "changed models/orders.sql" in out, out
    assert fake.file_content(f"{ROOT}/models/orders.sql") == b"select 1 as id\n"


def test_a_changed_model_updates_its_file_in_place(workspace, fake, capfd):
    path = write_contract(workspace, job_contract())
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    job_id = _only_job(fake)["job_id"]

    (workspace / "dbt" / "models" / "orders.sql").write_text("select 2 as id\n")
    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0 and "tofu plan: +0 ~1 -0" in out, out
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert fake.file_content(f"{ROOT}/models/orders.sql") == b"select 2 as id\n"
    assert _only_job(fake)["job_id"] == job_id


def test_a_git_build_runs_its_tag_continuously_and_uploads_nothing(workspace, fake, capfd):
    contract = job_contract(
        repository=f"{GIT}?tag=v1.2.0&path=transform", trigger={"type": "continuous"}
    )
    path = write_contract(workspace, contract)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    settings = _only_job(fake)["settings"]
    assert settings["git_source"] == {"git_url": GIT, "git_provider": "gitHub", "git_tag": "v1.2.0"}
    assert settings["continuous"] == {"pause_status": "UNPAUSED"}
    assert "schedule" not in settings
    dbt_task = settings["tasks"][0]["dbt_task"]
    assert dbt_task["source"] == "GIT" and dbt_task["project_directory"] == "transform"
    assert fake.workspace_files == {}
    assert "tofu plan: +0 ~0 -0" in apply_contract(capfd, path, "--mode", "dry-run")[1]


def test_a_continuous_job_with_retries_retries_on_failure_and_converges(workspace, fake, capfd):
    contract = job_contract(
        repository=f"{GIT}?tag=v1.2.0&path=transform", trigger={"type": "continuous"}
    )
    contract["builds"][0]["execution"]["retries"] = {"maxAttempts": 3, "initialDelay": "30s"}
    path = write_contract(workspace, contract)
    rc, out = run_fluid(capfd, "validate", path)
    assert rc == 0 and "Databricks' own backoff and count" in out, out
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    settings = _only_job(fake)["settings"]
    assert settings["continuous"] == {"pause_status": "UNPAUSED", "task_retry_mode": "ON_FAILURE"}
    assert "max_retries" not in settings["tasks"][0]
    assert "tofu plan: +0 ~0 -0" in apply_contract(capfd, path, "--mode", "dry-run")[1]


def test_removing_the_job_is_not_gated_and_is_said(workspace, fake, capfd):
    rc, out = apply_contract(capfd, write_contract(workspace, job_contract()))
    assert rc == 0, out
    # The build now runs locally: its job and uploaded project go; its table stays.
    rc, out = apply_contract(capfd, write_contract(workspace, job_contract(platform=None)))
    assert rc == 0, out
    assert (
        "job(s), workspace file(s), folder(s) or data quality monitor(s) removed (no table data lost; not gated"
        in out
    )
    assert fake.jobs == {} and fake.workspace_files == {}
    assert not [folder for folder in fake.workspace_dirs if folder.startswith(ROOT)]
    assert TABLE in fake.tables


def test_a_folder_holding_something_else_is_not_deleted_with_the_job(workspace, fake, capfd):
    # No folder is deleted recursively: a file someone else put there stops the removal
    # and is named, instead of going with the job.
    rc, out = apply_contract(capfd, write_contract(workspace, job_contract()))
    assert rc == 0, out
    fake._put_file(f"{ROOT}/models/notes.txt", b"kept")
    rc, out = apply_contract(capfd, write_contract(workspace, job_contract(platform=None)))
    assert rc == 1 and "is not empty" in out, out
    assert fake.file_content(f"{ROOT}/models/notes.txt") == b"kept"


def test_the_table_a_dbt_build_writes_keeps_what_dbt_made_and_the_drift_is_said(
    workspace, fake, capfd
):
    path = write_contract(workspace, job_contract())
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    # dbt's CREATE OR REPLACE typed amount from its SELECT and added a column.
    fake.tables[TABLE]["columns"] = [
        {"name": "id", "type": "bigint", "nullable": False},
        {"name": "amount", "type": "decimal(38,6)", "nullable": True},
        {"name": "region", "type": "string", "nullable": True},
        {"name": "loaded_at", "type": "timestamp", "nullable": True},
    ]
    marker = fake.tables[TABLE]["marker"]
    statements = len(fake.sql_log)

    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert "column drift NOT reconciled on main.sales.orders" in out
    assert "amount: contract=double live=decimal(38,6)" in out
    assert "loaded_at: present in the live table but not declared" in out
    assert fake.sql_log[statements:] == [] and fake.tables[TABLE]["marker"] == marker


def test_amend_provisions_the_job_and_starts_no_run(workspace, fake, capfd):
    rc, out = apply_contract(capfd, write_contract(workspace, job_contract()))
    assert rc == 0, out
    assert len(fake.jobs) == 1 and fake.job_runs == {}


def _sdk_missing() -> bool:
    try:
        return importlib.util.find_spec("databricks.sdk") is None
    except ModuleNotFoundError:
        return True


@pytest.fixture
def run_client(monkeypatch, fake: FakeDatabricks) -> None:
    """The client the build phase starts the job through.

    With the [databricks] extra installed it is the real SDK, against the stand-in. CI's lane
    installs `.[dev,test-emulators]`, which has no SDK; there it is the stand-in's own HTTP
    client and the SDK gate is lifted, so the run is still driven end to end.
    """
    if _sdk_missing():
        monkeypatch.setattr(
            "fluid_build.build_runners._databricks_job_run._default_client", fake.client
        )
        monkeypatch.setattr(
            "fluid_build.cli.apply._gate_databricks_sdk_for_apply", lambda *_a, **_k: None
        )


@pytest.mark.usefixtures("run_client")
def test_amend_and_build_starts_the_job_this_apply_provisioned_and_waits(workspace, fake, capfd):
    path = write_contract(workspace, job_contract())
    rc, out = apply_contract(capfd, path, "--mode", "amend-and-build")
    assert rc == 0, out

    ((job_id, job),) = fake.jobs.items()
    ((run_id, run),) = fake.job_runs.items()
    assert run["job_id"] == job_id  # the id this apply's state holds for the build
    assert run["body"]["queue"] == {"enabled": True}
    assert "dbt_commands" not in run["body"]
    assert run["polls"] == 3  # PENDING, RUNNING, then the end
    name = "fluid dbx.fake.orders dbt_daily (main.sales)"
    assert f"started run {run_id} of Databricks job '{name}' ({job_id})" in out
    assert f"run page: {fake.endpoint}/#job/{job_id}/run/{run_id}" in out
    assert "PENDING" in out and "RUNNING" in out and "TERMINATED SUCCESS" in out
    assert f"Databricks run {run_id} succeeded" in out and "Executed: 1" in out
    # Running it now wrote nothing to the job: its schedule stays as the apply set it.
    assert job["settings"]["schedule"]["pause_status"] == "UNPAUSED"
    started = fake.requests.index(("POST", "/api/2.2/jobs/run-now"))
    assert not [r for r in fake.requests[started:] if r[0] == "POST" and "jobs/run" not in r[1]]


@pytest.mark.usefixtures("run_client")
def test_a_failed_run_fails_amend_and_build_with_dbt_s_output(workspace, fake, capfd):
    fake.run_states = []
    fake.run_result = {
        "code": "RUN_EXECUTION_ERROR",
        "message": "Task dbt failed with message: dbt command failed.",
        "error": "dbt command failed",
        "logs": "Running with dbt=1.10.0\nCompilation Error in model orders (models/orders.sql)\n"
        "  [UNRESOLVED_COLUMN] A column with name `nope` cannot be resolved.",
    }
    rc, out = apply_contract(
        capfd, write_contract(workspace, job_contract()), "--mode", "amend-and-build"
    )
    assert rc == 1, out
    assert "ended RUN_EXECUTION_ERROR" in out
    assert "task 'dbt': dbt command failed" in out
    assert "A column with name `nope` cannot be resolved." in out
    assert "Failed: 1" in out


def test_a_job_that_writes_a_keyed_table_declares_its_keys_again_after_dbt(workspace, fake, capfd):
    document = job_contract()
    document["exposes"][0]["contract"]["schema"][0]["tags"] = ["primary-key"]
    path = write_contract(workspace, document)

    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    settings = _only_job(fake)["settings"]
    dbt_task, keys_task = settings["tasks"]
    assert dbt_task["task_key"] == "dbt"
    assert keys_task["task_key"] == "fluid_keys"
    assert keys_task["depends_on"] == [{"task_key": "dbt"}]
    assert keys_task["sql_task"] == {
        "warehouse_id": fake.warehouse_id,
        "file": {"path": f"/Workspace{ROOT}/fluid_keys.sql", "source": "WORKSPACE"},
    }
    script = fake.file_content(f"{ROOT}/fluid_keys.sql").decode("utf-8")
    assert "DECLARE CONTINUE HANDLER FOR SQLEXCEPTION" in script
    assert (
        "ALTER TABLE `main`.`sales`.`orders` ADD CONSTRAINT `fluid_pk_orders` PRIMARY KEY (`id`)"
        in script
    )
    # The provider reads back the task and the file as it sent them.
    assert "tofu plan: +0 ~0 -0" in apply_contract(capfd, path, "--mode", "dry-run")[1]
