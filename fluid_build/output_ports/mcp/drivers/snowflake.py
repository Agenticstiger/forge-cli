# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake driver for the consumer MCP output-port server.

Phase-1 identity model:

* Username + password OR private-key authentication, resolved
  through ``snowflake.connector.connect`` reading from environment
  variables (``SNOWFLAKE_ACCOUNT``, ``SNOWFLAKE_USER``,
  ``SNOWFLAKE_PASSWORD``, ``SNOWFLAKE_PRIVATE_KEY_PATH``,
  ``SNOWFLAKE_PRIVATE_KEY_PASSPHRASE``, ``SNOWFLAKE_WAREHOUSE``,
  ``SNOWFLAKE_ROLE``). A key that is protected by a passphrase needs
  ``SNOWFLAKE_PRIVATE_KEY_PASSPHRASE``, the variable the Snowflake provider,
  the dbt profile and the catalog read; its value is given to the connector
  and nothing else: it is not logged and not part of the connection identity.
* Phase-3 will add OAuth-token passthrough so the caller's identity
  is honoured by Snowflake's row-access policies and column masks.

Quoting:

* Snowflake double-quotes identifiers when case-sensitivity matters.
  Phase-1 keeps identifiers UPPERCASE-folded by default (Snowflake's
  natural case) and double-quotes only when the identifier contains
  characters the safe-ident regex can't accept.

Parameter binding:

* Snowflake DB-API uses ``%(name)s`` named placeholders. The query
  compiler emits ``:p_<index>``; this driver rewrites to the
  Snowflake form before executing.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.providers._sql_safety import validate_ident, validate_sql_expression_allowlist

from .._circuit import engine_work
from .base import (
    DriverDescriptor,
    EngineDriver,
    QueryResult,
    UnsupportedBindingError,
    get_binding,
    guard_against_injection_markers,
)

# Rewrite ``:p_<index>`` (compiler form) → ``%(p_<index>)s`` (Snowflake DB-API
# pyformat). Word-boundary anchored so ``:p_1`` is not rewritten inside
# ``:p_10`` — a per-index ``str.replace`` loop corrupts placeholders ≥11
# (``:p_10`` → ``%(p_1)s0``). Mirrors the postgres / athena driver pattern.
_PARAM_REWRITE = re.compile(r":p_(\d+)\b")


class SnowflakeDriver(EngineDriver):
    """Snowflake driver.

    Requires the ``snowflake`` extra:
    ``pip install 'data-product-forge[snowflake]'``.
    """

    name = "snowflake"

    def __init__(
        self,
        *,
        expose: Mapping[str, Any],
        contract: Mapping[str, Any],
        logger: Optional[logging.Logger] = None,
        connection_options: Optional[Mapping[str, Any]] = None,
        readable_paths: Tuple[Path, ...] = (),
    ) -> None:
        super().__init__(
            expose=expose,
            contract=contract,
            logger=logger,
            connection_options=connection_options,
            readable_paths=readable_paths,
        )
        platform, fmt, location = get_binding(expose)
        if platform != "snowflake":
            raise UnsupportedBindingError(
                f"SnowflakeDriver requires binding.platform='snowflake'; got {platform!r}"
            )
        if fmt != "snowflake_table":
            raise UnsupportedBindingError(
                f"SnowflakeDriver only handles binding.format='snowflake_table'; got {fmt!r}"
            )
        database_raw = location.get("database") or location.get("dataset")
        schema_raw = location.get("schema") or location.get("namespace")
        table_raw = location.get("table") or location.get("name")
        if not isinstance(database_raw, str) or not database_raw:
            raise UnsupportedBindingError("SnowflakeDriver requires binding.location.database")
        if not isinstance(schema_raw, str) or not schema_raw:
            raise UnsupportedBindingError("SnowflakeDriver requires binding.location.schema")
        if not isinstance(table_raw, str) or not table_raw:
            raise UnsupportedBindingError("SnowflakeDriver requires binding.location.table")
        validate_ident(database_raw)
        validate_ident(schema_raw)
        validate_ident(table_raw)
        self._database = database_raw
        self._schema = schema_raw
        self._table = table_raw
        self._table_reference = f"{database_raw}.{schema_raw}.{table_raw}"
        self._connection = None  # lazy

    def descriptor(self) -> DriverDescriptor:
        return DriverDescriptor(
            platform="snowflake",
            format="snowflake_table",
            table_reference=self._table_reference,
            dialect="snowflake",
            capabilities={
                "describe": True,
                "sample": True,
                "query": True,
                "query_sql": True,
                "lineage": False,
                "quality": False,
            },
        )

    def execute(
        self,
        *,
        sql: str,
        params: Sequence[Any] = (),
        timeout_seconds: Optional[float] = None,
    ) -> QueryResult:
        with engine_work():
            connection = self._get_connection()
        bound = {f"p_{index}": value for index, value in enumerate(params)}
        # With parameters bound the connector reads the statement as a pyformat string,
        # so a literal ``%`` (a LIKE pattern or a modulo in a contract expression or a row
        # filter) is doubled before the bind markers are written in.
        rendered = _PARAM_REWRITE.sub(r"%(p_\1)s", sql.replace("%", "%%") if bound else sql)
        guard_against_injection_markers(rendered, dialect="snowflake")
        cursor = connection.cursor()
        try:
            if timeout_seconds is not None:
                cursor.execute(
                    f"ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS={int(max(1, timeout_seconds))}"
                )
            cursor.execute(rendered, bound or None)
            description = cursor.description or []
            columns = tuple(
                str(col.name if hasattr(col, "name") else col[0]) for col in description
            )
            raw_rows = cursor.fetchall()
        finally:
            cursor.close()
        rows = tuple(dict(zip(columns, row, strict=False)) for row in raw_rows)
        return QueryResult(columns=columns, rows=rows)

    def health_check(self) -> Dict[str, Any]:
        try:
            import snowflake.connector  # type: ignore[import-not-found] # noqa: F401
        except ImportError as exc:  # pragma: no cover
            return {
                "status": "unavailable",
                "detail": "snowflake-connector-python not installed",
                "engine": "snowflake",
                "exception": str(exc),
            }
        started = time.monotonic()
        try:
            connection = self._get_connection()
            cursor = connection.cursor()
            try:
                cursor.execute("SELECT 1")
                cursor.fetchall()
            finally:
                cursor.close()
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "unavailable",
                "detail": str(exc),
                "engine": "snowflake",
            }
        return {
            "status": "ok",
            "detail": "snowflake-ok",
            "engine": "snowflake",
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _get_connection(self):
        with self._opening:
            if self._connection is None:
                self._connection = self._connect()
            return self._connection

    def _connect(self):
        try:
            import snowflake.connector  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover
            raise UnsupportedBindingError(
                "snowflake-connector-python is not installed; install via "
                "the 'snowflake' extra: pip install 'data-product-forge[snowflake]'"
            ) from exc
        kwargs: Dict[str, Any] = {
            "account": self._env("SNOWFLAKE_ACCOUNT"),
            "user": self._env("SNOWFLAKE_USER"),
            "warehouse": self._env("SNOWFLAKE_WAREHOUSE", required=False),
            "database": self._database,
            "schema": self._schema,
            "role": self._env("SNOWFLAKE_ROLE", required=False),
            "client_session_keep_alive": False,
        }
        password = os.environ.get("SNOWFLAKE_PASSWORD")
        private_key_path = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH")
        if password:
            kwargs["password"] = password
        elif private_key_path:
            kwargs["private_key_file"] = private_key_path
            passphrase = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
            if passphrase:
                kwargs["private_key_file_pwd"] = passphrase
        else:
            raise UnsupportedBindingError(
                "SnowflakeDriver requires SNOWFLAKE_PASSWORD or "
                "SNOWFLAKE_PRIVATE_KEY_PATH in the environment."
            )
        # the sign-in reaches Snowflake and nothing else: no cloud platform probe
        from fluid_build.providers._snowflake_sign_in import connector_arguments

        kwargs.update(connector_arguments())
        # Drop None-valued kwargs so the connector applies its own defaults.
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        return snowflake.connector.connect(**kwargs)

    def _connection_identity(self) -> Optional[Tuple[Any, ...]]:
        # Exactly what _connect connects with: the account, user, warehouse and role
        # of the environment, the database and schema of the binding, and how it signs in.
        # A table of another database or schema is not read as the same session reads its own.
        return (
            "snowflake",
            os.environ.get("SNOWFLAKE_ACCOUNT"),
            os.environ.get("SNOWFLAKE_USER"),
            os.environ.get("SNOWFLAKE_WAREHOUSE"),
            os.environ.get("SNOWFLAKE_ROLE"),
            self._database,
            self._schema,
            bool(os.environ.get("SNOWFLAKE_PASSWORD")),
            os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH"),
            # Whether one is set, never what it is: the identity is compared and may be shown.
            bool(os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")),
        )

    @staticmethod
    def _env(name: str, *, required: bool = True) -> Optional[str]:
        value = os.environ.get(name)
        if required and not value:
            raise UnsupportedBindingError(f"Snowflake driver requires environment variable {name}")
        return value
