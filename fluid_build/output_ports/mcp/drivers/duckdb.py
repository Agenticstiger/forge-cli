# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""DuckDB driver for the consumer MCP output-port server.

DuckDB is the Phase-1 reference driver because:

* No cloud credentials needed — the cert script and integration
  tests can run in any sandbox.
* DuckDB is the engine FLUID's ``local`` provider already uses
  (see ``fluid_build.engines.dbt_duckdb``), so a consumer who
  developed a contract locally can serve it via MCP without changing
  a line.
* The dialect is close enough to BigQuery / Snowflake that the same
  query-compiler output runs on all three engines (parameter syntax
  is the only meaningful difference).

Connection model:

* If ``binding.location.path`` is set, opens that file (read-only).
* Else opens an in-memory database — used by tests to load CSV
  fixtures and serve them as exposes.
* If ``binding.properties.dbFile`` is set, opens that DuckDB database
  file (read-only).
* The optional ``binding.properties.attach`` list is checked and not used
  yet; each entry must be a string filesystem path that resolves under
  the server's ``readable_paths`` allowlist.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.providers._duckdb_compat import json_read
from fluid_build.providers._sql_safety import (
    quote_ansi_string_literal,
    validate_ident,
    validate_sql_expression_allowlist,
)

from .._circuit import engine_work
from .._expose_utils import driver_setting
from .base import (
    DriverDescriptor,
    EngineDriver,
    QueryResult,
    UnsupportedBindingError,
    get_binding,
    guard_against_injection_markers,
)


class DuckDBDriver(EngineDriver):
    """DuckDB-backed engine driver.

    Reads from a file when ``binding.location.path`` is set; falls
    back to ``:memory:`` otherwise. Tables are referenced by their
    ``binding.location.table`` field, validated as a SQL identifier.

    ``binding.properties.dbFile`` optionally names a DuckDB database file
    to open directly (``:memory:`` for an in-memory database). Like
    ``path`` and ``attach`` it is confined to ``--readable-paths`` when
    that allowlist is configured. (``driver_setting`` reads both also from
    ``binding.location``, where no schema allows them.)
    """

    name = "duckdb"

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
        if platform != "local":
            raise UnsupportedBindingError(
                f"DuckDBDriver requires binding.platform='local'; got {platform!r}"
            )
        if fmt not in {"parquet", "csv", "json", "other"}:
            raise UnsupportedBindingError(
                f"DuckDBDriver does not yet handle binding.format={fmt!r}"
            )
        table_raw = location.get("table") or location.get("name")
        if not isinstance(table_raw, str) or not table_raw:
            raise UnsupportedBindingError("DuckDBDriver requires binding.location.table (or .name)")
        self._table = validate_ident(table_raw)
        path_raw = location.get("path")
        self._path: Optional[Path] = None
        if isinstance(path_raw, str) and path_raw:
            self._path = _readable(path_raw, "binding.location.path", readable_paths)
        attach_raw, attach_at = driver_setting(expose, "attach")
        if attach_raw is not None and not isinstance(attach_raw, (list, tuple)):
            raise UnsupportedBindingError(f"{attach_at} must be a list of paths")
        self._attach: Tuple[Path, ...] = tuple(
            self._resolve_attach_path(item, attach_at, readable_paths) for item in attach_raw or ()
        )
        # ``dbFile`` names a DuckDB database file to open directly. Like
        # ``path`` and ``attach`` it is a filesystem reference and MUST be held
        # inside ``--readable-paths`` — otherwise a served contract could set
        # ``dbFile`` to any host path and the driver would open and read it,
        # bypassing the confinement an operator set (``read_only=True`` stops
        # writes, not reads). The literal ``:memory:`` sentinel is not a file
        # and is passed through; anything else resolves + is allowlist-gated.
        db_file_raw, db_file_at = driver_setting(expose, "dbFile")
        if db_file_raw is not None and not isinstance(db_file_raw, str):
            raise UnsupportedBindingError(f"{db_file_at} must be a path")
        self._db_file: Optional[Path] = None
        if db_file_raw and db_file_raw != ":memory:":
            self._db_file = _readable(db_file_raw, db_file_at, readable_paths)
        self._connection = None  # lazy
        # The other exposes of the contract an as-of relationship of this expose reaches,
        # prepared once (related_table_reference), and why one cannot be read here.
        self._related: Optional[Dict[str, "DuckDBDriver"]] = None
        self._related_refused: Dict[str, str] = {}
        # Targets whose view could not be made on the live connection. Unlike a refusal
        # above, which is a fact of the contract, this one can pass (a file that was not
        # there yet), so it is retried on the next read.
        self._related_unviewed: Dict[str, str] = {}

    # ------------------------------------------------------------------
    # EngineDriver surface
    # ------------------------------------------------------------------

    def descriptor(self) -> DriverDescriptor:
        return DriverDescriptor(
            platform="local",
            format=str((self.expose.get("binding") or {}).get("format") or "other"),
            table_reference=self._table,
            dialect="duckdb",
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
        # DuckDB's Python API uses positional params with `?`. Our
        # compiler emits named ``:p_<index>`` placeholders, which the
        # DuckDB driver also accepts via the ``execute(sql, dict)``
        # path. Passing a dict keeps the placeholder→value mapping
        # explicit and leaves no room for off-by-one mistakes.
        bound: Dict[str, Any] = {f"p_{index}": value for index, value in enumerate(params)}
        rendered = sql
        # ``:p_<index>`` is DuckDB-native; no rewrite needed. The
        # compiler validates every interpolated identifier and
        # expression; ``guard_against_injection_markers`` is the
        # shared defence-in-depth pass that catches a regression
        # between compiler and cursor.
        guard_against_injection_markers(rendered)
        cursor = connection.cursor()
        try:
            if bound:
                cursor.execute(rendered, bound)
            else:
                cursor.execute(rendered)
            description = cursor.description or []
            columns = tuple(str(col[0]) for col in description)
            raw_rows = cursor.fetchall()
        finally:
            cursor.close()
        rows = tuple(dict(zip(columns, row, strict=False)) for row in raw_rows)
        return QueryResult(columns=columns, rows=rows)

    def health_check(self) -> Dict[str, Any]:
        started = time.monotonic()
        try:
            # A cursor of its own, as execute() uses: on DuckDB 2.0 a call on
            # the shared connection refuses while another thread is on it.
            cursor = self._get_connection().cursor()
            try:
                cursor.execute("SELECT 1").fetchall()
            finally:
                cursor.close()
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "unavailable",
                "detail": str(exc),
                "engine": "duckdb",
            }
        return {
            "status": "ok",
            "detail": "duckdb-ok",
            "engine": "duckdb",
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _get_connection(self) -> Any:
        """The one connection, opened and configured by the first call: DuckDB refuses a file
        that is open in this process with another configuration."""
        with self._opening:
            if self._connection is None:
                self._connection = self._connect()
            return self._connection

    def _connect(self) -> Any:
        try:
            import duckdb  # type: ignore[import-not-found]  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on optional dep
            raise UnsupportedBindingError(
                "duckdb is not installed; install via the 'local' extra: "
                "pip install 'data-product-forge[local]'"
            ) from exc
        from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

        target = str(self._db_file) if self._db_file is not None else ":memory:"
        # The bound file (if any), plus the file of each expose an as-of relationship of
        # this expose reaches, and nothing else: a query the MCP port compiles cannot
        # reach another file, URL or database.
        related = self._related_drivers()
        allow = DuckDBAllowlist.none().with_paths(
            self._path, *(driver._path for driver in related.values())
        )
        # DuckDB read-only mode protects against accidental writes
        # even though every advertised tool is SELECT-only. Skip
        # read-only when the target is in-memory because a fresh
        # in-memory instance is empty and would refuse the table-load
        # below.
        connection = secure_duckdb_connect(
            target, allow=allow, read_only=target != ":memory:", contract_dir=self.contract_dir
        )
        self._configure_connection(connection)
        for target_id, driver in related.items():
            if driver._path is None or target_id in self._related_refused:
                continue
            self._view_related(connection, target_id, driver)
        return connection

    def _view_related(self, connection: Any, target_id: str, driver: "DuckDBDriver") -> None:
        """Make ``driver``'s view on ``connection``; remember why not when it fails."""
        try:
            driver._configure_connection(connection)
        except Exception as exc:  # noqa: BLE001 - a target that fails is refused later
            self._related_unviewed[target_id] = "its file cannot be read in this connection"
            self.logger.info("duckdb_related_view_failed: %s: %s", target_id, exc)
        else:
            self._related_unviewed.pop(target_id, None)

    def _related_drivers(self) -> Dict[str, "DuckDBDriver"]:
        """A driver for each other expose of the contract that an as-of relationship of this
        expose reaches (relationships that declare ``asOf``; ``to`` names an expose of the
        contract). Building one validates its binding and ``--readable-paths``; one that
        fails, lives in another database, or names a table another file already holds is
        left out and refused with a reason by :meth:`related_table_reference`."""
        with self._opening:
            if self._related is None:
                self._related = self._find_related_drivers()
            return self._related

    def _find_related_drivers(self) -> Dict[str, "DuckDBDriver"]:
        found: Dict[str, "DuckDBDriver"] = {}
        own_id = self.expose.get("exposeId")
        semantics = self.expose.get("semantics")
        relationships = semantics.get("relationships") if isinstance(semantics, Mapping) else None
        exposes = self.contract.get("exposes") if isinstance(self.contract, Mapping) else None
        for relationship in relationships if isinstance(relationships, list) else []:
            if not isinstance(relationship, Mapping) or not relationship.get("asOf"):
                continue
            target_id = relationship.get("to")
            if not isinstance(target_id, str) or target_id == own_id or target_id in found:
                continue
            target = next(
                (
                    e
                    for e in (exposes if isinstance(exposes, list) else [])
                    if isinstance(e, Mapping) and e.get("exposeId") == target_id
                ),
                None,
            )
            if target is None:
                continue
            try:
                found[target_id] = DuckDBDriver(
                    expose=target,
                    contract=self.contract,
                    logger=self.logger,
                    connection_options=self.connection_options,
                    readable_paths=self.readable_paths,
                )
            except Exception as exc:  # noqa: BLE001 - refused later, with a reason
                self._related_refused[target_id] = "its binding cannot be read by this gateway"
                self.logger.info("duckdb_related_unreadable: %s: %s", target_id, exc)
        claimed: Dict[str, Tuple[Optional[Path], Optional[Path]]] = {
            self._table.casefold(): (self._path, self._db_file)
        }
        for target_id, driver in list(found.items()):
            where = (driver._path, driver._db_file)
            if driver._db_file != self._db_file:
                self._related_refused[target_id] = "it is stored in another database"
            elif claimed.setdefault(driver._table.casefold(), where) != where:
                self._related_refused[target_id] = (
                    "its table name is already used by another file or database"
                )
            if target_id in self._related_refused:
                del found[target_id]
        return found

    def related_table_reference(self, target: Mapping[str, Any]) -> str:
        """The target's table in this connection: the same database, readable here, and a
        table name no other file claims. Its file is made readable (and viewed) when the
        connection is built."""
        found = target.get("exposeId")
        target_id = found if isinstance(found, str) else ""
        driver: Optional[DuckDBDriver] = None
        if target_id and target_id == self.expose.get("exposeId"):
            driver = self
        elif target_id:
            driver = self._related_drivers().get(target_id)
        refused = self._related_refused.get(target_id)
        if driver is None or refused:
            raise UnsupportedBindingError(
                refused or "the expose is not one an as-of relationship of this expose reaches"
            )
        if driver.expose.get("binding") != target.get("binding"):
            raise UnsupportedBindingError("the expose supplied is not the one this gateway reads")
        with engine_work():
            connection = self._get_connection()
        refused = self._related_refused.get(target_id)
        if refused:
            raise UnsupportedBindingError(refused)
        with self._opening:
            if driver is not self and target_id in self._related_unviewed:
                self._view_related(connection, target_id, driver)
                if target_id in self._related_unviewed:
                    raise UnsupportedBindingError(self._related_unviewed[target_id])
        return driver._table

    def _configure_connection(self, connection: Any) -> None:
        """Wire the configured CSV/parquet/json file or attach list
        into the connection so the bound table reference resolves.

        The simplest world-class approach: if a path is configured,
        define a SQL VIEW with the same name as the table that
        SELECTs from the file. ``read_csv_auto``, ``read_parquet`` and
        ``read_json_auto`` are DuckDB's safe entry points. Quoting is
        strict: every interpolated identifier is allowlist-validated.
        """
        if self._path is None and not self._attach:
            return
        if self._path is not None:
            extension = self._path.suffix.lower()
            if extension == ".csv":
                read_fn = "read_csv_auto"
            elif extension == ".parquet":
                read_fn = "read_parquet"
            elif extension in {".json", ".ndjson"}:
                read_fn = "read_json_auto"
            else:
                raise UnsupportedBindingError(
                    f"DuckDB driver does not auto-load files with extension {extension!r}; "
                    "supported: .csv, .parquet, .json"
                )
            select = f"SELECT * FROM {read_fn}({quote_ansi_string_literal(self._path.as_posix())})"
            if read_fn == "read_json_auto":
                select = json_read(
                    select, lambda sql: connection.execute(f"DESCRIBE {sql}").fetchall()
                )
            connection.execute(f"CREATE OR REPLACE VIEW {self._table} AS {select}")
        # Future: handle ``attach`` paths once the schema for them
        # solidifies; today they are accepted but ignored to keep the
        # driver narrow.

    @staticmethod
    def _resolve_attach_path(item: Any, where: str, readable_paths: Tuple[Path, ...]) -> Path:
        if not isinstance(item, str) or not item:
            raise UnsupportedBindingError("attach entries must be non-empty strings")
        return _readable(item, where, readable_paths)


def _readable(declared: str, where: str, readable_paths: Tuple[Path, ...]) -> Path:
    """The file ``declared`` names, links followed; refused outside ``readable_paths``. Every file
    of a binding goes through here, wherever the contract names it (``where``)."""
    found = Path(declared).expanduser().resolve()
    if readable_paths and not _path_is_under(found, readable_paths):
        raise UnsupportedBindingError(
            f"{where} {_as_declared(declared)} is outside --readable-paths"
        )
    return found


def _as_declared(path: str) -> str:
    """``path`` made absolute for a message, as it is spelled: where a link leads is not said
    about a file that may not be read."""
    return str(Path.cwd() / Path(path).expanduser())


def _path_is_under(target: Path, roots: Tuple[Path, ...]) -> bool:
    if not roots:
        return True
    for root in roots:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            continue
    return False
