# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A ``management: session`` build against a real SQL Gateway, Kafka and Iceberg catalog.

Run explicitly with FLUID_TEST_FLINK_SESSION=1 after building the example image
(``docker build -t forge-flink:test examples/flink-iceberg/runtime``). The rows:

* a build is submitted, runs, and its rows land in the table;
* a changed plan stops the old job with a savepoint and the new job restores from it, with
  no row lost or written twice;
* a second job under the build's name is refused and nothing is stopped;
* the job outlives a restart of the gateway, and the same plan is then left alone;
* a table that differs from the contract is refused before the running job is touched.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from urllib.request import urlopen

import pytest
import yaml

from fluid_build.streaming.compiler import compile_contract, managed_config
from fluid_build.streaming.gateway import GatewayClient
from fluid_build.streaming.policy import GATEWAY_ALLOWLIST_ENV
from fluid_build.streaming.runtime import StreamingError, inspect_drift, reconcile

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.skipif(
        os.environ.get("FLUID_TEST_FLINK_SESSION") != "1",
        reason="set FLUID_TEST_FLINK_SESSION=1 and build examples/flink-iceberg/runtime",
    ),
]


def _wait(url, predicate, timeout=120):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=5) as response:  # noqa: S310 - isolated local fixture
                last = json.load(response)
            if predicate(last):
                return last
        except OSError:
            pass  # the fixture is still starting; poll again
        time.sleep(1)
    raise AssertionError(f"Fixture did not become ready: {url}; last response: {last}")


def _events(prefix, count):
    return [
        {
            "event_id": f"{prefix}-{i}",
            "customer": {"id": f"c-{i}", "address": None},
            "items": [{"sku": "p-4", "price": "19.95"}],
            "attributes": {"channel": "mobile"},
            "event_time": "2026-01-01T00:00:01.123456Z",
        }
        for i in range(count)
    ]


def _count_rows(gateway_url, want, timeout=120):
    """(rows, distinct event ids) of the table, read by a batch query through the gateway.

    A pyarrow read of the S3Mock fixture fails its response checksum, so the rows are read
    by the cluster that wrote them.
    """
    deadline = time.monotonic() + timeout
    with GatewayClient(gateway_url) as client:
        handle = client.open_session("count")
        try:
            client.execute(handle, "SET 'execution.runtime-mode' = 'batch'")
            client.execute(handle, _CATALOG)
            while True:
                (row,) = client.rows(
                    handle,
                    "SELECT COUNT(*) AS n, COUNT(DISTINCT event_id) AS d "
                    "FROM `lake`.`commerce`.`orders`",
                )
                counted = (int(row["n"]), int(row["d"]))
                if counted[0] >= want:
                    time.sleep(8)  # a row written twice would arrive by now
                    (row,) = client.rows(
                        handle,
                        "SELECT COUNT(*) AS n, COUNT(DISTINCT event_id) AS d "
                        "FROM `lake`.`commerce`.`orders`",
                    )
                    return int(row["n"]), int(row["d"])
                if time.monotonic() > deadline:
                    return counted
                time.sleep(2)
        finally:
            client.close_session(handle)


_CATALOG = (
    "CREATE CATALOG `lake` WITH ('type'='iceberg','catalog-type'='rest',"
    "'uri'='http://iceberg-rest:8181','io-impl'='org.apache.iceberg.aws.s3.S3FileIO',"
    "'warehouse'='s3://warehouse/','s3.endpoint'='http://s3:9090',"
    "'s3.path-style-access'='true','client.region'='us-east-1')"
)


def test_a_session_build_is_submitted_upgraded_through_a_savepoint_and_survives_the_gateway(
    tmp_path, monkeypatch, capsys
):
    if shutil.which("docker") is None:
        pytest.skip("Docker is required")
    image = os.environ.get("FLUID_FLINK_TEST_IMAGE", "forge-flink:test")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip("Build the example Flink runtime image first")
    root = Path(__file__).resolve().parents[2]
    example = root / "examples/flink-iceberg"
    shutil.copyfile(example / "compose.yaml", tmp_path / "compose.yaml")
    (tmp_path / "job.properties").write_text("")  # the operator job's file; unused here
    project = "forge-session-" + uuid.uuid4().hex[:12]
    base = ["docker", "compose", "-p", project, "-f", str(tmp_path / "compose.yaml")]
    with socket.socket() as probe:  # a port that stays the gateway's across its restart
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setenv("FLUID_FLINK_GATEWAY_PORT", str(probe.getsockname()[1]))

    def compose(*args, input=None, timeout=180):
        result = subprocess.run(
            [*base, *args], input=input, text=True, capture_output=True, timeout=timeout
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    def port(service, internal):
        return compose("port", service, str(internal)).rsplit(":", 1)[1]

    try:
        compose("up", "-d", timeout=300)
        flink = f"http://127.0.0.1:{port('jobmanager', 8081)}"
        gateway_url = f"http://127.0.0.1:{port('sql-gateway', 8083)}"
        catalog = f"http://127.0.0.1:{port('iceberg-rest', 8181)}"
        _wait(flink + "/overview", lambda x: x.get("taskmanagers", 0) > 0)
        _wait(catalog + "/v1/config", lambda x: "defaults" in x)
        _wait(gateway_url + "/v3/info", lambda x: "version" in x)
        deadline = time.monotonic() + 60
        while subprocess.run(
            [*base, "exec", "-T", "kafka", "rpk", "topic", "create", "orders"],
            capture_output=True,
        ).returncode:
            assert time.monotonic() < deadline, "the orders topic was never created"
            time.sleep(1)

        contract = yaml.safe_load((example / "contract.fluid.yaml").read_text())
        cfg = managed_config(contract["builds"][0])
        cfg.pop("deployment")
        cfg["management"] = "session"
        cfg["session"] = {"gateway": gateway_url, "parallelism": 1}
        cfg["source"]["startupMode"] = "earliest-offset"
        cfg["catalogProperties"] = {
            "s3.endpoint": "http://s3:9090",
            "s3.path-style-access": "true",
            "client.region": "us-east-1",
        }
        monkeypatch.setenv("FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST", "iceberg-rest,s3,kafka")
        monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "")
        (artifact,) = compile_contract(contract)

        def apply(contract):
            return reconcile(contract, mode="amend", workspace=tmp_path, timeout_seconds=120)

        def produce(events):
            compose(
                "exec",
                "-T",
                "kafka",
                "rpk",
                "topic",
                "produce",
                "orders",
                input="\n".join(json.dumps(e) for e in events) + "\n",
            )

        def running_jobs():
            overview = _wait(flink + "/jobs/overview", lambda x: "jobs" in x)
            return [j for j in overview["jobs"] if j["state"] == "RUNNING"]

        # (i) submitted, RUNNING, and its rows land
        (first,) = apply(contract)
        assert first["status"] == "running" and first["digest"] == artifact.digest
        (job,) = running_jobs()
        assert job["name"] == artifact.extra["jobName"]
        produce(_events("one", 50))
        assert _count_rows(gateway_url, 50) == (50, 50)
        (drift,) = inspect_drift(contract)
        assert drift["status"] == "in-sync" and drift["jobId"] == job["jid"]

        # (iv) the job outlives the gateway, and the same plan is then left alone
        compose("restart", "sql-gateway")
        _wait(gateway_url + "/v3/info", lambda x: "version" in x, timeout=120)
        assert [j["jid"] for j in running_jobs()] == [job["jid"]]
        (again,) = apply(contract)
        assert again["status"] == "unchanged" and again["jobId"] == job["jid"]

        # (iii) a second job under the build's name is refused and nothing is stopped
        with GatewayClient(gateway_url) as client:
            handle = client.open_session("stray")
            for statement in artifact.statements:
                if not statement.startswith("INSERT"):
                    client.execute(handle, statement)
            client.execute(handle, f"SET 'pipeline.name' = '{artifact.extra['jobNamePrefix']}:x'")
            stray = client.execute(handle, artifact.statements[-1]).job_id
            client.close_session(handle)
        assert stray
        with pytest.raises(StreamingError, match="jobs named .* are running"):
            apply(contract)
        assert {j["jid"] for j in running_jobs()} == {job["jid"], stray}
        stopped = subprocess.run(
            ["curl", "-s", "-X", "PATCH", f"{flink}/jobs/{stray}?mode=cancel"], capture_output=True
        )
        assert stopped.returncode == 0
        _wait(
            flink + "/jobs/overview",
            lambda x: [j["jid"] for j in x["jobs"] if j["state"] == "RUNNING"] == [job["jid"]],
        )

        # (ii) a changed plan: stopped with a savepoint, restored, no row lost or doubled
        upgraded = copy.deepcopy(contract)
        managed_config(upgraded["builds"][0])["session"]["checkpointIntervalMs"] = 3000
        (changed,) = compile_contract(upgraded)
        assert changed.digest != artifact.digest
        produce(_events("two", 50))
        (second,) = apply(upgraded)
        assert second["status"] == "running" and second["jobId"] != job["jid"]
        (new_job,) = running_jobs()
        assert new_job["name"] == changed.extra["jobName"]
        record = next((tmp_path / ".fluid/runs").rglob("*.json"), None)
        assert record is not None
        produce(_events("three", 50))
        assert _count_rows(gateway_url, 150) == (150, 150)

        # a table that drifted is refused before the running job is touched
        drifted = copy.deepcopy(upgraded)
        drifted["exposes"][0]["contract"]["schema"][0]["type"] = "long"
        drifted["builds"][0]["properties"]["stream"]["schema"][0]["type"] = "long"
        with pytest.raises(StreamingError, match="differs from the contract"):
            apply(drifted)
        assert [j["jid"] for j in running_jobs()] == [new_job["jid"]]

        # (v) a job that ended by itself: a new one starts, and what it lacks is said
        capsys.readouterr()
        ended = subprocess.run(
            ["curl", "-s", "-X", "PATCH", f"{flink}/jobs/{new_job['jid']}?mode=cancel"],
            capture_output=True,
        )
        assert ended.returncode == 0
        _wait(
            flink + "/jobs/overview",
            lambda x: not [j for j in x["jobs"] if j["state"] in ("RUNNING", "CANCELLING")],
        )
        (third,) = apply(upgraded)
        assert third["status"] == "running" and third["jobId"] != new_job["jid"]
        captured = capsys.readouterr()
        said = " ".join((captured.out + captured.err).split())
        assert f"job {new_job['jid']} ended (CANCELED)" in said and "WITHOUT its state" in said
        # earliest-offset: the topic is read again, and the table then holds the rows twice.
        assert "written a second time" in said
        assert _count_rows(gateway_url, 300) == (300, 150)
    finally:
        if (
            os.environ.get("FLUID_TEST_KEEP_STACK") != "1"
        ):  # set it to read the logs after a failure
            compose("down", "-v", "--remove-orphans")
