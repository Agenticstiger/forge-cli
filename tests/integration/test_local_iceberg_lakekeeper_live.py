# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""LIVE proof: ``fluid apply`` publishes a local Iceberg expose into a real Lakekeeper.

A contract with ``platform: local`` and ``format: iceberg`` is validated and
applied twice through the real command line, in its own process, against two
warehouses of one catalogue:

* ``vended``: Lakekeeper vends the table's storage keys (STS against Silo), and
  fluid runs with no AWS variable at all;
* ``plain``: STS and remote signing are off, so fluid uses the stack's throwaway
  keys from the environment, which it hands to a loopback endpoint only.

The rows are read back with DuckDB's ``iceberg`` extension and compared with the
same SQL run directly in DuckDB, and the REST API shows one snapshot per apply
and the identity stamped on the table. A changed column type is refused and
writes no snapshot.

The fluid process runs on the host, so server and host must use the same storage
URL: ``lakekeeper serve`` shares Silo's network namespace, and both ports are
published with the same number inside and outside.

Gating: ``integration`` + ``emulated_heavy``; self-skips unless
``FLUID_TEST_LAKEKEEPER=1`` and Docker is reachable. It runs in the
``lakekeeper-integration`` job of
``.github/workflows/integration-emulated-heavy.yml``. Locally, with the
``local`` and ``iceberg`` extras installed:

    FLUID_TEST_LAKEKEEPER=1 \\
      python -m pytest -v -m emulated_heavy \\
      tests/integration/test_local_iceberg_lakekeeper_live.py

Optional environment:

* ``FLUID_LK_LOCAL_PROJECT``: compose project name (default
  ``fluid-lk-local-<random>``), so CI can collect logs from, and tear down, a run
  the test could not clean up.
* ``FLUID_LK_LOG_DIR``: on failure, the compose logs are also written here.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

import pytest
import yaml

from tests.integration._iceberg_objectstore_live import _docker_available

# Imported, not copied, so every image pin and throwaway key stays in one place.
from tests.integration.test_lakekeeper_kafka_connect_live import (
    _BUCKET,
    _COMPOSE,
    _LK_ENCRYPTION_KEY,
    _PG_PASSWORD,
    _S3_PASSWORD,
    _S3_REGION,
    _S3_USER,
    _free_ports,
    _http,
    _parse,
    _Stack,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.slow,
    # The first test also pays for the module stack, image pulls included.
    pytest.mark.timeout(1800),
    pytest.mark.skipif(
        os.environ.get("FLUID_TEST_LAKEKEEPER") != "1" or not _docker_available(),
        reason=(
            "set FLUID_TEST_LAKEKEEPER=1 and have Docker running to run the "
            "local Iceberg publish live test"
        ),
    ),
]

_IMAGES = {name: service["image"] for name, service in yaml.safe_load(_COMPOSE)["services"].items()}

_NAMESPACE = "garden"
_NOTICE = "Iceberg: interim write path through PyIceberg."
_ROWS = 400

# Lakekeeper's metrics server listens on 9000 in the shared network namespace, so
# Silo is moved off its default port.
_LOCAL_COMPOSE = """\
services:
  db:
    image: @DB@
    environment:
      POSTGRES_PASSWORD: ${LK_PG_PASSWORD}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres -d postgres"]
      interval: 2s
      timeout: 5s
      retries: 60

  migrate:
    image: @LAKEKEEPER@
    command: ["migrate"]
    restart: "no"
    environment: &lakekeeper-env
      LAKEKEEPER__PG_DATABASE_URL_READ: postgresql://postgres:${LK_PG_PASSWORD}@db:5432/postgres
      LAKEKEEPER__PG_DATABASE_URL_WRITE: postgresql://postgres:${LK_PG_PASSWORD}@db:5432/postgres
      LAKEKEEPER__PG_ENCRYPTION_KEY: ${LK_ENCRYPTION_KEY}
      LAKEKEEPER__AUTHZ_BACKEND: allowall
      LAKEKEEPER__LISTEN_PORT: ${LK_CATALOG_PORT}
    depends_on:
      db:
        condition: service_healthy

  silo:
    image: @SILO@
    command: ["server", "/data", "--address", ":${LK_S3_PORT}"]
    environment:
      MINIO_ROOT_USER: ${LK_S3_USER}
      MINIO_ROOT_PASSWORD: ${LK_S3_PASSWORD}
      MC_HOST_local: http://${LK_S3_USER}:${LK_S3_PASSWORD}@127.0.0.1:${LK_S3_PORT}
    ports:
      - "127.0.0.1:${LK_S3_PORT}:${LK_S3_PORT}"
      - "127.0.0.1:${LK_CATALOG_PORT}:${LK_CATALOG_PORT}"
    healthcheck:
      test: ["CMD", "mc", "ready", "local"]
      interval: 2s
      timeout: 5s
      retries: 60

  create-bucket:
    image: @SILO@
    restart: "no"
    entrypoint: ["/bin/sh", "-ec"]
    command:
      - mc alias set local http://silo:${LK_S3_PORT} "$$S3_USER" "$$S3_PASSWORD" && mc mb --ignore-existing local/@BUCKET@
    environment:
      S3_USER: ${LK_S3_USER}
      S3_PASSWORD: ${LK_S3_PASSWORD}
    depends_on:
      silo:
        condition: service_healthy

  lakekeeper:
    image: @LAKEKEEPER@
    command: ["serve"]
    network_mode: "service:silo"
    environment: *lakekeeper-env
    depends_on:
      migrate:
        condition: service_completed_successfully
      create-bucket:
        condition: service_completed_successfully
    healthcheck:
      # Distroless image: no shell, so exec form only.
      test: ["CMD", "/home/nonroot/lakekeeper", "healthcheck"]
      interval: 2s
      timeout: 5s
      retries: 60
"""


@dataclass
class _LocalStack:
    stack: _Stack
    s3_endpoint: str  # host:port, the same for the catalogue and for the host
    prefixes: Dict[str, str]  # warehouse name -> REST path prefix


def _create_warehouse(catalog_url: str, s3_url: str, name: str, *, sts: bool) -> str:
    """Create one warehouse on Silo and return its REST path prefix."""
    profile: Dict[str, Any] = {
        "type": "s3",
        "bucket": _BUCKET,
        "key-prefix": name,
        "region": _S3_REGION,
        "endpoint": s3_url,
        "path-style-access": True,
        "flavor": "s3-compat",
        "sts-enabled": sts,
    }
    if sts:
        profile["sts-endpoint"] = s3_url
    else:
        profile["remote-signing-enabled"] = False
    warehouse = {
        "warehouse-name": name,
        "storage-profile": profile,
        "storage-credential": {
            "type": "s3",
            "credential-type": "access-key",
            "aws-access-key-id": _S3_USER,
            "aws-secret-access-key": _S3_PASSWORD,
        },
    }
    status, body = _http("POST", f"{catalog_url}/management/v1/warehouse", warehouse)
    assert status in (200, 201), f"create warehouse {name} -> {status}: {body}"

    status, body = _http("GET", f"{catalog_url}/catalog/v1/config?warehouse={name}")
    assert status == 200, f"GET /catalog/v1/config -> {status}: {body}"
    config = _parse(body)
    merged = {**(config.get("defaults") or {}), **(config.get("overrides") or {})}
    assert merged.get("prefix"), f"Lakekeeper /v1/config carries no prefix: {config}"
    return str(merged["prefix"])


@pytest.fixture(scope="module")
def publish_stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_LocalStack]:
    workdir = tmp_path_factory.mktemp("local-iceberg-live")
    compose = (
        _LOCAL_COMPOSE.replace("@DB@", _IMAGES["db"])
        .replace("@LAKEKEEPER@", _IMAGES["lakekeeper"])
        .replace("@SILO@", _IMAGES["silo"])
        .replace("@BUCKET@", _BUCKET)
    )
    (workdir / "docker-compose.yml").write_text(compose)

    catalog_port, s3_port = _free_ports(2)
    stack = _Stack(
        project=os.environ.get("FLUID_LK_LOCAL_PROJECT")
        or f"fluid-lk-local-{uuid.uuid4().hex[:8]}",
        workdir=workdir,
        env={
            "LK_PG_PASSWORD": _PG_PASSWORD,
            "LK_ENCRYPTION_KEY": _LK_ENCRYPTION_KEY,
            "LK_S3_USER": _S3_USER,
            "LK_S3_PASSWORD": _S3_PASSWORD,
            "LK_CATALOG_PORT": str(catalog_port),
            "LK_S3_PORT": str(s3_port),
        },
        catalog_url=f"http://127.0.0.1:{catalog_port}",
        connect_url="",  # no Kafka Connect in this stack
    )
    s3_endpoint = f"127.0.0.1:{s3_port}"
    try:
        pull = stack.compose("pull", "--quiet", "--policy", "missing", timeout=600)
        if pull.returncode != 0:
            pytest.fail(f"docker compose pull failed:\n{pull.stderr[-3000:]}")
        # `--wait` on a one-shot fails the moment it exits: name the server only.
        up = stack.compose("up", "-d", "--wait", "--wait-timeout", "300", "lakekeeper", timeout=420)
        if up.returncode != 0:
            stack.dump_logs("bring-up")
            pytest.fail(f"the Lakekeeper stack did not come up:\n{up.stderr[-3000:]}")
        with stack.logs_on_failure("bootstrap"):
            status, body = _http(
                "POST",
                f"{stack.catalog_url}/management/v1/bootstrap",
                {"accept-terms-of-use": True},
            )
            assert status == 204, f"bootstrap -> {status}: {body}"
            prefixes = {
                name: _create_warehouse(
                    stack.catalog_url, f"http://{s3_endpoint}", name, sts=name == "vended"
                )
                for name in ("vended", "plain")
            }
        yield _LocalStack(stack=stack, s3_endpoint=s3_endpoint, prefixes=prefixes)
    finally:
        stack.compose("down", "-v", "--remove-orphans", timeout=300)


# ---------------------------------------------------------------------------
# Contract, command line, read back
# ---------------------------------------------------------------------------

_SQL = f"""
SELECT
    i AS visit_id,
    CASE WHEN i % 7 = 0 THEN NULL ELSE 'visitor_' || CAST(i % 25 AS VARCHAR) END AS visitor,
    CAST((i % 97) * 1.25 AS DECIMAL(10, 2)) AS fee,
    DATE '2026-03-01' + CAST(i % 90 AS INTEGER) AS visit_date,
    TIMESTAMP '2026-03-01 08:00:00' + i * INTERVAL 1 HOUR AS entered_at,
    to_timestamp(1772352000 + i * 61) AS recorded_at
FROM range(1, {_ROWS + 1}) AS t(i)
"""

_COLUMNS = [
    {"name": "visit_id", "type": "bigint", "required": True},
    {"name": "visitor", "type": "string"},
    {"name": "fee", "type": "decimal(10,2)"},
    {"name": "visit_date", "type": "date"},
    {"name": "entered_at", "type": "timestamp"},
    {"name": "recorded_at", "type": "timestamptz"},
]

_AGGREGATES = (
    "count(*), count(visit_id), count(visitor), count(fee), count(visit_date), "
    "count(entered_at), count(recorded_at), sum(visit_id), sum(fee), "
    "sum(epoch_us(entered_at)), sum(epoch_us(recorded_at)), min(visit_date), max(visit_date)"
)


def _contract(catalog_url: str, warehouse: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": f"example.garden_visits_{warehouse}_v1",
        "name": "Garden visits",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "grounds-team"}},
        "builds": [
            {
                "id": "load_visits",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": _SQL},
            }
        ],
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "local",
                    "format": "iceberg",
                    "location": {
                        "catalog": "lakekeeper",
                        "uri": f"{catalog_url}/catalog",
                        "warehouse": warehouse,
                        "database": _NAMESPACE,
                        "table": "visits",
                        "path": "runtime/store/visits.parquet",
                    },
                },
                "contract": {"schema": [dict(column) for column in _COLUMNS]},
            }
        ],
    }


def _cli_environment(home: Path, *, storage_keys: bool) -> Dict[str, str]:
    """The environment of a fluid process: nothing of this machine's AWS, FLUID,
    PyIceberg or proxy settings, and a home directory of its own."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("AWS_", "FLUID_", "PYICEBERG_"))
        and not key.upper().endswith("_PROXY")
    }
    env.update(HOME=str(home), AWS_EC2_METADATA_DISABLED="true", COLUMNS="200")
    if storage_keys:
        env.update(AWS_ACCESS_KEY_ID=_S3_USER, AWS_SECRET_ACCESS_KEY=_S3_PASSWORD)
    return env


def _fluid(project: Path, env: Mapping[str, str], *argv: str) -> Tuple[int, str]:
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *argv],
        cwd=project,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=300,
    )
    # The console wraps long lines: judge the words, not the wrapping.
    return done.returncode, " ".join(f"{done.stdout}\n{done.stderr}".split())


def _load_metadata(live: _LocalStack, warehouse: str, table: str = "visits") -> Dict[str, Any]:
    url = (
        f"{live.stack.catalog_url}/catalog/v1/{live.prefixes[warehouse]}"
        f"/namespaces/{_NAMESPACE}/tables/{table}"
    )
    status, body = _http("GET", url)
    assert status == 200, f"loadTable {warehouse} {table} -> {status}: {body}"
    return _parse(body)["metadata"]


def _snapshots(metadata: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    return sorted(metadata.get("snapshots") or [], key=lambda s: s["sequence-number"])


def _read_back(
    live: _LocalStack,
    warehouse: str,
    table: str = "visits",
    aggregates: str = _AGGREGATES,
    select: str = _SQL,
) -> Tuple[Tuple[Any, ...], Tuple[Any, ...]]:
    """``(published, direct)``: the aggregates of the table as DuckDB's Iceberg
    reader sees it, and of the rows the build is meant to land (``select``)."""
    duckdb = pytest.importorskip("duckdb")
    connection = duckdb.connect()
    try:
        for extension in ("httpfs", "iceberg"):
            connection.execute(f"INSTALL {extension}")
            connection.execute(f"LOAD {extension}")
        connection.execute("SET TimeZone = 'UTC'")
        connection.execute(
            f"CREATE SECRET silo (TYPE s3, KEY_ID '{_S3_USER}', SECRET '{_S3_PASSWORD}', "
            f"ENDPOINT '{live.s3_endpoint}', REGION '{_S3_REGION}', URL_STYLE 'path', "
            "USE_SSL false)"
        )
        connection.execute(
            f"ATTACH '{warehouse}' AS published (TYPE iceberg, "
            f"ENDPOINT '{live.stack.catalog_url}/catalog', AUTHORIZATION_TYPE 'none', "
            "ACCESS_DELEGATION_MODE 'none')"
        )
        published = connection.execute(
            f"SELECT {aggregates} FROM published.{_NAMESPACE}.{table}"
        ).fetchone()
        direct = connection.execute(f"SELECT {aggregates} FROM ({select})").fetchone()
    finally:
        connection.close()
    return published, direct


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("warehouse", ["vended", "plain"])
def test_apply_publishes_into_lakekeeper(
    warehouse: str,
    publish_stack: _LocalStack,
    tmp_path: Path,
    request: pytest.FixtureRequest,
):
    live = publish_stack
    project, home = tmp_path / "project", tmp_path / "home"
    project.mkdir()
    home.mkdir()
    env = _cli_environment(home, storage_keys=warehouse == "plain")
    contract = _contract(live.stack.catalog_url, warehouse)
    path = project / "c.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    apply = ("apply", "c.yaml", "--env", "dev", "--yes")

    with live.stack.logs_on_failure(request.node.name):
        code, output = _fluid(project, env, "validate", "c.yaml")
        assert code == 0, output

        for run in ("first", "second"):
            code, output = _fluid(project, env, *apply)
            assert code == 0, f"{run} apply: {output}"
            assert _NOTICE in output, f"{run} apply: {output}"

        published, direct = _read_back(live, warehouse)
        assert published == direct
        assert published[0] == _ROWS
        assert 0 < published[2] < _ROWS  # the visitor column kept its nulls

        metadata = _load_metadata(live, warehouse)
        snapshots = _snapshots(metadata)
        assert [s["summary"]["operation"] for s in snapshots] == ["append", "overwrite"]
        assert metadata["current-snapshot-id"] == snapshots[-1]["snapshot-id"]
        properties = metadata.get("properties") or {}
        assert properties.get("fluid.product") == contract["id"], properties
        digest: Optional[str] = properties.get("fluid.contract-digest")
        assert digest and digest.startswith("sha256:"), properties

        # A changed column type is refused, and writes no snapshot.
        columns = contract["exposes"][0]["contract"]["schema"]
        next(c for c in columns if c["name"] == "fee")["type"] = "decimal(12,2)"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        code, output = _fluid(project, env, *apply)
        assert code != 0, output
        assert "does not match contract.schema" in output, output
        after = _load_metadata(live, warehouse)
        assert [s["snapshot-id"] for s in _snapshots(after)] == [
            s["snapshot-id"] for s in snapshots
        ]
        assert after["current-snapshot-id"] == metadata["current-snapshot-id"]


# ---------------------------------------------------------------------------
# A build whose runner lands the file: an acquisition build, a dbt build
# ---------------------------------------------------------------------------

_BEDS = 120
_BEDS_COLUMNS = [
    {"name": "bed_id", "type": "bigint", "required": True},
    {"name": "bed_name", "type": "string"},
    {"name": "area_m2", "type": "double"},
    {"name": "planted_on", "type": "date"},
]
_BEDS_AGGREGATES = "count(*), count(DISTINCT bed_name), sum(bed_id), sum(area_m2), min(planted_on), max(planted_on)"
_BEDS_SELECT = (
    "SELECT i::BIGINT AS bed_id, 'bed_' || CAST(i % 17 AS VARCHAR) AS bed_name, "
    "CAST((i % 9) * 1.5 AS DOUBLE) AS area_m2, "
    f"CAST(DATE '2026-04-01' + CAST(i % 28 AS INTEGER) AS DATE) AS planted_on "
    f"FROM range(1, {_BEDS + 1}) AS t(i)"
)


def _beds_csv() -> str:
    rows = (
        f"{i},bed_{i % 17},{(i % 9) * 1.5},2026-04-{1 + i % 28:02d}" for i in range(1, _BEDS + 1)
    )
    return "bed_id,bed_name,area_m2,planted_on\n" + "\n".join(rows) + "\n"


def _beds_contract(
    catalog_url: str, warehouse: str, build: Dict[str, Any], table: str = "beds"
) -> Dict[str, Any]:
    """The contract of the SQL-build tests, with ``build`` landing the ``beds`` expose."""
    contract = _contract(catalog_url, warehouse)
    contract.update(id=f"example.garden_beds_{warehouse}_v1", name="Garden beds", builds=[build])
    expose = contract["exposes"][0]
    expose["exposeId"] = "beds"
    expose["binding"]["location"].update(table=table, path="{{ env.FLUID_DATA_DIR }}/beds.parquet")
    expose["contract"]["schema"] = [dict(column) for column in _BEDS_COLUMNS]
    return contract


def _acquisition_build(source: Path) -> Dict[str, Any]:
    return {
        "id": "ingest_beds",
        "pattern": "acquisition",
        "engine": "duckdb",
        "outputs": ["beds"],
        "properties": {
            "source": {
                "kind": "filesystem",
                "mode": "full_refresh",
                "connection": {"uri": str(source)},
                "reader": {"format": "csv"},
                "streams": ["beds"],
            },
            "sink": {"format": "parquet"},
        },
    }


def _dbt_build() -> Dict[str, Any]:
    return {
        "id": "model_beds",
        "pattern": "hybrid-reference",
        "engine": "dbt-duckdb",
        "repository": "./dbt",
        "outputs": ["beds"],
        "properties": {"model": "beds"},
        "execution": {"runtime": {"platform": "local"}},
    }


def _write_dbt_project(project: Path) -> None:
    dbt = project / "dbt"
    (dbt / "models").mkdir(parents=True)
    (dbt / "dbt_project.yml").write_text(
        "name: garden\nversion: '1.0'\nprofile: garden\nconfig-version: 2\n", encoding="utf-8"
    )
    (dbt / "models" / "beds.sql").write_text(
        "{{ config(materialized='external', "
        "location=env_var('FLUID_DATA_DIR') ~ '/beds.parquet', format='parquet') }}\n"
        f"{_BEDS_SELECT}\n",
        encoding="utf-8",
    )


def _drop_publish_records(project: Path) -> int:
    """Delete every run record of an Iceberg publish under the project; how many went."""
    gone = 0
    for record in (project / ".fluid" / "runs").glob("*/*/runs/*.json"):
        if "iceberg_publish_expose" in record.read_text(encoding="utf-8"):
            record.unlink()
            gone += 1
    return gone


@pytest.mark.parametrize("kind", ["acquisition", "dbt"])
def test_a_build_that_lands_the_file_publishes_it_into_lakekeeper(
    kind: str,
    publish_stack: _LocalStack,
    tmp_path: Path,
    request: pytest.FixtureRequest,
):
    """The runner of a DuckDB acquisition build and of a dbt build lands the Parquet file and
    nothing else; the publish is the same one a SQL build gets: a snapshot per apply, the run
    identity on the table, and a ``verify --strict`` that fails without the publish's record."""
    pytest.importorskip("pyiceberg")
    if (
        kind == "dbt"
        and shutil.which("dbt") is None
        and not (Path(sys.prefix) / "bin" / "dbt").exists()
    ):
        pytest.skip("no dbt on this machine")
    live = publish_stack
    warehouse = "vended" if kind == "acquisition" else "plain"
    project, home = tmp_path / "project", tmp_path / "home"
    (project / "data").mkdir(parents=True)
    home.mkdir()
    env = _cli_environment(home, storage_keys=warehouse == "plain")
    env.update(FLUID_DATA_DIR=str(project / "data"), DBT_SEND_ANONYMOUS_USAGE_STATS="false")
    env["PATH"] = f"{Path(sys.prefix) / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin"
    if kind == "acquisition":
        source = project / "beds.csv"
        source.write_text(_beds_csv(), encoding="utf-8")
        build = _acquisition_build(source)
    else:
        _write_dbt_project(project)
        build = _dbt_build()
    contract = _beds_contract(live.stack.catalog_url, warehouse, build)
    path = project / "c.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    apply = ("apply", "c.yaml", "--mode", "amend-and-build", "--env", "dev", "--yes")

    with live.stack.logs_on_failure(request.node.name):
        code, output = _fluid(project, env, "validate", "c.yaml")
        assert code == 0, output

        for run in ("first", "second"):
            code, output = _fluid(project, env, *apply)
            assert code == 0, f"{run} apply: {output}"
            assert f"Published Iceberg table {_NAMESPACE}.beds" in output, f"{run} apply: {output}"

        published, direct = _read_back(live, warehouse, "beds", _BEDS_AGGREGATES, _BEDS_SELECT)
        assert published == direct
        assert published[0] == _BEDS

        metadata = _load_metadata(live, warehouse, "beds")
        snapshots = _snapshots(metadata)
        assert [s["summary"]["operation"] for s in snapshots] == ["append", "overwrite"]
        assert metadata["current-snapshot-id"] == snapshots[-1]["snapshot-id"]
        properties = metadata.get("properties") or {}
        assert properties.get("fluid.product") == contract["id"], properties
        assert properties.get("fluid.build") == build["id"], properties

        code, output = _fluid(project, env, "verify", "c.yaml", "--strict")
        assert code == 0, output

        # No record of a publish, no pass: the landed file alone says nothing about the table.
        assert _drop_publish_records(project) >= 1
        code, output = _fluid(project, env, "verify", "c.yaml", "--strict")
        assert code != 0, output
        assert f"no publish of {_NAMESPACE}.beds is recorded" in output, output


def test_ship_publishes_what_an_acquisition_build_landed(
    publish_stack: _LocalStack, tmp_path: Path, request: pytest.FixtureRequest
):
    """The command that went green with no table: ``fluid ship`` with an acquisition build in
    ``--apply-mode amend-and-build``. Its apply stage publishes the file and its verify stage
    holds the table to that publish."""
    pytest.importorskip("pyiceberg")
    live, warehouse, table = publish_stack, "plain", "beds_ship"
    project, home = tmp_path / "project", tmp_path / "home"
    (project / "data").mkdir(parents=True)
    home.mkdir()
    env = _cli_environment(home, storage_keys=True)
    env.update(FLUID_DATA_DIR=str(project / "data"))
    source = project / "beds.csv"
    source.write_text(_beds_csv(), encoding="utf-8")
    contract = _beds_contract(
        live.stack.catalog_url, warehouse, _acquisition_build(source), table=table
    )
    (project / "c.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")

    with live.stack.logs_on_failure(request.node.name):
        code, output = _fluid(
            project, env, "ship", "c.yaml", "--yes", "--apply-mode", "amend-and-build"
        )
        assert code == 0, output
        assert f"Published Iceberg table {_NAMESPACE}.{table}" in output, output

        published, direct = _read_back(live, warehouse, table, _BEDS_AGGREGATES, _BEDS_SELECT)
        assert published == direct and published[0] == _BEDS
        snapshots = _snapshots(_load_metadata(live, warehouse, table))
        assert [s["summary"]["operation"] for s in snapshots] == ["append"]


def test_a_data_dir_outside_the_project_needs_the_operators_say_so(
    publish_stack: _LocalStack, tmp_path: Path, request: pytest.FixtureRequest
):
    """A shared data folder beside the project, named through ``{{ env.FLUID_DATA_DIR }}``: the
    landing path is refused until the operator lists the folder, then the table is published."""
    pytest.importorskip("pyiceberg")
    live, warehouse, table = publish_stack, "plain", "beds_shared"
    project, home = tmp_path / "project", tmp_path / "home"
    shared = tmp_path / "shared" / "data"
    project.mkdir()
    shared.mkdir(parents=True)
    home.mkdir()
    env = _cli_environment(home, storage_keys=True)
    env.update(FLUID_DATA_DIR=str(shared))
    source = project / "beds.csv"
    source.write_text(_beds_csv(), encoding="utf-8")
    contract = _beds_contract(
        live.stack.catalog_url, warehouse, _acquisition_build(source), table=table
    )
    (project / "c.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    apply = ("apply", "c.yaml", "--mode", "amend-and-build", "--env", "dev", "--yes")

    with live.stack.logs_on_failure(request.node.name):
        code, output = _fluid(project, env, *apply)
        assert code != 0, output
        assert "FLUID_DUCKDB_ALLOWED_DIRS" in output, output
        assert "Published Iceberg table" not in output, output

        env.update(FLUID_DUCKDB_ALLOWED_DIRS=str(shared))
        code, output = _fluid(project, env, *apply)
        assert code == 0, output
        assert f"Published Iceberg table {_NAMESPACE}.{table}" in output, output
        published, direct = _read_back(live, warehouse, table, _BEDS_AGGREGATES, _BEDS_SELECT)
        assert published == direct and published[0] == _BEDS
