# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every sign-in forge makes to Snowflake turns the connector's platform probe off.

snowflake-connector-python and gosnowflake (the driver of the OpenTofu Snowflake provider) probe
the cloud they run on at each sign-in, for telemetry: instance metadata endpoints, and an AWS STS
``GetCallerIdentity`` signed with this machine's AWS credentials, which runs the operator's
``credential_process``. A sign-in from forge reaches Snowflake and nothing else. Connector 5
reads ``disable_platform_detection`` and connector 4 ``platform_detection_timeout_seconds=0``,
so a sign-in forge makes in this process passes both. A child process (dbt, tofu), and a load
whose connect call forge does not build (dlt), get ``SNOWFLAKE_DISABLE_PLATFORM_DETECTION=true``,
which both connectors and gosnowflake read. An operator who set that variable decides for
themselves. No connector is imported or reached here: each one is a stand-in.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fluid_build.providers.snowflake import connection as sf_connection

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]

SWITCH = "SNOWFLAKE_DISABLE_PLATFORM_DETECTION"
OFF = {"disable_platform_detection": True, "platform_detection_timeout_seconds": 0.0}
# Built at runtime so no credential-shaped literal is committed.
PASSWORD = "".join(["seed", "-", "tray", "-", "lid"])


@pytest.fixture(autouse=True)
def _operator_left_the_switch_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SWITCH, raising=False)


class _Connection:
    def close(self) -> None:
        return None


class _Stop(Exception):
    """Raised by a stand-in connector once it has the sign-in's arguments."""


@pytest.fixture
def connect_calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def connect(**kwargs: Any) -> _Connection:
        calls.append(kwargs)
        return _Connection()

    package = SimpleNamespace(connector=SimpleNamespace(connect=connect))
    monkeypatch.setattr(sf_connection, "snowflake", package, raising=False)
    monkeypatch.setattr(sf_connection, "SNOWFLAKE_AVAILABLE", True, raising=False)
    return calls


def _sign_in_through_the_provider() -> None:
    with sf_connection.SnowflakeConnection(
        account="garden-shed", user="GARDENER", password=PASSWORD
    ):
        pass


def test_the_provider_s_sign_in_turns_the_probe_off(connect_calls: List[Dict[str, Any]]) -> None:
    _sign_in_through_the_provider()

    assert {name: connect_calls[0].get(name) for name in OFF} == OFF


@pytest.mark.parametrize("value", ["false", "true"])
def test_an_operator_who_set_the_switch_decides(
    monkeypatch: pytest.MonkeyPatch, connect_calls: List[Dict[str, Any]], value: str
) -> None:
    monkeypatch.setenv(SWITCH, value)

    _sign_in_through_the_provider()

    assert not set(OFF) & set(connect_calls[0])
    assert os.environ[SWITCH] == value


def test_the_ddl_dump_s_sign_in_turns_the_probe_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.forge_datamodel.from_ddl import snowflake_dumper

    calls: List[Dict[str, Any]] = []

    def connect(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise _Stop

    monkeypatch.setattr(
        snowflake_dumper, "_import_connector", lambda: SimpleNamespace(connect=connect)
    )

    with pytest.raises(Exception):
        snowflake_dumper.dump_schema_ddl(
            "GARDEN", "BEDS", connection_params={"account": "garden-shed", "user": "GARDENER"}
        )

    assert {name: calls[0].get(name) for name in OFF} == OFF


def test_the_mcp_output_port_s_sign_in_turns_the_probe_off(monkeypatch: pytest.MonkeyPatch) -> None:
    connector = pytest.importorskip("snowflake.connector")
    from fluid_build.output_ports.mcp.drivers.snowflake import SnowflakeDriver

    calls: List[Dict[str, Any]] = []

    def connect(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise _Stop

    monkeypatch.setattr(connector, "connect", connect)
    for name, value in (
        ("SNOWFLAKE_ACCOUNT", "garden-shed"),
        ("SNOWFLAKE_USER", "GARDENER"),
        ("SNOWFLAKE_PASSWORD", PASSWORD),
    ):
        monkeypatch.setenv(name, value)
    expose = {
        "exposeId": "beds",
        "kind": "table",
        "contract": {"schema": [{"name": "BED_ID", "type": "STRING"}]},
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "GARDEN", "schema": "BEDS", "table": "PLOTS"},
        },
    }

    with pytest.raises(_Stop):
        SnowflakeDriver(expose=expose, contract={})._get_connection()

    assert {name: calls[0].get(name) for name in OFF} == OFF


def test_dbt_in_a_container_gets_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.build_runners.dbt import runner

    assert runner._container_env("snowflake")[SWITCH] == "true"
    assert SWITCH not in runner._container_env("postgres")

    monkeypatch.setenv(SWITCH, "false")
    assert runner._container_env("snowflake")[SWITCH] == "false"


def test_dbt_on_this_machine_gets_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.build_runners.dbt import runner

    env = runner._host_env()
    assert env[SWITCH] == "true"
    assert env["PATH"] == os.environ["PATH"]

    monkeypatch.setenv(SWITCH, "false")
    assert runner._host_env()[SWITCH] == "false"


def test_tofu_gets_the_switch_when_it_signs_in_to_snowflake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.iac.credentials import build_tofu_env
    from fluid_build.iac.providers.aws import AwsIacPlugin
    from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin

    base = {"PATH": "/usr/bin", "SNOWFLAKE_ACCOUNT_NAME": "garden"}

    assert build_tofu_env(SnowflakeIacPlugin(), base=base)[SWITCH] == "true"
    assert build_tofu_env(SnowflakeIacPlugin(), base={**base, SWITCH: "false"})[SWITCH] == "false"
    assert SWITCH not in build_tofu_env(AwsIacPlugin(), base=base)


@pytest.mark.parametrize("destination", ["snowflake", "duckdb"])
def test_a_dlt_load_into_snowflake_runs_with_the_switch(destination: str) -> None:
    from fluid_build.build_runners.dlt import runner

    seen: Dict[str, Any] = {}

    class _Pipeline:
        def run(self, source: Any, **kwargs: Any) -> str:
            seen["switch"] = os.environ.get(SWITCH)
            return "loaded"

    assert (
        runner._run_pipeline(_Pipeline(), [], destination, write_disposition="append") == "loaded"
    )
    assert seen["switch"] == ("true" if destination == "snowflake" else None)
    assert SWITCH not in os.environ
