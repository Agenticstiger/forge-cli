# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Calls side by side, statement timeouts and reserved names on a real PostgreSQL.

``test_postgres_connections.py`` covers the same with a stand-in. It skips unless
``FLUID_TEST_POSTGRES_DSN`` names a server whose user may create roles and tables; the CI job that
starts one runs it (``_live_postgres.py``)."""

from __future__ import annotations

import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator

import pytest

from ._live_postgres import live_postgres

pytestmark = pytest.mark.integration

_DSN, psycopg = live_postgres()

from psycopg import sql as pgsql  # noqa: E402
from psycopg.conninfo import conninfo_to_dict  # noqa: E402

from fluid_build.output_ports.mcp.drivers.postgres import PostgresDriver  # noqa: E402
from fluid_build.output_ports.mcp.query_compiler import (  # noqa: E402
    _POSTGRES_RESERVED,
    compile_semantic_query,
)

_TAG = secrets.token_hex(4)
_ROLE, _TABLE, _HELD = f"fluid_sbs_{_TAG}", f"loans_{_TAG}", f"held_{_TAG}"
_PASSWORD = secrets.token_hex(12)


@pytest.fixture(scope="module")
def admin() -> Iterator[Any]:
    """An admin connection, with a table and a role that may open two connections."""
    connection = psycopg.connect(_DSN, autocommit=True)
    role, table = pgsql.Identifier(_ROLE), pgsql.Identifier("public", _TABLE)
    held = pgsql.Identifier("public", _HELD)
    try:
        connection.execute(
            pgsql.SQL("CREATE ROLE {} LOGIN CONNECTION LIMIT 2 PASSWORD {}").format(
                role, pgsql.Literal(_PASSWORD)
            )
        )
        connection.execute(
            pgsql.SQL('CREATE TABLE {} ("order" integer, "user" text, branch text)').format(table)
        )
        connection.execute(
            pgsql.SQL(
                "INSERT INTO {} VALUES (1, 'ada', 'n'), (2, 'ada', 'n'), (3, 'bo', 'n')"
            ).format(table)
        )
        connection.execute(pgsql.SQL("CREATE TABLE {} (n integer)").format(held))
        connection.execute(pgsql.SQL("GRANT SELECT ON {} TO {}").format(table, role))
        yield connection
    finally:
        connection.execute(pgsql.SQL("DROP TABLE IF EXISTS {}, {}").format(table, held))
        connection.execute(pgsql.SQL("DROP ROLE IF EXISTS {}").format(role))
        connection.close()


def _expose(database: str) -> Dict[str, Any]:
    columns = [("order", "integer"), ("user", "string"), ("branch", "string")]
    return {
        "exposeId": "loans",
        "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
        "binding": {
            "platform": "postgres",
            "format": "postgres_table",
            "location": {"database": database, "schema": "public", "table": _TABLE},
        },
        "semantics": {"measures": [{"name": "last", "agg": "max", "expr": "order"}]},
        "policy": {
            "authz": {
                "columnRestrictions": [{"principal": "*", "columns": ["branch"], "access": "deny"}]
            }
        },
    }


@pytest.fixture
def driver(admin: Any) -> Iterator[Callable[..., PostgresDriver]]:
    made = []

    def make(**options: Any) -> PostgresDriver:
        server = conninfo_to_dict(_DSN)
        options = {**{k: server[k] for k in ("host", "port", "dbname") if k in server}, **options}
        expose = _expose(options.get("dbname", "postgres"))
        made.append(
            PostgresDriver(
                expose=expose, contract={"exposes": [expose]}, connection_options=options
            )
        )
        return made[-1]

    yield make
    for each in made:
        each.close()


def _admin_options() -> Dict[str, Any]:
    server = conninfo_to_dict(_DSN)
    return {key: server[key] for key in ("user", "password") if key in server}


@contextmanager
def _slow() -> Iterator[str]:
    """A statement that waits for a lock until the block is left. The driver refuses
    ``pg_sleep``."""
    held = pgsql.Identifier("public", _HELD)
    with psycopg.connect(_DSN) as holder:
        holder.execute(pgsql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(held))
        yield f'SELECT count(*) FROM "public"."{_HELD}"'


def _waiting(admin: Any) -> int:
    """How many statements wait for the lock."""
    return admin.execute(
        "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = %s::regclass",
        (f"public.{_HELD}",),
    ).fetchone()[0]


def test_a_sample_answers_while_slow_statements_run(admin: Any, driver: Any) -> None:
    port = driver(**_admin_options())
    with ThreadPoolExecutor(4) as threads:
        with _slow() as statement:
            slow = [
                threads.submit(port.execute, sql=statement, timeout_seconds=30) for _ in range(4)
            ]
            until = time.monotonic() + 10
            while _waiting(admin) < 4:
                assert time.monotonic() < until, "the slow statements did not start"
                time.sleep(0.05)
            assert len(port.sample(limit=10).rows) == 3
            assert _waiting(admin) == 4
        assert all(call.result(timeout=30).rows == ({"count": 0},) for call in slow)


def test_a_role_with_two_connections_serves_every_call(driver: Any) -> None:
    port = driver(user=_ROLE, password=_PASSWORD)
    with ThreadPoolExecutor(8) as threads:
        answers = list(threads.map(lambda _n: len(port.sample(limit=10).rows), range(24)))
    assert answers == [3] * 24


def test_a_statement_ends_at_its_timeout(admin: Any, driver: Any) -> None:
    port = driver(**_admin_options())
    with _slow() as statement, pytest.raises(psycopg.errors.QueryCanceled):
        port.execute(sql=statement, timeout_seconds=0.2)
    assert len(port.sample(limit=10).rows) == 3


def test_reserved_names_are_columns(driver: Any) -> None:
    """``user`` is the current role on PostgreSQL when it stands bare."""
    port = driver(user=_ROLE, password=_PASSWORD)
    compiled = compile_semantic_query(
        expose=port.expose,
        measure="last",
        dimensions=["user"],
        filters={"user": "ada"},
        limit=10,
        table_reference=port.descriptor().table_reference,
        dialect="postgres",
        restricted_columns=port.restricted_columns,
    )
    assert port.query(compiled=compiled).rows == ({"user": "ada", "last": 2},)


def test_the_list_of_reserved_words_is_the_servers(admin: Any) -> None:
    rows = admin.execute("SELECT word FROM pg_get_keywords() WHERE catcode IN ('R', 'T')")
    missing = {word for (word,) in rows.fetchall()} - _POSTGRES_RESERVED
    # One word is left out of the list: an option of VACUUM and COPY.
    assert len(missing) <= 1, missing
