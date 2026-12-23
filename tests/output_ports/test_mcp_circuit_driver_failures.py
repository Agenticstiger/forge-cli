# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The output port's circuit breaker counts the engine's failures, and only those.

Every client of an HTTP gateway shares one breaker, so what a caller can cause alone (a
wrong value, a statement the engine refuses, no identity) must not open it for the others.
Each test calls a tool through a client, with a driver that raises.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, List

import pytest

pytest.importorskip("mcp")

from fluid_build._mcp_compat import (  # noqa: E402
    open_inmemory_session,
    self_attesting_client_kwargs,
)
from fluid_build.output_ports.mcp import OutputPortMcpServer, OutputPortPolicy  # noqa: E402
from fluid_build.output_ports.mcp._circuit import (  # noqa: E402
    _CircuitBreaker,
    is_engine_failure,
)
from fluid_build.output_ports.mcp.query_compiler import (  # noqa: E402
    QueryValidationError,
    RowFilterIdentityMissing,
    RowFilterUnavailable,
)

from ._fixtures import make_expose, write_customer_csv  # noqa: E402

pytestmark = pytest.mark.asyncio

THRESHOLD = 2


class DatabaseError(Exception):
    """The DB-API 2.0 classes (PEP 249), which the engines' clients derive theirs from."""


class OperationalError(DatabaseError):
    """DuckDB's: a statement out of memory, or a file it cannot read."""


class ProgrammingError(DatabaseError):
    pass


class DataError(DatabaseError):
    pass


def _with_state(state: Any) -> Exception:
    """psycopg's and snowflake-connector's ``OperationalError``."""
    exc = OperationalError("engine")
    exc.sqlstate = state
    return exc


def _with_status(status: int, *, botocore: bool = False) -> Exception:
    """google-api-core's error, or botocore's ``ClientError``."""
    exc = DatabaseError("service")
    if botocore:
        exc.response = {"ResponseMetadata": {"HTTPStatusCode": status}}
    else:
        exc.code = status
    return exc


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> OutputPortMcpServer:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_RUN_ID", raising=False)
    csv_path = write_customer_csv(tmp_path / "customers.csv")
    expose = make_expose(
        binding={
            "platform": "local",
            "format": "csv",
            "location": {"path": str(csv_path), "table": "customer_profiles"},
        },
    )
    contract = {
        "fluidVersion": "0.7.4",
        "kind": "DataProduct",
        "id": "gym.local.demo",
        "exposes": [expose],
    }
    policy = OutputPortPolicy.from_contract_and_flags(
        expose=expose,
        cli_allowed_models=("circuit-driver",),
        readable_paths=(tmp_path.resolve(),),
        allow_free_form_sql=True,
    )
    built = OutputPortMcpServer(contract=contract, expose=expose, policy=policy)
    built.state._circuit = _CircuitBreaker(threshold=THRESHOLD, cooldown_seconds=60.0)
    return built


def _failing(server: OutputPortMcpServer, monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    def execute(*args: Any, **kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(server.state.get_driver(), "execute", execute)


def _unreachable(
    server: OutputPortMcpServer, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def connect() -> Any:
        raise exc

    monkeypatch.setattr(server.state.get_driver(), "_get_connection", connect)


async def _errors(server: OutputPortMcpServer, *calls: Any) -> List[Any]:
    """The ``error`` of each call's result, or ``None`` for a call that was served."""
    seen: List[Any] = []
    async with open_inmemory_session(
        server.server, **self_attesting_client_kwargs("circuit", "1.0.0", model="circuit-driver")
    ) as client:
        for call in calls:
            tool, arguments = call if isinstance(call, tuple) else (call, {})
            result = await client.call_tool(tool, arguments)
            body = json.loads("".join(getattr(b, "text", "") for b in result.content))
            seen.append(body.get("error"))
    return seen


SQL = ("query_sql", {"sql": "SELECT customer_id FROM customer_profiles"})


@pytest.mark.parametrize(
    "exc", [DatabaseError("denied"), ProgrammingError("no table"), TimeoutError("slow")]
)
async def test_sample_counts_every_engine_error(server, monkeypatch, exc):
    _failing(server, monkeypatch, exc)
    name = type(exc).__name__
    assert await _errors(server, *["sample"] * 3) == [name, name, "CircuitOpen"]


@pytest.mark.parametrize("call", [SQL, "sample"], ids=["query_sql", "sample"])
@pytest.mark.parametrize("exc", [OperationalError("refused"), TimeoutError(), ValueError("port")])
async def test_a_connection_that_cannot_be_opened_trips_it(server, monkeypatch, call, exc):
    _unreachable(server, monkeypatch, exc)
    name = type(exc).__name__
    assert await _errors(server, *[call] * 3) == [name, name, "CircuitOpen"]


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionResetError(),
        _with_state(None),
        _with_state("n/a"),
        _with_state("08006"),
        _with_state("57P01"),
        _with_status(503),
        _with_status(500, botocore=True),
    ],
    ids=["reset", "psycopg", "snowflake", "08006", "shutdown", "google-503", "botocore-500"],
)
async def test_a_connection_lost_under_the_callers_statement_trips_it(server, monkeypatch, exc):
    _failing(server, monkeypatch, exc)
    name = type(exc).__name__
    assert await _errors(server, *[SQL] * 3) == [name, name, "CircuitOpen"]


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("athena"),
        _with_state("57014"),
        _with_state("53200"),
        _with_status(504),
        _with_status(501),
        _with_status(400, botocore=True),
        OperationalError("out of memory"),
        ProgrammingError("syntax"),
        DataError("value"),
        ValueError("refused"),
        RuntimeError("Athena query FAILED"),
    ],
    ids=str,
)
async def test_what_the_callers_statement_causes_never_trips_it(server, monkeypatch, exc):
    _failing(server, monkeypatch, exc)
    assert await _errors(server, *[SQL] * 5) == [type(exc).__name__] * 5
    assert not server.state._circuit._failures


async def test_bad_input_never_trips_it(server):
    bad = ("query", {"measures": ["no_such_measure"]})
    assert "CircuitOpen" not in await _errors(server, bad, bad, bad, "no_such_tool", "sample")
    assert not server.state._circuit._failures


async def test_describe_between_failures_does_not_heal_it(server, monkeypatch):
    _failing(server, monkeypatch, DatabaseError("denied"))
    seen = await _errors(server, "sample", "describe", "sample", "sample")
    assert seen == ["DatabaseError", None, "DatabaseError", "CircuitOpen"]


async def test_a_served_read_heals_one_failure(server, monkeypatch):
    with monkeypatch.context() as broken:
        _failing(server, broken, DatabaseError("denied"))
        await _errors(server, "sample")
    assert len(server.state._circuit._failures) == 1
    assert await _errors(server, "sample") == [None]
    assert not server.state._circuit._failures


async def test_the_trip_is_logged(server, monkeypatch, caplog):
    _failing(server, monkeypatch, DatabaseError("denied"))
    await _errors(server, "sample", "sample")
    assert [r for r in caplog.records if "output_port_circuit_tripped" in r.getMessage()]


async def test_a_row_filter_error_counts_only_when_the_engine_caused_it():
    unread = RowFilterUnavailable("types")
    unread.__cause__ = _with_state("08006")
    malformed = RowFilterUnavailable("filter")
    malformed.__cause__ = ValueError("predicate")
    for tool in ("sample", "query", "query_sql"):
        assert is_engine_failure(tool, unread)
        for refused in (malformed, RowFilterIdentityMissing("who"), QueryValidationError("limit")):
            assert not is_engine_failure(tool, refused)


@pytest.mark.parametrize(
    ("engine", "driver", "opens"),
    [
        ("athena", "AthenaDriver", "_get_client"),
        ("bigquery", "BigQueryDriver", "_get_client"),
        ("duckdb", "DuckDBDriver", "_get_connection"),
        ("postgres", "PostgresDriver", "_get_connection"),
        ("snowflake", "SnowflakeDriver", "_get_connection"),
    ],
)
async def test_every_driver_marks_the_opening_of_its_connection(monkeypatch, engine, driver, opens):
    if engine == "bigquery":
        cloud = ModuleType("google.cloud")
        cloud.bigquery = ModuleType("google.cloud.bigquery")
        monkeypatch.setitem(sys.modules, "google.cloud", cloud)
        monkeypatch.setitem(sys.modules, "google.cloud.bigquery", cloud.bigquery)

    def refused(*args: Any) -> Any:
        raise OperationalError("refused")

    module = importlib.import_module(f"fluid_build.output_ports.mcp.drivers.{engine}")
    cls = getattr(module, driver)
    unopened = cls.__new__(cls)
    monkeypatch.setattr(unopened, opens, refused, raising=False)
    with pytest.raises(OperationalError) as failed:
        unopened.execute(sql="SELECT 1")
    assert is_engine_failure("query_sql", failed.value)
