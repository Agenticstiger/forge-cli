# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""LIVE proof: every change-data-capture connector reads its own changes.

A PostgreSQL replication slot serves one reader. forge gave every ``debezium`` connector the slot
``fluid_slot``, so the second product on a database got its first copy and then never a change,
while the connector said RUNNING. Only a real worker can show that, and what Kafka Connect's
``/status`` says right after a PUT. ``fluid apply`` runs here as a person runs it, against
Postgres, Kafka and Debezium's Kafka Connect:

* two new products get a slot each and both follow their tables, with ``engine: debezium`` and
  with ``engine: kafka-connect``;
* a connector written as 0.57.0 wrote it keeps its slot and publication;
* a second one on that slot gets no change, and ``fluid apply`` refuses both, writing nothing;
* a new slot name alone ends with exit 1, because the task finds no position in that slot;
* the way out the refusal prints (stop, delete the offsets, delete the connector, apply) ends
  with a slot of its own, a new first copy, and both following;
* with every replication slot of the server taken, ``fluid apply`` ends with 1 and says so; with
  the slots freed, the same ``fluid apply`` restarts the task and the product follows.

Gating: ``integration`` + ``emulated_heavy``; self-skips unless ``FLUID_TEST_CDC=1`` and Docker
is reachable. It runs in the ``cdc-integration`` job of
``.github/workflows/integration-emulated-heavy.yml``. Locally (the Connect image is large):

    FLUID_TEST_CDC=1 python -m pytest -v -m emulated_heavy \\
      tests/integration/test_one_slot_per_product_live.py

Optional environment: ``FLUID_CDC_PROJECT`` (compose project name, default ``fluid-cdc-<random>``)
and ``FLUID_CDC_LOG_DIR`` (on failure, the worker's log is also written here).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Set, Tuple

import pytest

from fluid_build.util.connector_names import own_slot_name
from tests.integration._iceberg_objectstore_live import _docker_available
from tests.integration.test_lakekeeper_kafka_connect_live import _free_ports, _http, _parse

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.slow,
    # The first test also pays for the module stack: the image pulls and the worker's start.
    pytest.mark.timeout(900),
    pytest.mark.skipif(
        os.environ.get("FLUID_TEST_CDC") != "1" or not _docker_available(),
        reason="set FLUID_TEST_CDC=1 and have Docker running to run the change-data-capture test",
    ),
]

# A throwaway password for containers that live only as long as this module.
_PG_PASSWORD = "fluid-cdc-live-test-only"  # pragma: allowlist secret
_POSTGRES_CLASS = "io.debezium.connector.postgresql.PostgresConnector"
_SLOT_IS_TAKEN = 'replication slot "fluid_slot" is active'
_TAKE_EVERY_SLOT = (
    "select pg_create_physical_replication_slot('taken' || n) from generate_series(1, "
    "(select setting::int from pg_settings where name = 'max_replication_slots') "
    "- (select count(*)::int from pg_replication_slots)) as n"
)
_FREE_THOSE_SLOTS = (
    "select pg_drop_replication_slot(slot_name) from pg_replication_slots "
    "where slot_name like 'taken%'"
)

_COMPOSE = """\
services:
  pg:
    image: postgres:17-alpine@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73
    command: ["postgres", "-c", "wal_level=logical", "-c", "max_replication_slots=20", "-c", "max_wal_senders=20"]
    environment:
      POSTGRES_PASSWORD: ${CDC_PG_PASSWORD}
      POSTGRES_DB: app
    healthcheck:
      # Over TCP: the server that initialises the database listens on its socket only.
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U postgres -d app"]
      interval: 2s
      timeout: 5s
      retries: 60

  kafka:
    image: apache/kafka:3.9.1@sha256:4ceccc577f03f51f6af8dbfda55194d0d892f4fa7913ffbded567ce3895622ed
    environment:
      KAFKA_NODE_ID: 1
      KAFKA_PROCESS_ROLES: broker,controller
      KAFKA_LISTENERS: PLAINTEXT://:9092,CONTROLLER://:9093
      KAFKA_ADVERTISED_LISTENERS: PLAINTEXT://kafka:9092
      KAFKA_CONTROLLER_LISTENER_NAMES: CONTROLLER
      KAFKA_LISTENER_SECURITY_PROTOCOL_MAP: CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT
      KAFKA_CONTROLLER_QUORUM_VOTERS: 1@localhost:9093
      KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR: 1
      KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR: 1
      KAFKA_TRANSACTION_STATE_LOG_MIN_ISR: 1
      KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS: 0
      KAFKA_HEAP_OPTS: -Xmx512m
    healthcheck:
      test: ["CMD-SHELL", "/opt/kafka/bin/kafka-broker-api-versions.sh --bootstrap-server localhost:9092 >/dev/null 2>&1"]
      interval: 5s
      timeout: 20s
      retries: 40
      start_period: 10s

  connect:
    # Not the newest patch release: its image is built anew every night and the old one deleted,
    # so a digest of it is gone the next day.
    image: quay.io/debezium/connect:3.7.0.Final@sha256:b9b983eda59570c526ddffa86ff73e56c53180d2676158ba5a5184cfd1b59a79
    depends_on:
      pg:
        condition: service_healthy
      kafka:
        condition: service_healthy
    ports:
      - "127.0.0.1:${CDC_CONNECT_PORT}:8083"
    environment:
      BOOTSTRAP_SERVERS: kafka:9092
      GROUP_ID: 1
      CONFIG_STORAGE_TOPIC: c_configs
      OFFSET_STORAGE_TOPIC: c_offsets
      STATUS_STORAGE_TOPIC: c_status
      OFFSET_FLUSH_INTERVAL_MS: 1000
"""


def _wait(what: str, probe: Callable[[], Any], *, seconds: float = 120) -> Any:
    """What ``probe`` returns, as soon as that is true."""
    deadline = time.monotonic() + seconds
    while True:
        found = probe()
        if found:
            return found
        if time.monotonic() > deadline:
            pytest.fail(f"no {what} after {seconds:.0f}s")
        time.sleep(1)


@dataclass
class _Stack:
    project: str
    workdir: Path
    env: Dict[str, str]
    connect_url: str

    def compose(
        self, *args: str, stdin: Optional[str] = None, timeout: int = 120
    ) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            ["docker", "compose", "-p", self.project, *args],
            cwd=self.workdir,
            env={**os.environ, **self.env},
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def sql(self, statement: str) -> List[str]:
        done = self.compose(
            *("exec", "-T", "pg", "psql", "-U", "postgres", "-d", "app"),
            *("-v", "ON_ERROR_STOP=1", "-tA"),
            stdin=statement,
        )
        assert done.returncode == 0, f"{statement}: {done.stderr}"
        return done.stdout.split()

    def ids(self, topic: str) -> Set[int]:
        """The ids of the rows the topic holds, read from its start."""
        done = self.compose(
            *("exec", "-T", "kafka", "/opt/kafka/bin/kafka-console-consumer.sh"),
            *("--bootstrap-server", "localhost:9092", "--topic", topic),
            *("--from-beginning", "--timeout-ms", "3000"),
        )
        found = set()
        for line in done.stdout.splitlines():
            try:
                event = json.loads(line) or {}  # a tombstone is null
            except ValueError:
                continue
            row = (event.get("payload", event) or {}).get("after") or {}
            if "id" in row:
                found.add(row["id"])
        return found

    def rest(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Any:
        status, text = _http(method, f"{self.connect_url}{path}", body)
        assert status < 300, f"{method} {path} -> {status}: {text}"
        return _parse(text)

    def config(self, name: str) -> Dict[str, str]:
        return dict(self.rest("GET", f"/connectors/{name}/config"))

    def states(self, name: str) -> Tuple[str, List[str]]:
        """The state of the connector and of each of its tasks; empty before Connect knows it."""
        status, text = _http("GET", f"{self.connect_url}/connectors/{name}/status")
        if status != 200:
            return "", []
        body = _parse(text)
        return body["connector"]["state"], [t["state"] for t in body.get("tasks") or []]

    def worker_log(self) -> str:
        done = self.compose("logs", "--no-color", "connect")
        return done.stdout + done.stderr

    def dump_logs(self, label: str) -> None:
        worker = self.worker_log()
        rest = self.compose("logs", "--no-color", "--tail=100", "pg", "kafka").stdout
        print(f"\n===== worker log ({label}), last 300 lines =====")
        print("\n".join(worker.splitlines()[-300:]))
        print(f"\n===== pg and kafka ({label}) =====\n{rest}")
        log_dir = os.environ.get("FLUID_CDC_LOG_DIR")
        if log_dir:
            out = Path(log_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / f"{self.project}-{label}-connect.log").write_text(worker, encoding="utf-8")
            (out / f"{self.project}-{label}-others.log").write_text(rest, encoding="utf-8")

    @contextlib.contextmanager
    def logs_on_failure(self, label: str) -> Iterator[None]:
        try:
            yield
        except BaseException:
            self.dump_logs(label)
            raise


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Stack]:
    workdir = tmp_path_factory.mktemp("cdc-live")
    (workdir / "docker-compose.yml").write_text(_COMPOSE, encoding="utf-8")
    (port,) = _free_ports(1)
    running = _Stack(
        project=os.environ.get("FLUID_CDC_PROJECT") or f"fluid-cdc-{uuid.uuid4().hex[:8]}",
        workdir=workdir,
        env={"CDC_PG_PASSWORD": _PG_PASSWORD, "CDC_CONNECT_PORT": str(port)},
        connect_url=f"http://127.0.0.1:{port}",
    )

    def answers() -> bool:
        try:
            return _http("GET", f"{running.connect_url}/connectors", timeout=5)[0] == 200
        except OSError:  # the worker's port is not open yet
            return False

    try:
        pull = running.compose("pull", "--quiet", "--policy", "missing", timeout=600)
        if pull.returncode != 0:
            pytest.fail(f"docker compose pull failed:\n{pull.stderr[-3000:]}")
        up = running.compose(
            "up", "-d", "--wait", "--wait-timeout", "240", "pg", "kafka", timeout=300
        )
        worker = running.compose("up", "-d", "connect", timeout=300)
        if up.returncode != 0 or worker.returncode != 0:
            running.dump_logs("bring-up")
            pytest.fail(f"the stack did not come up:\n{up.stderr[-2000:]}{worker.stderr[-2000:]}")
        with running.logs_on_failure("bring-up"):
            _wait("answer from Kafka Connect", answers, seconds=240)
        yield running
    finally:
        running.compose("down", "-v", "--remove-orphans", timeout=300)


@dataclass
class _Product:
    """A data product that reads one table: its contract, and the names forge gives it."""

    stack: _Stack
    root: Path
    engine: str
    tag: str

    @property
    def id(self) -> str:
        return f"bronze.live.{self.tag}"

    @property
    def table(self) -> str:
        return f"plants_{self.tag}"

    @property
    def connector(self) -> str:
        prefix = "forge-debezium-" if self.engine == "debezium" else "forge-"
        return prefix + self.id.replace(".", "-")

    @property
    def topic(self) -> str:
        prefix = self.id if self.engine == "debezium" else self.connector
        return f"{prefix.replace('.', '_').replace('-', '_')}.public.{self.table}"

    def create_table(self) -> None:
        self.stack.sql(f"create table {self.table} (id bigint primary key, email text)")
        self.insert(1)

    def insert(self, row: int) -> None:
        self.stack.sql(f"insert into {self.table} values ({row}, 'row{row}@garden.example')")

    def wait_for(self, *rows: int) -> None:
        _wait(
            f"rows {rows} in {self.topic}",
            lambda: set(rows) <= self.stack.ids(self.topic),
        )

    def contract(self, *, slot: Optional[str] = None) -> Dict[str, Any]:
        connection = {
            "host": "pg",
            "port": 5432,
            "database": "app",
            "user": "postgres",
            "secretRef": "env://CDC_PW",  # pragma: allowlist secret
            **({"slot_name": slot} if slot else {}),
        }
        settings: Dict[str, Any] = {
            "deployment": {"mode": "bring-your-own", "server_url": self.stack.connect_url},
            "status_timeout_seconds": 60,
        }
        if self.engine == "kafka-connect":
            settings["connector_class"] = _POSTGRES_CLASS
        return {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": self.id,
            "name": "Plants",
            "domain": "garden",
            "metadata": {"layer": "Bronze", "productType": "SDP", "owner": {"team": "garden"}},
            "builds": [
                {
                    "id": "ingest",
                    "pattern": "acquisition",
                    "engine": self.engine,
                    "capabilities": ["cdc"],
                    "outputs": ["plants"],
                    "properties": {
                        "source": {
                            "kind": "postgres",
                            "mode": "cdc",
                            "connection": connection,
                            "streams": [f"public.{self.table}"],
                        },
                        self.engine: settings,
                    },
                }
            ],
            "exposes": [
                {
                    "exposeId": "plants",
                    "kind": "stream",
                    "binding": {
                        "platform": "kafka",
                        "format": "kafka_topic",
                        "location": {"topic": self.topic},
                        "properties": {"bootstrap.servers": "kafka:9092"},
                    },
                    "contract": {"schema": [{"name": "id", "type": "bigint", "required": True}]},
                }
            ],
        }

    def apply(self, *, slot: Optional[str] = None) -> Tuple[int, str]:
        """``fluid apply`` in the product's own folder: the exit code and what it printed."""
        folder = self.root / self.tag
        folder.mkdir(exist_ok=True)
        (folder / "contract.fluid.yaml").write_text(
            json.dumps(self.contract(slot=slot), indent=2), encoding="utf-8"
        )
        done = subprocess.run(
            [sys.executable, "-m", "fluid_build.cli", "apply", "contract.fluid.yaml"]
            + ["--yes", "--mode", "amend-and-build"],
            cwd=folder,
            env={
                **os.environ,
                "HOME": str(self.root),
                "CDC_PW": _PG_PASSWORD,
                "FLUID_ACQUISITION_SECRET_REF_ALLOWLIST": "CDC_PW@pg",  # pragma: allowlist secret
                "COLUMNS": "1000",
                "NO_COLOR": "1",
            },
            capture_output=True,
            text=True,
            timeout=300,
        )
        # The console wraps long lines: judge the words, not the wrapping.
        output = " ".join(f"{done.stdout}\n{done.stderr}".split())
        print(f"\n$ fluid apply ({self.tag}) -> {done.returncode}\n{done.stdout}{done.stderr}")
        assert _PG_PASSWORD not in output
        return done.returncode, output

    def write_as_0_57_0(self) -> None:
        """The connector as release 0.57.0 wrote it for a contract that names no slot."""
        server = self.id.replace(".", "_")
        self.stack.rest(
            "POST",
            "/connectors",
            {
                "name": self.connector,
                "config": {
                    "connector.class": _POSTGRES_CLASS,
                    "database.server.name": server,
                    "topic.prefix": server,
                    "snapshot.mode": "initial",
                    "tasks.max": "1",
                    "database.hostname": "pg",
                    "database.port": "5432",
                    "database.user": "postgres",
                    "database.password": _PG_PASSWORD,
                    "database.dbname": "app",
                    "plugin.name": "pgoutput",
                    "slot.name": "fluid_slot",
                    "publication.name": "fluid_pub",
                    "table.include.list": f"public.{self.table}",
                },
            },
        )


def _send(method: str, url: str) -> None:
    """``method url`` until Connect accepts it: it refuses while it is still at work."""

    def accepted() -> bool:
        status, text = _http(method, url)
        if status >= 300:
            print(f"{method} {url} -> {status}: {text}")
        return status < 300

    _wait(f"accepted {method} {url}", accepted, seconds=60)


def _slots(stack: _Stack) -> Dict[str, str]:
    """Each replication slot of the server and whether a reader holds it (``t`` or ``f``)."""
    rows = stack.sql("select slot_name || ':' || active from pg_replication_slots")
    return {name: state[0] for name, state in (row.split(":") for row in rows)}


@pytest.mark.parametrize("engine, tag", [("debezium", "dbz"), ("kafka-connect", "kc")])
def test_two_new_products_read_their_own_changes(
    engine: str, tag: str, stack: _Stack, tmp_path: Path
) -> None:
    products = [_Product(stack, tmp_path, engine, f"{tag}{n}") for n in ("one", "two")]
    with stack.logs_on_failure(f"two-new-{tag}"):
        for product in products:
            product.create_table()
            code, output = product.apply()
            assert code == 0, output
        slots = [stack.config(p.connector)["slot.name"] for p in products]
        assert slots == [own_slot_name(p.id, "ingest") for p in products]
        for product in products:
            product.wait_for(1)
        _wait(
            f"two active slots {slots}", lambda: [_slots(stack).get(s) for s in slots] == ["t"] * 2
        )
        for product in products:
            product.insert(2)
        for product in products:
            product.wait_for(1, 2)


def test_a_slot_that_two_read_and_the_way_out(stack: _Stack, tmp_path: Path) -> None:
    first = _Product(stack, tmp_path, "debezium", "first")
    second = _Product(stack, tmp_path, "debezium", "second")
    both = (first, second)
    with stack.logs_on_failure("one-slot"):
        for product in both:
            product.create_table()

        # A connector from 0.57.0 keeps fluid_slot and fluid_pub, and goes on.
        first.write_as_0_57_0()
        first.wait_for(1)
        assert first.apply()[0] == 0
        config = stack.config(first.connector)
        assert (config["slot.name"], config["publication.name"]) == ("fluid_slot", "fluid_pub")
        first.insert(2)
        first.wait_for(2)

        # A second one on that slot: its first copy, and then nothing.
        second.write_as_0_57_0()
        second.wait_for(1)
        _wait(
            "line that the slot is taken",
            lambda: _SLOT_IS_TAKEN in stack.worker_log(),
            seconds=180,
        )
        second.insert(2)
        first.insert(3)
        first.wait_for(3)
        assert 2 not in stack.ids(second.topic)

        # Both applies are refused, and nothing is written.
        before = [stack.config(p.connector) for p in both]
        connectors = sorted(stack.rest("GET", "/connectors"))
        refused = {}
        for product, other in (both, both[::-1]):
            code, output = product.apply()
            assert code == 1, output
            assert f"connector '{other.connector}' on this Kafka Connect cluster reads" in output
            refused[product.tag] = output
        assert [stack.config(p.connector) for p in both] == before
        assert sorted(stack.rest("GET", "/connectors")) == connectors

        # A new slot name alone: the position is not in that slot, and the task stops.
        _wait(
            "stored position of the second connector",
            lambda: stack.rest("GET", f"/connectors/{second.connector}/offsets")["offsets"],
        )
        code, output = second.apply(slot="second_slot_of_its_own")
        assert code == 1, output
        assert f"a task of connector '{second.connector}' FAILED" in output
        assert stack.states(second.connector)[1] == ["FAILED"]

        # The way out, with the requests the refusal printed.
        printed = re.search(r"remove the connector and its position \(([^)]*)\)", refused["second"])
        assert printed, refused["second"]
        requests = re.findall(r"(PUT|DELETE) (http://[^\s,)]+)", printed.group(1))
        url = f"{stack.connect_url}/connectors/{second.connector}"
        assert requests == [("PUT", f"{url}/stop"), ("DELETE", f"{url}/offsets"), ("DELETE", url)]
        for method, request in requests:
            if request.endswith("/offsets"):
                # Connect deletes the offsets of a stopped connector only, and stops in turn.
                _wait("stop", lambda: stack.states(second.connector)[0] == "STOPPED")
            _send(method, request)
        _wait("removal", lambda: _http("GET", url)[0] == 404)
        code, output = second.apply()
        assert code == 0, output
        assert stack.config(second.connector)["slot.name"] == own_slot_name(second.id, "ingest")
        second.wait_for(1, 2)  # the first copy again, with the row it missed
        assert first.apply()[0] == 0
        first.insert(4)
        second.insert(3)
        first.wait_for(4)
        second.wait_for(3)


@pytest.mark.parametrize("engine, tag", [("debezium", "fulldbz"), ("kafka-connect", "fullkc")])
def test_a_second_apply_heals_a_failed_task(
    engine: str, tag: str, stack: _Stack, tmp_path: Path
) -> None:
    product = _Product(stack, tmp_path, engine, tag)
    with stack.logs_on_failure(f"heal-{tag}"):
        product.create_table()
        stack.sql(_TAKE_EVERY_SLOT)
        try:
            code, output = product.apply()
            assert code == 1, output
            assert "all replication slots are in use" in output
            assert "max_replication_slots" in output
        finally:
            stack.sql(_FREE_THOSE_SLOTS)
        # The settings are the same, so Kafka Connect would leave the failed task as it is.
        code, output = product.apply()
        assert code == 0, output
        assert "forge restarted it and it runs" in output
        product.wait_for(1)
        product.insert(2)
        product.wait_for(2)
