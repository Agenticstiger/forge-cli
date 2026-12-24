# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The connections one PostgreSQL output port reads through.

One statement runs on a connection at a time, so calls that run side by side need one each. A
few are opened when they are needed and kept for the next call. ``psycopg_pool`` connects in a
background worker: a refused login or a refused role is logged there and tried again, and the
caller sees only a ``PoolTimeout``, which counts as a lost connection. Here the call that connects
gets the reason.
"""

from __future__ import annotations

import contextlib
import re
import threading
import time
from typing import Any, Callable, Dict, Iterator, List

from .._circuit import EngineBusy, engine_work

#: The most connections at once: as many calls as the gateway runs side by side by default. A
#: call whose client has gone runs on in its thread and keeps its connection, so the limit is on
#: connections and not on calls.
MAX_CONNECTIONS = 8
#: How many connections stay open when nothing reads.
KEPT_IDLE = 2
#: How long a call waits for a connection when all are in use.
BUSY_SECONDS = 10.0

_BUSY = (
    "The database is busy: every connection this gateway may open to it is in use. "
    "Try again in a moment."
)
#: The server has no place for one more connection, or the role or the database has none.
_TOO_MANY = "53300"
#: The same for a server that refuses while connecting: psycopg has no SQLSTATE then, only the
#: server's text (PostgreSQL's, then PgBouncer's), in English unless its ``lc_messages`` says
#: otherwise.
_TOO_MANY_TEXT = re.compile(
    r"too many clients already|too many connections for (?:role|database)"
    r"|remaining connection slots are reserved|no more connections allowed"
)


class Connections:
    """Connections made by ``open_one`` and lent to one call at a time."""

    def __init__(self, open_one: Callable[[], Any]) -> None:
        self._open_one = open_one
        # Every change wakes every call that waits: one the server refused may not open a
        # connection, so a notice that reached it alone would be lost on the others.
        self._idle: List[Any] = []
        self._lent: Dict[int, Any] = {}
        self._opening = 0
        self._waiting = 0
        self._changed = threading.Condition()

    @property
    def open(self) -> int:
        """How many are open or being opened."""
        return len(self._idle) + len(self._lent) + self._opening

    @contextlib.contextmanager
    def lend(self) -> Iterator[Any]:
        """A connection for one call. Raises :class:`EngineBusy` when none is free in time."""
        connection = self._take()
        try:
            yield connection
        finally:
            self._give_back(connection)

    def close(self) -> None:
        """Close every connection, the ones in use too. The next call opens a new one."""
        with self._changed:
            connections = [*self._idle, *self._lent.values()]
            self._idle.clear()
            self._lent.clear()
            self._changed.notify_all()
        for connection in connections:
            _close(connection)

    def _take(self) -> Any:
        deadline = time.monotonic() + BUSY_SECONDS
        refused = False  # one more connection, by the server
        while True:
            with self._changed:
                while self._idle:
                    connection = self._idle.pop()
                    if not connection.closed:  # psycopg closes one the server dropped
                        self._lent[id(connection)] = connection
                        return connection
                if self.open < MAX_CONNECTIONS and not (refused and self.open):
                    self._opening += 1
                else:
                    self._wait(deadline)
                    continue
            # Outside the lock: a host that does not answer holds up this call alone.
            try:
                with engine_work():
                    connection = self._open_one()
            except BaseException as exc:
                with self._changed:
                    self._opening -= 1
                    self._changed.notify_all()
                    refused = self.open > 0 and _is_one_too_many(exc)
                if not refused:
                    raise
            else:
                with self._changed:
                    self._opening -= 1
                    self._lent[id(connection)] = connection
                return connection

    def _wait(self, deadline: float) -> None:
        """Until something changed. The caller looks for a free connection once more after the
        deadline: one may have come free, and its only notice gone to this call, just then."""
        left = deadline - time.monotonic()
        if left <= 0:
            raise EngineBusy(_BUSY)
        self._waiting += 1
        try:
            self._changed.wait(left)
        finally:
            self._waiting -= 1

    def _give_back(self, connection: Any) -> None:
        spare: List[Any] = []
        with self._changed:
            # Not among the lent ones: closed by :meth:`close` while it was in use.
            if self._lent.pop(id(connection), None) is not None and not connection.closed:
                if _in_a_transaction(connection):
                    spare.append(connection)
                else:
                    self._idle.append(connection)
                    if len(self._idle) > KEPT_IDLE + self._waiting:
                        spare.append(self._idle.pop(0))
            self._changed.notify_all()
        for left_over in spare:
            _close(left_over)


def _is_one_too_many(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == _TOO_MANY or (
        _TOO_MANY_TEXT.search(str(exc)) is not None
    )


def _in_a_transaction(connection: Any) -> bool:
    """Whether a call left its transaction open, or in an unknown state."""
    status = getattr(getattr(connection, "info", None), "transaction_status", 0)
    return isinstance(status, int) and status != 0


def _close(connection: Any) -> None:
    with contextlib.suppress(Exception):
        connection.close()
