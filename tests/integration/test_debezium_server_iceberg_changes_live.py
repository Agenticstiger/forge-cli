# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""LIVE proof of ``sink.changes: apply``: a CDC stream lands in Iceberg with its updates and
deletes applied, and a replay leaves the table as it was.

forge's real deriver (``emit_debezium_iceberg_sink_config`` with the ``apply`` properties) and the
runner's real renderer write ``application.properties``; a Debezium Server with the Iceberg
sink then reads a Postgres table into an Iceberg REST catalog on S3-compatible storage. The
test inserts, updates, deletes and changes a primary key, kills the server with SIGKILL while
it streams a burst of updates, starts it again, then drops its offsets so it snapshots the
whole table a second time. After each step the Iceberg table must hold exactly the source's
rows: no duplicate, no deleted row.

Gated OFF by default (heavy: five images, minutes under emulation). Enable with
``FLUID_TEST_DEBEZIUM_ICEBERG=1`` and a running Docker daemon.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from fluid_build.build_runners._sink_changes import sink_properties
from fluid_build.build_runners.debezium.iceberg_sink import emit_debezium_iceberg_sink_config
from fluid_build.build_runners.debezium.runner import render_application_properties
from fluid_build.providers._iceberg_catalog import resolve_iceberg_catalog
from tests._infrastructure.testcontainers_fixtures import _docker_available

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.skipif(
        os.environ.get("FLUID_TEST_DEBEZIUM_ICEBERG") != "1" or not _docker_available(),
        reason="set FLUID_TEST_DEBEZIUM_ICEBERG=1 and have Docker running to run the live test",
    ),
]

_PROJECT = os.environ.get("FLUID_TEST_COMPOSE_PROJECT", "fluidcdcapply")
_REST_PORT = int(os.environ.get("FLUID_TEST_REST_PORT", "18181"))
_PG_PORT = int(os.environ.get("FLUID_TEST_PG_PORT", "15432"))
_SILO = (
    "pgsty/silo:RELEASE.2026-09-03T13-18-01Z"
    "@sha256:b616a0cf8cb281e7e6bb3c9b1fb53875b4016a2878223925541c18f82d6c5ca3"
)

_COMPOSE = f"""\
services:
  postgres:
    image: postgres:16-alpine
    environment:
      POSTGRES_USER: postgres
      POSTGRES_PASSWORD: postgres
      POSTGRES_DB: garden
    command: ["postgres", "-c", "wal_level=logical", "-c", "max_replication_slots=4", "-c", "max_wal_senders=4"]
    ports:
      - "127.0.0.1:{_PG_PORT}:5432"
    volumes:
      - ./seed.sql:/docker-entrypoint-initdb.d/seed.sql:ro
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres -d garden"]
      interval: 3s
      timeout: 3s
      retries: 30
  minio:
    image: {_SILO}
    environment:
      MINIO_ROOT_USER: minioadmin
      MINIO_ROOT_PASSWORD: minioadmin
    command: ["server", "/data"]
  mc:
    image: {_SILO}
    depends_on: [minio]
    entrypoint: >
      /bin/sh -c "
      until mc alias set local http://minio:9000 minioadmin minioadmin; do sleep 1; done;
      mc mb -p local/warehouse || true;
      echo bucket-ready;
      "
  iceberg-rest:
    image: apache/iceberg-rest-fixture:1.10.0
    depends_on:
      mc:
        condition: service_completed_successfully
    environment:
      CATALOG_WAREHOUSE: s3://warehouse/
      CATALOG_IO__IMPL: org.apache.iceberg.aws.s3.S3FileIO
      CATALOG_S3_ENDPOINT: http://minio:9000
      CATALOG_S3_PATH__STYLE__ACCESS: "true"
      AWS_ACCESS_KEY_ID: minioadmin
      AWS_SECRET_ACCESS_KEY: minioadmin
      AWS_REGION: us-east-1
    ports:
      - "127.0.0.1:{_REST_PORT}:8181"
  debezium:
    image: ghcr.io/memiiso/debezium-server-iceberg:1.3.0.Final
    platform: linux/amd64
    depends_on:
      postgres:
        condition: service_healthy
      iceberg-rest:
        condition: service_started
    env_file: [./debezium.env]
    volumes:
      - ./application.properties:/debezium/config/application.properties:ro
      - ./data:/debezium/data
  reader:
    image: python:3.11-slim
    command: ["sh", "-c", "pip -q install duckdb==2.0.1 && touch /tmp/ready && sleep infinity"]
    volumes:
      - ./read_back.py:/read_back.py:ro
"""

_SEED = """\
CREATE TABLE public.plots (
    plot_id integer PRIMARY KEY,
    crop text NOT NULL,
    rows_planted integer NOT NULL
);
INSERT INTO public.plots (plot_id, crop, rows_planted) VALUES
    (1, 'beans', 10), (2, 'peas', 12), (3, 'kale', 8), (4, 'leeks', 6), (5, 'chard', 9);
"""

_READ_BACK = """\
import json, sys
import duckdb
con = duckdb.connect()
con.execute("INSTALL iceberg; LOAD iceberg; INSTALL httpfs; LOAD httpfs;")
con.execute(
    "CREATE SECRET s3 (TYPE S3, KEY_ID 'minioadmin', SECRET 'minioadmin', "
    "ENDPOINT 'minio:9000', URL_STYLE 'path', USE_SSL false, REGION 'us-east-1')"
)
con.execute(
    "ATTACH 'warehouse' AS lake "
    "(TYPE ICEBERG, ENDPOINT 'http://iceberg-rest:8181', AUTHORIZATION_TYPE 'none')"
)
try:
    rows = con.execute(
        "SELECT plot_id, crop, rows_planted FROM lake.garden.gardensrv_public_plots"
    ).fetchall()
except Exception as exc:
    print("NO_TABLE=" + type(exc).__name__); sys.exit(2)
print("ROWS=" + json.dumps(sorted([list(r) for r in rows])))
"""


def _properties() -> Tuple[str, Dict[str, str]]:
    binding = {
        "platform": "local",
        "format": "iceberg",
        "location": {
            "database": "garden",
            "table": "plots",
            "catalog": "rest",
            "uri": "http://iceberg-rest:8181",
            "warehouse": "s3://warehouse/",
            "region": "us-east-1",
        },
    }
    derived = emit_debezium_iceberg_sink_config(
        resolve_iceberg_catalog(binding),
        upsert=sink_properties("apply"),
        overrides={
            "s3.endpoint": "http://minio:9000",
            "s3.path-style-access": "true",
            "s3.access-key-id": "minioadmin",
            "s3.secret-access-key": "minioadmin",
        },
    )
    source = {
        "offset.storage": "org.apache.kafka.connect.storage.FileOffsetBackingStore",
        "offset.storage.file.filename": "/debezium/data/offsets.dat",
        "offset.flush.interval.ms": "0",
        "connector.class": "io.debezium.connector.postgresql.PostgresConnector",
        "database.hostname": "postgres",
        "database.port": "5432",
        "database.user": "postgres",
        "database.password": "postgres",  # pragma: allowlist secret
        "database.dbname": "garden",
        "topic.prefix": "gardensrv",
        "plugin.name": "pgoutput",
        "slot.name": "garden_slot",
        "publication.name": "garden_pub",
        "publication.autocreate.mode": "filtered",
        "snapshot.mode": "initial",
        "table.include.list": "public.plots",
    }
    props, env = render_application_properties(source, "iceberg", derived)
    lines = [
        props,
        "debezium.format.value=json",
        "debezium.format.value.schemas.enable=true",
        "debezium.format.key=json",
        "debezium.format.key.schemas.enable=true",
        "debezium.sink.batch.batch-size-wait=NoBatchSizeWait",
    ]
    return "\n".join(lines) + "\n", env


def _compose(args: List[str], cwd: Path, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", "-p", _PROJECT, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _psql(cwd: Path, sql: str) -> str:
    done = _compose(
        ["exec", "-T", "postgres", "psql", "-U", "postgres", "-d", "garden", "-At", "-c", sql],
        cwd,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


def _source_rows(cwd: Path) -> List[List]:
    out = _psql(cwd, "SELECT plot_id, crop, rows_planted FROM public.plots ORDER BY plot_id")
    rows = []
    for line in out.strip().splitlines():
        plot_id, crop, planted = line.split("|")
        rows.append([int(plot_id), crop, int(planted)])
    return sorted(rows)


def _iceberg(cwd: Path) -> Dict[str, str]:
    # DuckDB reads the equality deletes the sink commits; PyIceberg does not yet.
    read = _compose(["exec", "-T", "reader", "python", "/read_back.py"], cwd, timeout=120)
    out = {}
    for line in read.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            out[key] = value
    out["_raw"] = read.stdout + read.stderr
    return out


def _log_count(cwd: Path, text: str) -> int:
    logs = _compose(["logs", "--no-color", "debezium"], cwd)
    return (logs.stdout + logs.stderr).count(text)


def _wait_for_log(cwd: Path, text: str, at_least: int, attempts: int = 120) -> None:
    for _ in range(attempts):
        if _log_count(cwd, text) >= at_least:
            return
        time.sleep(5)
    raise AssertionError(f"the server never logged {text!r} {at_least} times")


def _wait_for_source(cwd: Path, what: str, attempts: int = 60) -> Dict[str, str]:
    expected = _source_rows(cwd)
    seen: Dict[str, str] = {}
    for _ in range(attempts):
        seen = _iceberg(cwd)
        if seen.get("ROWS") and json.loads(seen["ROWS"]) == expected:
            return seen
        time.sleep(5)
    raise AssertionError(f"{what}: Iceberg never matched the source {expected}: {seen.get('_raw')}")


def _table_metadata() -> Dict:
    url = f"http://127.0.0.1:{_REST_PORT}/v1/namespaces/garden/tables/gardensrv_public_plots"
    return json.loads(urllib.request.urlopen(url, timeout=10).read())["metadata"]


@pytest.mark.timeout(3600)
def test_apply_lands_updates_and_deletes_once(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text(_COMPOSE)
    (tmp_path / "seed.sql").write_text(_SEED)
    (tmp_path / "read_back.py").write_text(_READ_BACK)
    (tmp_path / "data").mkdir()
    props, env = _properties()
    (tmp_path / "application.properties").write_text(props)
    (tmp_path / "debezium.env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    assert "debezium.sink.iceberg.upsert=true" in props
    assert "debezium.sink.iceberg.upsert-keep-deletes=false" in props
    assert "debezium.sink.iceberg.create-identifier-fields=true" in props

    try:
        up = _compose(["up", "-d", "postgres", "minio", "mc", "iceberg-rest", "reader"], tmp_path)
        assert up.returncode == 0, up.stderr
        for _ in range(60):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{_REST_PORT}/v1/config", timeout=3)
                break
            except Exception:  # noqa: BLE001
                time.sleep(2)
        urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{_REST_PORT}/v1/namespaces",
                data=json.dumps({"namespace": ["garden"]}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            ),
            timeout=5,
        ).read()
        for _ in range(120):
            ready = _compose(["exec", "-T", "reader", "test", "-f", "/tmp/ready"], tmp_path)
            if ready.returncode == 0:
                break
            time.sleep(2)
        started = _compose(["up", "-d", "debezium"], tmp_path)
        assert started.returncode == 0, started.stderr

        # 1. The snapshot.
        _wait_for_source(tmp_path, "snapshot", attempts=90)
        metadata = _table_metadata()
        schema = metadata["schemas"][-1]
        identifiers = [
            f["name"] for f in schema["fields"] if f["id"] in schema.get("identifier-field-ids", [])
        ]
        assert identifiers == ["plot_id"], schema

        # 2. Updates, a delete, inserts and a primary key change.
        _psql(
            tmp_path,
            "UPDATE public.plots SET rows_planted = 20 WHERE plot_id = 1;"
            "UPDATE public.plots SET crop = 'broad beans' WHERE plot_id = 1;"
            "DELETE FROM public.plots WHERE plot_id = 3;"
            "INSERT INTO public.plots VALUES (6, 'onions', 14), (7, 'garlic', 11);"
            "UPDATE public.plots SET plot_id = 40 WHERE plot_id = 4;",
        )
        _wait_for_source(tmp_path, "changes")

        # 3. SIGKILL while a burst of updates streams, then start again.
        _psql(
            tmp_path,
            "DO $$ BEGIN FOR i IN 1..200 LOOP "
            "UPDATE public.plots SET rows_planted = rows_planted + 1 WHERE plot_id = 2; "
            "COMMIT; END LOOP; END $$;",
        )
        killed = _compose(["kill", "-s", "SIGKILL", "debezium"], tmp_path)
        assert killed.returncode == 0, killed.stderr
        _psql(tmp_path, "DELETE FROM public.plots WHERE plot_id = 5;")
        assert _compose(["start", "debezium"], tmp_path).returncode == 0
        _wait_for_source(tmp_path, "after SIGKILL")

        # 4. A full replay: drop the offsets, so the server snapshots every row again.
        assert _compose(["stop", "debezium"], tmp_path).returncode == 0
        for name in os.listdir(tmp_path / "data"):
            path = tmp_path / "data" / name
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        snapshots = _log_count(tmp_path, "Snapshot ended")
        commits = _log_count(tmp_path, "Committed")
        assert _compose(["start", "debezium"], tmp_path).returncode == 0
        _wait_for_log(tmp_path, "Snapshot ended", snapshots + 1)
        _wait_for_log(tmp_path, "Committed", commits + 1)
        last = _wait_for_source(tmp_path, "after a full replay")
        metadata = _table_metadata()
        print("LIVE_FORMAT=" + str(metadata["format-version"]))
        print("LIVE_ROWS=" + last["ROWS"])
        for snapshot in metadata.get("snapshots", []):
            summary = snapshot["summary"]
            print(
                "LIVE_SNAPSHOT="
                + json.dumps(
                    {
                        k: summary.get(k)
                        for k in (
                            "operation",
                            "added-records",
                            "added-equality-deletes",
                            "added-position-deletes",
                            "added-dvs",
                            "total-records",
                        )
                    }
                )
            )
    finally:
        logs = _compose(["logs", "--no-color", "debezium"], tmp_path)
        (tmp_path / "debezium.log").write_text(logs.stdout + logs.stderr)
        print("DEBEZIUM_LOG=" + str(tmp_path / "debezium.log"))
        _compose(["down", "-v", "--remove-orphans"], tmp_path)
