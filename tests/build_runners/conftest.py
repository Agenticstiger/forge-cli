# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Fixtures that several files of this folder share."""

from __future__ import annotations

import os

import pytest

from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV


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
