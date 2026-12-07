# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply --state-backend s3://...`` on an S3-compatible store, through the real CLI.

OpenTofu's S3 backend checks the caller against AWS STS and addresses buckets by virtual host, and
MinIO, Ceph and SeaweedFS serve neither, so ``tofu init`` failed against them whatever the
environment said. With ``AWS_ENDPOINT_URL_S3`` naming the store, ``fluid`` now passes the backend
switches that have no environment variable (``iac/s3_endpoint.py``). The apply target is the
Databricks stand-in (``_fake_databricks.py``), so the only S3 the run talks to is the store, and
no cloud is touched.

What it proves on a real store: two applies (the second plans no change), the state object in the
bucket, no lock object left behind, a lock held by someone else stops the apply (the lock is a
conditional write, so it is the store's refusal that stops it), ``fluid diff`` and ``fluid verify
--state-drift`` read the same state (each prints the state it read), and a changed endpoint is
refused instead of reading an empty state.

It runs in the ``s3-compatible-state`` job of ``integration-emulated-heavy.yml``, once against
moto's S3 server and once against SeaweedFS, each named in ``FLUID_S3_COMPAT_ENDPOINT``,
``FLUID_S3_COMPAT_ACCESS_KEY`` and ``FLUID_S3_COMPAT_SECRET_KEY``. Without them it takes the
``minio_container`` fixture of ``tests/_infrastructure/testcontainers_fixtures.py`` (Docker,
``testcontainers`` and a MinIO image that can still be pulled), and skips when neither is there.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.iac import runner

from ._databricks_cli import (  # noqa: F401 (plugin_cache is a fixture)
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
    pytest.mark.emulated_heavy,
    pytest.mark.skipif(runner.tofu_path() is None, reason="tofu binary not installed"),
]

PRODUCT = "dbx.fake.orders"
ENDPOINT_ENV = "FLUID_S3_COMPAT_ENDPOINT"


@pytest.fixture(scope="module")
def store(request: pytest.FixtureRequest) -> Dict[str, str]:
    """The S3-compatible store: the job's, else the testcontainers MinIO, else a skip."""
    if os.environ.get(ENDPOINT_ENV):
        return {
            "endpoint": os.environ[ENDPOINT_ENV],
            "access_key": os.environ["FLUID_S3_COMPAT_ACCESS_KEY"],
            "secret_key": os.environ["FLUID_S3_COMPAT_SECRET_KEY"],
        }
    container = request.getfixturevalue("minio_container")
    return {
        "endpoint": container["endpoint"],
        "access_key": container["access_key"],
        "secret_key": container["secret_key"],
    }


@pytest.fixture
def s3(store: Dict[str, str]) -> Any:
    boto3 = pytest.importorskip("boto3")
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=store["endpoint"],
        aws_access_key_id=store["access_key"],
        aws_secret_access_key=store["secret_key"],
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )


@pytest.fixture
def bucket(s3: Any) -> str:
    name = f"fluid-state-{uuid.uuid4().hex[:12]}"
    s3.create_bucket(Bucket=name)
    return name


@pytest.fixture
def fake(request: pytest.FixtureRequest) -> FakeDatabricks:
    server = FakeDatabricks().start()
    request.addfinalizer(server.stop)
    return server


@pytest.fixture
def workspace(
    monkeypatch, tmp_path: Path, fake: FakeDatabricks, plugin_cache: str, store, bucket
) -> Path:
    isolate_workspace(
        monkeypatch,
        tmp_path,
        host=fake.endpoint,
        warehouse_id=fake.warehouse_id,
        plugin_cache=plugin_cache,
    )
    # The store as every other S3 tool is told about it. The backend needs nothing else: no
    # region (the default is for a store that does not care), no STS, no virtual-host DNS.
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", store["endpoint"])
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", store["access_key"])
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", store["secret_key"])
    monkeypatch.setenv("FLUID_STATE_BACKEND", f"s3://{bucket}")
    return tmp_path


def _key(product: str = PRODUCT) -> str:
    """The object a bucket-only ``FLUID_STATE_BACKEND`` gives the contract: its id, and the
    provider (one contract applied to two clouds keeps two states)."""
    return f"fluid/{product}/databricks/terraform.tfstate"


def _objects(s3: Any, bucket: str) -> list:
    return [o["Key"] for o in s3.list_objects_v2(Bucket=bucket).get("Contents", [])]


def test_two_applies_keep_the_state_in_the_store_and_release_the_lock(
    workspace, fake, s3, bucket, capfd
):
    path = write_contract(workspace, make_contract())
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out
    assert "state: remote: s3://" in out

    state = json.loads(s3.get_object(Bucket=bucket, Key=_key())["Body"].read())
    assert state["resources"], "the state object holds what the apply made"
    # The lock is a conditional write next to the state: taken for the apply, gone after it.
    assert _objects(s3, bucket) == [_key()]
    assert "main.sales.orders" in fake.tables

    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0 and "tofu plan: +0 ~0 -0" in out, out


def test_a_state_backend_flag_names_the_object_and_wins_over_the_variable(
    workspace, fake, s3, bucket, capfd
):
    path = write_contract(workspace, make_contract())
    spec = f"s3://{bucket}/teams/library/loans.tfstate"
    rc, out = apply_contract(capfd, path, "--state-backend", spec)
    assert rc == 0, out
    assert _objects(s3, bucket) == ["teams/library/loans.tfstate"]


def test_a_lock_someone_else_holds_stops_the_apply_until_it_is_released(
    workspace, fake, s3, bucket, capfd
):
    path = write_contract(workspace, make_contract())
    assert apply_contract(capfd, path)[0] == 0
    lock = f"{_key()}.tflock"
    held = {"ID": "held-by-another-apply", "Operation": "OperationTypeApply", "Who": "ci@runner"}
    s3.put_object(Bucket=bucket, Key=lock, Body=json.dumps(held).encode())

    rc, out = apply_contract(capfd, path)
    assert rc != 0 and "state lock" in out.lower(), out
    assert _objects(s3, bucket).count(lock) == 1  # the one that was there

    s3.delete_object(Bucket=bucket, Key=lock)
    rc, out = apply_contract(capfd, path)
    assert rc == 0, out


def test_diff_and_verify_state_drift_read_the_state_in_the_store(workspace, fake, bucket, capfd):
    path = write_contract(workspace, make_contract())
    assert apply_contract(capfd, path)[0] == 0
    # Both print the state they read, and how many resources it holds: an init that failed, or
    # one that found an empty state, would not (``fluid diff`` exits 0 when its state pass could
    # not run, so the exit code alone proves nothing).
    read = re.compile(
        rf"State drift check: (\d+) resource\(s\) in the apply's state \(remote: s3://{bucket}/"
    )
    for argv in (("diff", path, "--exit-on-drift"), ("verify", path, "--state-drift")):
        rc, out = run_fluid(capfd, *argv)
        found = read.search(out)
        assert rc == 0 and found and int(found.group(1)) > 0, out


def test_a_changed_endpoint_is_refused_instead_of_reading_an_empty_state(
    workspace, fake, s3, bucket, capfd, monkeypatch, store
):
    path = write_contract(workspace, make_contract())
    assert apply_contract(capfd, path)[0] == 0
    before = _objects(s3, bucket)

    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:9")
    rc, out = apply_contract(capfd, path)
    assert rc != 0 and "empty state" in out and "s3-endpoint.json" in out, out
    monkeypatch.delenv("AWS_ENDPOINT_URL_S3")
    rc, out = apply_contract(capfd, path)
    assert rc != 0 and "empty state" in out, out

    # Nothing was written to the state or the store while it was refused; the one endpoint
    # that holds it still plans no change.
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", store["endpoint"])
    assert _objects(s3, bucket) == before
    rc, out = apply_contract(capfd, path, "--mode", "dry-run")
    assert rc == 0 and "tofu plan: +0 ~0 -0" in out, out
