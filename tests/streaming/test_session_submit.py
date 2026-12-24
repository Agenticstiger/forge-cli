# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Applying a ``management: session`` build through a gateway, against an in-memory one."""

import json
import logging
import os
import shutil
import socket
import time

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import build_parser
from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.policy import GATEWAY_ALLOWLIST_ENV, FlinkPolicyError
from fluid_build.streaming.runtime import StreamingError, reconcile
from fluid_build.streaming.target_schema import physical_sql
from fluid_build.util.record_trust import sign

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


SAVEPOINT = "s3://flink-state/savepoints/savepoint-1"
RUNS = "commerce.nested-events/ingest-orders/runs"


def _rewrite(path, signed=True, **facet):
    """Edit a record on disk as an operator might, then sign it with this machine's key."""
    record = json.loads(path.read_text())
    record.pop("trust", None)
    record["facets"]["flink_session"].update(facet)
    path.write_text(json.dumps(sign(record) if signed else record))


def _runs(tmp_path):
    return sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))


def _plant(tmp_path, name, source, signed=False, **facet):
    """A copy of a real record put in the contract's folder under another file name."""
    target = tmp_path / ".fluid" / "runs" / RUNS / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source.read_text())
    _rewrite(target, signed=signed, **facet)
    return target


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
    _rewrite(runs[-1], state="stopped-for-upgrade", savepoint_path=SAVEPOINT)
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
    _rewrite(runs[-1], state="stopped-for-upgrade", savepoint_path=SAVEPOINT)
    for job in gateway.jobs:
        if job["status"] == "RUNNING":
            job["status"] = "RESTARTING"
    _apply(session, tmp_path)
    assert _latest_record(tmp_path)["state"] == "stopped-for-upgrade"


# --- a record counts only if this machine wrote it ---------------------------------------


def _interrupted_upgrade(session, gateway, tmp_path):
    """An upgrade whose new job never started: the stopped-for-upgrade record is the newest."""
    _old_job(session, gateway)
    gateway.insert_status = "FAILED"
    with pytest.raises(StreamingError, match="ended before it was RUNNING"):
        _apply(session, tmp_path)
    gateway.insert_status = "RUNNING"
    gateway.stopped.clear()
    return sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))[-1]


def _restored(gateway):
    return [j for j in gateway.jobs if j["status"] == "RUNNING"][-1]["restored_from"]


def test_every_session_record_is_signed_by_this_machines_key(session, gateway, tmp_path):
    from fluid_build.util.record_trust import is_trusted

    _old_job(session, gateway)
    _apply(session, tmp_path)
    records = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    assert len(records) == 2  # the stop was taken, then the new job ran
    assert all(is_trusted(json.loads(r.read_text())) for r in records)


def test_the_same_machine_recovers_an_interrupted_upgrade(session, gateway, tmp_path):
    _interrupted_upgrade(session, gateway, tmp_path)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and gateway.stopped == []
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}


@pytest.mark.parametrize("how", ["unsigned", "edited", "other-machine"])
def test_an_untrusted_record_that_says_an_upgrade_is_pending_is_refused_and_never_restored_from(
    session, gateway, tmp_path, monkeypatch, fluid_home, how
):
    real = _interrupted_upgrade(session, gateway, tmp_path)
    # A real record, copied under a newer name into the folder the contract ships in.
    if how == "unsigned":
        untrusted = _plant(
            tmp_path, "zzz-untrusted.json", real, signed=False, savepoint_path="s3://x/y"
        )
    elif how == "edited":
        untrusted = _plant(tmp_path, "zzz-untrusted.json", real, signed=True)
        record = json.loads(untrusted.read_text())
        record["facets"]["flink_session"]["savepoint_path"] = "s3://other-bucket/state"
        untrusted.write_text(json.dumps(record))  # the MAC no longer fits
    else:
        monkeypatch.setenv("FLUID_USER_HOME", str(tmp_path / "another-machine"))
        untrusted = _plant(tmp_path, "zzz-untrusted.json", real, signed=True)
        monkeypatch.setenv("FLUID_USER_HOME", str(fluid_home))
    before = len(gateway.statements)
    with pytest.raises(StreamingError) as refused:
        _apply(session, tmp_path)
    text = str(refused.value)
    assert "zzz-untrusted.json" in text and "did not write" in text
    assert "other-bucket" not in text and "s3://" not in text
    sent = gateway.statements[before:]
    assert not [s for s in sent if s.startswith(("INSERT", "STOP", "SET"))]
    assert not [j for j in gateway.jobs if j["status"] == "RUNNING"]


def test_an_untrusted_record_that_is_only_an_ordinary_one_changes_nothing(
    session, gateway, tmp_path
):
    _apply(session, tmp_path)
    (real,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    _plant(tmp_path, "zzz-untrusted.json", real, signed=False, savepoint_path=SAVEPOINT)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert gateway.jobs[-1]["restored_from"] == {}


def test_a_trusted_record_newer_than_an_untrusted_pending_one_decides(session, gateway, tmp_path):
    _apply(session, tmp_path)
    (real,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    _plant(tmp_path, "0000-untrusted.json", real, signed=False, state="stopped-for-upgrade")
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    (result,) = _apply(session, tmp_path)  # the real, newer record settles the question
    assert result["status"] == "running" and gateway.jobs[-1]["restored_from"] == {}


def test_an_untrusted_pending_record_does_not_stop_an_apply_that_finds_its_job_running(
    session, gateway, tmp_path
):
    (first,) = _apply(session, tmp_path)
    (real,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    _plant(tmp_path, "zzz-untrusted.json", real, signed=False, state="stopped-for-upgrade")
    (again,) = _apply(session, tmp_path)
    assert again["status"] == "unchanged" and again["jobId"] == first["jobId"]


@pytest.mark.parametrize(
    "change,why",
    [
        ({"gateway_id": "0" * 64}, "another gateway"),
        ({"gateway_id": None}, "another gateway"),
        ({"job_id": "not-a-job"}, "no valid job id"),
        ({"job_id": None}, "no valid job id"),
        ({"build": "other-build"}, "another build"),
        ({"product": "other.product"}, "another build"),
        ({"prefix": "forge:other.product/other-build"}, "another build"),
    ],
)
def test_a_record_of_this_machine_for_another_gateway_or_build_is_refused(
    session, gateway, tmp_path, change, why
):
    record = _interrupted_upgrade(session, gateway, tmp_path)
    _rewrite(record, **change)  # still signed by this machine: only what it names is wrong
    before = len(gateway.statements)
    with pytest.raises(StreamingError) as refused:
        _apply(session, tmp_path)
    text = str(refused.value)
    assert record.name in text and why in text and "savepoint-1" not in text
    assert not [s for s in gateway.statements[before:] if s.startswith(("INSERT", "STOP"))]
    assert not [j for j in gateway.jobs if j["status"] == "RUNNING"]


def test_the_key_folder_is_never_made_by_a_read(session, gateway, tmp_path, fluid_home):
    from fluid_build.streaming.runtime import verify

    with pytest.raises(StreamingError):
        verify(session, timeout_seconds=0)  # not running: refused, nothing written
    assert not list(fluid_home.rglob("*"))


# --- an old record of this machine's own is not the latest one ---------------------------


def _recovered(session, gateway, tmp_path):
    """An interrupted upgrade, then the apply that recovers from it: [stopped-for-upgrade, running]."""
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    return pending, sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))[-1]


def test_an_old_pending_record_copied_under_a_newer_name_is_refused(session, gateway, tmp_path):
    pending, _ = _recovered(session, gateway, tmp_path)
    copy = tmp_path / ".fluid" / "runs" / RUNS / "zzz-copy.json"
    copy.write_text(pending.read_text())  # signed by this machine, but not under its own id
    with pytest.raises(StreamingError, match="zzz-copy.json"):
        _apply(session, tmp_path)
    assert gateway.jobs[-1]["status"] == "CANCELED"  # nothing was started


def test_newer_records_deleted_so_that_an_old_pending_one_is_the_newest_is_refused(
    session, gateway, tmp_path
):
    pending, newest = _recovered(session, gateway, tmp_path)
    newest.unlink()
    with pytest.raises(StreamingError, match="newer record of this machine"):
        _apply(session, tmp_path)
    assert gateway.jobs[-1]["status"] == "CANCELED"
    pending.unlink()  # the way out the message gives: no pending record is left
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"


def test_deleting_the_pending_record_leaves_the_older_ordinary_one_which_is_no_refusal(
    session, gateway, tmp_path
):
    (first,) = _apply(session, tmp_path)  # a record of the running job
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    pending.unlink()
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and _restored(gateway) == {}


def test_a_clock_that_went_back_does_not_make_new_records_look_old(
    session, gateway, tmp_path, monkeypatch
):
    from fluid_build.build_runners import _acquisition_common as common

    ids = iter(["01" + "0" * 10 + "AAAAAA"] * 10)
    monkeypatch.setattr(common, "generate_run_id", lambda: next(ids))
    pending = _interrupted_upgrade(session, gateway, tmp_path)  # the clock reads the same twice
    (result,) = _apply(session, tmp_path)  # the pending record is the latest one: it is used
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}
    names = [r.stem for r in sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))]
    assert names == sorted(set(names)) and len(names) == 2 and pending.stem == names[0]


@pytest.mark.parametrize(
    "change",
    [{"build": "other-build"}, {"product": "other.product"}],
)
def test_a_record_signed_for_another_build_never_decides_this_ones_restore(
    session, gateway, tmp_path, change
):
    record = _interrupted_upgrade(session, gateway, tmp_path)
    _rewrite(record, **change)
    before = len(gateway.statements)
    with pytest.raises(StreamingError, match="another build"):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements[before:] if s.startswith(("INSERT", "STOP"))]


def test_a_settled_pair_from_another_machine_is_no_refusal(session, gateway, tmp_path):
    _apply(session, tmp_path)
    (real,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    _plant(tmp_path, "0001-old.json", real, signed=False, state="stopped-for-upgrade")
    _plant(tmp_path, "0002-old.json", real, signed=False, state="running")
    real.unlink()
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and gateway.jobs[-1]["restored_from"] == {}


def test_a_link_and_an_oversized_file_in_the_runs_folder_are_skipped(
    session, gateway, tmp_path, caplog
):
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    runs = pending.parent
    (runs / "zzz-link.json").symlink_to(pending)
    (runs / "zzz-big.json").write_text(" " * (2 << 20))
    with caplog.at_level(logging.WARNING):
        (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}
    assert sum("was skipped" in r.getMessage() for r in caplog.records) == 2


def test_a_machine_that_can_keep_no_key_refuses_before_anything_is_changed(
    session, gateway, tmp_path, monkeypatch
):
    _old_job(session, gateway)
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv("FLUID_USER_HOME", str(blocker / "home"))
    with pytest.raises(StreamingError, match="FLUID_USER_HOME"):
        _apply(session, tmp_path)
    assert gateway.requests == [] and gateway.stopped == []


def test_a_refusal_says_how_to_continue_by_hand_and_how_to_start_without_state(
    session, gateway, tmp_path
):
    record = _interrupted_upgrade(session, gateway, tmp_path)
    _rewrite(record, signed=False)
    with pytest.raises(StreamingError) as refused:
        _apply(session, tmp_path)
    text = " ".join(str(refused.value).split())
    assert f"'{_job_name(session)}'" in text and "session/ingest-orders/submit.sql" in text
    assert "execution.state-recovery.path on Flink 1.20" in text and "before its INSERT" in text
    assert "`savepoint_path` field of that record file" in text
    assert "To start without state instead" in text and "delete that record file" in text


@pytest.mark.parametrize("newer", [1, 3])
def test_the_walk_goes_past_untrusted_ordinary_records_to_the_real_pending_one(
    session, gateway, tmp_path, newer
):
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    for n in range(newer):  # newer records that this machine did not write, none of them pending
        _plant(
            tmp_path, f"zzz-{n}.json", pending, signed=False, state="running", savepoint_path=None
        )
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}


def test_the_newest_record_this_machine_wrote_decides_over_older_ones(session, gateway, tmp_path):
    pending, settled = _recovered(session, gateway, tmp_path)
    assert pending.stem < settled.stem
    assert json.loads(settled.read_text())["facets"]["flink_session"]["state"] == "running"
    (result,) = _apply(session, tmp_path)  # the older pending record is not looked at again
    assert result["status"] == "running" and gateway.jobs[-1]["restored_from"] == {}


def _switch_gateway(session, url):
    managed = session["builds"][0]["properties"]["parameters"]["flink"]
    managed["session"]["gateway"] = url


def test_a_pending_record_cannot_be_put_back_after_the_gateway_is_spelled_another_way(
    session, gateway, tmp_path
):
    first = gateway.url
    other = first + "/."  # the same gateway, spelled with a dot segment: another id
    pending = _interrupted_upgrade(session, gateway, tmp_path)  # under the first spelling
    aside = pending.rename(tmp_path / "aside.json")
    _switch_gateway(session, other)
    (result,) = _apply(session, tmp_path)  # the second spelling starts the build, with state
    assert result["status"] == "running"
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    aside.rename(pending)  # put back, and the contract goes back to the first spelling
    _switch_gateway(session, first)
    with pytest.raises(StreamingError, match="newer record of this machine"):
        _apply(session, tmp_path)
    assert gateway.jobs[-1]["status"] == "CANCELED"


def test_a_trusted_pending_record_for_another_spelling_of_the_gateway_still_refuses(
    session, gateway, tmp_path
):
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    _switch_gateway(session, gateway.url + "/.")
    with pytest.raises(StreamingError, match="another gateway") as refused:
        _apply(session, tmp_path)
    assert pending.name in str(refused.value)


def test_a_pending_record_without_a_mark_to_prove_it_is_the_latest_is_refused(
    session, gateway, tmp_path, fluid_home
):
    _interrupted_upgrade(session, gateway, tmp_path)
    for mark in (fluid_home / "trust").glob("latest-*.json"):
        mark.unlink()
    before = len(gateway.statements)
    with pytest.raises(StreamingError, match="keeps no mark"):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements[before:] if s.startswith(("INSERT", "STOP"))]


@pytest.mark.skipif(os.name == "nt", reason="a read-only folder is a POSIX mode")
def test_an_apply_that_cannot_write_a_mark_refuses_before_anything_is_changed(
    session, gateway, tmp_path, fluid_home
):
    sign({})  # a key that was made earlier, in a folder that can no longer be written
    (fluid_home / "trust").chmod(0o500)
    if os.access(fluid_home / "trust", os.W_OK):
        pytest.skip("the folder stays writable (running as root)")
    _old_job(session, gateway)
    try:
        with pytest.raises(StreamingError, match="FLUID_USER_HOME"):
            _apply(session, tmp_path)
    finally:
        (fluid_home / "trust").chmod(0o700)
    assert gateway.requests == [] and gateway.stopped == []


def test_a_record_nested_too_deep_to_read_is_skipped(session, gateway, tmp_path, caplog):
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    (pending.parent / "zzz-deep.json").write_text("[" * 400_000)
    with caplog.at_level(logging.WARNING):
        (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}
    assert any("zzz-deep.json" in r.getMessage() for r in caplog.records)


def test_a_savepoint_that_cannot_be_recorded_is_named_in_the_error(
    session, gateway, tmp_path, monkeypatch
):
    from fluid_build.build_runners._state import FileStateStore

    real = FileStateStore.write_run_record

    def full_disk(self, product, build, record):
        if record["facets"]["flink_session"]["state"] == "stopped-for-upgrade":
            raise OSError(28, "No space left on device")
        return real(self, product, build, record)

    monkeypatch.setattr(FileStateStore, "write_run_record", full_disk)
    _old_job(session, gateway)
    with pytest.raises(StreamingError) as failed:
        _apply(session, tmp_path)
    assert SAVEPOINT in str(failed.value) and "submit.sql" in str(failed.value)
    assert not [s for s in gateway.statements if s.startswith("INSERT")]


def test_an_ordinary_record_copied_under_a_newer_name_is_skipped_by_its_name_alone(
    session, gateway, tmp_path
):
    _apply(session, tmp_path)
    (first,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    assert first.stem < pending.stem
    # An older ordinary record, byte for byte, under the newest name: the mark does not catch an
    # ordinary record (it is not pending), only the name does.
    (first.parent / "zzz-copy.json").write_text(first.read_text())
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}


def test_a_signed_mark_document_saved_as_a_record_does_not_hide_the_pending_one(
    session, gateway, tmp_path, fluid_home
):
    from fluid_build.util.record_trust import remember_latest

    pending = _interrupted_upgrade(session, gateway, tmp_path)
    newer = "02" + "Z" * 16
    remember_latest("another scope", newer)  # a signed document, in this machine's own folder
    (mark,) = [m for m in (fluid_home / "trust").glob("latest-*.json") if newer in m.read_text()]
    (pending.parent / f"{newer}.json").write_text(mark.read_text())  # under its own id, newest
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}


def test_a_savepoint_that_a_record_would_mask_is_not_recorded_as_pending(
    session, gateway, tmp_path, capsys
):
    from fluid_build import _console

    masked_path = "s3://flink-state/" + "AKIA" + "ABCDEFGHIJKLMNOP" + "/savepoint-1"
    gateway.savepoint_path = masked_path
    old = _old_job(session, gateway)
    with pytest.raises(StreamingError) as failed:
        _apply(session, tmp_path)
    assert masked_path not in str(failed.value) and "AKIA" not in str(failed.value)
    assert not [s for s in gateway.statements if s.startswith("INSERT")]
    states = [
        json.loads(r.read_text())["facets"]["flink_session"]["state"] for r in _runs(tmp_path)
    ]
    assert "stopped-for-upgrade" not in states
    # What the screen shows is the message through the console's own masking.
    capsys.readouterr()
    _console.error(str(failed.value))
    shown = " ".join(capsys.readouterr().err.split())
    assert old["id"] in shown and "REDACTED" not in shown and "AKIA" not in shown
    assert "cluster's savepoint directory" in shown and "submit.sql" in shown
    assert "delete that record file" in shown and "no new job was started" in shown


def _plant_signed(tmp_path, run_id, **fields):
    """A record this machine signed itself, but of another shape, under its own run id."""
    base = {
        "run_id": run_id,
        "state": "succeeded",
        "kind": "flink-session-run",
        "facets": {"flink_session": {"state": "running"}},
    }
    base.update(fields)
    target = tmp_path / ".fluid" / "runs" / RUNS / f"{run_id}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(sign(base)))


def test_a_signed_record_of_another_kind_is_skipped_by_its_kind_alone(session, gateway, tmp_path):
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    # A whole, matching facet of an ordinary record: only the kind of the document is wrong.
    facet = {**json.loads(pending.read_text())["facets"]["flink_session"], "state": "running"}
    _plant_signed(tmp_path, "zzzz-other-kind", kind="latest-mark", facets={"flink_session": facet})
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}


def test_a_signed_record_of_the_right_kind_without_a_facet_is_skipped_by_that_alone(
    session, gateway, tmp_path
):
    _interrupted_upgrade(session, gateway, tmp_path)
    _plant_signed(tmp_path, "zzzz-no-facet", facets=None)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    assert _restored(gateway) == {"execution.state-recovery.path": SAVEPOINT}


# --- a stop that may have finished must not lose its savepoint ---------------------------


@pytest.fixture
def slow_stop(gateway, monkeypatch):
    """The cluster takes the stop but never reports it finished, and forge's deadline is short."""
    from fluid_build.streaming import session as session_module

    monkeypatch.setattr(session_module, "_STOP_DEADLINE", 0.5)
    gateway.hang_statement = lambda statement: statement.startswith("STOP")


def _unconfirmed_stop(session, gateway, tmp_path):
    old = _old_job(session, gateway)
    with pytest.raises(StreamingError) as failed:
        _apply(session, tmp_path)
    gateway.hang_statement = lambda statement: False
    return old, failed.value


def _markers(tmp_path):
    runs = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    return [(r, json.loads(r.read_text())["facets"]["flink_session"]) for r in runs]


def test_the_stop_has_a_deadline_of_its_own_and_other_statements_keep_theirs():
    from fluid_build.streaming import session as session_module
    from fluid_build.streaming.gateway import GatewayClient

    assert session_module._STOP_DEADLINE == 900.0
    assert GatewayClient("http://127.0.0.1:1").statement_deadline == 120.0


def test_a_stop_that_may_have_finished_leaves_a_record_and_says_where_to_look(
    session, gateway, tmp_path, slow_stop
):
    old, error = _unconfirmed_stop(session, gateway, tmp_path)
    ((path, facet),) = _markers(tmp_path)
    assert facet["state"] == "stop-requested" and facet["job_id"] == old["id"]
    assert facet["gateway_id"] and facet["prefix"] == _job_name(session).rsplit(":", 1)[0]
    text = str(error)
    assert "may have completed" in text and path.name in text and old["id"] in text
    assert "savepoint directory" in text
    assert not [s for s in gateway.statements if s.startswith("INSERT")]


def test_the_marker_is_on_disk_before_the_stop_is_sent(session, gateway, tmp_path):
    seen = []

    def look(statement):
        if statement.startswith("STOP"):
            seen.append([f["state"] for _, f in _markers(tmp_path)])
        return False

    gateway.fail_statement = look
    _old_job(session, gateway)
    _apply(session, tmp_path)
    assert seen == [["stop-requested"]]


def test_a_stop_the_gateway_fails_keeps_the_marker_too(session, gateway, tmp_path):
    _old_job(session, gateway)
    gateway.fail_statement = lambda statement: statement.startswith("STOP")
    with pytest.raises(StreamingError, match="may have completed"):
        _apply(session, tmp_path)
    assert [f["state"] for _, f in _markers(tmp_path)] == ["stop-requested"]


def test_the_next_apply_refuses_while_the_marker_is_the_newest_record(
    session, gateway, tmp_path, slow_stop
):
    old, _ = _unconfirmed_stop(session, gateway, tmp_path)
    ((path, _),) = _markers(tmp_path)
    before = len(gateway.statements)
    with pytest.raises(StreamingError) as refused:
        _apply(session, tmp_path)
    text = str(refused.value)
    assert path.name in text and old["id"] in text and "delete that record" in text
    assert not [s for s in gateway.statements[before:] if s.startswith(("INSERT", "STOP", "SET"))]


def test_deleting_the_marker_lets_the_apply_continue(session, gateway, tmp_path, slow_stop):
    _unconfirmed_stop(session, gateway, tmp_path)
    ((path, _),) = _markers(tmp_path)
    path.unlink()
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and _restored(gateway) == {}


def test_a_marker_next_to_a_running_job_of_the_same_name_is_settled(
    session, gateway, tmp_path, slow_stop
):
    _unconfirmed_stop(session, gateway, tmp_path)
    gateway.jobs.append({"id": "d" * 32, "name": _job_name(session), "status": "RUNNING"})
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "unchanged"
    assert [f["state"] for _, f in _markers(tmp_path)] == ["stop-requested", "running"]
    # Settled: losing the job later is not met by the old marker.
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    (again,) = _apply(session, tmp_path)
    assert again["status"] == "running"


def test_an_untrusted_marker_is_refused_like_an_untrusted_upgrade_record(
    session, gateway, tmp_path, slow_stop
):
    _unconfirmed_stop(session, gateway, tmp_path)
    ((path, _),) = _markers(tmp_path)
    _plant(tmp_path, "zzz-untrusted.json", path, signed=False)
    path.unlink()
    with pytest.raises(StreamingError, match="did not write"):
        _apply(session, tmp_path)


def test_a_completed_upgrade_is_not_met_by_its_own_marker(session, gateway, tmp_path):
    _old_job(session, gateway)
    _apply(session, tmp_path)
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    (result,) = _apply(session, tmp_path)  # the final record is newer than the marker
    assert result["status"] == "running"


# --- a machine with no record of its own ---------------------------------------------------


def _ended_job(session, gateway, status="FINISHED"):
    prefix = _job_name(session).rsplit(":", 1)[0]
    job = {"id": "e" * 32, "name": f"{prefix}:0000", "status": status}
    gateway.jobs.append(job)
    return job


def test_a_first_apply_that_finds_an_ended_job_of_the_build_warns_and_goes_on(
    session, gateway, tmp_path, capsys
):
    _ended_job(session, gateway, "FINISHED")
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and _restored(gateway) == {}
    out = " ".join((lambda c: c.out + c.err)(capsys.readouterr()).split())
    assert "e" * 32 in out and "FINISHED" in out
    assert "WITHOUT restored state" in out and "offsets and aggregates start over" in out
    assert "savepoint directory" in out and "machine that took it" in out


def _said(capsys):
    captured = capsys.readouterr()
    return " ".join((captured.out + captured.err).split())


def test_a_first_apply_says_nothing(session, gateway, tmp_path, capsys):
    _apply(session, tmp_path)
    assert "WITHOUT" not in _said(capsys)


@pytest.mark.parametrize("status", ["FAILED", "CANCELED"])
def test_a_job_that_failed_is_named_with_what_is_lost(session, gateway, tmp_path, capsys, status):
    """This machine has an ordinary record of it, and that used to silence the warning."""
    (first,) = _apply(session, tmp_path)
    capsys.readouterr()
    for job in gateway.jobs:
        job["status"] = status
    (second,) = _apply(session, tmp_path)
    assert second["status"] == "running" and _restored(gateway) == {}
    said = _said(capsys)
    assert f"job {first['jobId']} ended ({status}), and a new job starts WITHOUT its state" in said
    assert "joins, aggregates and windows start empty" in said
    # Only what Flink can still have, and only if the cluster was told to keep it.
    assert "If the cluster keeps checkpoints" in said and "default keeps none" in said
    assert "session/ingest-orders/submit.sql" in said
    assert "execution.state-recovery.path on Flink 1.20" in said


def test_a_job_that_finished_is_promised_no_checkpoint(session, gateway, tmp_path, capsys):
    _apply(session, tmp_path)
    capsys.readouterr()
    for job in gateway.jobs:
        job["status"] = "FINISHED"
    _apply(session, tmp_path)
    said = _said(capsys)
    assert "ended (FINISHED)" in said and "keeps no checkpoint of a job that finished" in said
    assert "a savepoint taken when it was stopped by hand" in said
    assert "externalized-checkpoint-retention" not in said


def test_a_job_that_vanished_is_said_too(session, gateway, tmp_path, capsys):
    """A cluster that was restarted lists no job at all."""
    (first,) = _apply(session, tmp_path)
    capsys.readouterr()
    gateway.jobs.clear()
    _apply(session, tmp_path)
    said = _said(capsys)
    assert f"job {first['jobId']} is not on the cluster any more" in said
    assert "WITHOUT its state" in said


@pytest.mark.parametrize(
    "mode, where",
    [
        (None, "reads on from the offsets the consumer group 'nested-orders' last committed"),
        ("group-offsets", "reads on from the offsets the consumer group"),
        ("earliest-offset", "are written a second time"),
    ],
)
def test_the_warning_names_where_the_source_starts(session, gateway, tmp_path, capsys, mode, where):
    source = session["builds"][0]["properties"]["parameters"]["flink"]["source"]
    source.pop("startupMode", None)
    source["groupId"] = "nested-orders"
    if mode:
        source["startupMode"] = mode
    _apply(session, tmp_path)
    capsys.readouterr()
    gateway.jobs.clear()
    _apply(session, tmp_path)
    assert where in _said(capsys)


def test_offsets_that_are_gone_are_said_to_start_over(session, gateway, tmp_path, capsys):
    """The job reads such a partition from the beginning (properties.auto.offset.reset)."""
    source = session["builds"][0]["properties"]["parameters"]["flink"]["source"]
    source.pop("startupMode", None)
    _apply(session, tmp_path)
    gateway.jobs.clear()
    capsys.readouterr()
    _apply(session, tmp_path)
    assert "with none, or none any more, it reads from the beginning" in _said(capsys)


def test_the_job_named_is_the_last_one_that_ran(session, gateway, tmp_path, capsys):
    """Not the recorded one, when a later job of the build ran without a record here."""
    (first,) = _apply(session, tmp_path)
    for job in gateway.jobs:
        job["status"] = "FINISHED"
    _ended_job(session, gateway, "FAILED")["start"] = "2026-12-10"
    capsys.readouterr()
    _apply(session, tmp_path)
    said = _said(capsys)
    assert f"job {'e' * 32} ended (FAILED)" in said and f"under {'e' * 32}" in said
    assert first["jobId"] not in said


@pytest.mark.parametrize("group", ["orders[/x]", "team[blue]"])
def test_a_group_id_is_shown_as_it_is_written(session, gateway, tmp_path, capsys, group):
    source = session["builds"][0]["properties"]["parameters"]["flink"]["source"]
    source["groupId"] = group
    source.pop("startupMode", None)
    _apply(session, tmp_path)
    gateway.jobs.clear()
    capsys.readouterr()
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running" and f"'{group}'" in _said(capsys)


def test_an_upgrade_that_restores_says_nothing(session, gateway, tmp_path, capsys):
    _apply(session, tmp_path)
    flink = session["builds"][0]["properties"]["parameters"]["flink"]
    flink["session"]["parallelism"] = 3
    capsys.readouterr()
    _apply(session, tmp_path)
    assert _restored(gateway) != {} and "WITHOUT" not in _said(capsys)


def test_the_apply_lock_outlasts_a_stop_and_the_wait_for_its_result(
    session, gateway, tmp_path, monkeypatch
):
    from fluid_build.streaming import session as session_module

    leases = []
    real = session_module.exclusive

    def recording(path, lease):
        leases.append(lease)
        return real(path, lease)

    monkeypatch.setattr(session_module, "exclusive", recording)
    _apply(session, tmp_path, timeout_seconds=7)
    (lease,) = leases
    # The stop, and as long again for its result, then the new job's wait: the lease is not renewed.
    assert lease >= 2 * session_module._STOP_DEADLINE + 7


def test_a_stop_that_did_not_take_effect_says_the_next_apply_takes_the_upgrade_path_again(
    session, gateway, tmp_path, slow_stop
):
    old = _old_job(session, gateway)
    gateway.stop_leaves_job_running = True
    with pytest.raises(StreamingError) as failed:
        _apply(session, tmp_path)
    text = str(failed.value)
    assert "still running" in text and "upgrade path again" in text
    assert "savepoint directory" not in text and "pipeline.name" not in text
    assert old["status"] == "RUNNING"
    gateway.hang_statement = lambda statement: False
    gateway.stop_leaves_job_running = False
    (result,) = _apply(session, tmp_path)  # the stale marker next to a running job is no obstacle
    assert result["status"] == "running"


def test_the_warning_shows_what_the_gateway_said_only_when_it_has_the_shape(
    session, gateway, tmp_path, capsys
):
    prefix = _job_name(session).rsplit(":", 1)[0]
    # The gateway client reads the first row's id itself; the next rows reach the warning as they are.
    gateway.jobs.append({"id": "b" * 32, "name": "forge:other/x:0000", "status": "FINISHED"})
    gateway.jobs.append({"id": "not a job id", "name": f"{prefix}:0000", "status": "canceled"})
    _apply(session, tmp_path)
    out = " ".join((lambda c: c.out + c.err)(capsys.readouterr()).split())
    assert "WITHOUT restored state" in out
    assert "not a job id" not in out and "canceled" not in out


def test_a_record_of_another_build_does_not_silence_the_warning(session, gateway, tmp_path, capsys):
    _apply(session, tmp_path)
    (record,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    _rewrite(record, build="other-build")  # signed by this machine, but not for this build
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    capsys.readouterr()
    _apply(session, tmp_path)
    assert "run record of this machine for it is missing" in " ".join(
        capsys.readouterr().out.split()
    )


def test_a_copy_under_another_name_does_not_silence_the_warning(session, gateway, tmp_path, capsys):
    _apply(session, tmp_path)
    (record,) = sorted((tmp_path / ".fluid" / "runs").rglob("*.json"))
    (record.parent / "zzz-copy.json").write_text(record.read_text())
    record.unlink()
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    capsys.readouterr()
    _apply(session, tmp_path)
    assert "run record of this machine for it is missing" in " ".join(
        capsys.readouterr().out.split()
    )


def test_deleting_the_newest_record_warns_that_a_newer_one_is_missing(
    session, gateway, tmp_path, capsys
):
    _apply(session, tmp_path)  # an ordinary record of a running job
    for job in gateway.jobs:
        job["status"] = "CANCELED"
    pending = _interrupted_upgrade(session, gateway, tmp_path)
    pending.unlink()
    capsys.readouterr()
    (result,) = _apply(session, tmp_path)  # the older ordinary record decides: no refusal
    out = " ".join((lambda c: c.out + c.err)(capsys.readouterr()).split())
    assert result["status"] == "running" and _restored(gateway) == {}
    assert "run record of this machine for it is missing" in out and "WITHOUT restored state" in out


def test_no_run_records_left_while_the_mark_remains_warns_and_does_not_refuse(
    session, gateway, tmp_path, capsys
):
    _interrupted_upgrade(session, gateway, tmp_path)
    shutil.rmtree(tmp_path / ".fluid")
    capsys.readouterr()
    (result,) = _apply(session, tmp_path)
    out = " ".join((lambda c: c.out + c.err)(capsys.readouterr()).split())
    assert result["status"] == "running" and _restored(gateway) == {}
    assert "run record of this machine for it is missing" in out and "WITHOUT restored state" in out


def _mark_lock(fluid_home, product="commerce.nested-events", build="ingest-orders"):
    from fluid_build.streaming.session import _scope
    from fluid_build.util import record_trust

    sign({})  # makes the trust folder
    mark = record_trust._mark_path(fluid_home / "trust", _scope(product, build))
    return mark.with_name(f".{mark.name}.lock")


def test_a_stop_is_not_sent_when_the_mark_of_its_record_cannot_be_kept(
    session, gateway, tmp_path, fluid_home, monkeypatch
):
    from fluid_build.util import record_trust

    monkeypatch.setattr(record_trust, "_LOCK_WAIT", 0.2)
    _mark_lock(fluid_home).write_text("")  # another writer holds the mark's lock
    _old_job(session, gateway)
    with pytest.raises(StreamingError, match="FLUID_USER_HOME"):
        _apply(session, tmp_path)
    assert gateway.stopped == [] and not _runs(tmp_path)  # the record was taken back


def test_a_later_record_whose_mark_is_not_kept_warns_loudly(
    session, gateway, tmp_path, monkeypatch, capsys
):
    from fluid_build.util import record_trust

    monkeypatch.setattr(record_trust, "remember_latest", lambda scope, run_id: False)
    (result,) = _apply(session, tmp_path)
    out = " ".join((lambda c: c.out + c.err)(capsys.readouterr()).split())
    assert result["status"] == "running"
    assert "mark of the latest run record" in out and "could not be kept" in out


def test_a_leftover_lock_dated_in_the_future_does_not_stop_the_marks(
    session, gateway, tmp_path, fluid_home, monkeypatch
):
    from fluid_build.util import record_trust

    monkeypatch.setattr(record_trust, "_LOCK_WAIT", 0.2)
    lock = _mark_lock(fluid_home)
    lock.write_text("")
    future = time.time() + 3600
    os.utime(lock, (future, future))
    _old_job(session, gateway)
    (result,) = _apply(session, tmp_path)
    assert result["status"] == "running"
    from fluid_build.streaming.session import _scope

    assert (
        record_trust.latest(_scope("commerce.nested-events", "ingest-orders"))
        == _runs(tmp_path)[-1].stem
    )


def test_a_stopped_record_that_went_out_unsigned_does_not_take_the_marker_with_it(
    session, gateway, tmp_path, monkeypatch
):
    from fluid_build.util import record_trust

    real = record_trust.sign

    def unsigned_when_stopped(record):
        signed = real(record)
        facet = ((record.get("facets") or {}).get("flink_session")) or {}
        if facet.get("state") == "stopped-for-upgrade":
            signed.pop("trust", None)
        return signed

    monkeypatch.setattr(record_trust, "sign", unsigned_when_stopped)
    _old_job(session, gateway)
    _apply(session, tmp_path)
    states = [f["state"] for _, f in _markers(tmp_path)]
    assert "stop-requested" in states and "stopped-for-upgrade" in states
