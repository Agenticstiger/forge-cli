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
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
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
from fluid_build.output_ports.mcp.drivers import base as drivers_base  # noqa: E402
from fluid_build.output_ports.mcp.query_compiler import (  # noqa: E402
    QueryValidationError,
    RowFilterIdentityMissing,
    RowFilterUnavailable,
)

from ._fixtures import make_expose, write_customer_csv  # noqa: E402

pytestmark = pytest.mark.asyncio

THRESHOLD = 2

POSTGRES = {
    "platform": "postgres",
    "format": "postgres_table",
    "location": {"database": "gym", "schema": "public", "table": "visits"},
}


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


def _bad_gateway() -> Exception:
    exc = _with_status(502)
    exc.errors = [{"reason": "badGateway"}]
    return exc


class InternalServerError(Exception):
    """google-api-core's 500, which google-cloud-bigquery raises for a job that failed for a
    reason it has no status for. snowflake-connector has a class of the same name."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.code = 500
        self.errors = [{"reason": reason}]


class RetryError(Exception):
    """google-api-core's, raised with the last error once its retries are used up."""

    def __init__(self, cause: Any) -> None:
        super().__init__("retries used up")
        self.cause = cause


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
    """The ``error`` of each call's result, or ``None`` for a call that was served. An answer that
    is not JSON is a refusal of the MCP SDK, which may check the arguments against the tool's
    schema before the port sees them: its text."""
    seen: List[Any] = []
    async with open_inmemory_session(
        server.server, **self_attesting_client_kwargs("circuit", "1.0.0", model="circuit-driver")
    ) as client:
        for call in calls:
            tool, arguments = call if isinstance(call, tuple) else (call, {})
            result = await client.call_tool(tool, arguments)
            text = "".join(getattr(b, "text", "") for b in result.content)
            try:
                seen.append(json.loads(text).get("error"))
            except json.JSONDecodeError:
                seen.append(text)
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
        _bad_gateway(),
        _with_status(503),
        _with_status(500, botocore=True),
        InternalServerError("backendError"),
        RetryError(_with_status(503)),
    ],
    ids=[
        "reset",
        "psycopg",
        "snowflake",
        "08006",
        "shutdown",
        "google-502",
        "google-503",
        "botocore-500",
        "bigquery-backend",
        "google-retries",
    ],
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
        InternalServerError("timeout"),
        InternalServerError("attributeError"),
        RetryError(_with_status(504)),
        RetryError(None),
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


@pytest.mark.parametrize("tool", ["sample", "query"])
async def test_a_limit_json_reads_as_infinity_is_clamped(server, tool):
    """``1e999`` is valid JSON and ``int()`` of it raises ``OverflowError``."""
    limit = {"limit": float("inf")}
    arguments = limit if tool == "sample" else {**limit, "measures": ["no_such_measure"]}
    errors = await _errors(server, *[(tool, arguments)] * 3)
    assert not any("OverflowError" in str(error) for error in errors)
    assert not server.state._circuit._failures


async def test_an_error_of_the_gateway_in_sample_does_not_count(server, monkeypatch):
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise KeyError("column")

    monkeypatch.setattr(drivers_base, "declared_result_columns", broken)
    assert await _errors(server, *["sample"] * 3) == ["KeyError"] * 3
    assert not server.state._circuit._failures


async def test_bad_input_never_trips_it(server):
    bad = ("query", {"measures": ["no_such_measure"]})
    assert "CircuitOpen" not in await _errors(server, bad, bad, bad, "no_such_tool", "sample")
    assert not server.state._circuit._failures


@pytest.mark.parametrize(
    ("exc", "counted"), [(DataError("filter"), 0), (TimeoutError(), 0), (_with_state("08006"), 1)]
)
async def test_one_principals_row_filter_does_not_trip_it_for_the_others(
    server, monkeypatch, exc, counted
):
    """The filter is part of that principal's ``sample``, so an engine that refuses it fails
    that caller alone; a lost connection still counts."""
    _failing(server, monkeypatch, exc)
    monkeypatch.setattr(drivers_base, "row_filter_predicate", lambda *a, **k: "customer_id = 5")
    assert await _errors(server, "sample") == [type(exc).__name__]
    assert len(server.state._circuit._failures) == counted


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


async def test_a_busy_engine_opens_no_breaker_and_tells_the_caller_to_try_again(
    server, monkeypatch
):
    from fluid_build.output_ports.mcp._circuit import EngineBusy

    busy = EngineBusy("The database is busy. Try again in a moment.")
    _failing(server, monkeypatch, busy)
    assert await _errors(server, *["sample"] * (THRESHOLD + 1)) == ["EngineBusy"] * (THRESHOLD + 1)
    assert not server.state._circuit._failures
    _failing(server, monkeypatch, busy)  # the first session closed its driver
    async with open_inmemory_session(
        server.server, **self_attesting_client_kwargs("circuit", "1.0.0", model="circuit-driver")
    ) as client:
        result = await client.call_tool("sample", {})
    assert "Try again in a moment" in result.content[0].text


async def test_the_trip_is_logged(server, monkeypatch, caplog):
    _failing(server, monkeypatch, DatabaseError("denied"))
    await _errors(server, "sample", "sample")
    assert [r for r in caplog.records if "output_port_circuit_tripped" in r.getMessage()]


async def test_a_row_filter_error_counts_only_when_the_engine_caused_it():
    unread = RowFilterUnavailable("types")
    unread.__cause__ = _with_state("08006")
    malformed = RowFilterUnavailable("filter")
    malformed.__cause__ = ValueError("predicate")
    assert is_engine_failure(unread)
    for refused in (malformed, RowFilterIdentityMissing("who"), QueryValidationError("limit")):
        assert not is_engine_failure(refused)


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
    if engine == "postgres":
        unopened._connections = module.Connections(lambda: unopened._get_connection())
    monkeypatch.setattr(unopened, opens, refused, raising=False)
    with pytest.raises(OperationalError) as failed:
        unopened.execute(sql="SELECT 1")
    assert is_engine_failure(failed.value)


async def test_duckdb_marks_the_connection_an_as_of_query_opens(monkeypatch):
    """Such a query names the other expose's table before it runs, which opens the connection."""
    from fluid_build.output_ports.mcp.drivers.duckdb import DuckDBDriver

    def refused() -> Any:
        raise OperationalError("no such file")

    expose = make_expose()
    driver = DuckDBDriver.__new__(DuckDBDriver)
    driver.expose, driver._related_refused = expose, {}
    monkeypatch.setattr(driver, "_get_connection", refused)
    with pytest.raises(OperationalError) as failed:
        driver.related_table_reference(expose)
    assert is_engine_failure(failed.value)


async def test_postgres_runs_one_request_at_a_time_on_each_connection():
    """psycopg fails two transactions that overlap on one connection, and ``sample``'s errors
    count, so overlapping calls opened the breaker with the engine healthy."""
    from fluid_build.output_ports.mcp.drivers.postgres import PostgresDriver

    overlapped: List[int] = []

    class Connection:
        closed = False

        def __init__(self) -> None:
            self.open_now: List[int] = []

        def close(self) -> None:
            self.closed = True

        @contextmanager
        def transaction(self, *, force_rollback: bool) -> Any:
            self.open_now.append(1)
            overlapped.append(len(self.open_now))
            try:
                yield
            finally:
                self.open_now.pop()

        @contextmanager
        def cursor(self) -> Any:
            yield SimpleNamespace(
                execute=lambda *args: time.sleep(0.002), description=[("n",)], fetchall=list
            )

    driver = PostgresDriver(expose=make_expose(binding=POSTGRES), contract={})
    driver._get_connection = Connection
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _n: driver.execute(sql="SELECT 1"), range(24)))
    assert len(overlapped) == 24 and max(overlapped) == 1


async def test_postgres_opens_a_new_connection_after_it_lost_one(monkeypatch):
    """psycopg never reopens a connection the server dropped: kept, it failed every later
    call, and the breaker opened again after each cooldown until the gateway restarted."""
    from fluid_build.output_ports.mcp.drivers import postgres

    opened: List[Any] = []

    class Connection:
        """Loses the server on its first request when it is the first one opened."""

        def __init__(self) -> None:
            self.closed, self.role_checks, self.loses = False, 0, not opened
            opened.append(self)

        def close(self) -> None:
            self.closed = True

        @contextmanager
        def transaction(self, *, force_rollback: bool) -> Any:
            yield

        @contextmanager
        def cursor(self) -> Any:
            yield SimpleNamespace(
                execute=self.execute, description=[("n",)], fetchall=lambda: [(False, [])]
            )

        def execute(self, sql: str, *args: Any) -> None:
            if self.closed:
                raise _with_state(None)  # "the connection is closed"
            if sql == postgres._PRIVILEGE_QUERY:
                self.role_checks += 1
            elif self.loses:
                self.closed = True
                raise _with_state("57P01")

    psycopg = SimpleNamespace(connect=lambda **options: Connection())
    monkeypatch.setitem(sys.modules, "psycopg", psycopg)
    driver = postgres.PostgresDriver(expose=make_expose(binding=POSTGRES), contract={})
    with pytest.raises(OperationalError) as lost:
        driver.execute(sql="SELECT 1")
    assert is_engine_failure(lost.value)
    with ThreadPoolExecutor(8) as pool:
        served = list(pool.map(lambda _n: driver.execute(sql="SELECT 1"), range(8)))
    assert all(result.columns == ("n",) for result in served)
    assert len(opened) > 1 and {connection.role_checks for connection in opened} == {1}
