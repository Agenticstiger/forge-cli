# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Engine-driver abstraction for the consumer MCP output-port server.

A driver knows how to:

* Resolve a fully-qualified, dialect-quoted table reference from an
  expose's ``binding.location`` block (so the query compiler can
  treat it as opaque text).
* Execute a parameterised SQL statement against the engine and
  return rows.
* Apply column-level masking before returning results — restricted
  columns are dropped from the projection and from each row.

The base class enforces the contract; concrete drivers in
``drivers/duckdb.py``, ``drivers/bigquery.py``, ``drivers/snowflake.py``
implement the engine-specific bits.

Driver discovery is keyed by ``(binding.platform, binding.format)``;
unknown combinations raise :class:`UnsupportedBindingError`.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Iterable, Mapping, Optional, Sequence, Set, Tuple

from fluid_build.policy.column_selection import (
    ColumnSelectionError,
    restriction_selections,
    top_level_columns,
)
from fluid_build.providers._sql_safety import (
    names_duckdb_setting_reader,
    names_refused_duckdb_function,
    names_refused_postgres_function,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from pathlib import Path

    from ..query_compiler import CompiledQuery

# Row-level security lives in query_compiler (the lower layer that also compiles
# the semantic ``query`` / free-form ``query_sql`` statements), so one resolver
# enforces ``policy.authz.rowFilters`` on EVERY read path: ``sample`` here, plus
# ``query`` / ``query_sql`` at compile time. The refusals are re-exported from this
# module so ``from ...drivers.base import RowFilterIdentityMissing`` keeps working.
from .._circuit import engine_work
from ..query_compiler import (
    ROW_FILTER_ALIAS,
    ColumnType,
    catalog_columns_sql,
    column_type,
    declared_result_columns,
    row_filter_predicate,
    select_body,
    strip_projection_open,
    unrestricted_columns,
)
from ..query_compiler import (
    RowFilterIdentityMissing as RowFilterIdentityMissing,
)
from ..query_compiler import (
    RowFilterUnavailable as RowFilterUnavailable,
)


class UnsupportedBindingError(RuntimeError):
    """Raised when no driver supports the (platform, format) pair."""


#: How long a driver keeps the exposed table's column types before reading the catalog
#: again (:meth:`EngineDriver.physical_column_types`).
PHYSICAL_TYPES_TTL_SECONDS = 300.0


# ---------------------------------------------------------------------
# Statement-level injection guard, shared across drivers.
# ---------------------------------------------------------------------

_INJECTION_MARKERS: Tuple[str, ...] = (";", "--", "/*", "*/")

# Body keywords blocked AFTER the leading ``SELECT`` is consumed.
# Catches a regression in :func:`compile_free_form_sql` that would
# slip a DDL/DML / set-operator past the body allowlist (the
# whitespace-bypass class of bug). ``select`` is included because a
# body SELECT (e.g. ``... UNION ALL SELECT secret FROM …``) is the
# canonical exfiltration pattern.
_TAIL_BLOCKED_TOKENS = re.compile(
    r"(?i)\b("
    r"alter|call|copy|create|delete|drop|execute|grant|insert|merge|put|remove|"
    r"revoke|select|show|truncate|update|use|union|intersect|except"
    r")\b"
)


def guard_against_injection_markers(sql: str, *, dialect: str = "duckdb") -> None:
    """Reject a rendered SQL statement that contains injection
    markers or banned body keywords.

    Drivers see only compiler output; the compiler is the primary
    safety net. This guard is defence-in-depth against a regression
    that introduces ``;`` / ``--`` / ``/*`` / ``*/`` or a banned
    keyword (UNION / DROP / …) into the body."""
    if any(marker in sql for marker in _INJECTION_MARKERS):
        raise ValueError(f"Refusing to execute statement with injection marker: {sql!r}")
    if names_refused_duckdb_function(sql):
        raise ValueError(
            "Refusing to execute statement that calls a DuckDB logging function, reads a "
            "log view or runs a statement given as text"
        )
    if names_refused_postgres_function(sql):
        raise ValueError(
            "Refusing to execute statement that calls a function which reads a relation, "
            "runs a query given as text or changes the session, or that writes a name with "
            "Unicode escapes"
        )
    if names_duckdb_setting_reader(sql, show=dialect == "duckdb"):
        raise ValueError("Refusing to execute statement that reads the settings of the connection")
    # The body is everything after the leading SELECT keyword, a name or a parenthesis
    # written against it included. The one body SELECT the compiler writes itself is the
    # allowed-column projection an expose that restricts columns or rows is read through.
    body = select_body(sql.lstrip())
    if _TAIL_BLOCKED_TOKENS.search(strip_projection_open(sql if body is None else body)):
        raise ValueError(
            "Refusing to execute statement: rendered SQL body contains a "
            f"banned keyword (compiler safety regression). sql={sql!r}"
        )


@dataclass(frozen=True)
class DriverDescriptor:
    """Metadata returned by :meth:`EngineDriver.descriptor`.

    Surfaced via the MCP ``describe`` tool and the ``resources/list``
    advertisement so an LLM client can reason about the engine
    without hitting it.
    """

    platform: str
    format: str
    table_reference: str
    """Fully-qualified, dialect-quoted table identifier the engine
    accepts in ``FROM`` clauses."""

    dialect: str
    """Dialect token recognised by
    :meth:`fluid_build.output_ports.mcp.query_compiler.CompiledQuery.render_sql_for_dialect`.
    """

    capabilities: Dict[str, bool] = field(default_factory=dict)
    """Per-feature flags, e.g. ``{"sample": True, "query": True,
    "lineage": False}``. Tools whose capabilities are absent or
    ``False`` are still advertised by the server but a call returns a
    typed error explaining the gap.
    """


@dataclass(frozen=True)
class SampleResult:
    """Result of a :meth:`EngineDriver.sample` call.

    Rows are dicts of column → value. Restricted columns have already
    been dropped by the time the result reaches the caller.
    """

    columns: Tuple[str, ...]
    rows: Tuple[Dict[str, Any], ...]
    truncated: bool
    """True when the engine returned exactly ``limit`` rows; the data
    set may have more rows than the cap permitted us to show."""


@dataclass(frozen=True)
class QueryResult:
    """Result of a :meth:`EngineDriver.query` call.

    ``columns`` is the projection (validated identifiers); ``rows``
    is one dict per row keyed by those columns.
    """

    columns: Tuple[str, ...]
    rows: Tuple[Dict[str, Any], ...]

    truncated: bool = False
    """True when the statement's ``LIMIT`` clipped the result set.

    Mirrors :attr:`SampleResult.truncated`. Defaulted so the raw
    ``execute()`` results every concrete driver builds stay valid —
    only :meth:`EngineDriver.query`, which knows the compiled row cap,
    sets it. Before this field existed the wire serializer read
    ``getattr(result, "truncated", False)`` and therefore reported
    ``truncated: false`` on EVERY ``query``, including a GROUP BY clipped
    from thousands of groups down to the sample cap.
    """


def _not_served(reason: str, fix: str) -> ColumnSelectionError:
    return ColumnSelectionError(f"{reason}; the expose is not served until it is fixed", fix)


class EngineDriver(ABC):
    """Abstract base for engine drivers.

    Drivers are stateless from the server's perspective: the server
    creates one instance per stdio process and re-uses it for every
    tools/call. Concrete drivers are free to maintain a pool / cached
    client internally; the only invariant the server relies on is
    that the methods below can be called repeatedly without producing
    side-effects beyond the audited query.
    """

    #: Driver registry key — set on the subclass.
    name: str = "base"

    def __init__(
        self,
        *,
        expose: Mapping[str, Any],
        contract: Mapping[str, Any],
        logger: Optional[logging.Logger] = None,
        connection_options: Optional[Mapping[str, Any]] = None,
        readable_paths: Tuple["Path", ...] = (),
    ) -> None:
        self.expose: Mapping[str, Any] = expose
        self.contract: Mapping[str, Any] = contract
        self.logger = logger or logging.getLogger(f"fluid.output_port.mcp.{self.name}")
        self.connection_options: Mapping[str, Any] = connection_options or {}
        # ``--readable-paths`` allowlist, forwarded by ``build_driver`` from
        # the server's ``OutputPortPolicy``. Part of the *base* contract (not
        # just the file-backed drivers) so a driver that later grows a
        # filesystem reference — a credentials file, a local cache dir — has
        # the confinement roots already in hand instead of silently reading
        # outside the sandbox. Empty tuple means "no confinement configured".
        self.readable_paths: Tuple["Path", ...] = tuple(readable_paths)
        self._restricted_columns: Set[str] = self._compute_restricted_columns(expose)
        # NEW in v0.7.4: row-level PII redaction. Columns marked
        # ``sensitivity: pii`` (or ``sensitivity: phi`` for healthcare)
        # in ``expose.contract.schema`` are kept in the row but their
        # values are replaced with a constant ``[REDACTED-PII]`` token
        # before the row leaves the gateway. Closes the gap where
        # ``columnRestrictions`` dropped columns wholesale but PII-
        # marked columns still leaked when the consumer was allowed
        # to see them.
        self._pii_columns: Set[str] = self._compute_pii_columns(expose)
        # The exposed table's column types as the engine holds them, read on first use
        # and again once PHYSICAL_TYPES_TTL_SECONDS have passed.
        self._physical_types: Optional[Dict[str, Optional[ColumnType]]] = None
        self._physical_types_read_at = 0.0

    # ------------------------------------------------------------------
    # Abstract surface — concrete drivers must override these.
    # ------------------------------------------------------------------

    @abstractmethod
    def descriptor(self) -> DriverDescriptor:
        """Return engine metadata for ``describe`` / ``resources/list``."""

    @abstractmethod
    def execute(
        self,
        *,
        sql: str,
        params: Sequence[Any] = (),
        timeout_seconds: Optional[float] = None,
    ) -> QueryResult:
        """Execute a parameterised SQL statement and return its rows.

        ``sql`` is the ``CompiledQuery.sql`` after dialect rendering;
        the driver MUST treat ``params`` as values to be bound by the
        engine's parameter mechanism, NOT as substrings to interpolate.

        ``timeout_seconds`` is advisory — drivers that can enforce a
        statement timeout should do so; ones that can't can ignore the
        argument. The server still wraps the call in its own deadline
        guard so a misbehaving driver can't hang the stdio loop.
        """

    @abstractmethod
    def health_check(self) -> Dict[str, Any]:
        """Cheap liveness probe — drivers should round-trip a trivial
        query (``SELECT 1`` or equivalent) and return a small dict
        with ``"status"`` ∈ ``{"ok", "degraded", "unavailable"}``,
        ``"detail"`` (string), and any driver-specific telemetry.

        Used by the ``health`` tool (Phase-2) and the cert script.
        """

    def close(self) -> None:
        """Release any held network connection / boto3 client / DB
        cursor pool. Default implementation walks the driver for a
        ``_connection`` or ``_client`` attribute and calls
        ``.close()`` if present, so subclasses that follow the
        existing convention get cleanup for free.

        Drivers that hold non-standard handles (e.g. a Spark session
        or an Iceberg catalog handle) should override. Base impl is
        idempotent — calling close() twice is safe.

        Closes the previous gap where Postgres/Athena had explicit
        ``close()`` and DuckDB/Snowflake/BigQuery relied on
        ``SessionState.close_driver()`` doing attribute discovery.
        Hoisting it here makes the contract symmetric: every driver
        has a ``close()``, called once at gateway shutdown.
        """
        for attr in ("_connection", "_client"):
            handle = getattr(self, attr, None)
            if handle is None:
                continue
            try:
                close_fn = getattr(handle, "close", None)
                if callable(close_fn):
                    close_fn()
            except Exception as exc:  # noqa: BLE001
                if self.logger is not None:
                    self.logger.debug("driver_close_failed: %s", exc)
            try:
                setattr(self, attr, None)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------
    # Default implementations driver authors typically don't override.
    # ------------------------------------------------------------------

    @property
    def restricted_columns(self) -> Set[str]:
        """Read-only view of columns dropped from any returned row.

        Computed once at construction time from
        ``expose.policy.authz.columnRestrictions`` so subsequent
        tool-calls don't pay the parsing cost.
        """
        return frozenset(self._restricted_columns)

    def project(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        columns: Optional[Sequence[str]] = None,
        extra_redacted: Iterable[str] = (),
    ) -> Tuple[Tuple[str, ...], Tuple[Dict[str, Any], ...]]:
        """Apply column masking + projection to engine rows.

        The driver-specific ``execute`` returns raw rows; this helper
        runs the universal masking/projection step so no driver can
        forget to do it. Returns ``(visible_columns, masked_rows)``.

        Snowflake (and BigQuery in some configurations) folds
        unquoted aliases to UPPERCASE, while the compiler emits
        lowercase aliases driven by the contract. The lookup is
        case-insensitive so the visible-column key (taken from
        ``columns``) matches the engine's echo regardless of case.
        Restricted-column matching is also case-insensitive — a
        contract that lists ``email`` denies ``EMAIL`` too.

        ``extra_redacted`` carries PII redaction targets the driver
        cannot infer from column names alone —
        :attr:`...query_compiler.CompiledQuery.redacted_columns`, the set
        of projection ALIASES whose source expression reads a PII column.
        Redacting on the output name only was an alias bypass: a
        dimension declared ``{name: seg_alias, expr: MARKET_SEGMENT}``
        projected raw PII because ``seg_alias`` is not the column's name.
        """
        rows_list = list(rows)
        if not rows_list:
            return tuple(columns or ()), ()
        all_columns = list(columns) if columns else list(rows_list[0].keys())
        restricted = {c.casefold() for c in self._restricted_columns}
        visible_columns = tuple(c for c in all_columns if c.casefold() not in restricted)
        pii_lower = {c.lower() for c in self._pii_columns}
        pii_lower |= {c.lower() for c in extra_redacted if isinstance(c, str) and c}
        masked_rows = tuple(
            self._mask_row(row, visible_columns, pii_lower=pii_lower) for row in rows_list
        )
        return visible_columns, masked_rows

    PII_TOKEN = "[REDACTED-PII]"
    """Wire-side replacement value for PII / PHI column values.

    Constant rather than per-column-typed so consumers know
    immediately when they're looking at a redacted cell vs a real
    value. When a contract author wants finer control (e.g. last-4
    digits of a credit card), the right surface is a column-level
    masking expression in the contract — not a per-driver flag.
    """

    @classmethod
    def _mask_row(
        cls,
        row: Mapping[str, Any],
        visible_columns: Sequence[str],
        *,
        pii_lower: Optional[Set[str]] = None,
    ) -> Dict[str, Any]:
        """Return a row keyed by the requested ``visible_columns``,
        looking values up case-insensitively against the engine's
        echo. Columns whose name (case-folded) is in ``pii_lower``
        have their value replaced with ``PII_TOKEN`` before the row
        leaves the driver — this is the "PII-marked column visible
        but redacted" case, distinct from columns dropped wholesale
        by ``columnRestrictions``.

        Performance note: builds a per-row case-fold map. With
        Phase-1 sample/query result sets capped at ~100 rows the
        cost is negligible; if a future code path returns 100k+
        rows this can be lifted out and amortised once per result
        set."""
        pii_lower = pii_lower or set()
        case_fold_map = {key.lower(): key for key in row}
        out: Dict[str, Any] = {}
        for column in visible_columns:
            engine_key = case_fold_map.get(column.lower())
            value = row.get(engine_key) if engine_key else row.get(column)
            if column.lower() in pii_lower and value is not None:
                out[column] = cls.PII_TOKEN
            else:
                out[column] = value
        return out

    def sample(
        self,
        *,
        limit: int,
        caller_attributes: Optional[Mapping[str, Any]] = None,
    ) -> SampleResult:
        """Default ``sample`` implementation: ``SELECT * FROM <table>
        [AS _fluid_rows WHERE <row filter>] LIMIT n``, keeping only the columns
        ``contract.schema`` declares (:func:`...query_compiler.declared_columns`).

        A column the contract does not declare is dropped before the rows leave the
        driver, so a column added to the table later stays unreadable until the
        contract declares it. Each declared name keeps the column the engine reads for
        it (:func:`...query_compiler.declared_result_columns`), so a column whose name
        differs from a declared one only in case is not returned with it. Restricted
        columns are then left out and PII columns masked (:meth:`project`). An expose
        that declares no column, or only restricted ones, is refused.

        ``caller_attributes`` is the request's verified identity. When the
        contract declares ``policy.authz.rowFilters``,
        :func:`...query_compiler.row_filter_predicate` resolves the rows the
        caller's principals may read and the read is limited to them. A
        caller no filter or reader names raises
        :class:`RowFilterIdentityMissing`, and a filter that cannot be
        applied :class:`RowFilterUnavailable`: no row is returned unfiltered.

        Drivers can override if the engine has a cheaper sampling
        primitive (BigQuery's ``TABLESAMPLE``, Snowflake's
        ``SAMPLE``), as long as they apply the same predicate.
        """
        if not isinstance(limit, int) or limit < 1 or limit > 1_000_000:
            raise ValueError("limit must be an integer in [1, 1_000_000]")
        descriptor = self.descriptor()
        predicate = row_filter_predicate(
            self.expose, caller_attributes, dialect=descriptor.dialect, contract=self.contract
        )
        # Refuses an expose that declares no column, or only restricted ones: empty rows
        # would still count the table's rows.
        unrestricted_columns(self.expose, self._restricted_columns)
        source = descriptor.table_reference
        if predicate is not None:
            # The predicate is the contract's own literal SQL, its columns qualified
            # with ROW_FILTER_ALIAS; it binds no parameter.
            source = f"{source} AS {ROW_FILTER_ALIAS} WHERE {predicate}"
        # Without a row filter nothing in the statement is the caller's but a checked limit. A
        # filter is its principal's: one the engine refuses fails that caller's reads alone.
        with engine_work() if predicate is None else contextlib.nullcontext():
            result = self.execute(sql=f"SELECT * FROM {source} LIMIT {limit}", params=())
        kept = declared_result_columns(self.expose, result.columns, descriptor.dialect)
        declared_rows = [{column: row[column] for column in kept} for row in result.rows]
        visible_columns, rows = self.project(declared_rows, columns=kept)
        truncated = len(rows) >= limit
        return SampleResult(columns=visible_columns, rows=rows, truncated=truncated)

    def physical_column_types(self) -> Dict[str, Optional[ColumnType]]:
        """``{column name (case-folded): type}`` of the exposed table as the engine holds
        it, read from its catalog (see :func:`...query_compiler.catalog_columns_sql`) and
        read again once :data:`PHYSICAL_TYPES_TTL_SECONDS` have passed, so a table that
        is altered is typed by its new columns within minutes. ``query_sql`` types a
        filtered caller's comparisons by it. Raises :class:`RowFilterUnavailable` when
        the catalog cannot be read: a filtered caller's comparisons cannot be typed
        then, and an earlier read is not used. Drivers override this when the engine has
        a cheaper or more exact source."""
        now = time.monotonic()
        fresh = now - self._physical_types_read_at < PHYSICAL_TYPES_TTL_SECONDS
        if self._physical_types is None or not fresh:
            self._physical_types = None
            descriptor = self.descriptor()
            try:
                sql = catalog_columns_sql(descriptor.table_reference, descriptor.dialect)
                rows = self.execute(sql=sql, params=()).rows
            except Exception as exc:  # noqa: BLE001 - any engine failure fails closed
                raise RowFilterUnavailable(
                    "the gateway could not read the exposed table's column types from the "
                    "engine's catalog, so it cannot type a filtered caller's comparisons."
                ) from exc
            types: Dict[str, Optional[ColumnType]] = {}
            for row in rows:
                fields = {str(key).lower(): value for key, value in row.items()}
                name = fields.get("column_name")
                if isinstance(name, str):
                    found = column_type(
                        fields.get("data_type"),
                        descriptor.dialect,
                        fields.get("numeric_precision"),
                        fields.get("numeric_scale"),
                    )
                    folded = name.casefold()
                    # Two catalog rows for one name with different types: not known.
                    types[folded] = found if types.get(folded, found) == found else None
            self._physical_types, self._physical_types_read_at = types, now
        return dict(self._physical_types)

    def query(
        self,
        *,
        compiled: "CompiledQuery",
        timeout_seconds: Optional[float] = None,
    ) -> QueryResult:
        """Default ``query`` implementation — render for dialect,
        execute, project.

        Takes the whole :class:`CompiledQuery` (not pre-decomposed
        ``sql`` / ``params`` / ``projection``) so the portable
        ``:p_<index>`` SQL, its aligned parameter values, and the
        validated projection always travel together — a mismatched
        projection can't be passed by accident. This is the signature
        the MCP tool handlers (``tool_query`` / ``tool_query_sql``)
        have always called; the previous decomposed signature never
        matched them, so every ``query`` / ``query_sql`` call raised
        ``TypeError`` before reaching the engine.

        Dialect rendering happens HERE, centrally, so no caller has to
        remember to call ``render_sql_for_dialect`` first — the
        ``execute`` contract ("``sql`` is the ``CompiledQuery.sql``
        after dialect rendering") is satisfied for every driver from
        one place. ``timeout_seconds`` is threaded through to
        ``execute`` (drivers that can enforce a statement timeout do
        so; the rest ignore it) — it used to be dropped on the floor.
        ``compiled.columns`` is the validated projection, so we never
        trust the engine's column-name echo blindly, and
        ``compiled.redacted_columns`` carries the aliases whose source
        expression reads a PII column so redaction survives aliasing.

        ``truncated`` is derived from ``compiled.row_cap`` — the LIMIT the
        compiler embedded, and ``None`` for statements a LIMIT cannot clip
        (an ungrouped aggregate). Reporting it is what stops a GROUP BY
        clipped to the sample cap from being handed to an agent as a
        complete answer.
        """
        rendered = compiled.render_sql_for_dialect(self.descriptor().dialect)
        result = self.execute(
            sql=rendered,
            params=compiled.params,
            timeout_seconds=timeout_seconds,
        )
        visible_columns, rows = self.project(
            result.rows,
            columns=compiled.columns,
            extra_redacted=getattr(compiled, "redacted_columns", ()),
        )
        row_cap = getattr(compiled, "row_cap", None)
        truncated = isinstance(row_cap, int) and len(rows) >= row_cap
        return QueryResult(columns=visible_columns, rows=rows, truncated=truncated)

    # ------------------------------------------------------------------
    # Another expose in the same statement
    # ------------------------------------------------------------------

    def _connection_identity(self) -> Optional[Tuple[Any, ...]]:
        """What this driver connects with, as a value two drivers can be compared by: equal
        identities read the same data through the same connection, so a table one names
        can be read in a statement the other runs. ``None`` when the driver cannot say, and
        :meth:`related_table_reference` then refuses."""
        return None

    def related_table_reference(self, target: Mapping[str, Any]) -> str:
        """``target``'s table reference as THIS driver's connection reads it in the same
        statement (an as-of relationship's table, joined in a ``query``).

        ``target`` is another expose of the contract. The default builds a sibling driver of
        the same class for it (no network: only its binding is read) and returns the
        sibling's table reference when both drivers would connect the same way
        (:meth:`_connection_identity`); a driver with no identity, a target on another
        platform or a target another connection reads raises
        :class:`UnsupportedBindingError`. A driver whose engine reads files or attached
        databases overrides it."""
        identity = self._connection_identity()
        if identity is None:
            raise UnsupportedBindingError(
                "this engine does not read another expose in the same statement"
            )
        sibling = type(self)(
            expose=target,
            contract=self.contract,
            logger=self.logger,
            connection_options=self.connection_options,
            readable_paths=self.readable_paths,
        )
        if sibling._connection_identity() != identity:
            raise UnsupportedBindingError(
                "the expose is read through another connection than this one, so it cannot "
                "be read in the same statement"
            )
        return sibling.descriptor().table_reference

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @classmethod
    def _compute_restricted_columns(cls, expose: Mapping[str, Any]) -> Set[str]:
        """Return the set of column names that must never be returned.

        Reads ``expose.policy.authz.columnRestrictions`` and the
        privacy block. Every column a restriction names is dropped for
        every client, whatever its ``access`` and principal. The gateway
        reads with its own engine account, so the platform's masks and
        column grants do not stand between a client and the raw values:
        ``mask`` promises that its principal never reads them, and
        ``allow`` that nobody else does. Serving masked values, or raw
        ones to the principal an ``allow`` names, is not implemented.

        Every column a privacy ``masking`` rule names is dropped the
        same way, whatever the strategy (``mask`` / ``hash`` /
        ``tokenize`` / ``encrypt``, and also ``scale`` / ``shift`` /
        ``permute``, which are applied at landing and do not stop the
        gateway from dropping the column); Phase-2 will render the
        actual masking expression in the engine. This is safer than
        returning the raw value with a comment-only mask annotation.

        A restriction may select its columns by tag (``tag: pii``): the columns of the
        expose's schema whose ``tags`` hold the word. Every restriction is read, whatever its
        access, and one whose columns cannot be told (a tag no column carries, a malformed
        entry) raises :class:`~fluid_build.policy.column_selection.ColumnSelectionError`, so
        the expose is not served rather than served with the columns left in.

        A name of a nested field (``address.city``) restricts its top-level column, as rows are
        projected by top-level columns. A name that is no column of the schema raises the same
        error, and so does a ``masking`` that cannot be read.
        """
        restricted: Set[str] = set()
        policy = expose.get("policy") or {}
        try:
            selections = restriction_selections(expose)
        except ColumnSelectionError as exc:
            raise _not_served(f"policy.authz.{exc.reason}", exc.fix) from None
        for index, (_restriction, columns) in enumerate(selections):
            at = f"policy.authz.columnRestrictions[{index}]"
            for name in columns:
                restricted |= cls._covered(expose, name, at)
        privacy = policy.get("privacy") or {}
        rules = (privacy.get("masking") if isinstance(privacy, Mapping) else privacy) or []
        for index, rule in enumerate(rules if isinstance(rules, list) else [None]):
            column = rule.get("column") if isinstance(rule, Mapping) else None
            if not isinstance(column, str) or not column:
                raise _not_served(
                    "policy.privacy.masking is not a list of rules that each name a column",
                    "Write masking as a list, each rule with column and strategy.",
                )
            restricted |= cls._covered(expose, column, f"policy.privacy.masking[{index}]")
        return restricted

    @staticmethod
    def _covered(expose: Mapping[str, Any], name: str, at: str) -> Set[str]:
        """``name`` as the rule ``at`` writes it, and the top-level columns it covers. Refuses a
        name that covers none: the column it means would be served."""
        covered = top_level_columns(expose, name)
        if covered is None:
            raise _not_served(
                f"{at} names {name!r}, and which column of the expose's schema it means cannot "
                "be told",
                "Write the top-level column as exposes[].contract.schema does.",
            )
        return {name, *covered}

    @staticmethod
    def _compute_pii_columns(expose: Mapping[str, Any]) -> Set[str]:
        """Return the set of column names whose VALUES must be redacted
        but whose KEYS may still appear in the wire response.

        Reads ``expose.contract.schema[].sensitivity`` and treats any
        of ``pii`` / ``phi`` / ``sensitive`` as a value-redaction
        signal. Distinct from :meth:`_compute_restricted_columns`,
        which drops the column wholesale: a PII-marked column stays
        VISIBLE in the schema (so the calling agent knows the field
        exists) but its values are replaced with the constant
        ``EngineDriver.PII_TOKEN``.

        Why two layers: an analyst agent might legitimately need to
        know that a ``customer_email`` column exists on the table
        (to write an aggregate query like ``COUNT(DISTINCT
        customer_email)``) without ever needing to see the actual
        addresses. ``columnRestrictions`` removes the column entirely
        (semantic break for the agent); the PII-redaction layer
        preserves the schema while preventing data egress.
        """
        pii: Set[str] = set()
        contract = expose.get("contract") or {}
        schema = contract.get("schema") or []
        sensitive_markers = {"pii", "phi", "sensitive"}
        for column in schema:
            if not isinstance(column, Mapping):
                continue
            sensitivity = column.get("sensitivity")
            if isinstance(sensitivity, str) and sensitivity.lower() in sensitive_markers:
                name = column.get("name")
                if isinstance(name, str) and name:
                    pii.add(name)
        return pii


# ---------------------------------------------------------------------
# Helpers for driver implementations
# ---------------------------------------------------------------------


def get_binding(expose: Mapping[str, Any]) -> Tuple[str, str, Mapping[str, Any]]:
    """Return ``(platform, format, location)`` from an expose's binding.

    Raises :class:`UnsupportedBindingError` if the expose has no
    binding or the binding is malformed. Concrete drivers call this
    in ``__init__`` to fail fast.
    """
    binding = expose.get("binding") or {}
    platform = binding.get("platform")
    fmt = binding.get("format")
    location = binding.get("location") or {}
    if not isinstance(platform, str) or not platform:
        raise UnsupportedBindingError("binding.platform missing or empty")
    if not isinstance(fmt, str) or not fmt:
        raise UnsupportedBindingError("binding.format missing or empty")
    if not isinstance(location, Mapping):
        raise UnsupportedBindingError("binding.location must be a mapping")
    return platform, fmt, location
