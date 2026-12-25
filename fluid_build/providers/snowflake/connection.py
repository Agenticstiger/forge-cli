# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/provider/snowflake/connection.py
from __future__ import annotations

import functools
import logging
import sys
from collections.abc import Iterable
from typing import Any, Dict, List, Optional

# snowflake.connector is imported on first USE, never at import. ``snowflake`` and
# ``SNOWFLAKE_AVAILABLE`` stay readable as module attributes (PEP 562); a
# ``setattr`` on the module (tests) shadows them, and ``_connect`` reaches them
# through ``_self`` so a patch is honoured.
_self = sys.modules[__name__]


def _sdk() -> Any:
    """The ``snowflake`` top-level package with ``.connector`` imported, or ``None``."""
    try:
        import snowflake.connector  # noqa: F401
    except Exception:  # noqa: BLE001 - an installed-but-broken connector is unavailable
        return None
    return sys.modules["snowflake"]


@functools.lru_cache(maxsize=1)
def _connector_importable() -> bool:
    """Whether ``snowflake.connector`` imports, tried once on first access and cached."""
    return _sdk() is not None


def __getattr__(name: str) -> Any:
    if name == "snowflake":
        return _sdk()
    if name == "SNOWFLAKE_AVAILABLE":
        return _connector_importable()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


from fluid_build.providers._snowflake_sign_in import connector_arguments
from fluid_build.providers._sql_safety import validate_ident

from .types import ProviderOptions

log = logging.getLogger("fluid.provider.snowflake")


class SnowflakeConnection:
    def __init__(
        self,
        opts: ProviderOptions = None,
        *,
        login_timeout: Optional[float] = None,
        network_timeout: Optional[float] = None,
        **kwargs,
    ):
        """
        Initialize Snowflake connection.

        Accepts either a ProviderOptions dataclass or keyword arguments
        matching ProviderOptions fields. This supports both:
            SnowflakeConnection(opts=provider_options)
            SnowflakeConnection(**connection_params_dict)

        ``login_timeout`` and ``network_timeout`` (seconds) cap the sign-in and each
        request, for a caller that must answer quickly (``fluid doctor --live``).
        Unset, the connector's own defaults apply, which a browser sign-in needs.
        """
        if opts is not None:
            self.opts = opts
        elif kwargs:
            # Build ProviderOptions from keyword args
            self.opts = ProviderOptions(
                account=kwargs.get("account", ""),
                user=kwargs.get("user", ""),
                password=kwargs.get("password"),
                private_key_path=kwargs.get("private_key_path"),
                private_key_passphrase=kwargs.get("private_key_passphrase"),
                role=kwargs.get("role"),
                warehouse=kwargs.get("warehouse"),
                database=kwargs.get("database"),
                schema=kwargs.get("schema"),
                oauth_token=kwargs.get("oauth_token"),
                authenticator=kwargs.get("authenticator"),
                workload_identity_provider=kwargs.get("workload_identity_provider"),
                token_file_path=kwargs.get("token_file_path"),
                session_params=kwargs.get("session_params"),
            )
        else:
            raise ValueError("SnowflakeConnection requires either opts or keyword arguments")
        self._conn = None
        self._timeouts = {
            name: value
            for name, value in (
                ("login_timeout", login_timeout),
                ("network_timeout", network_timeout),
            )
            if value is not None
        }

    def __enter__(self):
        self._conn = self._connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self._conn is not None:
                self._conn.close()
        finally:
            self._conn = None

    def _connect(self):
        if not _self.SNOWFLAKE_AVAILABLE or _self.snowflake is None:
            # ``snowflake`` is None when the connector is installed but its import
            # failed (a broken install); the hint covers both cases.
            raise RuntimeError(
                "snowflake-connector-python not installed (or it could not be imported). "
                "Install with: pip install snowflake-connector-python"
            )

        kwargs: Dict[str, Any] = dict(
            account=self.opts.account,
            user=self.opts.user,
            role=self.opts.role,
            warehouse=self.opts.warehouse,
            database=self.opts.database,
            schema=self.opts.schema,
            session_parameters=self.opts.session_params or {"QUERY_TAG": "fluid-forge"},
        )

        if str(self.opts.authenticator or "").upper() == "WORKLOAD_IDENTITY":
            # snowflake-connector-python >= 3.17: for an OIDC provider the
            # connector reads the token file itself.
            if not kwargs.get("user"):
                del kwargs["user"]
            kwargs["authenticator"] = "WORKLOAD_IDENTITY"
            kwargs["workload_identity_provider"] = self.opts.workload_identity_provider
            if self.opts.token_file_path:
                kwargs["token_file_path"] = self.opts.token_file_path
        elif self.opts.oauth_token:
            kwargs["authenticator"] = "oauth"
            kwargs["token"] = self.opts.oauth_token
        elif self.opts.private_key_path:
            from cryptography.hazmat.primitives import serialization

            with open(self.opts.private_key_path, "rb") as f:
                pkey = serialization.load_pem_private_key(
                    f.read(),
                    password=(
                        self.opts.private_key_passphrase.encode("utf-8")
                        if self.opts.private_key_passphrase
                        else None
                    ),
                )
            pkb = pkey.private_bytes(
                serialization.Encoding.DER,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            kwargs["private_key"] = pkb
        else:
            kwargs["password"] = self.opts.password

        log.info(
            "Connecting to Snowflake account=%s role=%s wh=%s db=%s sch=%s",
            kwargs.get("account"),
            kwargs.get("role"),
            kwargs.get("warehouse"),
            kwargs.get("database"),
            kwargs.get("schema"),
        )
        kwargs.update(self._timeouts)
        # the sign-in reaches Snowflake and nothing else: no cloud platform probe
        kwargs.update(connector_arguments())
        conn = _self.snowflake.connector.connect(**kwargs)
        self._initialize_session(conn, self.opts)
        return conn

    @staticmethod
    def _validate_qualified_ident(value: str) -> str:
        """Validate a possibly dot-qualified Snowflake identifier.

        Snowflake permits dotted forms such as ``DB.SCHEMA`` for ``USE
        DATABASE``/``USE SCHEMA``. Each segment must independently pass
        ``validate_ident``, so no quoting, whitespace, or injection metacharacter
        can slip through the relaxation.
        """
        segments = str(value).split(".")
        if not segments or any(segment == "" for segment in segments):
            raise ValueError(f"Invalid qualified SQL identifier: {value!r}")
        return ".".join(validate_ident(segment) for segment in segments)

    @classmethod
    def _initialize_session(cls, conn: Any, opts: ProviderOptions) -> None:
        """Pin the active Snowflake session context explicitly after connect."""
        statements = []
        # ROLE and WAREHOUSE are single-segment in Snowflake; DATABASE and
        # SCHEMA may be dot-qualified (e.g. ``MY_DB.MY_SCHEMA``).
        label_validators = {
            "ROLE": validate_ident,
            "WAREHOUSE": validate_ident,
            "DATABASE": cls._validate_qualified_ident,
            "SCHEMA": cls._validate_qualified_ident,
        }
        for label, value in (
            ("ROLE", opts.role),
            ("WAREHOUSE", opts.warehouse),
            ("DATABASE", opts.database),
            ("SCHEMA", opts.schema),
        ):
            if not value:
                continue
            if label == "SCHEMA" and not opts.database:
                # Snowflake cannot resolve a schema without a current database.
                # Skip eager schema initialization so auth checks and
                # database-creation actions can connect before the target
                # database exists.
                continue
            try:
                safe = label_validators[label](str(value))
            except ValueError as exc:
                try:
                    conn.close()
                except Exception:
                    pass
                raise RuntimeError(
                    f"Invalid Snowflake {label.lower()} configured for session initialization: {value!r}"
                ) from exc
            statements.append(f"USE {label} {safe}")

        if not statements:
            return

        try:
            with conn.cursor() as cur:
                for sql in statements:
                    cur.execute(sql)
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            raise RuntimeError(
                f"Snowflake session initialization failed after connect: {exc}"
            ) from exc

    def execute(self, sql: str, params: Optional[Iterable] = None, many: bool = False):
        log.debug("Executing SQL:\n%s", sql)
        with self._conn.cursor() as cur:
            if many and isinstance(params, list):
                cur.executemany(sql, params)
            elif params is not None:
                cur.execute(sql, params)
            else:
                cur.execute(sql)
            try:
                return cur.fetchall()
            except Exception:
                return None

    def records(self, sql: str) -> List[Dict[str, Any]]:
        """The rows of ``sql`` as mappings of column name to value, in one statement. A result
        that cannot be fetched raises: it is never read as no rows."""
        log.debug("Executing SQL:\n%s", sql)
        with self._conn.cursor() as cur:
            cur.execute(sql)
            if cur.description is None:
                raise RuntimeError("Snowflake returned no columns for a query")
            names = [column[0] for column in cur.description]
            if len({str(name).lower() for name in names}) != len(names):
                raise RuntimeError(f"Snowflake returned two columns of one name: {names}")
            return [dict(zip(names, row, strict=True)) for row in cur.fetchall()]

    def executescript(self, script: str):
        # Split on ; safely (Snowflake supports multi-statements when enabled; we do manual split).
        stmts = [s.strip() for s in script.split(";") if s.strip()]
        for s in stmts:
            self.execute(s)
