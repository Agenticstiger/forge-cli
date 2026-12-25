# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Driver registry for the consumer MCP output-port server.

Drivers are keyed on ``(binding.platform, binding.format)``. The
registry intentionally lives in this module (rather than the
top-level ``providers/__init__.py``) because consumer-side drivers
are a separate concern from the build-side providers and have a
narrower surface (just ``execute`` + ``health_check`` rather than
``plan`` / ``apply`` / ``render``).

Out-of-tree drivers can register themselves at runtime via
:func:`register_driver`. Internal teams that ship a Databricks /
Postgres / Redshift driver as a private wheel only need to:

1. Subclass :class:`fluid_build.output_ports.mcp.drivers.base.EngineDriver`.
2. Call ``register_driver(("databricks", "delta_table"), DatabricksDriver)``
   from the wheel's ``__init__``.
"""

from __future__ import annotations

import inspect
import logging
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Type

from .athena import AthenaDriver
from .base import EngineDriver, UnsupportedBindingError, get_binding
from .bigquery import BigQueryDriver
from .duckdb import DuckDBDriver
from .postgres import PostgresDriver
from .snowflake import SnowflakeDriver

_LOG = logging.getLogger("fluid.output_port.mcp.drivers")

DriverKey = Tuple[str, str]
"""Tuple of ``(binding.platform, binding.format)`` used to look up
the right driver class."""


_DRIVER_REGISTRY: Dict[DriverKey, Type[EngineDriver]] = {
    ("local", "parquet"): DuckDBDriver,
    ("local", "csv"): DuckDBDriver,
    ("local", "json"): DuckDBDriver,
    ("local", "other"): DuckDBDriver,
    ("gcp", "bigquery_table"): BigQueryDriver,
    ("snowflake", "snowflake_table"): SnowflakeDriver,
    # NEW in v0.7.4: enterprise OLTP + AWS analytics surfaces.
    ("postgres", "postgres_table"): PostgresDriver,
    ("postgres", "table"): PostgresDriver,
    ("aws", "athena_table"): AthenaDriver,
    ("aws", "glue_table"): AthenaDriver,
}


def register_driver(key: DriverKey, driver_class: Type[EngineDriver]) -> None:
    """Register or replace a driver class for ``(platform, format)``.

    Intended for out-of-tree drivers shipped as separate Python
    packages. The most-recently-registered driver wins; calling
    ``register_driver`` with an existing key replaces the previous
    binding silently — this is on purpose, so a customer's private
    package can override the upstream default without forking.
    """
    if not isinstance(key, tuple) or len(key) != 2:
        raise TypeError(f"driver key must be a (platform, format) tuple; got {key!r}")
    platform, fmt = key
    if not isinstance(platform, str) or not isinstance(fmt, str):
        raise TypeError("driver key entries must be strings")
    _DRIVER_REGISTRY[(platform, fmt)] = driver_class
    _LOG.debug("registered driver %s -> %s", key, driver_class.__name__)


def supported_keys() -> Tuple[DriverKey, ...]:
    """Snapshot of registered ``(platform, format)`` pairs.

    Used by ``describe`` and the ``health`` tool to advertise the
    server's supported binding shapes.
    """
    return tuple(sorted(_DRIVER_REGISTRY.keys()))


def _accepts_kwarg(driver_class: Type[EngineDriver], name: str) -> bool:
    """Whether ``driver_class.__init__`` accepts the keyword ``name``.

    Out-of-tree drivers registered via :func:`register_driver` may predate a
    keyword the in-tree drivers grew, so :func:`build_driver` probes before
    forwarding rather than raising ``TypeError`` inside a customer's wheel.
    A ``**kwargs`` catch-all counts as accepting.
    """
    try:
        params = inspect.signature(driver_class.__init__).parameters
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def registered_driver_name(expose: Mapping[str, Any]) -> Optional[str]:
    """The ``name`` of the driver :func:`build_driver` would build for ``expose``, or
    ``None`` when its binding names no registered driver. Every built-in driver's name
    is its dialect token, so the CLI can check a contract against the engine before a
    driver (and its connection) exists."""
    try:
        platform, fmt, _ = get_binding(expose)
    except UnsupportedBindingError:
        return None
    driver_class = _DRIVER_REGISTRY.get((platform, fmt))
    return None if driver_class is None else driver_class.name


def build_driver(
    *,
    expose: Mapping[str, Any],
    contract: Mapping[str, Any],
    logger: Optional[logging.Logger] = None,
    extra_kwargs: Optional[Mapping[str, Any]] = None,
    readable_paths: Sequence[Path] = (),
) -> EngineDriver:
    """Build the right driver for the given expose's binding.

    Raises :class:`UnsupportedBindingError` if no driver covers the
    ``(platform, format)`` pair. The error message lists the keys
    that are registered so an operator can install the right extra
    or register an out-of-tree driver.

    ``readable_paths`` is the operator's ``--readable-paths`` allowlist. It
    MUST be forwarded to the driver: the file-backed drivers gate
    ``binding.location.path`` and the ``dbFile`` / ``attach`` of the binding against it, and a
    driver built without it silently reads any host path the served contract
    names. Callers that omit it get an unconfined driver, which is only
    correct for in-process/test construction.
    """
    platform, fmt, _ = get_binding(expose)
    key = (platform, fmt)
    driver_class = _DRIVER_REGISTRY.get(key)
    if driver_class is None:
        raise UnsupportedBindingError(
            f"No driver registered for binding ({platform!r}, {fmt!r}). "
            f"Supported: {sorted(_DRIVER_REGISTRY.keys())}"
        )
    kwargs: Dict[str, Any] = {
        "expose": expose,
        "contract": contract,
        "logger": logger,
    }
    if readable_paths:
        if _accepts_kwarg(driver_class, "readable_paths"):
            kwargs["readable_paths"] = tuple(readable_paths)
        else:
            # Never drop the allowlist quietly — an operator who passed
            # --readable-paths must be told when a driver cannot honour it.
            _LOG.warning(
                "driver %s does not accept readable_paths; the --readable-paths "
                "allowlist is NOT enforced for binding (%r, %r)",
                driver_class.__name__,
                platform,
                fmt,
            )
    if extra_kwargs:
        kwargs.update(extra_kwargs)
    return driver_class(**kwargs)


__all__ = [
    "EngineDriver",
    "DuckDBDriver",
    "BigQueryDriver",
    "SnowflakeDriver",
    "PostgresDriver",
    "AthenaDriver",
    "build_driver",
    "register_driver",
    "registered_driver_name",
    "supported_keys",
    "UnsupportedBindingError",
]
