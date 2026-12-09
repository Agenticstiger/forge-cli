# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Applying a ``management: session`` build through a gateway, against an in-memory one."""

import json
import logging
import socket
import uuid

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import build_parser
from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.policy import GATEWAY_ALLOWLIST_ENV, FlinkPolicyError
from fluid_build.streaming.runtime import StreamingError, reconcile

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
    return contract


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
    assert submitted[0] == f"SET 'pipeline.name' = '{artifact.extra['jobName']}'"
    assert tuple(submitted[1:]) == artifact.statements
    assert submitted[-1].startswith("INSERT INTO")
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


def test_a_different_plan_running_is_not_replaced_without_the_savepoint_step(
    session, gateway, tmp_path
):
    prefix = _job_name(session).rsplit(":", 1)[0]
    gateway.jobs.append({"id": "c" * 32, "name": f"{prefix}:0000", "status": "RUNNING"})
    with pytest.raises(StreamingError, match="savepoint upgrade"):
        _apply(session, tmp_path)
    assert not [s for s in gateway.statements if s.startswith(("INSERT", "STOP"))]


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
    managed["session"]["gateway"] = "http://gw.lab.example:8083"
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
    from fluid_build.build_runners._state import FileStateStore

    store = FileStateStore(tmp_path / ".fluid")
    with store.acquire_lock("flink-session", "commerce.nested-events.ingest-orders", 600):
        with pytest.raises(Exception, match="lock|held|Lock"):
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
    managed["session"]["gateway"] = "http://gw.lab.example:8083"
    with pytest.raises(FlinkPolicyError) as refused:
        _cli(session, tmp_path)
    assert GATEWAY_ALLOWLIST_ENV in refused.value.fix
