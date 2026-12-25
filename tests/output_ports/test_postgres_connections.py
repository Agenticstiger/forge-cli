# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A PostgreSQL output port reads through a few connections: calls run side by side, a call
that finds none free is told to try again, and each connection is checked before it is used."""

from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Callable, Iterator, List, Optional

import pytest

from fluid_build.output_ports.mcp._circuit import EngineBusy, is_engine_failure
from fluid_build.output_ports.mcp.drivers import _postgres_connections as pool
from fluid_build.output_ports.mcp.drivers import postgres
from fluid_build.output_ports.mcp.query_compiler import RowFilterUnavailable

from ._fixtures import make_expose

pytestmark = pytest.mark.unit

_LOCATION = {"database": "library", "schema": "public", "table": "loans"}
_BINDING = {"platform": "postgres", "format": "postgres_table", "location": _LOCATION}


class OperationalError(Exception):
    """psycopg's: a server that refuses while connecting gives no SQLSTATE."""

    sqlstate: Optional[str] = None


class _Server:
    """What ``psycopg.connect`` reaches: ``places`` connections, and ``run`` for a statement."""

    def __init__(self, places: int = 100, role: Any = (False, [])) -> None:
        self.places, self.role = places, role
        self.connections: List[Any] = []
        self.statements: List[str] = []
        self.run: Callable[[str], None] = lambda statement: None
        self.connecting: Callable[[], None] = lambda: None
        self.refused = threading.Semaphore(0)

    @property
    def open(self) -> List[Any]:
        return [connection for connection in self.connections if not connection.closed]

    def connect(self, **_options: Any) -> Any:
        self.connecting()
        if len(self.open) >= self.places:
            self.refused.release()
            raise OperationalError("connection failed: FATAL:  sorry, too many clients already")
        self.connections.append(_Connection(self))
        return self.connections[-1]


class _Connection:
    def __init__(self, server: _Server) -> None:
        self.server, self.closed, self.checked, self.busy = server, False, 0, 0

    def close(self) -> None:
        self.closed = True

    @contextmanager
    def transaction(self, *, force_rollback: bool) -> Iterator[None]:
        self.busy += 1
        assert self.busy == 1, "two transactions on one connection"
        try:
            yield
        finally:
            self.busy -= 1

    @contextmanager
    def cursor(self) -> Iterator[Any]:
        yield SimpleNamespace(
            execute=self.execute, description=[("n",)], fetchall=lambda: [self.server.role]
        )

    def execute(self, statement: str, *_bound: Any) -> None:
        if statement == postgres._PRIVILEGE_QUERY:
            self.checked += 1
        elif not statement.startswith("SET "):
            assert self.checked == 1, "read before the role was checked"
            self.server.run(statement)
        self.server.statements.append(statement)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    made = _Server()
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=made.connect))
    return made


def _driver(**policy: Any) -> postgres.PostgresDriver:
    expose = make_expose(binding=_BINDING, columns=[{"name": "n", "type": "INTEGER"}])
    if policy:
        expose["policy"] = {"authz": policy}
    return postgres.PostgresDriver(expose=expose, contract={"exposes": [expose]})


def _read(driver: postgres.PostgresDriver) -> Any:
    return driver.execute(sql="SELECT n FROM loans").columns


def test_calls_run_side_by_side(server: _Server) -> None:
    both = threading.Barrier(2, timeout=10)  # broken unless two statements run at once
    server.run = lambda _statement: both.wait()
    driver = _driver()
    with ThreadPoolExecutor(2) as threads:
        assert list(threads.map(lambda _n: _read(driver), range(2))) == [("n",)] * 2
    assert [connection.checked for connection in server.connections] == [1, 1]


def test_two_connections_stay_open_when_nothing_reads(server: _Server) -> None:
    together = threading.Barrier(6, timeout=10)
    server.run = lambda _statement: together.wait()
    driver = _driver()
    with ThreadPoolExecutor(6) as threads:
        list(threads.map(lambda _n: _read(driver), range(6)))
    assert len(server.connections) == 6 and len(server.open) == 2
    server.run = lambda _statement: None
    assert _read(driver) == ("n",) and len(server.connections) == 6
    driver.close()
    assert server.open == [] and driver._connections.open == 0


@contextmanager
def _held(server: _Server, driver: postgres.PostgresDriver, calls: int) -> Iterator[None]:
    """``calls`` statements that run until the block is left."""
    running, release = threading.Semaphore(0), threading.Event()

    def hold(_statement: str) -> None:
        running.release()
        assert release.wait(timeout=10)

    server.run = hold
    with ThreadPoolExecutor(calls) as threads:
        held = [threads.submit(_read, driver) for _ in range(calls)]
        try:
            for _ in held:
                assert running.acquire(timeout=10)
            server.run = lambda _statement: None
            yield
        finally:
            release.set()
        assert [call.result() for call in held] == [("n",)] * calls


def test_a_call_that_finds_none_free_is_told_so(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool, "MAX_CONNECTIONS", 2)
    monkeypatch.setattr(pool, "BUSY_SECONDS", 0.05)
    driver = _driver()
    with _held(server, driver, 2):
        reads = (lambda: _read(driver), lambda: driver.sample(limit=1))
        for read in (*reads, driver.physical_column_types):
            with pytest.raises(EngineBusy, match="Try again") as busy:
                read()
            assert not is_engine_failure(busy.value)
        assert driver.health_check()["status"] == "degraded"
    assert _read(driver) == ("n",) and len(server.connections) == 2


def test_a_call_waits_for_a_connection_that_comes_free(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool, "MAX_CONNECTIONS", 1)
    driver = _driver()
    with ThreadPoolExecutor(1) as threads:
        with _held(server, driver, 1):
            waiting = threads.submit(_read, driver)
        assert waiting.result(timeout=10) == ("n",)
    assert len(server.connections) == 1


def test_a_connect_that_hangs_holds_up_nobody_else(server: _Server) -> None:
    driver = _driver()
    assert _read(driver) == ("n",)
    connecting, answer = threading.Event(), threading.Event()

    def hang() -> None:
        connecting.set()
        assert answer.wait(timeout=10)

    server.connecting = hang
    with ThreadPoolExecutor(1) as threads:
        with _held(server, driver, 1):
            hanging = threads.submit(_read, driver)
            assert connecting.wait(timeout=10)
        assert _read(driver) == ("n",)  # on the first connection, free again
        answer.set()
        assert hanging.result(timeout=10) == ("n",)


def test_a_server_with_fewer_places_serves_every_call(server: _Server) -> None:
    server.places = 2
    driver = _driver()
    with ThreadPoolExecutor(6) as threads:
        with _held(server, driver, 2):
            waiting = [threads.submit(_read, driver) for _ in range(6)]
            assert server.refused.acquire(timeout=10)  # and the call goes on waiting
        assert [call.result(timeout=10) for call in waiting] == [("n",)] * 6
    assert len(server.connections) == len(server.open) == 2


def test_a_free_place_is_taken_while_a_refused_call_waits(server: _Server) -> None:
    """The refused call may not open a connection while another is open, the next one may."""
    driver = _driver()
    connections = driver._connections
    lent = [connections._take() for _ in range(pool.MAX_CONNECTIONS - 1)]
    server.places = len(lent)
    with ThreadPoolExecutor(2) as threads:
        refused = threads.submit(_read, driver)
        assert server.refused.acquire(timeout=10)
        server.places = 100
        lent.append(connections._take())  # the last place
        full = threads.submit(_read, driver)
        while connections._waiting < 2:
            time.sleep(0.001)
        started = time.monotonic()
        dead = lent.pop()
        dead.close()
        connections._give_back(dead)
        assert full.result(timeout=5) == refused.result(timeout=5) == ("n",)
        assert time.monotonic() - started < 5
    for connection in lent:
        connections._give_back(connection)


def test_a_connection_that_comes_free_as_the_wait_ends_is_taken(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pool, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(pool, "BUSY_SECONDS", 0.05)
    connections = _driver()._connections
    lent = connections._take()

    def too_late(_seconds: float) -> bool:
        connections._lent.clear()
        connections._idle.append(lent)
        time.sleep(0.06)
        return False

    monkeypatch.setattr(connections._changed, "wait", too_late)
    assert connections._take() is lent


@pytest.mark.parametrize("known_by", ["text", "sqlstate"])
def test_a_server_that_has_no_place_at_all_is_the_engines_failure(
    server: _Server, known_by: str
) -> None:
    if known_by == "sqlstate":

        def refuse() -> None:
            error = OperationalError("zu viele Verbindungen")
            error.sqlstate = "53300"
            raise error

        server.connecting = refuse
    server.places = 0
    with pytest.raises(OperationalError) as refused:
        _read(_driver())
    assert is_engine_failure(refused.value)


def test_a_refused_role_is_refused_on_every_connection(server: _Server) -> None:
    server.role = (True, [])
    driver = _driver(rowFilters=[{"principal": "group:readers", "where": "n > 0"}])
    for _ in range(2):
        with pytest.raises(RowFilterUnavailable, match="superuser"):
            _read(driver)
    assert len(server.connections) == 2 and server.open == []


def test_a_connection_left_in_a_transaction_is_not_lent_again(server: _Server) -> None:
    driver = _driver()
    assert _read(driver) == ("n",)
    server.connections[0].info = SimpleNamespace(transaction_status=2)
    assert _read(driver) == ("n",)
    assert server.connections[0].closed and _read(driver) == ("n",)
    assert len(server.connections) == 2


def test_what_no_caller_gives_a_timeout_has_the_servers(server: _Server) -> None:
    driver = _driver()
    driver.sample(limit=1)
    assert not [s for s in server.statements if "statement_timeout" in s]
    driver.statement_timeout_seconds = 60.0
    server.statements.clear()
    driver.sample(limit=1)
    driver.physical_column_types()
    assert server.statements.count("SET LOCAL statement_timeout = 60000") == 2
