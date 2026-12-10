# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Applying a ``management: session`` build through a gateway, against an in-memory one."""

import json
import logging
import socket

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import build_parser
from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.policy import GATEWAY_ALLOWLIST_ENV, FlinkPolicyError
from fluid_build.streaming.runtime import StreamingError, reconcile
from fluid_build.streaming.target_schema import physical_sql

from .fake_gateway import FakeGateway
from .test_session_target import to_session

LOG = logging.getLogger("test")


@pytest.fixture
def gateway():
    with FakeGateway() as fake:
        yield fake


@pytest.fixture
def session(contract, gateway):
    """The example as a session build whose gateway is the fake one (loopback: no entry)."""
    to_session(contract)
    contract["builds"][0]["properties"]["parameters"]["flink"]["session"]["gateway"] = gateway.url
    gateway.describe_rows = table_rows(contract)
    return contract


def table_rows(contract):
    """The table the contract describes, as DESCRIBE prints it once Iceberg has stored it."""
    (artifact,) = compile_contract(contract)
    return [
        (name, physical_sql(dtype), not dtype.required) for name, dtype in artifact.target_fields
    ]


def _apply(contract, tmp_path, **kwargs):
    kwargs.setdefault("timeout_seconds", 5)
    return reconcile(contract, mode="amend", workspace=tmp_path, **kwargs)


def _job_name(contract):
    (artifact,) = compile_contract(contract)
    return artifact.extra["jobName"]


def test_a_new_build_is_submitted_in_one_session_in_order(session, gateway, tmp_path):
    (result,) = _apply(session, tmp_path)
    (artifact,) = compile_contract(session)
    assert result["status"] == "running" and result["digest"] == artifact.digest
    submitted = [s for s in gateway.statements if s != "SHOW JOBS"]
    *setup, insert = artifact.statements
    # The session sets up, reads the target table, then names the job and submits.
    assert submitted[: len(setup)] == setup
    assert submitted[len(setup)] == f"DESCRIBE {artifact.extra['targetTable']}"
    assert submitted[len(setup) + 1] == f"SET 'pipeline.name' = '{artifact.extra['jobName']}'"
    assert submitted[-1] == insert
    assert len(gateway.calls("POST", "/sessions")) == len(gateway.statements) + 1
    assert gateway.closed and not gateway.sessions  # closed, and only the one opened
    assert [j["name"] for j in gateway.jobs] == [artifact.extra["jobName"]]


def test_the_run_record_names_the_job_and_holds_no_sql_or_secret(session, gateway, tmp_path):
    (result,) = _apply(session, tmp_path)
    (path,) = (tmp_path / ".fluid" / "runs").rglob("*.json")
    assert path.parent.parent.name == "ingest-orders"
    record = json.loads(path.read_text())
    facet = record["facets"]["flink_session"]
    assert facet["job_id"] == result["jobId"] and facet["savepoint_path"] is None
    assert facet["job_name"] == _job_name(session)
    text = path.read_text()
    assert "INSERT" not in text and "CREATE" not in text and "token" not in text.lower()


def test_the_same_plan_already_running_posts_nothing(session, gateway, tmp_path):
    _apply(session, tmp_path)
    before = len(gateway.statements)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "unchanged"
    assert gateway.statements[before:] == ["SHOW JOBS"]
    assert len(gateway.jobs) == 1


def test_a_job_that_is_over_does_not_count_as_running(session, gateway, tmp_path):
    prefix = _job_name(session).rsplit(":", 1)[0]
    gateway.jobs.append({"id": "b" * 32, "name": f"{prefix}:0000", "status": "FINISHED"})
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"


def _old_job(session, gateway, name="0000"):
    prefix = _job_name(session).rsplit(":", 1)[0]
    job = {"id": "c" * 32, "name": f"{prefix}:{name}", "status": "RUNNING", "restored_from": {}}
    gateway.jobs.append(job)
    return job


def test_a_changed_plan_is_stopped_with_a_savepoint_and_restored_from_it(
    session, gateway, tmp_path
):
    old = _old_job(session, gateway)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert gateway.stopped == [old["id"]] and old["status"] == "FINISHED"
    new = next(j for j in gateway.jobs if j is not old)
    # Flink 1.20: the key FLIP-406 introduced.
    assert new["restored_from"] == {
        "execution.state-recovery.path": "s3://flink-state/savepoints/savepoint-1"
    }
    order = [s.split()[0] for s in gateway.statements if s != "SHOW JOBS"]
    assert order.index("STOP") < order.index("INSERT")
    records = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    facets = [json.loads(r.read_text())["facets"]["flink_session"] for r in records]
    assert [f["state"] for f in facets] == ["stopped-for-upgrade", "running"]
    assert facets[0]["savepoint_path"] == facets[1]["savepoint_path"]


@pytest.mark.parametrize(
    "flink,key",
    [
        ("1.18.1", "execution.savepoint.path"),
        ("1.19.0", "execution.savepoint.path"),
        ("1.20.3", "execution.state-recovery.path"),
    ],
)
def test_the_restore_key_is_the_one_of_the_clusters_flink(session, tmp_path, flink, key):
    with FakeGateway(flink=flink) as gateway:
        managed = session["builds"][0]["properties"]["parameters"]["flink"]
        managed["session"]["gateway"] = gateway.url
        gateway.describe_rows = table_rows(session)
        _old_job(session, gateway)
        _apply(session, tmp_path)
        (new,) = [j for j in gateway.jobs if j["status"] == "RUNNING"]
    assert list(new["restored_from"]) == [key]


@pytest.mark.parametrize("flink", ["1.17.2", "2.0.0", "1.21.0"])
def test_a_flink_this_was_not_run_on_is_refused_with_the_old_job_still_running(
    session, tmp_path, flink
):
    with FakeGateway(flink=flink) as gateway:
        managed = session["builds"][0]["properties"]["parameters"]["flink"]
        managed["session"]["gateway"] = gateway.url
        old = _old_job(session, gateway)
        with pytest.raises(StreamingError, match=f"Flink {flink[:4]}"):
            _apply(session, tmp_path)
        assert old["status"] == "RUNNING" and gateway.stopped == []


def test_a_stop_that_gives_no_savepoint_starts_nothing(session, gateway, tmp_path):
    _old_job(session, gateway)
    gateway.savepoint_path = None
    with pytest.raises(StreamingError, match="no savepoint path"):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements if s.startswith("INSERT")]


def test_a_stop_that_fails_starts_nothing(session, gateway, tmp_path):
    _old_job(session, gateway)
    gateway.fail_statement = lambda statement: statement.startswith("STOP")
    with pytest.raises(StreamingError):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements if s.startswith("INSERT")]


def test_a_savepoint_that_is_not_a_path_is_never_put_into_a_statement(session, gateway, tmp_path):
    _old_job(session, gateway)
    gateway.savepoint_path = "s3://x/y'; DROP TABLE t; --"
    with pytest.raises(StreamingError, match="no savepoint path"):
        _apply(session, tmp_path)


def test_a_new_job_that_never_started_is_restored_from_the_recorded_savepoint_next_time(
    session, gateway, tmp_path
):
    _old_job(session, gateway)
    gateway.insert_status = "FAILED"
    with pytest.raises(StreamingError, match="ended before it was RUNNING"):
        _apply(session, tmp_path)
    # The new job's record is the stopped-for-upgrade one, naming the savepoint.
    gateway.insert_status = "RUNNING"
    gateway.stopped.clear()
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and gateway.stopped == []  # nothing left to stop
    new = [j for j in gateway.jobs if j["status"] == "RUNNING"][-1]
    assert new["restored_from"] == {
        "execution.state-recovery.path": "s3://flink-state/savepoints/savepoint-1"
    }


def test_a_first_apply_with_no_record_starts_without_a_restore_point(session, gateway, tmp_path):
    _apply(session, tmp_path)
    assert gateway.jobs[0]["restored_from"] == {}


def test_two_jobs_of_the_build_are_refused_and_nothing_is_stopped(session, gateway, tmp_path):
    prefix = _job_name(session).rsplit(":", 1)[0]
    for letter in "de":
        gateway.jobs.append({"id": letter * 32, "name": f"{prefix}:x{letter}", "status": "RUNNING"})
    with pytest.raises(StreamingError, match="2 jobs named"):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements if s.startswith(("INSERT", "STOP", "SET"))]


def test_a_second_job_that_appears_after_the_submit_is_refused_and_not_stopped(
    session, gateway, tmp_path
):
    prefix = _job_name(session).rsplit(":", 1)[0]
    gateway.racing_jobs = [{"id": "f" * 32, "name": f"{prefix}:other", "status": "RUNNING"}]
    with pytest.raises(StreamingError, match="raced this one"):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements if s.startswith("STOP")]


def test_a_dry_run_dials_nothing_but_the_policy_still_runs(session, gateway, tmp_path, monkeypatch):
    (result,) = reconcile(session, mode="dry-run", dry_run=True, workspace=tmp_path)
    assert result["status"] == "planned" and gateway.requests == []
    managed = session["builds"][0]["properties"]["parameters"]["flink"]
    managed["session"]["gateway"] = "http://gw.garden.example:8083"
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("dialled"))
    with pytest.raises(FlinkPolicyError) as refused:
        reconcile(session, mode="dry-run", dry_run=True, workspace=tmp_path)
    assert GATEWAY_ALLOWLIST_ENV in refused.value.fix


def test_create_only_refuses_a_build_that_already_runs(session, gateway, tmp_path):
    _apply(session, tmp_path)
    with pytest.raises(StreamingError, match="already exists"):
        reconcile(session, mode="create-only", workspace=tmp_path, timeout_seconds=5)


def test_replace_is_refused_for_a_session_build_too(session, gateway, tmp_path):
    with pytest.raises(StreamingError, match="replace"):
        reconcile(session, mode="replace", workspace=tmp_path)
    assert gateway.requests == []


def test_a_failed_statement_closes_the_session_and_does_not_echo_the_server(
    session, gateway, tmp_path
):
    gateway.fail_statement = lambda statement: statement.startswith("INSERT")
    with pytest.raises(StreamingError) as failed:
        _apply(session, tmp_path)
    assert "ERROR" in str(failed.value) and "INSERT" not in str(failed.value)
    assert gateway.closed and not gateway.sessions
    assert not list((tmp_path / ".fluid").rglob("*.json"))  # nothing was recorded as deployed


def test_a_job_that_never_runs_is_an_error_not_a_pass(session, gateway, tmp_path):
    gateway.insert_status = "FAILED"
    with pytest.raises(StreamingError, match="ended before it was RUNNING"):
        _apply(session, tmp_path)


def test_a_lock_held_by_another_apply_refuses_this_one_before_any_change(
    session, gateway, tmp_path
):
    from fluid_build.streaming._apply_lock import exclusive

    lock = tmp_path / ".fluid/runs/commerce.nested-events/ingest-orders/apply.lock"
    with exclusive(lock, 600):
        with pytest.raises(StreamingError, match="Another apply of build .* is running"):
            _apply(session, tmp_path)
    assert not [s for s in gateway.statements if s.startswith("INSERT")]


def _cli(session, tmp_path, *argv):
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(session))
    args = build_parser().parse_args(["apply", str(source), "--yes", *argv])
    return args.func(args, LOG)


def test_apply_from_the_cli_submits_and_reports_the_build(
    session, gateway, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    assert _cli(session, tmp_path) == 0
    assert "Flink ingest-orders: running" in capsys.readouterr().out
    assert [j["status"] for j in gateway.jobs] == ["RUNNING"]


def test_apply_dry_run_from_the_cli_makes_no_request(session, gateway, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert _cli(session, tmp_path, "--mode", "dry-run") == 0
    assert gateway.requests == []


def test_apply_from_the_cli_names_the_allowlist_for_an_unlisted_gateway(
    session, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    managed = session["builds"][0]["properties"]["parameters"]["flink"]
    managed["session"]["gateway"] = "http://gw.garden.example:8083"
    with pytest.raises(FlinkPolicyError) as refused:
        _cli(session, tmp_path)
    assert GATEWAY_ALLOWLIST_ENV in refused.value.fix


# --- verify and diff ---------------------------------------------------------------------

EVIDENCE = {"snapshotId": 7, "snapshotAgeSeconds": 3, "schemaId": 0, "target": "commerce.orders"}


@pytest.fixture
def commit_evidence(monkeypatch):
    monkeypatch.setattr(
        "fluid_build.streaming.runtime.catalog_evidence", lambda *args, **kwargs: dict(EVIDENCE)
    )


def _planned_job(session, gateway, status="RUNNING"):
    job = {"id": "a" * 32, "name": _job_name(session), "status": status, "restored_from": {}}
    gateway.jobs.append(job)
    return job


def test_verify_reads_the_job_and_the_commit_and_says_the_checkpoint_was_not_checked(
    session, gateway, commit_evidence
):
    from fluid_build.streaming.runtime import verify

    _planned_job(session, gateway)
    (item,) = verify(session, timeout_seconds=0)
    assert item["status"] == "delivery-verified" and item["jobId"] == "a" * 32
    assert item["checkpointId"] is None and "not checked" in item["checkpoint"]
    assert item["snapshotId"] == 7
    assert gateway.closed and not gateway.sessions


@pytest.mark.parametrize(
    "setup,match",
    [
        ("none", "not running"),
        ("other", "different plan"),
        ("two", "2 jobs named"),
    ],
)
def test_verify_refuses_a_build_that_is_not_at_its_planned_job(
    session, gateway, commit_evidence, setup, match
):
    from fluid_build.streaming.runtime import verify

    prefix = _job_name(session).rsplit(":", 1)[0]
    if setup in ("other", "two"):
        gateway.jobs.append({"id": "1" * 32, "name": f"{prefix}:old", "status": "RUNNING"})
    if setup == "two":
        _planned_job(session, gateway)
    with pytest.raises(StreamingError, match=match):
        verify(session, timeout_seconds=0)


def test_a_job_that_is_not_yet_running_is_pending_not_verified(session, gateway, commit_evidence):
    from fluid_build.streaming.runtime import _DeliveryPending, verify

    _planned_job(session, gateway, status="CREATED")
    with pytest.raises(_DeliveryPending):
        verify(session, timeout_seconds=0)


def test_verify_from_the_cli_prints_the_unchecked_checkpoint(
    session, gateway, commit_evidence, tmp_path, capsys
):
    _planned_job(session, gateway)
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(session))
    out = tmp_path / "evidence.json"
    args = build_parser().parse_args(["verify", str(source), "--out", str(out)])
    assert args.func(args, LOG) == 0
    assert "checkpoint not checked" in capsys.readouterr().out
    assert json.loads(out.read_text())[0]["checkpointId"] is None


def test_verify_and_diff_refuse_an_unlisted_gateway_before_a_request(
    session, tmp_path, monkeypatch
):
    from fluid_build.streaming.runtime import inspect_drift, verify

    managed = session["builds"][0]["properties"]["parameters"]["flink"]
    managed["session"]["gateway"] = "http://gw.garden.example:8083"
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("dialled"))
    with pytest.raises(FlinkPolicyError):
        verify(session, timeout_seconds=0)
    with pytest.raises(FlinkPolicyError):
        inspect_drift(session)


@pytest.mark.parametrize(
    "setup,status,drift",
    [
        ("none", "pending", False),
        ("planned", "in-sync", False),
        ("other", "pending", False),
        ("two", "drifted", True),
    ],
)
def test_diff_compares_job_name_and_digest(session, gateway, setup, status, drift):
    from fluid_build.streaming.runtime import inspect_drift

    prefix = _job_name(session).rsplit(":", 1)[0]
    if setup == "planned":
        _planned_job(session, gateway)
    if setup in ("other", "two"):
        gateway.jobs.append({"id": "1" * 32, "name": f"{prefix}:old", "status": "RUNNING"})
    if setup == "two":
        _planned_job(session, gateway)
    (row,) = inspect_drift(session)
    assert (row["status"], row["has_drift"]) == (status, drift)
    assert row["plannedJob"] == _job_name(session)


def test_diff_from_the_cli_names_the_session_source_and_what_it_read(
    session, gateway, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "contract.fluid.yaml"
    source.write_text(yaml.safe_dump(session))
    out = tmp_path / "drift.json"
    args = build_parser().parse_args(["diff", str(source), "--out", str(out)])
    assert args.func(args, LOG) == 0
    report = json.loads(out.read_text())
    assert report["drift_source"] == "flink-session"
    assert "job name and plan digest" in report["scope"]
    args = build_parser().parse_args(["diff", str(source), "--out", str(out), "--no-live"])
    with pytest.raises(CLIError, match="flink_diff_requires_live|gateway"):
        args.func(args, LOG)


def _latest_record(tmp_path):
    runs = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    return json.loads(runs[-1].read_text())["facets"]["flink_session"]


def test_a_savepoint_the_cluster_gave_is_recorded_even_when_the_stop_check_then_fails(
    session, gateway, tmp_path
):
    """The old job is stopped on the cluster: its savepoint must outlive a failure after it."""
    _old_job(session, gateway)
    gateway.stop_leaves_job_running = True
    with pytest.raises(StreamingError, match="still running after its stop"):
        _apply(session, tmp_path)
    saved = _latest_record(tmp_path)
    assert saved["state"] == "stopped-for-upgrade"
    assert saved["savepoint_path"] == "s3://flink-state/savepoints/savepoint-1"


def test_an_apply_that_finds_its_own_job_running_settles_an_upgrade_left_open(
    session, gateway, tmp_path
):
    """An upgrade whose apply ended before the final record: the job is running, so settle it."""
    _old_job(session, gateway)
    gateway.insert_status = "RUNNING"
    gateway.stopped.clear()
    (first,) = _apply(session, tmp_path)
    # Put the record back as the interrupted apply left it.
    runs = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    record = json.loads(runs[-1].read_text())
    record["facets"]["flink_session"]["state"] = "stopped-for-upgrade"
    record["facets"]["flink_session"]["savepoint_path"] = "s3://flink-state/savepoints/savepoint-1"
    runs[-1].write_text(json.dumps(record))
    (again,) = _apply(session, tmp_path)
    assert again["status"] == "unchanged" and again["jobId"] == first["jobId"]
    assert _latest_record(tmp_path)["state"] == "running"
    # So losing the job later is a fresh start, not a restore from the old savepoint.
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    (third,) = _apply(session, tmp_path)
    assert third["status"] == "running"
    assert gateway.jobs[-1]["restored_from"] == {}


def test_a_restore_that_fails_names_the_savepoint_and_how_to_leave_it(session, gateway, tmp_path):
    _old_job(session, gateway)
    gateway.insert_status = "FAILED"
    with pytest.raises(StreamingError) as failed:
        _apply(session, tmp_path)
    text = str(failed.value)
    assert "s3://flink-state/savepoints/savepoint-1" in text and "remove that record" in text


def test_a_job_that_is_not_running_yet_leaves_the_upgrade_record_open(session, gateway, tmp_path):
    """Settling is for a job that is RUNNING: one still restoring may yet fail."""
    _old_job(session, gateway)
    _apply(session, tmp_path)
    runs = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    record = json.loads(runs[-1].read_text())
    record["facets"]["flink_session"]["state"] = "stopped-for-upgrade"
    record["facets"]["flink_session"]["savepoint_path"] = "s3://flink-state/savepoints/savepoint-1"
    runs[-1].write_text(json.dumps(record))
    for job in gateway.jobs:
        if job["status"] == "RUNNING":
            job["status"] = "RESTARTING"
    _apply(session, tmp_path)
    assert _latest_record(tmp_path)["state"] == "stopped-for-upgrade"
