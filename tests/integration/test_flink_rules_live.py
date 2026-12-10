# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Column rules and a dead letter on a real Flink cluster, Kafka and Iceberg catalog.

Run explicitly with FLUID_TEST_FLINK_RULES=1 after building the example image
(``docker build -t forge-flink:test examples/flink-iceberg/runtime``). The rows:

* the operator's runner (one job from ``job.properties`` with ``inserts=2``) and a session
  build (one ``EXECUTE STATEMENT SET``) each land the good rows in the table, send the bad
  rows to the dead-letter topic with the rule ids and the source offset, and read the source
  once: the job graph holds one source node;
* every FLUID SQL/1 conformance vector whose tree lies in the subset a managed job prints
  is evaluated on Flink, and gives the evaluator's answer. A vector that does not leaves the
  subset: narrow the printer in ``fluid_build.streaming.flink_sql`` so the construct is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.request import urlopen

import pytest
import yaml

from fluid_build.providers._sql_safety import quote_ansi_string_literal
from fluid_build.streaming.compiler import compile_contract, managed_config
from fluid_build.streaming.gateway import GatewayClient
from fluid_build.streaming.policy import GATEWAY_ALLOWLIST_ENV, TARGET_ALLOWLIST_ENV
from fluid_build.streaming.runtime import reconcile
from tests.streaming._subset_vectors import SubsetVector, subset_vectors

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.skipif(
        os.environ.get("FLUID_TEST_FLINK_RULES") != "1",
        reason="set FLUID_TEST_FLINK_RULES=1 and build examples/flink-iceberg/runtime",
    ),
]

GOOD = 30  # evt-0 ... evt-29, but evt-13, which fails the second rule
BAD = 12  # bad-0 ... bad-11, which fail the first
CATALOG = (
    "CREATE CATALOG `lake` WITH ('type'='iceberg','catalog-type'='rest',"
    "'uri'='http://iceberg-rest:8181','io-impl'='org.apache.iceberg.aws.s3.S3FileIO',"
    "'warehouse'='s3://warehouse/','s3.endpoint'='http://s3:9090',"
    "'s3.path-style-access'='true','client.region'='us-east-1')"
)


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


class Stack:
    """One compose project: Kafka, an object store, a catalog, a Flink cluster and a gateway."""

    def __init__(self, tmp_path: Path) -> None:
        root = Path(__file__).resolve().parents[2]
        self.example = root / "examples/flink-iceberg"
        self.dir = tmp_path
        shutil.copyfile(self.example / "compose.yaml", tmp_path / "compose.yaml")
        (tmp_path / "job.properties").write_text("")  # the operator job's file; unused here
        self.project = "forge-rules-" + uuid.uuid4().hex[:12]

    def compose(self, *args, input=None, timeout=180):
        result = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                self.project,
                "-f",
                str(self.dir / "compose.yaml"),
                *args,
            ],
            input=input,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    def port(self, service, internal):
        return self.compose("port", service, str(internal)).rsplit(":", 1)[1]

    def start(self, services=()):
        self.compose("up", "-d", *services, timeout=300)
        self.flink = f"http://127.0.0.1:{self.port('jobmanager', 8081)}"
        self.gateway = f"http://127.0.0.1:{self.port('sql-gateway', 8083)}"
        _wait(self.flink + "/overview", lambda x: x.get("taskmanagers", 0) > 0)
        _wait(self.gateway + "/v3/info", lambda x: "version" in x)

    def create_topics(self, *names):
        deadline = time.monotonic() + 60
        for name in names:
            while subprocess.run(
                [
                    "docker",
                    "compose",
                    "-p",
                    self.project,
                    "-f",
                    str(self.dir / "compose.yaml"),
                    "exec",
                    "-T",
                    "kafka",
                    "rpk",
                    "topic",
                    "create",
                    name,
                ],
                capture_output=True,
            ).returncode:
                assert time.monotonic() < deadline, f"the topic {name} was never created"
                time.sleep(1)

    def produce(self, topic, events):
        self.compose(
            "exec",
            "-T",
            "kafka",
            "rpk",
            "topic",
            "produce",
            topic,
            input="\n".join(json.dumps(e) for e in events) + "\n",
        )

    def consume(self, topic, count):
        out = self.compose(
            "exec",
            "-T",
            "kafka",
            "rpk",
            "topic",
            "consume",
            topic,
            "-n",
            str(count),
            "--offset",
            "start",
            "--format",
            "%v\\n",
            timeout=120,
        )
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def running_jobs(self):
        overview = _wait(self.flink + "/jobs/overview", lambda x: "jobs" in x)
        return [j for j in overview["jobs"] if j["state"] == "RUNNING"]

    def cancel_jobs(self):
        """Stop every running job: the cluster has two slots, and a batch query needs one."""
        from urllib.request import Request

        for job in self.running_jobs():
            request = Request(f"{self.flink}/jobs/{job['jid']}?mode=cancel", method="PATCH")
            urlopen(request, timeout=10).close()  # noqa: S310 - isolated local fixture
        _wait(self.flink + "/jobs/overview", lambda x: not self.running_jobs())

    def event_ids(self, table, want, timeout=150):
        """The event ids of ``table``, read by a batch query once at least ``want`` have landed."""
        deadline = time.monotonic() + timeout
        found: list[str] = []
        with GatewayClient(self.gateway) as client:
            handle = client.open_session("read")
            try:
                client.execute(handle, "SET 'execution.runtime-mode' = 'batch'")
                client.execute(handle, CATALOG)
                while True:
                    rows = client.rows(handle, f"SELECT event_id FROM `lake`.`commerce`.`{table}`")
                    found = sorted(str(row["event_id"]) for row in rows)
                    if len(found) >= want or time.monotonic() > deadline:
                        break
                    time.sleep(2)
                if len(found) >= want:
                    time.sleep(8)  # a row written twice, or one that should not be, is here by now
                    rows = client.rows(handle, f"SELECT event_id FROM `lake`.`commerce`.`{table}`")
                    found = sorted(str(row["event_id"]) for row in rows)
            finally:
                client.close_session(handle)
        return found

    def down(self):
        if os.environ.get("FLUID_TEST_KEEP_STACK") != "1":
            self.compose("down", "-v", "--remove-orphans")


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    if shutil.which("docker") is None:
        pytest.skip("Docker is required")
    image = os.environ.get("FLUID_FLINK_TEST_IMAGE", "forge-flink:test")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip("Build the example Flink runtime image first")
    running = Stack(tmp_path_factory.mktemp("rules"))
    try:
        running.start()
        yield running
    finally:
        running.down()


def _contract(example: Path, *, topic: str, table: str, dead: str, group: str) -> dict:
    """The example reading ``topic``, with two column rules and a dead-letter topic."""
    contract = yaml.safe_load((example / "contract.fluid.yaml").read_text())
    build = contract["builds"][0]
    stream = build["properties"]["stream"]
    stream["topic"] = topic
    stream["deadLetter"] = {"sink": "topic", "topic": dead}
    cfg = managed_config(build)
    cfg["source"]["groupId"] = group
    cfg["source"]["startupMode"] = "earliest-offset"
    cfg["catalogProperties"] = {
        "s3.endpoint": "http://s3:9090",
        "s3.path-style-access": "true",
        "client.region": "us-east-1",
    }
    expose = contract["exposes"][0]
    expose["binding"]["location"]["table"] = table
    schema = expose["contract"]["schema"]
    next(c for c in schema if c["name"] == "event_id")["validationRules"] = [
        {"type": "regex", "constraint": r"^evt-\d+$"}
    ]
    expose["contract"]["quality"] = [
        {"rule": "not-thirteen", "expression": "event_id <> 'evt-13'", "severity": "error"}
    ]
    return contract


def _events():
    def event(event_id):
        return {
            "event_id": event_id,
            "customer": {"id": "c-1", "address": None},
            "items": [{"sku": "p-4", "price": "19.95"}],
            "attributes": {"channel": "mobile"},
            "event_time": "2026-01-01T00:00:01.123Z",
        }

    return [event(f"evt-{i}") for i in range(GOOD)] + [event(f"bad-{i}") for i in range(BAD)]


def _prove_routing(stack: Stack, *, table: str, topic: str, dead: str, job_id: str) -> None:
    good = sorted(f"evt-{i}" for i in range(GOOD) if i != 13)
    assert stack.event_ids(table, len(good)) == good  # each good row once, no bad one

    records = stack.consume(dead, BAD + 1)
    assert len(records) == BAD + 1
    by_rule = {}
    for record in records:
        by_rule.setdefault(record["rule_ids"], []).append(record)
    assert sorted(by_rule) == ["event_id.regex", "not-thirteen"]
    assert [r["record"]["event_id"] for r in by_rule["not-thirteen"]] == ["evt-13"]
    assert sorted(r["record"]["event_id"] for r in by_rule["event_id.regex"]) == sorted(
        f"bad-{i}" for i in range(BAD)
    )
    for record in records:
        assert record["source_topic"] == topic and record["source_partition"] == 0
        assert isinstance(record["source_offset"], int)
    # Offsets of the produced events: evt-13 is the 14th, bad-i follows the GOOD good ones.
    assert {r["source_offset"] for r in records} == {13, *range(GOOD, GOOD + BAD)}
    # No good row is also a dead letter, and no row is lost.
    assert "evt-5" not in {r["record"]["event_id"] for r in records}

    plan = _wait(f"{stack.flink}/jobs/{job_id}", lambda x: "plan" in x)["plan"]
    sources = [n for n in plan["nodes"] if "source_events" in n["description"]]
    assert len(sources) == 1, [n["description"] for n in plan["nodes"]]  # the source is read once


def test_the_operators_runner_sends_good_rows_to_the_table_and_bad_rows_to_the_topic(stack):
    topic, dead, table = "ops-orders", "ops-rejected", "orders_ops"
    contract = _contract(
        stack.example, topic=topic, table=table, dead=dead, group="forge-rules-ops"
    )
    (artifact,) = compile_contract(contract)
    properties = artifact.resources[0]["data"]["job.properties"]
    assert "\ninserts=2\n" in properties
    stack.create_topics(topic, dead)
    stack.compose(
        "exec", "-T", "jobmanager", "sh", "-c", "cat > /tmp/rules.properties", input=properties
    )
    stack.compose(
        "exec",
        "-T",
        "jobmanager",
        "flink",
        "run",
        "-d",
        "-c",
        "io.fluid.forge.ForgeSqlRunner",
        "/opt/flink/usrlib/forge-sql-runner.jar",
        "/tmp/rules.properties",
    )
    jobs = _wait(
        stack.flink + "/jobs/overview",
        lambda x: any(j["state"] == "RUNNING" for j in x.get("jobs", [])),
    )
    job_id = next(j["jid"] for j in jobs["jobs"] if j["state"] == "RUNNING")
    stack.produce(topic, _events())
    _prove_routing(stack, table=table, topic=topic, dead=dead, job_id=job_id)
    stack.cancel_jobs()


def test_a_session_build_does_the_same_in_one_statement_set(stack, tmp_path, monkeypatch):
    topic, dead, table = "session-orders", "session-rejected", "orders_session"
    contract = _contract(
        stack.example, topic=topic, table=table, dead=dead, group="forge-rules-session"
    )
    cfg = managed_config(contract["builds"][0])
    cfg.pop("deployment")
    cfg["management"] = "session"
    cfg["session"] = {"gateway": stack.gateway, "parallelism": 1}
    monkeypatch.setenv("FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST", "iceberg-rest,s3,kafka")
    monkeypatch.setenv(GATEWAY_ALLOWLIST_ENV, "")
    monkeypatch.setenv(TARGET_ALLOWLIST_ENV, f"kafka-write:kafka:9092/{dead}")
    stack.create_topics(topic, dead)
    (result,) = reconcile(contract, mode="amend", workspace=tmp_path, timeout_seconds=120)
    assert result["status"] == "running"
    stack.produce(topic, _events())
    _prove_routing(stack, table=table, topic=topic, dead=dead, job_id=result["jobId"])
    assert len(stack.running_jobs()) == 1  # one statement set is one job
    stack.cancel_jobs()


# -- every vector in the subset, on Flink ------------------------------------------------


def _value(value, dtype) -> str:
    """One cell of a ``VALUES`` row: the vector's JSON value as a typed Flink literal."""
    sql_type = dtype.sql()
    if value is None:
        return f"CAST(NULL AS {sql_type})"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return f"CAST({quote_ansi_string_literal(str(value))} AS {sql_type})"


def _query(vector: SubsetVector) -> str:
    names = ", ".join(f"`{name}`" for name, _ in vector.columns)
    rows = ", ".join(
        "("
        + ", ".join([str(index)] + [_value(row[name], dtype) for name, dtype in vector.columns])
        + ")"
        for index, (row, _) in enumerate(vector.cases)
    )
    return (
        f"SELECT `idx`, {vector.sql} AS `ok` "
        f"FROM (VALUES {rows}) AS `t` (`idx`{', ' if names else ''}{names})"
    )


def test_every_vector_in_the_subset_gives_flinks_answer_the_evaluators(stack):
    found = [v for v in subset_vectors() if v.cases]
    assert len(found) >= 40
    # NULL inputs are among the cases: the answer for a NULL is where Flink and the evaluator
    # could part, so a run that held none would prove little.
    assert sum(any(c is None for c in row.values()) for v in found for row, _ in v.cases) >= 20
    differences = []
    stack.cancel_jobs()
    with GatewayClient(stack.gateway) as client:
        handle = client.open_session("vectors")
        try:
            client.execute(handle, "SET 'execution.runtime-mode' = 'batch'")
            for vector in found:
                answers = {
                    int(row["idx"]): str(row["ok"]).lower() == "true"
                    for row in client.rows(handle, _query(vector))
                }
                for index, (_, expected) in enumerate(vector.cases):
                    if answers.get(index) is not expected:
                        differences.append(
                            f"{vector.id} case {index}: Flink {answers.get(index)}, "
                            f"evaluator {expected} for {vector.text!r}"
                        )
        finally:
            client.close_session(handle)
    assert not differences, "\n".join(differences)


def test_a_value_rule_passes_a_null_and_a_null_check_fails_it_on_flink(stack):
    """The shapes ``rules.py`` builds, not only the vectors: NULL is the case they differ on."""
    from fluid_build.fluid_sql import _nodes as n
    from fluid_build.streaming import flink_sql
    from fluid_build.streaming.types import parse_type

    column = n.Column(name="kind")
    model = flink_sql.column_model([("kind", parse_type({"type": "string"}))])
    shapes = {
        "enum": flink_sql.or_null("kind", flink_sql.values_in("kind", ["a", "b"])),
        "regex": flink_sql.or_null("kind", flink_sql.regex_match("kind", "^a+$")),
        "not null": n.IsNull(operand=column, negated=True),
        "custom": n.Compare(op="=", left=column, right=n.String(value="a")),
    }
    expected = {  # for the values a, z and NULL
        "enum": [True, False, True],
        "regex": [True, False, True],
        "not null": [True, True, False],
        "custom": [True, False, False],
    }
    stack.cancel_jobs()
    with GatewayClient(stack.gateway) as client:
        handle = client.open_session("null-shapes")
        try:
            client.execute(handle, "SET 'execution.runtime-mode' = 'batch'")
            for name, shape in shapes.items():
                sql = flink_sql.print_predicate(shape, model)
                rows = client.rows(
                    handle,
                    f"SELECT `idx`, {sql} AS `ok` FROM (VALUES (0, CAST('a' AS STRING)), "
                    "(1, CAST('z' AS STRING)), (2, CAST(NULL AS STRING))) AS `t` (`idx`, `kind`)",
                )
                got = [str(r["ok"]).lower() == "true" for r in sorted(rows, key=lambda r: r["idx"])]
                assert got == expected[name], (name, sql, got)
        finally:
            client.close_session(handle)
