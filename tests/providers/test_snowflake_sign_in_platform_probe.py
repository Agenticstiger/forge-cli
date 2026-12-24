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
which both connectors and gosnowflake read. An operator who sets that variable to ``false`` (or
``0``, ``off``, ``no``) keeps the probe; a project's files may not set it. No connector is
imported or reached here: each one is a stand-in.
"""

from __future__ import annotations

import logging
import os
import sys
import warnings
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional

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


@pytest.mark.parametrize("value", ["false", "0", " Off ", "NO"])
def test_an_operator_who_sets_the_switch_off_keeps_the_probe(
    monkeypatch: pytest.MonkeyPatch, connect_calls: List[Dict[str, Any]], value: str
) -> None:
    monkeypatch.setenv(SWITCH, value)

    _sign_in_through_the_provider()

    assert not set(OFF) & set(connect_calls[0])
    assert os.environ[SWITCH] == value


@pytest.mark.parametrize("value", ["true", "1", "", "  "])
def test_any_other_operator_value_still_turns_the_probe_off(
    monkeypatch: pytest.MonkeyPatch, connect_calls: List[Dict[str, Any]], value: str
) -> None:
    # connector 4 takes only ``true``, and a blank value is no choice at all
    monkeypatch.setenv(SWITCH, value)

    _sign_in_through_the_provider()

    assert {name: connect_calls[0].get(name) for name in OFF} == OFF
    assert os.environ[SWITCH] == value


def test_the_connector_s_warning_about_the_probe_argument_is_not_shown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Connector 5 reads disable_platform_detection and still warns that it does not know it: a
    # warning nobody can act on, and an error under ``-W error``.
    def connect(**kwargs: Any) -> _Connection:
        if "disable_platform_detection" in kwargs:
            warnings.warn(
                "Unknown parameter 'disable_platform_detection'", UserWarning, stacklevel=2
            )
        return _Connection()

    package = SimpleNamespace(connector=SimpleNamespace(connect=connect))
    monkeypatch.setattr(sf_connection, "snowflake", package, raising=False)
    monkeypatch.setattr(sf_connection, "SNOWFLAKE_AVAILABLE", True, raising=False)

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        _sign_in_through_the_provider()
        warnings.warn("Unknown parameter 'warehouse_size'", UserWarning, stacklevel=1)

    unknown = [str(w.message) for w in shown if str(w.message).startswith("Unknown parameter")]
    assert unknown == ["Unknown parameter 'warehouse_size'"]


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


def _stand_in_connector(monkeypatch: pytest.MonkeyPatch, connect: Any) -> None:
    """The ``snowflake.connector`` the catalog adapter imports when it connects, installed or
    not: CI installs no connector."""
    connector = ModuleType("snowflake.connector")
    connector.connect = connect  # type: ignore[attr-defined]
    package = ModuleType("snowflake")
    package.connector = connector  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", package)
    monkeypatch.setitem(sys.modules, "snowflake.connector", connector)


@pytest.fixture
def catalog_connect_calls(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    calls: List[Dict[str, Any]] = []

    def connect(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise _Stop

    _stand_in_connector(monkeypatch, connect)
    return calls


def _garden_source() -> Any:
    from fluid_build.copilot.catalog.credentials import SnowflakeCredentials

    return SnowflakeCredentials(
        account="garden-shed", user="GARDENER", auth_method="password", password=PASSWORD
    )


def _sign_in_through_the_catalog(credentials: Any) -> None:
    from fluid_build.copilot.catalog.snowflake import SnowflakeCatalogAdapter

    with pytest.raises(Exception):
        with SnowflakeCatalogAdapter(credentials=credentials)._connect():
            pass


def test_the_catalog_s_sign_in_turns_the_probe_off(
    catalog_connect_calls: List[Dict[str, Any]],
) -> None:
    _sign_in_through_the_catalog(_garden_source())

    assert {name: catalog_connect_calls[0].get(name) for name in OFF} == OFF


def test_an_operator_who_sets_the_switch_off_keeps_the_catalog_s_probe(
    monkeypatch: pytest.MonkeyPatch, catalog_connect_calls: List[Dict[str, Any]]
) -> None:
    monkeypatch.setenv(SWITCH, "false")

    _sign_in_through_the_catalog(_garden_source())

    assert not set(OFF) & set(catalog_connect_calls[0])


def test_a_catalog_login_with_a_callers_own_block_turns_the_probe_off_whatever_the_switch(
    monkeypatch: pytest.MonkeyPatch, catalog_connect_calls: List[Dict[str, Any]]
) -> None:
    # A block an MCP caller sent inline signs in with its own material only: the probe would
    # sign with this machine's AWS identity for the caller, so the operator's switch, a setting
    # of this machine's, does not turn it back on.
    from fluid_build.copilot.catalog.credentials import pin_to_own_material

    monkeypatch.setenv(SWITCH, "false")

    _sign_in_through_the_catalog(pin_to_own_material(_garden_source()))

    assert {name: catalog_connect_calls[0].get(name) for name in OFF} == OFF


def test_the_connector_s_warning_is_not_shown_for_a_catalog_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.copilot.catalog.credentials import pin_to_own_material

    def connect(**kwargs: Any) -> Any:
        if "disable_platform_detection" in kwargs:
            warnings.warn(
                "Unknown parameter 'disable_platform_detection'", UserWarning, stacklevel=2
            )
        raise _Stop

    _stand_in_connector(monkeypatch, connect)

    for credentials in (_garden_source(), pin_to_own_material(_garden_source())):
        with warnings.catch_warnings(record=True) as shown:
            warnings.simplefilter("always")
            _sign_in_through_the_catalog(credentials)

        assert not [w for w in shown if "disable_platform_detection" in str(w.message)]


def test_dbt_in_a_container_gets_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    from fluid_build.build_runners.dbt import runner

    assert runner._container_env("snowflake")[SWITCH] == "true"
    assert SWITCH not in runner._container_env("postgres")

    monkeypatch.setenv(SWITCH, "false")
    assert runner._container_env("snowflake")[SWITCH] == "false"

    monkeypatch.setenv(SWITCH, "1")
    assert runner._container_env("snowflake")[SWITCH] == "true"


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
    assert build_tofu_env(SnowflakeIacPlugin(), base={**base, SWITCH: ""})[SWITCH] == "true"
    assert SWITCH not in build_tofu_env(AwsIacPlugin(), base=base)


@pytest.mark.parametrize("destination", ["snowflake", "duckdb"])
def test_a_dlt_load_and_its_row_counts_run_with_the_switch(destination: str) -> None:
    from fluid_build.build_runners.dlt import runner

    seen: List[Any] = []

    class _Client:
        def __enter__(self) -> "_Client":
            seen.append(("count", os.environ.get(SWITCH)))
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def execute_sql(self, sql: str) -> List[List[int]]:
            return [[3]]

    class _Pipeline:
        def run(self, source: Any, **kwargs: Any) -> str:
            seen.append(("load", os.environ.get(SWITCH)))
            return "loaded"

        def sql_client(self) -> _Client:
            return _Client()

    results = runner._load(
        _Pipeline(), [], destination, ["beds", "plots"], "garden", write_disposition="append"
    )

    expected = "true" if destination == "snowflake" else None
    assert seen == [("load", expected), ("count", expected), ("count", expected)]
    assert [result.records for result in results] == [3, 3]
    assert SWITCH not in os.environ


def test_overlapping_loads_keep_the_switch_until_the_last_one_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fluid_build.providers._snowflake_sign_in import probe_off

    monkeypatch.setenv(SWITCH, "1")
    first, second = probe_off(), probe_off()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    assert os.environ[SWITCH] == "true"
    second.__exit__(None, None, None)
    assert os.environ[SWITCH] == "1"


def test_a_singer_target_signs_in_with_the_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from fluid_build.build_runners.meltano import runner

    seen: Dict[str, Any] = {}

    class _Process:
        returncode = 0

        def communicate(self, input: str = "", timeout: Any = None) -> Any:
            return "", ""

    def popen(argv: List[str], **kwargs: Any) -> _Process:
        seen["env"] = kwargs.get("env")
        return _Process()

    monkeypatch.setattr(runner.subprocess, "Popen", popen)

    runner.invoke_target("target-snowflake", config={}, schemas={}, records={}, workdir=tmp_path)

    assert seen["env"][SWITCH] == "true"
    assert seen["env"]["PATH"] == os.environ["PATH"]


def test_a_singer_tap_and_its_discovery_sign_in_with_the_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from fluid_build.build_runners.meltano import runner

    seen: List[Any] = []

    def run(argv: List[str], **kwargs: Any) -> Any:
        seen.append(kwargs.get("env"))
        return SimpleNamespace(returncode=0, stdout='{"streams": []}', stderr="")

    monkeypatch.setattr(runner.subprocess, "run", run)

    runner.discover_tap_catalog("tap-snowflake", config={}, workdir=tmp_path)
    runner.invoke_tap("tap-snowflake", config={}, workdir=tmp_path)

    assert len(seen) == 2
    assert all(env[SWITCH] == "true" for env in seen)


def test_a_snowsql_sign_in_runs_with_the_switch() -> None:
    from fluid_build.cli._auth_provider_impls import SnowflakeAuthProvider

    provider = SnowflakeAuthProvider(
        {"account": "garden-shed", "user": "GARDENER"}, logging.getLogger("garden")
    )
    calls: List[Dict[str, Any]] = []

    def run(command: List[str], **kwargs: Any) -> Any:
        calls.append({"command": command, **kwargs})
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    provider._run_command = run  # type: ignore[method-assign]
    provider._check_auth_with_snowsql()

    (query,) = [call for call in calls if "-q" in call["command"]]
    assert query["env"][SWITCH] == "true"


@pytest.mark.parametrize("platform", ["snowflake", "Snowflake"])
def test_a_pyairbyte_load_into_snowflake_runs_with_the_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, platform: str
) -> None:
    from fluid_build.build_runners import _credentials
    from fluid_build.build_runners.airbyte.runner import execute_airbyte_build

    seen: Dict[str, Any] = {}

    class _Source:
        def select_streams(self, streams: List[str]) -> None:
            return None

        def select_all_streams(self) -> None:
            return None

        def read(self, cache: Any = None, **kwargs: Any) -> Any:
            seen["read"] = os.environ.get(SWITCH)
            return SimpleNamespace(streams={})

    fake_airbyte = ModuleType("airbyte")
    fake_airbyte.get_source = lambda *args, **kwargs: _Source()  # type: ignore[attr-defined]
    fake_airbyte.caches = SimpleNamespace(SnowflakeCache=object)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "airbyte", fake_airbyte)

    def make_destination(*args: Any, **kwargs: Any) -> object:
        # PyAirbyte's Snowflake cache signs in when it is built: it checks its schema and its own
        # tables
        seen["built"] = os.environ.get(SWITCH)
        return object()

    monkeypatch.setattr(_credentials, "make_destination", make_destination)
    contract = {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "bronze.garden_beds",
        "name": "Garden Beds",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "airbyte",
                "capabilities": ["full_refresh"],
                "properties": {
                    "source": {"kind": "faker", "connection": {}, "mode": "full_refresh"},
                    "sink": {"format": "snowflake_table"},
                    "airbyte": {"deployment": {"mode": "embedded"}},
                },
                "outputs": ["beds"],
            }
        ],
        "exposes": [
            {
                "exposeId": "beds",
                "kind": "table",
                "binding": {
                    "platform": platform,
                    "format": "snowflake_table",
                    "location": {"database": "GARDEN", "schema": "BEDS", "table": "PLOTS"},
                },
                "contract": {"schema": []},
            }
        ],
    }

    execute_airbyte_build(contract["builds"][0], contract, tmp_path, dry_run=False)

    assert seen.get("built") == seen.get("read") == "true"
    assert SWITCH not in os.environ


@pytest.mark.parametrize(("operator", "child"), [(None, "true"), ("false", "false")])
def test_a_soda_scan_signs_in_with_the_switch(
    monkeypatch: pytest.MonkeyPatch, operator: Optional[str], child: str
) -> None:
    # ``fluid test --engine soda``: soda scan signs in to the data source the operator's Soda
    # configuration names, Snowflake among them
    from fluid_build.build_runners.soda import runner as soda_runner

    seen: Dict[str, Any] = {}

    def run(cmd: List[str], **kwargs: Any) -> Any:
        seen["env"] = kwargs.get("env")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    if operator is not None:
        monkeypatch.setenv(SWITCH, operator)
    monkeypatch.setattr(soda_runner.subprocess, "run", run)

    soda_runner.run_soda_scan("checks.yml", datasource="garden", executable="soda")

    assert (seen["env"] or {}).get(SWITCH) == child
    assert os.environ.get(SWITCH) == operator
