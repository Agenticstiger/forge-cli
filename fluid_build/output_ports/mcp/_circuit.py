# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Circuit breaker for the MCP output-port server.

Physically extracted from ``server.py``. ``server.py`` re-imports
:class:`_CircuitBreaker` so existing
``from fluid_build.output_ports.mcp.server import _CircuitBreaker``
imports (e.g. tests/output_ports/test_pii_audit_circuit_token.py)
keep resolving unchanged.

In-process, single-replica. See the :class:`_CircuitBreaker` docstring
for the borrow-before-build rationale.
"""

from __future__ import annotations

import collections
import contextlib
import os
import time
from dataclasses import dataclass, field
from typing import Deque, Iterator, Optional

# Circuit breaker: when a driver fails ``threshold`` times within
# ``window_seconds``, subsequent calls fast-fail with a
# ``CircuitOpen`` envelope for ``cooldown_seconds`` instead of
# hitting the engine. Prevents a downstream outage from cascading
# into per-call timeouts that pin event-loop slots.
DEFAULT_CIRCUIT_THRESHOLD = int(os.environ.get("FLUID_MCP_CIRCUIT_THRESHOLD", "5"))
DEFAULT_CIRCUIT_WINDOW_SECONDS = float(os.environ.get("FLUID_MCP_CIRCUIT_WINDOW_SECONDS", "60"))
DEFAULT_CIRCUIT_COOLDOWN_SECONDS = float(os.environ.get("FLUID_MCP_CIRCUIT_COOLDOWN_SECONDS", "30"))


@dataclass
class _CircuitBreaker:
    """Sliding-window failure counter that trips into ``open`` for
    ``cooldown_seconds`` once ``threshold`` failures land within
    ``window_seconds``. Half-open behaviour is implicit: the first
    call after cooldown is allowed; if it fails, the circuit
    re-opens.

    In-process (single-replica). A cross-replica, Redis-backed variant
    was removed as speculative — no deployment ran multiple gateway
    replicas, so the fleet-wide coordination it provided had no
    consumer. Re-add a shared backend only when that topology is real.

    Borrow-before-build: surveyed ``pybreaker`` (de-facto Python
    circuit breaker) and ``tenacity``. We keep this hand-rolled breaker
    because it is a dependency-free ~1-deque-plus-timestamp counter;
    adopt ``pybreaker`` if the breaker ever needs richer state.
    """

    threshold: int = DEFAULT_CIRCUIT_THRESHOLD
    window_seconds: float = DEFAULT_CIRCUIT_WINDOW_SECONDS
    cooldown_seconds: float = DEFAULT_CIRCUIT_COOLDOWN_SECONDS
    _failures: Deque[float] = field(default_factory=collections.deque)
    _opened_at: Optional[float] = None

    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if time.monotonic() - self._opened_at < self.cooldown_seconds:
            return True
        # Cooldown elapsed → reset to closed (half-open semantics).
        self._opened_at = None
        self._failures.clear()
        return False

    def record_failure(self) -> bool:
        """Append a failure timestamp; returns True if the circuit
        just tripped from this failure."""
        now = time.monotonic()
        cutoff = now - self.window_seconds
        while self._failures and self._failures[0] < cutoff:
            self._failures.popleft()
        self._failures.append(now)
        tripped = self._opened_at is None and len(self._failures) >= self.threshold
        if tripped:
            self._opened_at = now
        return tripped

    def record_success(self) -> None:
        # Successful call partially heals the breaker — clear the
        # most recent failure so a flaky engine doesn't permanently
        # accumulate towards the threshold.
        if self._failures:
            self._failures.pop()


class EngineBusy(RuntimeError):
    """The engine works, and has no connection free for this call. Its message goes to the
    caller as it is, so it names nothing of the binding. Never counts towards the breaker."""


#: Set on an error that is the engine's whatever its class (:func:`engine_work`).
_ENGINES_OWN = "_fluid_engines_own"

#: Classes that say the connection was lost, by name, since each client has its own: the
#: standard library, requests and botocore (``ConnectionError``), and snowflake-connector's
#: classes for a 500, 502 and 503.
_CONNECTION_LOST = frozenset(
    {
        "ConnectionError",
        "ConnectionClosedError",
        "InternalServerError",
        "BadGatewayError",
        "ServiceUnavailableError",
    }
)

#: The reasons BigQuery gives for a failure of its own. Its client maps every reason it does
#: not know to a 500, a job stopped at the statement's time limit among them.
_BIGQUERY_FAILED = frozenset(
    {"backendError", "internalError", "jobBackendError", "jobInternalError"}
)

#: The service failed. Not 501, which refuses the statement, nor 504, which is a timeout.
_SERVER_FAILED = frozenset({500, 502, 503})

#: PostgreSQL: the server is shutting down, crashed, or cannot take a connection yet.
_SERVER_GONE = frozenset({"57P01", "57P02", "57P03"})


@contextlib.contextmanager
def engine_work() -> Iterator[None]:
    """Mark an error raised inside as the engine's: work no caller had a part in.

    Opening the connection, and the statement ``sample`` runs without a row filter. The
    class alone does not say so: a DuckDB statement out of memory and a refused PostgreSQL
    connection are both ``OperationalError``.
    """
    try:
        yield
    except Exception as exc:
        with contextlib.suppress(Exception):  # a class that takes no attribute
            setattr(exc, _ENGINES_OWN, True)
        raise


def _http_status(exc: BaseException) -> Optional[int]:
    """The status of a google-api-core (``code``) or a botocore (``response``) error."""
    code = getattr(exc, "code", None)
    if code is None:
        response = getattr(exc, "response", None)
        metadata = response.get("ResponseMetadata") if isinstance(response, dict) else None
        code = metadata.get("HTTPStatusCode") if isinstance(metadata, dict) else None
    return code if isinstance(code, int) else None


def _bigquery_reason(exc: BaseException) -> Optional[str]:
    errors = getattr(exc, "errors", None)
    first = errors[0] if isinstance(errors, (list, tuple)) and errors else None
    return first.get("reason") if isinstance(first, dict) else None


def _connection_lost(exc: BaseException) -> bool:
    """Whether a running statement ended because the engine went away, and not because of
    the statement: neither its timeout nor the memory it used counts."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if "RetryError" in names:  # google-api-core gave up: its last error says why
        cause = getattr(exc, "cause", None)
        return isinstance(cause, Exception) and _connection_lost(cause)
    status = _http_status(exc)
    if status is not None:  # before the class: google-api-core names its 500 like a lost service
        reason = _bigquery_reason(exc) if status == 500 else None
        return status in _SERVER_FAILED and reason in _BIGQUERY_FAILED | {None}
    if names & _CONNECTION_LOST:
        return True
    if "OperationalError" not in names or not hasattr(exc, "sqlstate"):
        return False
    # psycopg and snowflake-connector: no SQLSTATE came back when the connection broke.
    state = exc.sqlstate
    return state in (None, "", "n/a") or str(state)[:2] == "08" or state in _SERVER_GONE


def is_engine_failure(exc: BaseException) -> bool:
    """Whether ``exc``, raised by a tool, counts towards opening the breaker.

    Every client of a gateway shares the breaker, so an error one caller can cause alone
    does not count: a refused input, a missing identity, a row filter that cannot be
    applied, an engine that is busy with other calls, an error of the gateway itself. What
    counts is an error of the engine's own work (:func:`engine_work`), a timeout included, and,
    while the values or the statement of a caller run (``query``, ``query_sql``), a lost
    connection or a failed service.
    """
    from .query_compiler import RowFilterUnavailable

    if isinstance(exc, RowFilterUnavailable):
        # Raised for a malformed filter, and for a catalog read the engine failed.
        if exc.__cause__ is None:
            return False
        exc = exc.__cause__
    if isinstance(exc, EngineBusy):
        return False
    return hasattr(exc, _ENGINES_OWN) or _connection_lost(exc)
