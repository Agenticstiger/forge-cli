# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The gate and the connection for live Snowflake tests outside ``tests/iac``.

A live test runs only when the operator opts in with ``FLUID_IAC_LIVE_SNOWFLAKE=1`` (the
switch the IaC live tests use, so one variable turns every live Snowflake test on), the
environment names an account and a user with a credential, and the connector is installed.
Otherwise it skips, with the reason, so CI and a laptop without an account stay green.

The connection is forge's own (``get_connection_params`` and ``SnowflakeConnection``): the
tests prove the code path ``fluid verify`` signs in with, not a second one.

Every object a test creates lives in a database named ``<prefix><hex>``, which the test
drops when it ends. The prefix is ``FLUID_LIVETEST_``, or ``FLUID_SNOWFLAKE_TEST_PREFIX``
when an account's owner wants test objects named another way.
"""

from __future__ import annotations

import os
import re
import secrets
from contextlib import contextmanager
from typing import Any, Iterator, Optional

_TRUE = {"1", "true", "yes", "on"}

#: The credential variables any of which lets forge sign in without a browser.
_CREDENTIALS = (
    "SNOWFLAKE_PASSWORD",
    "SNOWFLAKE_PRIVATE_KEY_PATH",
    "SNOWFLAKE_OAUTH_TOKEN",
    "SNOWFLAKE_WORKLOAD_IDENTITY_PROVIDER",
)

DEFAULT_PREFIX = "FLUID_LIVETEST_"
_PREFIX_RE = re.compile(r"[A-Z][A-Z0-9_]{0,40}")


def switch_is_on() -> bool:
    """Whether the operator opted in to live Snowflake tests (``FLUID_IAC_LIVE_SNOWFLAKE``)."""
    return os.environ.get("FLUID_IAC_LIVE_SNOWFLAKE", "").strip().lower() in _TRUE


def skip_reason() -> Optional[str]:
    """Why live Snowflake tests cannot run here, or ``None`` when they can."""
    if not switch_is_on():
        return "live Snowflake tests are opt-in: set FLUID_IAC_LIVE_SNOWFLAKE=1"
    missing = [name for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER") if not os.environ.get(name)]
    if missing:
        return f"missing Snowflake settings: {', '.join(missing)}"
    if not any(os.environ.get(name) for name in _CREDENTIALS):
        return f"no Snowflake credential set (one of {', '.join(_CREDENTIALS)})"
    try:
        import snowflake.connector  # noqa: F401
    except ImportError:
        return "snowflake-connector-python is not installed"
    return None


def name_prefix() -> str:
    """The prefix of every object a live test makes: ``FLUID_LIVETEST_``, or the operator's."""
    prefix = os.environ.get("FLUID_SNOWFLAKE_TEST_PREFIX", "").strip().upper() or DEFAULT_PREFIX
    if not _PREFIX_RE.fullmatch(prefix):
        raise ValueError(
            "FLUID_SNOWFLAKE_TEST_PREFIX must be an upper-case Snowflake name of at most 41 "
            "characters"
        )
    return prefix


def database_name() -> str:
    """A fresh database name: the prefix and six hex digits."""
    return f"{name_prefix()}{secrets.token_hex(3).upper()}"


@contextmanager
def connection() -> Iterator[Any]:
    """A ``SnowflakeConnection`` signed in as forge signs in, from the environment."""
    from fluid_build.providers.snowflake.connection import SnowflakeConnection
    from fluid_build.providers.snowflake.util.config import get_connection_params

    params = get_connection_params()
    with SnowflakeConnection(**params) as conn:
        yield conn


@contextmanager
def scratch_database() -> Iterator[tuple]:
    """``(connection, database)``: a new database, dropped when the block ends."""
    database = database_name()
    with connection() as conn:
        conn.execute(f"CREATE DATABASE {database}")
        try:
            yield conn, database
        finally:
            conn.execute(f"DROP DATABASE IF EXISTS {database}")


__all__ = [
    "DEFAULT_PREFIX",
    "connection",
    "database_name",
    "name_prefix",
    "scratch_database",
    "skip_reason",
    "switch_is_on",
]
