# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Local validation provider.

Implements the ValidationProvider interface for validating FLUID contracts
against local resources using DuckDB for file introspection (CSV, Parquet,
JSON, and DuckDB tables).
"""

from __future__ import annotations

import logging
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fluid_build._errors import spell
from fluid_build.providers._duckdb_compat import (
    first_row,
    has_no_value,
    json_read,
    pin_session_zone_to_utc,
)
from fluid_build.providers._duckdb_names import PlainNames
from fluid_build.providers._duckdb_sandbox import (
    DuckDBAllowlist,
    DuckDBSandboxError,
    confine_connection_sql,
    declaration_roots,
    declared_output,
    secure_duckdb_connect,
)
from fluid_build.providers._sql_safety import (
    quote_ansi_string_literal,
    quote_identifier_for,
    validate_ident,
)
from fluid_build.providers.quality_engine import (
    QualityCheckResult,
    execute_quality_checks,
    expose_columns,
    quality_results_to_issues,
)
from fluid_build.providers.validation_provider import (
    FieldSchema,
    ResourceSchema,
    ResourceType,
    ValidationIssue,
    ValidationProvider,
    ValidationResult,
)
from fluid_build.util.binding_paths import (
    asks_local_provider_for_iceberg,
    is_remote_uri,
    local_provider_landing,
    resolve_binding_path,
)

LOG = logging.getLogger("fluid.providers.local_validation")


def _has_expressions(rules: List[Dict[str, Any]]) -> bool:
    return any(isinstance(r, dict) and r.get("type") == "expression" for r in rules)


def _expression_config(rules: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The DuckDB start-up options of a run that holds contract-supplied expressions: a memory
    ceiling (set before the sandbox locks the configuration). Other runs keep today's."""
    from fluid_build.providers.quality_expressions import DUCKDB_MEMORY_LIMIT

    return {"memory_limit": DUCKDB_MEMORY_LIMIT} if _has_expressions(rules) else None


def _timed(conn: Any, run: Any, rules: List[Dict[str, Any]]) -> Any:
    """``run`` with a stop for the expression queries of ``rules``; ``None`` when it has none."""
    if not _has_expressions(rules):
        return None
    from fluid_build.providers.quality_expressions import with_duckdb_timeout

    return with_duckdb_timeout(conn, run)


def _why(exc: BaseException) -> str:
    """Why a path cannot be read, in words: the system's text for an OS error."""
    if isinstance(exc, OSError) and exc.errno:
        return os.strerror(exc.errno)
    return str(exc)


def _relation(conn: Any, read_fn: str, path: str) -> str:
    """The file at ``path`` as a relation of a check's SQL. Of a JSON file it holds also the later
    values of a field that is null at first (:func:`json_read`)."""
    relation = f"{read_fn}({quote_ansi_string_literal(path)})"
    if read_fn != "read_json_auto":
        return relation
    select = "SELECT * FROM "
    try:
        return json_read(conn, f"{select}{relation}")[len(select) :]
    except Exception:  # noqa: BLE001 - the check's own query reports it
        return relation


def _build_duckdb_table_ref(schema_name: str, table_name: str) -> str:
    """Build a quoted ``"schema"."table"`` reference for a DuckDB-native table.

    Both identifiers are routed through the central
    :func:`~fluid_build.providers._sql_safety.validate_ident` allowlist
    (alphanumeric + underscore, must start with a letter/underscore) so a
    contract cannot smuggle SQL through ``binding.location.{schema,table}``.
    A malicious value such as a double-quote-bearing table name (which would
    otherwise close the identifier quote and let ``ATTACH``/``COPY ... TO``
    statements run) raises :class:`ValueError` before any query is built —
    fail-closed, mirroring the parquet/csv branches that route the file path
    through :func:`quote_ansi_string_literal`.
    """
    return f'"{validate_ident(schema_name)}"."{validate_ident(table_name)}"'


#: The formats that store no column types, by the ``format`` a schema read records (the file's
#: suffix without its dot): DuckDB reads each column's type from its values, so a decimal comes
#: back as DOUBLE (BIGINT when every value is a whole number). The value names the file kind.
_INFERRED_FORMATS = {
    "csv": "csv",
    "tsv": "tsv",
    "json": "json",
    "jsonl": "json",
    "ndjson": "json",
}


def _file_kind(schema: ResourceSchema) -> Optional[str]:
    """``csv``, ``tsv`` or ``json`` when the schema was read from a file that stores no column
    types, else ``None``. A cached schema comes back as it was written, so a ``format`` that is
    not a name reads as none."""
    metadata = schema.metadata if isinstance(schema.metadata, dict) else {}
    name = metadata.get("format")
    return _INFERRED_FORMATS.get(name) if isinstance(name, str) else None


#: Where a schema keeps ``{column: nulls}`` of the required columns, by lower-cased name.
_NULLS = "required_nulls"


def _null_counts(schema: ResourceSchema) -> Dict[str, int]:
    """The null counts read with ``schema``: none for a file that could not be counted."""
    metadata = schema.metadata if isinstance(schema.metadata, dict) else {}
    counts = metadata.get(_NULLS)
    return dict(counts) if isinstance(counts, dict) else {}


def _null_issue(name: str, nulls: int, rows: Optional[int]) -> ValidationIssue:
    return ValidationIssue(
        severity="error",
        category="mode_mismatch",
        message=f"Required field '{name}' holds {nulls} null value{'' if nulls == 1 else 's'}"
        + (f" in {rows} rows" if rows is not None else ""),
        path=f"fields.{name}.mode",
        expected="REQUIRED",
        actual=f"{nulls} null",
        suggestion=f"Fill '{name}' in the build, or declare it with required: false",
    )


def _names_one_file(path: str) -> bool:
    """Whether a reference's ``path`` is a file, whatever its name looks like: DuckDB would take
    ``b[1].parquet`` for a pattern and read a ``b1.parquet`` beside it. ``<directory>/*.parquet``
    stands for a directory, also when a file in it has that very name."""
    return not os.path.basename(path).startswith("*.") and os.path.isfile(path)


def _scoped_reference(
    scope: Any, workspace: Any, head: str, column: str, env: Any
) -> Tuple[Any, Any]:
    """``(file, None)`` for the file ``head.column`` reads, or ``(None, why)`` it may not be read.

    The label is the contract author's: a head that cannot name a product in ``scope`` is refused
    before the workspace is read, and the product the workspace chose is checked again before its
    file is granted (``util.column_reference.ReferenceScope``).
    """
    from fluid_build.build_runners._reference_files import resolve_reference_file
    from fluid_build.util.column_reference import reference_refusal

    if scope is None or not scope.may_name(head):
        return None, str(reference_refusal(scope, head))
    try:
        ref = resolve_reference_file(workspace, head, column, env=env, logger=LOG)
    except LookupError as exc:
        return None, str(exc)
    why = reference_refusal(scope, ref.product_id)
    return (None, why) if why is not None else (ref, None)


def _written_elsewhere(config: Dict[str, Any], resource_spec: Dict[str, Any]) -> str:
    """Why the local provider lands no Parquet file for ``resource_spec``, a local Iceberg expose
    another engine writes (a Spark build, through its catalog), else ``""``. The contract being
    checked, when ``config`` holds it, says which exposes the provider lands; without it the
    binding alone decides and the answer is ``""``."""
    contract = config.get("contract")
    if not isinstance(contract, dict):
        return ""
    from fluid_build.providers.local.planner import local_iceberg_written_elsewhere

    return local_iceberg_written_elsewhere(contract, resource_spec)


def _quality_not_run(
    config: Dict[str, Any], resource_spec: Dict[str, Any]
) -> List[ValidationIssue]:
    """The note that the quality checks of a local Iceberg expose another engine writes are not
    run (:func:`_written_elsewhere`), else no issue."""
    why = _written_elsewhere(config, resource_spec)
    message = f"Quality checks not run: the table is {why}"
    return [ValidationIssue("info", "quality", message, path="contract.dq.rules")] if why else []


class LocalValidationProvider(ValidationProvider):
    """Validation provider for local files using DuckDB."""

    decimal_stand_ins = ("DOUBLE", "BIGINT")

    TYPE_MAPPINGS: Dict[str, List[str]] = {
        "VARCHAR": ["VARCHAR", "STRING", "TEXT", "CHAR", "JSON", "JSONB"],
        "BIGINT": [
            "BIGINT",
            "INT",
            "INTEGER",
            "SMALLINT",
            "TINYINT",
            "INT64",
            "HUGEINT",
            "UBIGINT",
            "UINTEGER",
        ],
        "DOUBLE": ["DOUBLE", "FLOAT", "REAL", "DECIMAL", "NUMERIC", "FLOAT64"],
        "BOOLEAN": ["BOOLEAN", "BOOL"],
        "DATE": ["DATE"],
        "TIMESTAMP": [
            "TIMESTAMP",
            "DATETIME",
            "TIMESTAMP_NTZ",
            "TIMESTAMPTZ",
            "TIMESTAMP WITH TIME ZONE",
        ],
        "TIME": ["TIME"],
        "BLOB": ["BLOB", "BINARY", "BYTES", "VARBINARY"],
        "JSON": ["JSON", "JSONB", "VARIANT", "PARQUET_VARIANT"],
        "LIST": ["LIST", "ARRAY"],
        "STRUCT": ["STRUCT", "OBJECT", "RECORD"],
    }

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.base_dir = config.get("base_dir", ".")
        #: The overlay this run reads the other products' contracts with (reference rules).
        self.env = config.get("env")
        #: Where the contract may declare an output (:meth:`_output_file`), looked up once.
        self._roots: Optional[List[Any]] = None
        self._duckdb = None

    def _get_duckdb(self):
        """Lazy-load duckdb module."""
        if self._duckdb is None:
            try:
                import duckdb

                self._duckdb = duckdb
            except ImportError:
                raise RuntimeError(
                    "duckdb is required for local validation. Install with: pip install 'duckdb>=1.5,<3'"
                )
        return self._duckdb

    def _connect(
        self,
        database: str = ":memory:",
        *,
        allow: DuckDBAllowlist,
        read_only: bool = False,
        config: Optional[Dict[str, Any]] = None,
    ):
        """A sandboxed DuckDB confined to ``allow`` (see ``_duckdb_sandbox``).

        Every connection this provider opens goes through here: the quality
        rules it runs are contract input, so each reaches the one file it
        checks and nothing else.

        The session zone is UTC, set before the sandbox locks the configuration: DuckDB
        takes it from the machine, and the date of a ``TIMESTAMPTZ``, ``CURRENT_DATE`` and
        the age of a zone-less timestamp go through it, so a rule's verdict would depend on
        where it ran. It is set once connected and not as a start-up option, because that
        option makes DuckDB load its ICU extension while it connects, which it cannot do
        without a network or a writable home folder. A zone the caller names itself is kept.
        """
        self._get_duckdb()  # a base install has none: say what to install, not a bare ImportError
        return secure_duckdb_connect(
            database,
            allow=allow,
            read_only=read_only,
            config=config,
            before_lock=None if "TimeZone" in (config or {}) else self._pin_zone,
            contract_dir=self.base_dir,
        )

    def _pin_zone(self, con: Any) -> None:
        """Set the zone of ``con`` and of its cursors to UTC (``GLOBAL``, as a cursor is a
        connection of its own). A DuckDB without a ``TimeZone`` setting goes on, with a warning
        (:func:`~fluid_build.providers._duckdb_compat.pin_session_zone_to_utc`)."""
        self._get_duckdb()
        pin_session_zone_to_utc(con)

    @property
    def provider_name(self) -> str:
        return "local"

    def validate_connection(self) -> bool:
        """Local provider is always reachable."""
        try:
            conn = self._connect(allow=DuckDBAllowlist.none())
            conn.execute("SELECT 1").fetchall()
            conn.close()
            return True
        except Exception:
            return False

    def get_resource_schema(self, resource_spec: Dict[str, Any]) -> Optional[ResourceSchema]:
        """Introspect a local file using DuckDB's auto-detection."""
        try:
            file_path, abs_path, refused = self._output_file(resource_spec)
            if refused is not None:
                raise ValueError(refused)
            if not file_path or not abs_path or not Path(abs_path).exists():
                return None

            path = Path(file_path)
            ext = path.suffix.lower()
            # The one file this introspects; a .duckdb file is opened read-only
            # below, and the sandbox grants a read-only database file itself.
            conn = self._connect(
                allow=DuckDBAllowlist.none().with_one_file(abs_path, within=self._roots or ())
            )

            try:
                # DuckDB native database file — connect and query the table directly
                if ext in (".duckdb", ".db"):
                    binding = resource_spec.get("binding", {})
                    loc = binding.get("location", {})
                    schema_name = loc.get("schema", "main")
                    table_name = loc.get("table", "")
                    if not table_name:
                        LOG.warning("DuckDB binding: no table specified in location")
                        return None
                    # Validate identifiers BEFORE opening the on-disk DB so a
                    # malicious schema/table never reaches a query (fail-closed).
                    table_ref = _build_duckdb_table_ref(schema_name, table_name)
                    conn.close()
                    conn = self._connect(abs_path, allow=DuckDBAllowlist.none(), read_only=True)
                    describe_sql = f"DESCRIBE SELECT * FROM {table_ref}"
                    rows = conn.execute(describe_sql).fetchall()
                    fields: List[FieldSchema] = []
                    for row in rows:
                        fields.append(FieldSchema(name=row[0], type=row[1], mode="NULLABLE"))
                    count_row = first_row(conn.execute(f"SELECT COUNT(*) FROM {table_ref}"))
                    row_count = count_row[0] if count_row else None
                    nulls = self._required_nulls(conn, table_ref, fields, resource_spec, row_count)
                    size_bytes = Path(abs_path).stat().st_size
                    conn.close()
                    return ResourceSchema(
                        resource_type=ResourceType.TABLE,
                        fully_qualified_name=table_ref,
                        fields=fields,
                        row_count=row_count,
                        size_bytes=size_bytes,
                        metadata={_NULLS: nulls},
                    )

                if ext in (".parquet", ".pq"):
                    read_fn = "read_parquet"
                elif ext in (".csv", ".tsv"):
                    read_fn = "read_csv_auto"
                elif ext in (".json", ".jsonl", ".ndjson"):
                    read_fn = "read_json_auto"
                else:
                    LOG.warning("Unsupported file extension: %s", ext)
                    return None

                # Use parameterised path – DuckDB read functions accept a string literal
                relation = _relation(conn, read_fn, abs_path)
                rows = conn.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()

                fields: List[FieldSchema] = []
                for row in rows:
                    col_name = row[0]
                    col_type = row[1]
                    fields.append(
                        FieldSchema(
                            name=col_name,
                            type=col_type,
                            mode="NULLABLE",
                        )
                    )

                # Row count
                quoted_path = quote_ansi_string_literal(abs_path)
                count_row = first_row(
                    conn.execute(f"SELECT COUNT(*) FROM {read_fn}({quoted_path})")
                )
                row_count = count_row[0] if count_row else None

                # The nulls are counted without the types DuckDB guessed from the first rows: a
                # later value that does not fit its column would end the query.
                untyped = {
                    "read_csv_auto": ", all_varchar=true, allow_quoted_nulls=false",
                    "read_json_auto": ", maximum_depth=1",
                }.get(read_fn, "")
                nulls = self._required_nulls(
                    conn,
                    f"{read_fn}({quoted_path}{untyped})",
                    fields,
                    resource_spec,
                    row_count,
                    as_text=read_fn == "read_csv_auto",
                )

                # File size
                size_bytes = Path(abs_path).stat().st_size

                return ResourceSchema(
                    resource_type=ResourceType.TABLE,
                    fully_qualified_name=str(path),
                    fields=fields,
                    row_count=row_count,
                    size_bytes=size_bytes,
                    last_modified=str(Path(abs_path).stat().st_mtime),
                    metadata={
                        "format": ext.lstrip("."),
                        "read_function": read_fn,
                        _NULLS: nulls,
                    },
                )
            finally:
                conn.close()

        except Exception as e:
            raise Exception(f"Error reading local file: {str(e)}") from e

    def required_columns(self, resource_spec: Dict[str, Any]) -> Dict[str, bool]:
        """``{column: holds text}`` of the columns the contract requires, by lower-cased name.

        The null counts of a schema are counted for these, so a cached schema answers only for
        a contract that asks the same (``ContractValidator._resource_cache_key``)."""
        text = self.normalize_type("VARCHAR")
        return {
            f.name.lower(): self.normalize_type(str(f.type).split("(")[0].strip()) == text
            for f in self._extract_expected_fields(resource_spec)
            if f.mode.upper() == "REQUIRED"
        }

    def _required_nulls(
        self,
        conn: Any,
        source: str,
        fields: List[FieldSchema],
        resource_spec: Dict[str, Any],
        rows: Optional[int],
        *,
        as_text: bool = False,
    ) -> Dict[str, int]:
        """``{column: nulls}`` in ``source``, for the columns the contract requires.

        forge reads no constraint from a file, and CSV and JSON have no place for one, so the
        data is asked. ``as_text`` is a CSV file read as text: an empty value is then a null of
        a number or a date, and a value of a text column when it is quoted. Empty when the
        file cannot be counted: the columns are then judged by their mode, as before."""
        required = self.required_columns(resource_spec)
        names = [f.name for f in fields if f.name.lower() in required]
        if not names:
            return {}
        held = []
        for name in names:
            column = quote_identifier_for("duckdb", name)
            if as_text and not required[name.lower()]:
                column = f"NULLIF(TRIM({column}), '')"
            held.append(f"COUNT({column})")
        try:
            counted = first_row(conn.execute(f"SELECT COUNT(*), {', '.join(held)} FROM {source}"))
        except Exception as exc:  # noqa: BLE001 - the schema was read; only this check is left out
            LOG.debug("required_nulls_not_counted err=%s", type(exc).__name__)
            return {}
        if not counted or counted[0] != rows:
            return {}  # this read took a header for a row, or a row for a header
        return {
            name.lower(): counted[0] - held for name, held in zip(names, counted[1:], strict=True)
        }

    def validate_resource(
        self,
        contract_spec: Dict[str, Any],
        actual_schema: Optional[ResourceSchema],
    ) -> ValidationResult:
        """Validate a local file against the contract."""
        issues: List[ValidationIssue] = []
        resource_name = contract_spec.get("id") or contract_spec.get("exposeId") or "unknown"

        if actual_schema is None:
            file_path, _, refused = self._output_file(contract_spec)
            file_path = file_path or "unknown"
            issues.append(
                ValidationIssue(
                    severity="error",
                    category="missing_resource",
                    message=refused or f"File '{file_path}' does not exist",
                    path="exposes[].binding.location",
                    expected=file_path,
                    actual=None,
                    suggestion="Verify the file path and ensure data has been generated",
                )
            )
            return ValidationResult(
                resource_name=resource_name,
                success=False,
                issues=issues,
                schema=None,
            )

        expected_fields = self._extract_expected_fields(contract_spec)
        if expected_fields:
            nulls = _null_counts(actual_schema)
            required = {f.name.lower() for f in expected_fields if f.mode.upper() == "REQUIRED"}
            said = {f.name.lower(): f.type for f in expected_fields}
            schema_issues = self.compare_schemas(
                expected_fields,
                [
                    replace(f, mode="REQUIRED") if f.name.lower() in required & set(nulls) else f
                    for f in (
                        # A column without any value has no type that could be another one.
                        (
                            replace(f, type=said[f.name.lower()])
                            if has_no_value(str(f.type)) and f.name.lower() in said
                            else f
                        )
                        for f in actual_schema.fields
                    )
                ],
                inferred_from=_file_kind(actual_schema),
            )
            # A CSV or TSV with a header and no rows has names and no types: DuckDB calls every
            # column text, so only the names are compared.
            if actual_schema.row_count == 0 and _file_kind(actual_schema) in ("csv", "tsv"):
                schema_issues = [i for i in schema_issues if i.category != "type_mismatch"]
            issues.extend(schema_issues)
            issues.extend(
                _null_issue(field.name, nulls[field.name.lower()], actual_schema.row_count)
                for field in expected_fields
                if field.name.lower() in required and nulls.get(field.name.lower())
            )

        if actual_schema.row_count == 0:
            issues.append(
                ValidationIssue(
                    severity="warning",
                    category="empty_table",
                    message=f"File '{actual_schema.fully_qualified_name}' has no rows",
                    path="exposes[].binding.location",
                    expected="> 0 rows",
                    actual="0 rows",
                    suggestion="Verify data has been generated",
                )
            )

        unpublished = self._publish_issue(contract_spec)
        if unpublished is not None:
            issues.append(unpublished)

        sla = contract_spec.get("sla", {})
        if "row_count_min" in sla and actual_schema.row_count is not None:
            min_rows = sla["row_count_min"]
            if actual_schema.row_count < min_rows:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        category="row_count_below_threshold",
                        message=f"File has {actual_schema.row_count} rows, below minimum of {min_rows}",
                        path="exposes[].sla.row_count_min",
                        expected=f">= {min_rows} rows",
                        actual=f"{actual_schema.row_count} rows",
                        suggestion="Check data generation pipeline",
                    )
                )

        return ValidationResult(
            resource_name=resource_name,
            success=len([i for i in issues if i.severity == "error"]) == 0,
            issues=issues,
            schema=actual_schema,
        )

    def normalize_type(self, provider_type: str) -> str:
        upper = provider_type.upper()
        for standard, variants in self.TYPE_MAPPINGS.items():
            if upper == standard or upper in variants:
                return standard
        return upper

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _resolve_path(
        self, resource_spec: Dict[str, Any], anchor: Optional[str] = None
    ) -> Optional[str]:
        """Resolve the local file path from a resource spec, against ``anchor`` or ``base_dir``."""
        binding = resource_spec.get("binding", {})
        location = binding.get("location", {})

        # location.path is standard for local bindings
        path = location.get("path")
        lands = asks_local_provider_for_iceberg(binding) and not _written_elsewhere(
            self.config, resource_spec
        )
        if not path and lands:
            from fluid_build.providers.local.iceberg_publish import landing_file

            path = landing_file(resource_spec)
        if not path:
            props = location.get("properties", {})
            path = props.get("path")

        if not path:
            return None

        # Resolve relative to base_dir, after ``{{ env.NAME }}`` is resolved the
        # way the build runner resolves it before it writes (see
        # ``fluid_build.util.binding_paths``); an absolute result is kept as is.
        resolved = str(resolve_binding_path(str(path), anchor or self.base_dir))
        # An Iceberg expose's rows are landed as Parquet, whatever its path's suffix.
        if lands:
            return local_provider_landing(resolved, binding.get("format"))[0]
        return resolved

    def _output_file(
        self, resource_spec: Dict[str, Any]
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """``(path, file, why)``: the output's path (:meth:`_resolve_path`), the file to open for
        it, and why it may not be read. Every read of an output's rows or columns goes through
        here, before anything looks whether a file is there.

        A contract may read an output where it may write one, as ``fluid verify`` reads it
        (``_duckdb_sandbox.declared_output``). ``file`` is ``None`` for a URL, which this
        provider does not read, and for a path that is refused.
        """
        path = self._resolve_path(resource_spec)
        if not path or is_remote_uri(path):
            return path, None, None
        # The real folder of the contract, as ``fluid verify`` anchors it: one reached through a
        # link has the parent the file system gives it, and a ``~`` in a folder's name is a name.
        folder = os.path.realpath(self.base_dir)
        if self._roots is None:
            self._roots = declaration_roots(folder)
        location = self._resolve_path(resource_spec, folder) or path
        return (path, *declared_output(location, within=self._roots))

    def resource_refusal(self, resource_spec: Dict[str, Any]) -> Optional[str]:
        """Why the output may not be read (:meth:`_output_file`), or ``None``."""
        return self._output_file(resource_spec)[2]

    def _publish_issue(self, contract_spec: Dict[str, Any]) -> Optional[ValidationIssue]:
        """For a local Iceberg expose: an error when its last publish failed or sent
        another file, a warning when none is recorded (another engine may write it)."""
        if not asks_local_provider_for_iceberg(contract_spec.get("binding")) or _written_elsewhere(
            self.config, contract_spec
        ):
            return None
        from fluid_build.providers.local.iceberg_publish import publish_state

        state = publish_state(
            contract_spec, Path(self.base_dir), self._resolve_path(contract_spec) or ""
        )
        if state is None:
            return None
        recorded = state[0] != "no_record"
        return ValidationIssue(
            severity="error" if recorded else "warning",
            # the categories ``fluid test`` shows: a table that is not there, or a note
            category="missing_resource" if recorded else "metadata",
            message=state[1] if recorded else f"{state[1]}: this checks the file only",
            path="exposes[].binding",
            expected="the file published into the table",
            actual=state[0],
            suggestion=(
                "Run fluid apply, with --mode amend-and-build when a build runner lands the file."
            ),
        )

    @staticmethod
    def _extract_expected_fields(resource_spec: Dict[str, Any]) -> List[FieldSchema]:
        """Extract expected FieldSchema list from contract spec."""
        fields: List[FieldSchema] = []
        schema_fields = resource_spec.get("contract", {}).get("schema", [])
        if not schema_fields:
            schema_fields = resource_spec.get("schema", [])

        for f in schema_fields:
            if isinstance(f, dict):
                mode = f.get("mode", "NULLABLE")
                if "required" in f:
                    mode = "REQUIRED" if f["required"] else "NULLABLE"
                elif "nullable" in f:
                    mode = "NULLABLE" if f["nullable"] else "REQUIRED"
                fields.append(
                    FieldSchema(
                        name=f.get("name", ""),
                        type=f.get("type", "STRING"),
                        mode=mode,
                        description=f.get("description"),
                    )
                )
        return fields

    def _with_references(
        self,
        allow: DuckDBAllowlist,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
        names: PlainNames,
    ):
        """``(allow, resolve_reference)``: the files the reference rules read, granted.

        A ``valid_values`` column that declares ``labels.references: <product>.<column>`` is
        checked against that product's file (``build_runners._reference_files``). The file is
        read by the rules' SQL, so it is granted here, before the connection locks its
        configuration, one file per reference and only inside the directories the contract may
        declare files in (``DuckDBAllowlist.with_declared``: its own directory, its workspace
        and the operator's ``FLUID_DUCKDB_ALLOWED_DIRS``). A reference that cannot be resolved,
        or whose file is outside them or does not exist yet, leaves its rule "not executed"
        with the reason, never passed. ``names`` holds the names the SQL calls the files by.
        """
        from fluid_build.providers.quality_engine import rule_references

        wanted = rule_references(rules, expose_columns(resource_spec), self.fluid_version)
        if not wanted:
            return allow, None
        from fluid_build.build_runners._reference_files import open_workspace, require_present

        contract_dir = Path(self.base_dir).resolve()
        # As the local provider confines its own declarations: the contract's directory unless
        # it is a broad one ($HOME, a temp directory), and the vetted workspace with its roots.
        within = declaration_roots(contract_dir)
        workspace = open_workspace(contract_dir)
        found: Dict[Any, Any] = {}
        refused: Dict[Any, str] = {}
        # Whose references the rules may follow (``util.column_reference.ReferenceScope``);
        # without one, a reference rule reads no other product.
        scope = self.config.get("reference_scope")
        for product, column in wanted:
            ref, why = _scoped_reference(scope, workspace, product, column, self.env)
            if why is not None:
                refused[(product, column)] = why
                continue
            try:
                granted = allow.with_declared(ref.path, within=within)
                one_file = _names_one_file(ref.path)
                if one_file:
                    granted = allow.with_one_file(ref.path, within=within)
            except DuckDBSandboxError as exc:
                refused[(product, column)] = spell(exc.what)
                continue
            except (OSError, ValueError) as exc:
                # A path the file system cannot resolve (a NUL in it, a name too long).
                refused[(product, column)] = f"{ref.path!r} cannot be read ({_why(exc)})"
                continue
            try:
                # Only now that the path is inside the roots: a path outside them is not asked about.
                require_present(ref)
            except LookupError as exc:
                refused[(product, column)] = str(exc)
                continue
            try:
                named = names.file(ref.path) if one_file else names.pattern(ref.path)
            except DuckDBSandboxError as exc:
                refused[(product, column)] = spell(exc.what)
                continue
            allow = granted
            found[(product, column)] = replace(ref, path=named)

        def resolve(product: str, column: str) -> str:
            key = (product, column)
            if key in refused:
                raise LookupError(refused[key])
            return found[key].table_ref

        return allow, resolve

    def run_quality_results(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> Optional[List[Any]]:
        """Every rule's result, passes included, so a report pairs each result with its own
        rule (ids that repeat, or hold a dot, stay apart). ``None`` when the file could not be
        read at all: the generic issue of :meth:`run_quality_checks` then says so."""
        out = self._quality(resource_spec, rules)
        return out if out and all(isinstance(r, QualityCheckResult) for r in out) else None

    def run_quality_checks(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[ValidationIssue]:
        """Execute DQ rules against a local file via DuckDB."""
        out = self._quality(resource_spec, rules)
        if out and all(isinstance(r, QualityCheckResult) for r in out):
            return quality_results_to_issues(out)
        return out

    def _quality(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[Any]:
        """Execute DQ rules against a local file via DuckDB: every rule's ``QualityCheckResult``,
        or, when the file cannot be read at all, the generic ``ValidationIssue`` for it."""
        with PlainNames() as names:
            return self._quality_by(names, resource_spec, rules)

    def _quality_by(
        self, names: PlainNames, resource_spec: Dict[str, Any], rules: List[Dict[str, Any]]
    ) -> List[Any]:
        """:meth:`_quality`, with the files called by ``names`` in its SQL."""
        if skipped := _quality_not_run(self.config, resource_spec):
            return skipped
        file_path, abs_path, refused = self._output_file(resource_spec)
        if refused is not None:
            return [
                ValidationIssue(
                    severity="error",
                    category="quality",
                    message=f"Cannot run quality checks: {refused}",
                    path="contract.dq.rules",
                )
            ]
        if not file_path:
            return [
                ValidationIssue(
                    severity="warning",
                    category="quality",
                    message="Cannot run quality checks: unable to resolve file path",
                    path="contract.dq.rules",
                )
            ]
        if not abs_path or not Path(abs_path).exists():
            return [
                ValidationIssue(
                    severity="warning",
                    category="quality",
                    message=f"Cannot run quality checks: file '{file_path}' not found",
                    path="contract.dq.rules",
                )
            ]
        ext = Path(file_path).suffix.lower()

        # DuckDB native database: connect directly and query the bound table
        if ext in (".duckdb", ".db"):
            binding = resource_spec.get("binding", {})
            loc = binding.get("location", {})
            schema_name = loc.get("schema", "main")
            table_name = loc.get("table", "")
            if not table_name:
                return [
                    ValidationIssue(
                        severity="warning",
                        category="quality",
                        message="DuckDB binding missing location.table — cannot run quality checks",
                        path="contract.dq.rules",
                    )
                ]
            # Validate identifiers BEFORE opening the on-disk DB so a malicious
            # schema/table never reaches a query (fail-closed, mirroring the
            # parquet/csv branches that route the path through
            # ``quote_ansi_string_literal``).
            try:
                table_ref = _build_duckdb_table_ref(schema_name, table_name)
            except ValueError as exc:
                LOG.warning("local_validation.invalid_duckdb_identifier err=%s", exc)
                return [
                    ValidationIssue(
                        severity="error",
                        category="quality",
                        message=(
                            "DuckDB binding has an invalid location.schema/location.table "
                            "identifier — refusing to run quality checks"
                        ),
                        path="exposes[].binding.location",
                    )
                ]
            allow, resolver = self._with_references(
                DuckDBAllowlist.none(), resource_spec, rules, names
            )
            conn = self._connect(
                abs_path, allow=allow, read_only=True, config=_expression_config(rules)
            )
            try:

                def _exec(sql):
                    confine_connection_sql(conn, sql)
                    return conn.execute(sql).fetchall()

                results = execute_quality_checks(
                    rules=rules,
                    table_ref=table_ref,
                    execute_fn=_exec,
                    dialect="ansi",
                    columns=expose_columns(resource_spec),
                    resolve_reference=resolver,
                    expression_execute_fn=_timed(conn, _exec, rules),
                    fluid_version=self.fluid_version,
                )
                return results
            finally:
                conn.close()

        if ext in (".parquet", ".pq"):
            read_fn = "read_parquet"
        elif ext in (".csv", ".tsv"):
            read_fn = "read_csv_auto"
        elif ext in (".json", ".jsonl", ".ndjson"):
            read_fn = "read_json_auto"
        else:
            return [
                ValidationIssue(
                    severity="warning",
                    category="quality",
                    message=f"Unsupported file format for quality checks: {ext}",
                    path="contract.dq.rules",
                )
            ]
        # The rules are contract input: they reach the file they check and the ones they refer to.
        allow, resolver = self._with_references(
            DuckDBAllowlist.none().with_one_file(abs_path, within=self._roots or ()),
            resource_spec,
            rules,
            names,
        )
        try:
            named = names.file(abs_path, alone=resolver is None)
        except DuckDBSandboxError as exc:
            return [
                ValidationIssue(
                    severity="error",
                    category="quality",
                    message=f"Cannot run quality checks: {spell(exc.what)}. {spell(exc.fix)}",
                    path="contract.dq.rules",
                )
            ]
        conn = self._connect(allow=allow, config=_expression_config(rules))
        try:
            table_ref = _relation(conn, read_fn, named)

            def _exec(sql):
                confine_connection_sql(conn, sql)
                return conn.execute(sql).fetchall()

            results = execute_quality_checks(
                rules=rules,
                table_ref=table_ref,
                execute_fn=_exec,
                dialect="ansi",
                columns=expose_columns(resource_spec),
                resolve_reference=resolver,
                expression_execute_fn=_timed(conn, _exec, rules),
                fluid_version=self.fluid_version,
            )
            return results
        finally:
            conn.close()

    #: The file formats the invariants check reads as one view each.
    _VIEW_READERS = {
        ".parquet": "read_parquet",
        ".pq": "read_parquet",
        ".csv": "read_csv_auto",
        ".tsv": "read_csv_auto",
        ".json": "read_json_auto",
        ".jsonl": "read_json_auto",
        ".ndjson": "read_json_auto",
    }

    def run_invariants(self, contract: Dict[str, Any]) -> Optional[List[Any]]:
        """Judge the contract's rules about valid data on DuckDB: one view per expose that is a
        file this run can read, every such file on the sandbox allowlist and no other path. Each
        is read by a name that stands for it alone, so one output is never read for another.
        An expose that is not a readable file (a DuckDB database, a missing file, a table another
        engine writes) has no view, so a rule that reads it is listed as not executed."""
        with PlainNames() as names:
            return self._invariants_by(names, contract)

    def _invariants_by(self, names: PlainNames, contract: Dict[str, Any]) -> Optional[List[Any]]:
        """:meth:`run_invariants`, with the files called by ``names`` in its SQL."""
        from fluid_build import fluid_sql as fs
        from fluid_build.providers import quality_invariants as qi
        from fluid_build.providers.quality_engine import QueryTimeout
        from fluid_build.providers.quality_expressions import with_duckdb_timeout

        if not qi.declared_rules(contract):
            return []
        files: Dict[str, tuple] = {}
        for expose in contract.get("exposes") or []:
            if not isinstance(expose, dict) or not isinstance(expose.get("exposeId"), str):
                continue
            binding = expose.get("binding")
            if not isinstance(binding, dict) or binding.get("platform") != "local":
                continue
            if _written_elsewhere(self.config, expose):
                continue  # not read: a rule that reads this expose is not executed
            try:
                path, file, _ = self._output_file(expose)
                reader = self._VIEW_READERS.get(Path(path).suffix.lower()) if path else None
                if reader and file and Path(file).is_file():
                    files[expose["exposeId"]] = (file, reader)
            except Exception:  # noqa: BLE001 - one odd expose has no view; the others still run
                continue
        # Each file is granted only inside the roots a contract may declare files in (the
        # contract's directory or the workspace), as a reference check grants its upstream's file;
        # a path outside them has no view, so a rule that reads it is not executed.
        within = declaration_roots(Path(self.base_dir).resolve())
        allow = DuckDBAllowlist.none()
        for expose_id, (path, reader) in list(files.items()):
            try:
                allow = allow.with_one_file(path, within=within)
            except (DuckDBSandboxError, OSError, ValueError):
                del files[expose_id]
        conn = self._connect(
            ":memory:", allow=allow, config=_expression_config([{"type": "expression"}])
        )
        try:
            table_of: Dict[str, str] = {}
            duckdb = self._get_duckdb()
            for expose_id, (path, reader) in files.items():
                try:
                    name = fs.sql_name("duckdb", expose_id)
                    named = names.file(path, alone=len(files) == 1)
                    sql = f"CREATE VIEW {name} AS SELECT * FROM {_relation(conn, reader, named)}"
                    confine_connection_sql(conn, sql)
                    # binding the view reads the file's header, so it is stopped like a query
                    with_duckdb_timeout(conn, lambda text: conn.execute(text))(sql)
                except (duckdb.Error, DuckDBSandboxError, ValueError, QueryTimeout):
                    continue  # no view: a rule that reads this expose is not executed
                table_of[expose_id] = name

            def run(statement: str) -> Any:
                confine_connection_sql(conn, statement)
                return conn.execute(statement).fetchall()

            return qi.judge(
                qi.StatementConnection(with_duckdb_timeout(conn, run)),
                contract,
                dialect="duckdb",
                table_of=table_of,
            )
        finally:
            conn.close()
