# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Source-discovery CLI for ``fluid init --discover <connection-uri>``.

Introspects a live source and emits a deterministic Bronze contract for every
discoverable stream. Supported source kinds:

  - ``postgres://...``   — full schema/table introspection via DuckDB's postgres extension (ATTACH)
  - ``mysql://...``      — same via the mysql extension
  - ``sqlite:///...``    — via the sqlite extension
  - ``s3://`` / ``file://`` / ``https://`` — filesystem (CSV / Parquet / JSONL)

The output is a list of ``contract.<id>.fluid.yaml`` files plus an optional
``<contract>.suggested-pii.yaml`` that captures classifications discovered
during the introspection.

This is the **deterministic** forge path for Bronze. AI-mode forge is
governed by ``contract.py::apply_suggestion`` which honors the same
suggestion-file contract.
"""

from __future__ import annotations

from .filesystem import FilesystemDiscoverer
from .mysql import MySqlDiscoverer
from .postgres import PostgresDiscoverer
from .registry import DISCOVERERS, DiscoveredStream, get_discoverer, register_discoverer
from .sqlite import SqliteDiscoverer

__all__ = [
    "DISCOVERERS",
    "DiscoveredStream",
    "FilesystemDiscoverer",
    "MySqlDiscoverer",
    "PostgresDiscoverer",
    "SqliteDiscoverer",
    "get_discoverer",
    "register_discoverer",
]


# Auto-register the built-in discoverers (after all per-source modules are
# imported above, breaking the circular import).
register_discoverer("postgres", PostgresDiscoverer())
register_discoverer("mysql", MySqlDiscoverer())
register_discoverer("sqlite", SqliteDiscoverer())
register_discoverer("file", FilesystemDiscoverer())
