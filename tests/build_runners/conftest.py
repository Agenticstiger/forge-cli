# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fixtures that several files of this folder share."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV


@pytest.fixture(autouse=True)
def _no_wait_for_a_restart(monkeypatch):
    """A stand-in for Kafka Connect restarts nothing, so no test waits for that.
    test_one_slot_per_product.py::TestAfterAChange holds what the wait is for."""
    from fluid_build.build_runners.kafka_connect import runner

    monkeypatch.setattr(runner, "_RESTART_SECONDS", 0.0)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty project folder, which the test runs in."""
    (tmp_path / "work").mkdir()
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "work"


@pytest.fixture
def listed_catalogs(request, monkeypatch):
    """The operator lists the catalog hosts of the fixtures. That the list is asked for is pinned
    in test_iceberg_sink_catalog_host.py."""
    for name in ("kafka_connect_mock", "sink_engine", "engine"):
        if name in request.fixturenames:
            request.getfixturevalue(name)  # the mock sets the list for its own server: extend it
    current = [h for h in os.environ.get(ALLOWLIST_ENV, "").split(",") if h.strip()]
    hosts = ("lakekeeper", "polaris", "nessie", "iceberg", "iceberg-rest", "rest", "c", "x", "lk")
    hosts += ("pg", "catalog-db")
    monkeypatch.setenv(ALLOWLIST_ENV, ",".join([*current, *hosts]))
