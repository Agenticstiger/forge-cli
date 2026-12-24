# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""SQLite source discoverer (DuckDB sqlite extension)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List
from urllib.parse import urlsplit

from fluid_build.cli._errors import SchemaValidationError
from fluid_build.cli.console import cprint_literal
from fluid_build.providers._sql_safety import validate_ident

from .registry import DiscoveredColumn, DiscoveredStream, Discoverer

#: What every SQLite database file starts with (https://www.sqlite.org/fileformat2.html).
_MAGIC = b"SQLite format 3\x00"


def _refused(what: str, why: str) -> SchemaValidationError:
    return SchemaValidationError(
        what=f"--discover cannot read this SQLite source: {what}",
        why=why,
        fix="Name an existing database file: sqlite:///relative/path.db, or sqlite:////absolute"
        "/path.db with four slashes.",
        doc="https://agenticstiger.github.io/forge_docs/cli/init.html",
    )


def sqlite_path(uri: str) -> str:
    """The database file ``uri`` names, as written: ``sqlite:///x.db`` is ``x.db`` under the
    working directory and ``sqlite:////x.db`` is ``/x.db``, as SQLAlchemy reads them.

    Refuses what names no file of this machine alone, and never opens anything."""
    parts = urlsplit(uri)
    if parts.netloc:
        raise _refused("the URI names a host or a user", "SQLite reads a file on this machine.")
    if parts.query or parts.fragment:
        raise _refused(
            "the URI has a query string or a fragment",
            "The file is opened read-only and takes no options, so they would be ignored.",
        )
    path = parts.path[1:]
    if not path or path == ":memory:":
        raise _refused("the URI names no file", "A database in memory has nothing to discover.")
    return path


def _require_database(path: str) -> None:
    file = Path(path)
    if file.is_dir():
        raise _refused(f"{path} is a folder", "SQLite keeps a database in one file.")
    try:
        with file.open("rb") as handle:
            start = handle.read(len(_MAGIC))
    except FileNotFoundError:
        raise _refused(f"{path} does not exist", "Discovery creates no database.") from None
    except OSError as exc:
        raise _refused(f"{path} cannot be read", exc.strerror or type(exc).__name__) from None
    if start != _MAGIC:
        raise _refused(f"{path} is no SQLite database", "The file does not start as one does.")


@dataclass
class SqliteDiscoverer(Discoverer):
    """One stream per table of a SQLite file, opened read-only.

    The names come from a file somebody else may have written. They reach no SQL here: one
    constant query lists them. A table whose name is no plain identifier is left out and said,
    since the build runner takes no other.
    """

    scheme: str = "sqlite"

    def discover(self, uri: str) -> List[DiscoveredStream]:
        path = sqlite_path(uri)
        _require_database(path)
        from ._jdbc_introspect import attach_jdbc_source

        source = attach_jdbc_source("sqlite", f"sqlite:///{path}", read_only=True)
        try:
            # SQLite has no information_schema of its own: DuckDB's lists the tables of every
            # attached database. Views are left out, and so are SQLite's own tables.
            rows = source.connection.execute(
                "SELECT c.table_name, c.column_name, c.data_type, c.is_nullable "
                "FROM information_schema.columns AS c "
                "JOIN information_schema.tables AS t USING (table_catalog, table_schema, table_name) "
                "WHERE c.table_catalog = ? AND t.table_type = 'BASE TABLE' "
                "AND NOT starts_with(lower(c.table_name), 'sqlite_') "
                "ORDER BY c.table_name, c.ordinal_position",
                [source.alias],
            ).fetchall()
        finally:
            source.connection.close()
        columns: Dict[str, List[DiscoveredColumn]] = {}
        for table, column, data_type, nullable in rows:
            columns.setdefault(table, []).append(
                DiscoveredColumn(column, str(data_type), str(nullable).upper() == "YES")
            )
        streams = []
        for table, found in columns.items():
            try:
                validate_ident(table)
            except ValueError:
                cprint_literal(f"  - left out the table {table!a}: its name is no plain identifier")
                continue
            streams.append(
                DiscoveredStream(name=f"main.{table}", columns=found, metadata={"table": table})
            )
        return streams
