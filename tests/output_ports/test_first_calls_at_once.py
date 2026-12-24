# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Calls that arrive together right after the start of a gateway build one driver and open one
connection, and all of them answer."""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

from fluid_build.output_ports.mcp.drivers import build_driver
from fluid_build.output_ports.mcp.policy import OutputPortPolicy
from fluid_build.output_ports.mcp.server import SessionState

from ._fixtures import make_expose

pytestmark = pytest.mark.unit

_CALLS = 8
#: How long an open takes here: long enough for every other call to arrive while it runs.
_OPENING_SECONDS = 0.2


def _together(call: Callable[[], Any]) -> List[Any]:
    """What ``call`` returns, or raises, in threads released at the same moment."""
    gate = threading.Barrier(_CALLS)
    answers: List[Any] = []

    def work() -> None:
        gate.wait()
        try:
            answers.append(call())
        except Exception as exc:  # noqa: BLE001 - collected for the assert
            answers.append(exc)

    threads = [threading.Thread(target=work) for _ in range(_CALLS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(answers) == _CALLS
    return answers


def _slowly(opened: List[Any], make: Callable[..., Any]) -> Callable[..., Any]:
    """``make``, taking its time, with what it made in ``opened``."""

    def slow(*args: Any, **kwargs: Any) -> Any:
        time.sleep(_OPENING_SECONDS)
        opened.append(make(*args, **kwargs))
        return opened[-1]

    return slow


def _library(tmp_path: Path) -> Dict[str, Any]:
    """An expose that reads the table ``loans`` of a DuckDB file."""
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / "library.duckdb"
    with duckdb.connect(str(path)) as connection:
        connection.execute("CREATE TABLE loans AS SELECT 1 AS loan_id, 'north' AS branch")
    location = {"dbFile": str(path), "table": "loans"}
    return make_expose(
        expose_id="loans",
        columns=[{"name": "loan_id", "type": "INTEGER"}, {"name": "branch", "type": "STRING"}],
        binding={"platform": "local", "format": "other", "location": location},
    )


def test_first_calls_on_a_duckdb_file_open_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.providers import _duckdb_sandbox

    opened: List[Any] = []
    connect = _slowly(opened, _duckdb_sandbox.secure_duckdb_connect)
    monkeypatch.setattr(_duckdb_sandbox, "secure_duckdb_connect", connect)
    expose = _library(tmp_path)
    driver = build_driver(expose=expose, contract={"exposes": [expose]})

    answers = _together(lambda: driver.sample(limit=5).rows)

    assert answers == [({"loan_id": 1, "branch": "north"},)] * _CALLS
    assert len(opened) == 1


def test_first_calls_on_a_gateway_build_one_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.output_ports.mcp import server

    built: List[Any] = []
    monkeypatch.setattr(server, "build_driver", _slowly(built, build_driver))
    expose = _library(tmp_path)
    state = SessionState(
        contract={"exposes": [expose]},
        expose=expose,
        policy=OutputPortPolicy.from_contract_and_flags(
            expose=expose, readable_paths=(tmp_path.resolve(),)
        ),
        logger=logging.getLogger("test.output_port.first_calls"),
    )

    answers = _together(lambda: state.get_driver().sample(limit=5).rows)

    assert answers == [({"loan_id": 1, "branch": "north"},)] * _CALLS
    assert len(built) == 1
    assert built[0].statement_timeout_seconds == state.query_timeout_seconds == 60.0
    state.close_driver()


def _module(monkeypatch: pytest.MonkeyPatch, name: str, **attributes: Any) -> ModuleType:
    module = ModuleType(name)
    vars(module).update(attributes)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.mark.parametrize("engine", ["snowflake", "bigquery", "athena"])
def test_first_calls_on_a_cloud_engine_open_one_connection(
    engine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: List[Any] = []
    connect = _slowly(opened, lambda *_args, **_kwargs: SimpleNamespace(close=lambda: None))
    if engine == "snowflake":
        for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"):
            monkeypatch.setenv(name, "library")
        connector = _module(monkeypatch, "snowflake.connector", connect=connect)
        _module(monkeypatch, "snowflake", connector=connector)
        location = {"database": "LIBRARY", "schema": "PUBLIC", "table": "LOANS"}
        binding = {"platform": "snowflake", "format": "snowflake_table", "location": location}
        arguments = ()
    elif engine == "bigquery":
        location = {"project": "library", "dataset": "loans", "table": "loans"}
        binding = {"platform": "gcp", "format": "bigquery_table", "location": location}
        arguments = (SimpleNamespace(Client=connect),)
    else:
        _module(monkeypatch, "boto3", client=connect)
        location = {"database": "library", "table": "loans", "region": "eu-west-1"}
        location["outputLocation"] = "s3://library-results/"
        binding = {"platform": "aws", "format": "athena_table", "location": location}
        arguments = ()
    expose = make_expose(expose_id="loans", binding=binding)
    driver = build_driver(expose=expose, contract={"exposes": [expose]})
    opener = driver._get_connection if engine == "snowflake" else driver._get_client

    answers = _together(lambda: opener(*arguments))

    assert len(opened) == 1
    assert all(answer is opened[0] for answer in answers)
