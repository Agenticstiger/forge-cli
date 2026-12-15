# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``SnowflakeConnection`` caps the connector's sign-in and request time only when asked.

``fluid doctor --live`` passes ``login_timeout`` and ``network_timeout`` so its identity check
answers within its cap; every other caller passes neither and keeps the connector's own
defaults, which a person's browser sign-in needs. The stand-in for the connector package is set
on the module, which shadows the lazily imported one (``connection.py``), so the real
connector is not imported here.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.providers.snowflake import connection as sf_connection

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

# Built at runtime so no credential-shaped literal is committed.
PASSWORD = "".join(["seed", "-", "tray", "-", "lid"])


class _Connection:
    def close(self) -> None:
        return None


@pytest.fixture
def connect_calls(monkeypatch) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def connect(**kwargs: Any) -> _Connection:
        calls.append(kwargs)
        return _Connection()

    package = SimpleNamespace(connector=SimpleNamespace(connect=connect))
    monkeypatch.setattr(sf_connection, "snowflake", package, raising=False)
    monkeypatch.setattr(sf_connection, "SNOWFLAKE_AVAILABLE", True, raising=False)
    return calls


def test_the_caps_reach_the_connector_when_given(connect_calls: List[Dict[str, Any]]) -> None:
    with sf_connection.SnowflakeConnection(
        account="garden-shed",
        user="GARDENER",
        password=PASSWORD,
        login_timeout=10,
        network_timeout=10,
    ):
        pass
    assert connect_calls[0]["login_timeout"] == 10
    assert connect_calls[0]["network_timeout"] == 10


def test_without_a_cap_the_connector_keeps_its_defaults(
    connect_calls: List[Dict[str, Any]],
) -> None:
    with sf_connection.SnowflakeConnection(
        account="garden-shed", user="GARDENER", password=PASSWORD
    ):
        pass
    assert "login_timeout" not in connect_calls[0]
    assert "network_timeout" not in connect_calls[0]


def test_one_cap_alone_is_passed_alone(connect_calls: List[Dict[str, Any]]) -> None:
    with sf_connection.SnowflakeConnection(
        account="garden-shed", user="GARDENER", password=PASSWORD, login_timeout=4
    ):
        pass
    assert connect_calls[0]["login_timeout"] == 4
    assert "network_timeout" not in connect_calls[0]
