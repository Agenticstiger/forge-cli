# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Actual generated Flink job -> nested Iceberg rows, including task recovery.

Run explicitly with FLUID_TEST_FLINK_ICEBERG=1 after building the example image.
This tests the data plane, not Kubernetes Operator lifecycle certification.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from urllib.request import urlopen

import pytest
import yaml

from fluid_build.streaming.compiler import compile_contract
from fluid_build.streaming.gateway import GatewayClient
from fluid_build.streaming.types import columns_sql

_LOG = logging.getLogger(__name__)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.skipif(
        os.environ.get("FLUID_TEST_FLINK_ICEBERG") != "1",
        reason="set FLUID_TEST_FLINK_ICEBERG=1 and build examples/flink-iceberg/runtime",
    ),
]


def _wait_json(url, predicate, timeout=120):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            with urlopen(url, timeout=5) as response:  # noqa: S310 - isolated local fixture
                last = json.load(response)
            if predicate(last):
                return last
        except OSError:
            # The fixture is still starting (connection refused or reset); poll again.
            pass
        time.sleep(1)
    raise AssertionError(f"Fixture did not become ready: {url}; last response: {last}")


_CATALOG = (
    "CREATE CATALOG `lake` WITH ('type'='iceberg','catalog-type'='rest',"
    "'uri'='http://iceberg-rest:8181','io-impl'='org.apache.iceberg.aws.s3.S3FileIO',"
    "'warehouse'='s3://warehouse/','s3.endpoint'='http://s3:9090',"
    "'s3.path-style-access'='true','client.region'='us-east-1')"
)


def _items_by_event(gateway_url, want, timeout=150):
    """``{event_id: items}`` of ``commerce.orders``, read by Flink SQL through the gateway.

    The cluster that wrote the table reads the NULL, the empty array and the elements back
    as they were written. (The read-back below uses pyiceberg for every other column, and
    pyiceberg 0.10.0 and 0.11.1 return a NULL ``array<row>`` as ``[]`` (apache/iceberg-python#3833,
    fixed on its main branch after 0.12.0), so it cannot judge that column.)
    """
    deadline = time.monotonic() + timeout
    with GatewayClient(gateway_url) as client:
        handle = client.open_session("items")
        try:
            client.execute(handle, "SET 'execution.runtime-mode' = 'batch'")
            client.execute(handle, _CATALOG)
            while True:
                rows = client.rows(handle, "SELECT event_id, items FROM `lake`.`commerce`.`orders`")
                if len(rows) >= want or time.monotonic() > deadline:
                    return {row["event_id"]: row["items"] for row in rows}
                time.sleep(2)
        finally:
            client.close_session(handle)


def test_generated_flink_job_preserves_nested_values_after_task_restart(tmp_path):
    if shutil.which("docker") is None:
        pytest.skip("Docker is required")
    image = os.environ.get("FLUID_FLINK_TEST_IMAGE", "forge-flink:test")
    inspection = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    if inspection.returncode:
        pytest.skip("Build the example Flink runtime image first")
    root = Path(__file__).resolve().parents[2]
    example = root / "examples/flink-iceberg"
    contract = yaml.safe_load((example / "contract.fluid.yaml").read_text())
    cfg = contract["builds"][0]["properties"]["parameters"]["flink"]
    cfg["source"]["startupMode"] = "earliest-offset"
    cfg["catalogProperties"] = {
        "s3.endpoint": "http://s3:9090",
        "s3.path-style-access": "true",
        "client.region": "us-east-1",
    }
    (artifact,) = compile_contract(contract)
    (tmp_path / "job.properties").write_text(artifact.resources[0]["data"]["job.properties"])
    shutil.copyfile(example / "compose.yaml", tmp_path / "compose.yaml")
    project = "forge-flink-" + uuid.uuid4().hex[:12]

    def compose(*args, input=None, timeout=180):
        result = subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(tmp_path / "compose.yaml"), *args],
            input=input,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()

    try:
        compose("up", "-d", timeout=300)
        port = compose("port", "jobmanager", "8081").rsplit(":", 1)[1]
        rest_port = compose("port", "iceberg-rest", "8181").rsplit(":", 1)[1]
        flink = f"http://127.0.0.1:{port}"
        catalog = f"http://127.0.0.1:{rest_port}"
        _wait_json(flink + "/overview", lambda x: x.get("taskmanagers", 0) > 0)
        _wait_json(catalog + "/v1/config", lambda x: "defaults" in x)
        deadline = time.monotonic() + 60
        while True:
            result = subprocess.run(
                [
                    "docker",
                    "compose",
                    "-p",
                    project,
                    "-f",
                    str(tmp_path / "compose.yaml"),
                    "exec",
                    "-T",
                    "kafka",
                    "rpk",
                    "topic",
                    "create",
                    "orders",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode == 0:
                break
            assert time.monotonic() < deadline, result.stderr
            time.sleep(1)
        compose(
            "exec",
            "-T",
            "jobmanager",
            "flink",
            "run",
            "-d",
            "-c",
            "io.fluid.forge.ForgeSqlRunner",
            "/opt/flink/usrlib/forge-sql-runner.jar",
            "/etc/forge/job.properties",
        )
        overview = _wait_json(
            flink + "/jobs/overview",
            lambda x: any(j["state"] == "RUNNING" for j in x.get("jobs", [])),
        )
        job_id = next(j["jid"] for j in overview["jobs"] if j["state"] == "RUNNING")
        events = [
            {
                "event_id": f"evt-{i}",
                "customer": (
                    None
                    if i % 7 == 0
                    else {
                        "id": f"c-{i}",
                        "address": (
                            None
                            if i % 5 == 0
                            else {
                                "country": "DE",
                                "geo": {
                                    "location": {
                                        "coordinates": {
                                            "latitude": 52.52,
                                            "longitude": 13.405,
                                        }
                                    }
                                },
                            }
                        ),
                    }
                ),
                "items": (
                    None
                    if i % 13 == 0
                    else (
                        [{"sku": "p-4", "price": "19.95"}, {"sku": None, "price": None}, None]
                        if i % 2
                        else []
                    )
                ),
                "attributes": (
                    None
                    if i % 11 == 0
                    else ({"channel": "mobile", "campaign": None} if i % 3 else {})
                ),
                "event_time": "2026-01-01T00:00:01.123Z",
            }
            for i in range(100)
        ]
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
        _wait_json(
            flink + f"/jobs/{job_id}/checkpoints",
            lambda x: x.get("counts", {}).get("completed", 0) >= 2,
        )
        metadata_url = catalog + "/v1/namespaces/commerce/tables/orders"
        _wait_json(
            metadata_url, lambda x: x.get("metadata", {}).get("current-snapshot-id", -1) != -1
        )
        compose("restart", "taskmanager")
        _wait_json(
            flink + "/jobs/overview",
            lambda x: any(
                j["jid"] == job_id and j["state"] == "RUNNING" for j in x.get("jobs", [])
            ),
        )
        # A second batch proves progress after recovery, not just stale row count.
        more = [{**e, "event_id": f"after-{i}"} for i, e in enumerate(events)]
        compose(
            "exec",
            "-T",
            "kafka",
            "rpk",
            "topic",
            "produce",
            "orders",
            input="\n".join(json.dumps(e) for e in more) + "\n",
        )
        gateway_port = compose("port", "sql-gateway", "8083").rsplit(":", 1)[1]
        stored = _items_by_event(f"http://127.0.0.1:{gateway_port}", 200)
        # Exact: a NULL array is NULL in the table, an empty one is empty, and every one of
        # the 16 NULLs and the empty arrays the events carry is where it was sent.
        sent = {e["event_id"]: e["items"] for e in events + more}
        assert {k: v for k, v in stored.items() if v is None} == {
            k: None for k, v in sent.items() if v is None
        } and sum(v is None for v in sent.values()) == 16
        assert {k for k, v in stored.items() if v == []} == {k for k, v in sent.items() if v == []}
        null_items = sorted(k for k, v in stored.items() if v is None)
        readback = """
import time
import json
from decimal import Decimal
from datetime import datetime
from pyiceberg.catalog.rest import RestCatalog
cat = RestCatalog("test", uri="http://iceberg-rest:8181",
                  **{"s3.endpoint":"http://s3:9090", "s3.access-key-id":"minioadmin",
                     "s3.secret-access-key":"minioadmin", "s3.region":"us-east-1"})
rows = []
for _ in range(90):
    rows = cat.load_table("commerce.orders").scan().to_arrow().to_pylist()
    if len(rows) >= 200:
        break
    time.sleep(1)
assert len(rows) == 200, len(rows)
assert {r["event_id"] for r in rows} == (
    {f"evt-{i}" for i in range(100)} | {f"after-{i}" for i in range(100)})
expected = json.loads(EXPECTED_EVENTS)
for event in expected:
    event["event_time"] = datetime.fromisoformat(event["event_time"].replace("Z", "+00:00"))
    if event["items"] is not None:
        for item in event["items"]:
            if item is not None and item["price"] is not None:
                item["price"] = Decimal(item["price"])
for row in rows:
    if row["attributes"] is not None:
        row["attributes"] = dict(row["attributes"])
# pyiceberg returns a NULL array<row> as [] (apache/iceberg-python#3833, fixed on main, not in
# 0.12.0): the table holds the NULL, as the gateway read in the test shows. Pin what this reader
# does, so a release that fixes it fails here and the pin is deleted with this block.
for row in rows:
    if row["event_id"] in NULL_ITEMS:
        assert row["items"] == [], ("pyiceberg now returns the NULL: drop this block", row)
        row["items"] = None
got = sorted(rows, key=lambda x: x["event_id"])
want = sorted(expected, key=lambda x: x["event_id"])
for have, wanted in zip(got, want):
    assert have == wanted, ("DIFF", have, wanted)
print("PASS: 200 unique records; five nested structs, nulls, empty containers, exact decimals; task recovery")
"""
        # A separate statement: black 24 (ci.yml) and black 26 (the dev extra)
        # disagree on how to wrap a call made on a triple-quoted string.
        readback = readback.replace("EXPECTED_EVENTS", repr(json.dumps(events + more)))
        readback = readback.replace("NULL_ITEMS", repr(set(null_items)))
        network = project + "_default"
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",  # without it the script on stdin never reaches python
                "--network",
                network,
                # S3Mock answers without the checksum headers newer clients expect.
                "-e",
                "AWS_RESPONSE_CHECKSUM_VALIDATION=when_required",  # pragma: allowlist secret
                "-e",
                "AWS_REQUEST_CHECKSUM_CALCULATION=when_required",  # pragma: allowlist secret
                "python:3.11-slim",
                "sh",
                "-ec",
                "pip -q install 'pyiceberg[s3fs,pyarrow]==0.10.0' && python -",
            ],
            input=readback,
            text=True,
            capture_output=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        # The script's last line: a read-back that never ran must not read as a pass.
        assert "PASS: 200 unique records" in result.stdout, result.stdout + result.stderr
        # Existing tables must be checked before INSERT planning/submission,
        # including changes the planner could otherwise coerce implicitly.
        drifted = copy.deepcopy(contract)
        # The contract agrees with itself (stream and output both int), so it compiles;
        # only the table the first run created disagrees, and the runner must refuse it.
        drifted["exposes"][0]["contract"]["schema"][1]["fields"][1]["fields"][0]["type"] = "int"
        stream = drifted["builds"][0]["properties"]["stream"]
        stream["schema"][1]["fields"][1]["fields"][0]["type"] = "int"
        (mismatch,) = compile_contract(drifted)
        (tmp_path / "job.properties").write_text(mismatch.resources[0]["data"]["job.properties"])
        rejected = subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                project,
                "-f",
                str(tmp_path / "compose.yaml"),
                "exec",
                "-T",
                "jobmanager",
                "flink",
                "run",
                "-c",
                "io.fluid.forge.ForgeSqlRunner",
                "/opt/flink/usrlib/forge-sql-runner.jar",
                "/etc/forge/job.properties",
                "--validate-only",
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
        assert rejected.returncode != 0
        assert (
            "Existing Iceberg schema differs from the contract" in rejected.stdout + rejected.stderr
        )
    finally:
        compose("down", "-v", "--remove-orphans")


#: The shapes example: two products reading one stream fragment.
_SHAPES = ("order-items", "orders-nested")


def _shape_events():
    """Order events that exercise every null the mappings have to carry."""
    events = []
    for i in range(60):
        customer = (
            None
            if i % 7 == 0
            else {
                "id": f"c-{i}",
                "address": (
                    None
                    if i % 5 == 0
                    else {
                        "country": "DE",
                        "geo": {
                            "location": {"coordinates": {"latitude": 52.52, "longitude": 13.405}}
                        },
                    }
                ),
            }
        )
        items = (
            None
            if i % 13 == 0
            else (
                [{"sku": f"p-{i}", "price": "19.95"}, {"sku": None, "price": None}, None]
                if i % 2
                else []
            )
        )
        attributes = (
            None if i % 11 == 0 else ({"channel": "mobile"} if i % 3 else {"campaign": "x"})
        )
        events.append(
            {
                "event_id": f"evt-{i}",
                "customer": customer,
                "items": items,
                "attributes": attributes,
                "event_time": "2026-01-01T00:00:01.123Z",
            }
        )
    return events


def test_generated_flink_jobs_flatten_and_reshape_keyed_events(tmp_path):
    """Both shapes, from one stream fragment: rows per item, and a nested reshape.

    The records carry a key and a header, so the key column, Kafka metadata,
    header lookup, struct lifts, map lookup, explode and struct rebuilding are all
    read back from Iceberg and compared with what was produced.
    """
    if shutil.which("docker") is None:
        pytest.skip("Docker is required")
    image = os.environ.get("FLUID_FLINK_TEST_IMAGE", "forge-flink:test")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip("Build the example Flink runtime image first")
    from fluid_build._contract_loader import load_contract_with_overlay

    root = Path(__file__).resolve().parents[2]
    example = root / "examples/flink-iceberg"
    jobs = {}
    for shape in _SHAPES:
        contract = load_contract_with_overlay(
            str(example / "shapes" / shape / "contract.fluid.yaml"), None, _LOG
        )
        cfg = contract["builds"][0]["properties"]["parameters"]["flink"]
        cfg["source"]["startupMode"] = "earliest-offset"
        cfg["catalogProperties"] = {
            "s3.endpoint": "http://s3:9090",
            "s3.path-style-access": "true",
            "client.region": "us-east-1",
        }
        (artifact,) = compile_contract(contract)
        jobs[shape] = artifact.resources[0]["data"]["job.properties"]
    shutil.copyfile(example / "compose.yaml", tmp_path / "compose.yaml")
    project = "forge-flink-shapes-" + uuid.uuid4().hex[:12]
    base = ["docker", "compose", "-p", project, "-f", str(tmp_path / "compose.yaml")]

    def compose(*args, input=None, timeout=180, check=True):
        result = subprocess.run(
            [*base, *args], input=input, text=True, capture_output=True, timeout=timeout
        )
        if check:
            assert result.returncode == 0, result.stdout + result.stderr
        return result

    (tmp_path / "job.properties").write_text(jobs[_SHAPES[0]])
    try:
        compose("up", "-d", timeout=300)
        port = compose("port", "jobmanager", "8081").stdout.strip().rsplit(":", 1)[1]
        rest_port = compose("port", "iceberg-rest", "8181").stdout.strip().rsplit(":", 1)[1]
        flink = f"http://127.0.0.1:{port}"
        catalog = f"http://127.0.0.1:{rest_port}"
        _wait_json(flink + "/overview", lambda x: x.get("slots-available", 0) >= 2)
        _wait_json(catalog + "/v1/config", lambda x: "defaults" in x)
        deadline = time.monotonic() + 60
        while compose(
            "exec", "-T", "kafka", "rpk", "topic", "create", "orders", check=False
        ).returncode:
            assert time.monotonic() < deadline, "the orders topic was never created"
            time.sleep(1)
        for shape in _SHAPES:
            # The job reads job.properties when it is submitted, so the next one can follow.
            (tmp_path / "job.properties").write_text(jobs[shape])
            compose(
                "exec",
                "-T",
                "jobmanager",
                "flink",
                "run",
                "-d",
                "-c",
                "io.fluid.forge.ForgeSqlRunner",
                "/opt/flink/usrlib/forge-sql-runner.jar",
                "/etc/forge/job.properties",
            )
        _wait_json(
            flink + "/jobs/overview",
            lambda x: sum(j["state"] == "RUNNING" for j in x.get("jobs", [])) == 2,
        )
        events = _shape_events()
        # One key per record (rpk's %k %v: key, a space, then the value), one header
        # per batch. Compact JSON keeps the value free of spaces.
        for batch, header in ((events[:30], "trace-a"), (events[30:], "trace-b")):
            compose(
                "exec",
                "-T",
                "kafka",
                "rpk",
                "topic",
                "produce",
                "orders",
                "-f",
                "%k %v\n",
                "-H",
                f"trace-id:{header}",
                input="".join(
                    f"key-{e['event_id']} {json.dumps(e, separators=(',', ':'))}\n" for e in batch
                ),
            )
        for table in ("order_items", "orders_nested"):
            _wait_json(
                catalog + f"/v1/namespaces/commerce/tables/{table}",
                lambda x: x.get("metadata", {}).get("current-snapshot-id", -1) != -1,
            )
        readback = """
import json
import time
from decimal import Decimal
from datetime import datetime
from pyiceberg.catalog.rest import RestCatalog
cat = RestCatalog("test", uri="http://iceberg-rest:8181",
                  **{"s3.endpoint":"http://s3:9090", "s3.access-key-id":"minioadmin",
                     "s3.secret-access-key":"minioadmin", "s3.region":"us-east-1"})
events = json.loads(EVENTS)
when = datetime.fromisoformat("2026-01-01T00:00:01.123+00:00")
offset = {e["event_id"]: i for i, e in enumerate(events)}
trace = {e["event_id"]: ("trace-a" if i < 30 else "trace-b") for i, e in enumerate(events)}

def rows(table, count):
    found = []
    for _ in range(90):
        found = cat.load_table(f"commerce.{table}").scan().to_arrow().to_pylist()
        if len(found) >= count:
            break
        time.sleep(1)
    return found

def address(e):
    return (e["customer"] or {}).get("address") or {}

def coordinates(e):
    return ((address(e).get("geo") or {}).get("location") or {}).get("coordinates")

expected_items = [
    {
        "event_id": e["event_id"],
        "order_key": "key-" + e["event_id"],
        "customer_id": (e["customer"] or {}).get("id"),
        "country": address(e).get("country"),
        "latitude": (coordinates(e) or {}).get("latitude"),
        "longitude": (coordinates(e) or {}).get("longitude"),
        "channel": (e["attributes"] or {}).get("channel"),
        # A null element reads as a row whose element fields are null.
        "sku": (item or {}).get("sku"),
        "price": None if (item or {}).get("price") is None else Decimal(item["price"]),
        "trace_id": trace[e["event_id"]],
        "kafka_partition": 0,
        "kafka_offset": offset[e["event_id"]],
        "event_time": when,
    }
    for e in events
    for item in e["items"] or []
]
items = rows("order_items", len(expected_items))
key = lambda r: (r["event_id"], r["sku"] or "")
assert sorted(items, key=key) == sorted(expected_items, key=key), (len(items), len(expected_items))

nested = rows("orders_nested", len(events))
assert len(nested) == len(events), len(nested)
for row in nested:
    e = events[offset[row["event_id"]]]
    stamp = row["kafka"].pop("timestamp")
    assert stamp is not None
    assert row["order"] == {
        "key": "key-" + e["event_id"],
        "channel": (e["attributes"] or {}).get("channel"),
        "placed_at": when,
    }, row
    assert row["customer"] == (
        None if e["customer"] is None
        else {"id": e["customer"]["id"], "country": address(e).get("country")}
    ), row
    assert row["location"] == coordinates(e), row
    expected = e["items"]
    if expected is not None:
        expected = [
            None if i is None
            else {"sku": i["sku"], "price": None if i["price"] is None else Decimal(i["price"])}
            for i in expected
        ]
    assert row["items"] == expected, row
    assert row["kafka"] == {"partition": 0, "offset": offset[e["event_id"]]}, row
    assert row["event_time"] == when, row
print(f"PASS: {len(items)} item rows, {len(nested)} nested rows; key, header, metadata, nulls")
"""
        readback = readback.replace("EVENTS", repr(json.dumps(events)))
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                project + "_default",
                "python:3.11-slim",
                "sh",
                "-ec",
                "pip -q install 'pyiceberg[s3fs,pyarrow]==0.10.0' && python -",
            ],
            input=readback,
            text=True,
            capture_output=True,
            timeout=240,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        compose("down", "-v", "--remove-orphans", check=False)


def _column(name, type_, **kw):
    return {"name": name, "type": type_, **kw}


def _planner_cases():
    """Every example, plus the mappings whose SQL is hardest on Flink's validator."""
    from fluid_build._contract_loader import load_contract_with_overlay

    example = Path(__file__).resolve().parents[2] / "examples/flink-iceberg"
    base = yaml.safe_load((example / "contract.fluid.yaml").read_text())
    cases = {"example": base}
    for shape in _SHAPES:
        cases[shape] = load_contract_with_overlay(
            str(example / "shapes" / shape / "contract.fluid.yaml"), None, _LOG
        )

    def variant(name, columns, mapping=None, stream=None):
        contract = copy.deepcopy(base)
        props = contract["builds"][0]["properties"]
        if stream is not None:
            stream(props["stream"])
        contract["exposes"][0]["contract"]["schema"] = columns
        if mapping is not None:
            props["mapping"] = mapping
        cases[name] = contract

    def required_fields(stream):
        customer = stream["schema"][1]
        customer["fields"][0]["required"] = True
        customer["fields"].append(_column("visits", "int", required=True))

    event_id = _column("event_id", "string", required=True)
    variant(
        "required fields of an optional struct, widened",
        [
            event_id,
            _column(
                "customer",
                "struct",
                fields=[
                    _column("visits", "long", required=True),
                    _column("id", "string", required=True),
                ],
            ),
        ],
        stream=required_fields,
    )
    variant(
        "a null-propagated struct inside another",
        [
            event_id,
            _column(
                "customer",
                "struct",
                fields=[
                    _column("id", "string"),
                    _column("address", "struct", fields=[_column("country", "string")]),
                ],
            ),
        ],
    )
    variant(
        "the headers map whole",
        [
            event_id,
            _column(
                "hdrs",
                "map",
                key={"type": "string", "required": True},
                value={"type": "binary"},
            ),
        ],
        stream=lambda s: s.update(metadata=[{"name": "hdrs", "from": "headers"}]),
    )
    variant(
        "an exploded element kept nested",
        [
            event_id,
            _column(
                "item",
                "struct",
                fields=[_column("sku", "string"), _column("price", "decimal(18,2)")],
            ),
        ],
        mapping={"explode": {"path": "items", "as": "item"}},
    )

    def finer_time(kind):
        def declare(stream):
            for column in stream["schema"]:
                if column["name"] == "event_time":
                    column["type"] = kind

        return declare

    for kind in ("timestamp_ltz", "timestamp"):
        variant(
            f"microsecond event time, {kind}",
            [event_id, _column("event_time", kind)],
            stream=finer_time(kind),
        )

    def widenable(stream):
        stream["schema"].extend(
            [
                _column("scores", "array", element={"type": "int"}),
                _column(
                    "totals",
                    "map",
                    key={"type": "string", "required": True},
                    value={"type": "int"},
                ),
            ]
        )

    variant(
        "an array and a map widened whole",
        [
            event_id,
            _column("scores", "array", element={"type": "long"}),
            _column(
                "totals",
                "map",
                key={"type": "string", "required": True},
                value={"type": "long"},
            ),
        ],
        stream=widenable,
    )
    sql = copy.deepcopy(base)
    sql["builds"][0]["properties"]["sql"] = "SELECT * FROM source_events"
    cases["contract SQL, bound by name"] = sql
    return cases


def test_generated_queries_plan_in_flink(tmp_path):
    """The runtime image's own planner accepts every query forge-cli writes.

    The job's statements need a Kafka broker and an Iceberg catalog to run, but not
    to plan: the source table is the generated Kafka DDL, and the output is a
    blackhole table with the expose's columns, so EXPLAIN validates the generated
    query exactly as the job would submit it.
    """
    if shutil.which("docker") is None:
        pytest.skip("Docker is required")
    image = os.environ.get("FLUID_FLINK_TEST_IMAGE", "forge-flink:test")
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
        pytest.skip("Build the example Flink runtime image first")
    refused = []
    for name, contract in _planner_cases().items():
        (artifact,) = compile_contract(contract)
        source, insert = artifact.statements[3], artifact.statements[4]
        sink = (
            f"CREATE TEMPORARY TABLE `sink` (\n  {columns_sql(artifact.target_fields)}\n)"
            " WITH ('connector' = 'blackhole')"
        )
        query = "EXPLAIN INSERT INTO `sink`\n" + insert.split("\n", 1)[1]
        (tmp_path / "plan.sql").write_text(";\n".join([source, sink, query]) + ";\n")
        run = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-v",
                f"{tmp_path / 'plan.sql'}:/plan.sql:ro",
                image,
                "/opt/flink/bin/sql-client.sh",
                "-f",
                "/plan.sql",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        out = run.stdout + run.stderr
        if run.returncode or "[ERROR]" in out or "== Optimized Physical Plan ==" not in out:
            reason = next((line for line in out.splitlines() if "Exception" in line), out[-400:])
            refused.append(f"{name}: {reason.strip()[:400]}")
    assert not refused, "\n".join(refused)
