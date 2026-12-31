# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Snowflake validation provider.

Implements the ValidationProvider interface for validating FLUID contracts
against actual Snowflake resources via INFORMATION_SCHEMA queries.
"""

from __future__ import annotations

import logging
import re
from contextlib import ExitStack, contextmanager
from typing import Any, Dict, Iterator, List, Optional

from fluid_build.providers._sql_safety import validate_ident
from fluid_build.providers.quality_engine import (
    QualityCheckResult,
    execute_quality_checks,
    expose_columns,
    quality_results_to_issues,
    rule_columns,
)
from fluid_build.providers.validation_provider import (
    FieldSchema,
    ResourceSchema,
    ResourceType,
    ValidationIssue,
    ValidationProvider,
    ValidationResult,
)
from fluid_build.util.dq_checks import reads_as_0_8


def _build_sf_table_ref(fqn: tuple) -> str:
    """Build a per-part double-quoted ``"DB"."SCHEMA"."TABLE"`` reference.

    Each of the three identifier parts is validated independently via
    :func:`validate_ident` and quoted on its own — so a double-quote
    smuggled into any single part can never break out of its quote pair.
    Raises ``ValueError`` (fail-closed) on any invalid part.
    """
    database, schema, table = fqn
    return (
        f'"{validate_ident(database)}".' f'"{validate_ident(schema)}".' f'"{validate_ident(table)}"'
    )


try:
    from fluid_build.providers.snowflake.connection import SnowflakeConnection

    SNOWFLAKE_AVAILABLE = True
except ImportError:
    SNOWFLAKE_AVAILABLE = False
    SnowflakeConnection = None  # type: ignore[assignment,misc]

LOG = logging.getLogger("fluid.providers.snowflake_validation")

#: A name Snowflake takes without quotes, and then reads in upper case.
_PLAIN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class SnowflakeValidationProvider(ValidationProvider):
    """Validation provider for Snowflake Data Cloud."""

    # ``get_resource_schema`` selects ``DATA_TYPE`` alone, which is ``NUMBER`` for every exact
    # numeric whatever its precision and scale. ``NUMERIC_PRECISION`` and ``NUMERIC_SCALE``
    # would state them; until the query reads them, a declared ``decimal(p,s)`` is checked
    # as a ``NUMBER`` and nothing is said about what the query cannot see.
    reports_type_parameters = False

    # Snowflake type → standard type mapping
    TYPE_MAPPINGS: Dict[str, List[str]] = {
        "STRING": ["VARCHAR", "CHAR", "CHARACTER", "TEXT", "STRING"],
        "NUMBER": [
            "NUMBER",
            "DECIMAL",
            "NUMERIC",
            "INT",
            "INTEGER",
            "BIGINT",
            "SMALLINT",
            "TINYINT",
            "BYTEINT",
            "FLOAT",
            "FLOAT4",
            "FLOAT8",
            "DOUBLE",
            "DOUBLE PRECISION",
            "REAL",
        ],
        "BOOLEAN": ["BOOLEAN", "BOOL"],
        "DATE": ["DATE"],
        # A contract's bare ``TIMESTAMP`` normalises to TIMESTAMP_NTZ, in
        # step with the DDL FLUID itself emits
        # (``providers/snowflake/util/types.py``: timestamp → TIMESTAMP_NTZ)
        # and with Snowflake's own default TIMESTAMP_TYPE_MAPPING. Mapping
        # it to TIMESTAMP_TZ made `fluid test` report a type mismatch on
        # the very table `fluid apply` had just created from the same
        # contract — including the shipped examples/snowflake/smoke one.
        "TIMESTAMP_NTZ": [
            "TIMESTAMP_NTZ",
            "TIMESTAMP",
            "DATETIME",
            "TIMESTAMP WITHOUT TIME ZONE",
        ],
        "TIMESTAMP_LTZ": ["TIMESTAMP_LTZ", "TIMESTAMP WITH LOCAL TIME ZONE"],
        "TIMESTAMP_TZ": ["TIMESTAMP_TZ", "TIMESTAMP WITH TIME ZONE"],
        "TIME": ["TIME"],
        "BINARY": ["BINARY", "VARBINARY", "BYTES"],
        "VARIANT": ["VARIANT", "JSON", "JSONB"],
        "OBJECT": ["OBJECT", "STRUCT"],
        "ARRAY": ["ARRAY"],
    }

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.account = config.get("account", "")
        self.user = config.get("user", "")
        self.password = config.get("password")
        self.private_key_path = config.get("private_key_path")
        self.private_key_passphrase = config.get("private_key_passphrase")
        self.role = config.get("role")
        self.warehouse = config.get("warehouse")
        self.database = config.get("database")
        self.schema = config.get("schema")
        self.oauth_token = config.get("oauth_token")
        self.authenticator = config.get("authenticator")
        # ONE login per provider instance. See :meth:`_connect`.
        self._stack = ExitStack()
        self._conn: Optional[SnowflakeConnection] = None
        self._connect_failure: Optional[BaseException] = None
        # The columns of each table as Snowflake spells them (:meth:`_stored_columns`).
        self._stored: Dict[tuple, List[str]] = {}

    @property
    def provider_name(self) -> str:
        return "snowflake"

    @contextmanager
    def _connect(self) -> Iterator[SnowflakeConnection]:
        """Yield the provider's single, shared Snowflake connection.

        Every check used to open its own connection: one for
        :meth:`validate_connection`, then one each for
        :meth:`get_resource_schema` and :meth:`run_quality_checks` **per
        expose** — ``1 + 2N`` logins for one ``fluid test``. Two consequences,
        both real:

        * A mistyped credential produced ``1 + 2N`` *failed* logins from a
          single command. Snowflake locks a user after 5 consecutive failures
          (15 minutes by default), so a 2-expose contract locked the service
          account on the first bad run — and it locks it for every other job
          sharing that account.
        * Login is the slowest part of a small validation run; N of them are
          pure latency.

        So the connection is opened lazily on first use and reused for the
        rest of the provider's life, and a login *failure* is cached: after
        one failed attempt no further attempt is made, capping a bad-password
        run at exactly one failed login. Call :meth:`close` when done (the
        CLI does); the ``ExitStack`` closes the underlying connection.
        """
        if self._connect_failure is not None:
            raise RuntimeError(
                "Snowflake connection unavailable — an earlier login attempt "
                f"failed and is not retried to avoid account lockout: {self._connect_failure}"
            ) from self._connect_failure
        if self._conn is None:
            connection = SnowflakeConnection(
                account=self.account,
                user=self.user,
                password=self.password,
                private_key_path=self.private_key_path,
                private_key_passphrase=self.private_key_passphrase,
                role=self.role,
                warehouse=self.warehouse,
                database=self.database,
                schema=self.schema,
                oauth_token=self.oauth_token,
                authenticator=self.authenticator,
            )
            try:
                self._conn = self._stack.enter_context(connection)
            except BaseException as exc:
                self._connect_failure = exc
                raise
        yield self._conn

    def close(self) -> None:
        """Close the shared connection. Idempotent."""
        self._stack.close()
        self._conn = None

    def validate_connection(self) -> bool:
        """Test Snowflake connectivity with a simple query."""
        try:
            with self._connect() as conn:
                rows = conn.execute("SELECT 1")
                return rows is not None
        except Exception:
            return False

    def get_resource_schema(self, resource_spec: Dict[str, Any]) -> Optional[ResourceSchema]:
        """Retrieve Snowflake table/view schema via INFORMATION_SCHEMA."""
        try:
            fqn = self._extract_fqn(resource_spec)
            if not fqn:
                return None

            db, sch, tbl = fqn
            # Validate every identifier BEFORE it reaches SQL. ``db`` is
            # interpolated unquoted into ``FROM {db}.INFORMATION_SCHEMA.*`` and
            # all three parts are quoted into the row-count query, so an
            # unvalidated value (e.g. a backtick/quote-bearing table from an
            # unconstrained binding) could inject. validate_ident raises on a
            # malicious identifier; fail closed (no schema, no query executed).
            try:
                db = validate_ident(db)
                sch = validate_ident(sch)
                tbl = validate_ident(tbl)
            except ValueError:
                LOG.warning("snowflake_get_resource_schema_invalid_identifier")
                return None

            with self._connect() as conn:
                # Query column metadata
                rows = conn.execute(
                    "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COMMENT "
                    f"FROM {db}.INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "ORDER BY ORDINAL_POSITION",
                    [sch, tbl],
                )

                if not rows:
                    return None

                fields: List[FieldSchema] = []
                for row in rows:
                    col_name, data_type, is_nullable, comment = (
                        row[0],
                        row[1],
                        row[2],
                        row[3] if len(row) > 3 else None,
                    )
                    mode = "NULLABLE" if is_nullable == "YES" else "REQUIRED"
                    fields.append(
                        FieldSchema(
                            name=col_name,
                            type=data_type,
                            mode=mode,
                            description=comment,
                        )
                    )

                self._stored[fqn] = [field.name for field in fields]

                # Fetch row count
                count_rows = conn.execute(f'SELECT COUNT(*) FROM "{db}"."{sch}"."{tbl}"')
                row_count = count_rows[0][0] if count_rows else None

                # Fetch table metadata
                meta_rows = conn.execute(
                    "SELECT TABLE_TYPE, BYTES, LAST_ALTERED, COMMENT "
                    f"FROM {db}.INFORMATION_SCHEMA.TABLES "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                    [sch, tbl],
                )
                metadata: Dict[str, Any] = {}
                size_bytes: Optional[int] = None
                last_modified: Optional[str] = None
                resource_type = ResourceType.TABLE
                if meta_rows:
                    mr = meta_rows[0]
                    table_type = mr[0] if mr[0] else "BASE TABLE"
                    if "VIEW" in table_type.upper():
                        resource_type = ResourceType.VIEW
                    size_bytes = mr[1]
                    last_modified = str(mr[2]) if mr[2] else None
                    metadata["table_type"] = table_type
                    metadata["comment"] = mr[3] if len(mr) > 3 else None

                fqn_str = f'"{db}"."{sch}"."{tbl}"'
                return ResourceSchema(
                    resource_type=resource_type,
                    fully_qualified_name=fqn_str,
                    fields=fields,
                    row_count=row_count,
                    size_bytes=size_bytes,
                    last_modified=last_modified,
                    metadata=metadata,
                )

        except Exception as e:
            raise Exception(f"Error retrieving Snowflake schema: {str(e)}") from e

    def validate_resource(
        self,
        contract_spec: Dict[str, Any],
        actual_schema: Optional[ResourceSchema],
    ) -> ValidationResult:
        """Validate a Snowflake resource against the contract."""
        issues: List[ValidationIssue] = []
        resource_name = contract_spec.get("id") or contract_spec.get("exposeId") or "unknown"

        if actual_schema is None:
            fqn = self._extract_fqn(contract_spec)
            fqn_str = '"{0}"."{1}"."{2}"'.format(*fqn) if fqn else "unknown"
            issues.append(
                ValidationIssue(
                    severity="error",
                    category="missing_resource",
                    message=f"Table '{fqn_str}' does not exist in Snowflake",
                    path="exposes[].binding.location",
                    expected=fqn_str,
                    actual=None,
                    suggestion="Create the table or verify the database/schema/table names",
                )
            )
            return ValidationResult(
                resource_name=resource_name,
                success=False,
                issues=issues,
                schema=None,
            )

        # Compare schemas
        expected_fields = self._extract_expected_fields(contract_spec)
        if expected_fields:
            schema_issues = self.compare_schemas(expected_fields, actual_schema.fields)
            issues.extend(schema_issues)

        # Warn on empty table
        if actual_schema.row_count == 0:
            issues.append(
                ValidationIssue(
                    severity="warning",
                    category="empty_table",
                    message=f"Table '{actual_schema.fully_qualified_name}' has no rows",
                    path="exposes[].binding.location",
                    expected="> 0 rows",
                    actual="0 rows",
                    suggestion="Verify data has been loaded",
                )
            )

        # Check SLA thresholds
        sla = contract_spec.get("sla", {})
        if "row_count_min" in sla and actual_schema.row_count is not None:
            min_rows = sla["row_count_min"]
            if actual_schema.row_count < min_rows:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        category="row_count_below_threshold",
                        message=f"Table has {actual_schema.row_count} rows, below minimum of {min_rows}",
                        path="exposes[].sla.row_count_min",
                        expected=f">= {min_rows} rows",
                        actual=f"{actual_schema.row_count} rows",
                        suggestion="Check data pipeline for issues",
                    )
                )

        return ValidationResult(
            resource_name=resource_name,
            success=len([i for i in issues if i.severity == "error"]) == 0,
            issues=issues,
            schema=actual_schema,
        )

    def normalize_type(self, provider_type: str) -> str:
        """Normalize Snowflake type to a standard form for comparison."""
        upper = provider_type.upper()
        for standard, variants in self.TYPE_MAPPINGS.items():
            if upper == standard or upper in variants:
                return standard
        return upper

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _extract_fqn(
        self,
        resource_spec: Dict[str, Any],
    ) -> Optional[tuple]:
        """Return (database, schema, table) from a resource spec, or None."""
        binding = resource_spec.get("binding", {})
        location = binding.get("location", {})

        database = location.get("database") or self.database
        schema = location.get("schema") or self.schema
        table = location.get("table")

        # Fallback: location.properties (standard FLUID pattern)
        if not table:
            props = location.get("properties", {})
            database = props.get("database") or database
            schema = props.get("schema") or schema
            table = props.get("table")

        if not all([database, schema, table]):
            return None
        return (database, schema, table)

    @staticmethod
    def _extract_expected_fields(resource_spec: Dict[str, Any]) -> List[FieldSchema]:
        """Extract expected FieldSchema list from contract spec."""
        fields: List[FieldSchema] = []
        # Try contract.schema first, then schema directly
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

    def run_quality_results(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> Optional[List[Any]]:
        """Every rule's result for a 0.8.0 contract, so that a rule with nothing to measure is
        not read as one that passed: it raises no issue. ``None`` for an earlier contract,
        whose report is made from :meth:`run_quality_checks`, and when the table could not be
        named."""
        if not reads_as_0_8(self.fluid_version):
            return None
        out = self._quality(resource_spec, rules)
        return out if out and all(isinstance(r, QualityCheckResult) for r in out) else None

    def run_quality_checks(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[ValidationIssue]:
        """Execute DQ rules against Snowflake via SQL."""
        out = self._quality(resource_spec, rules)
        if out and all(isinstance(r, QualityCheckResult) for r in out):
            return quality_results_to_issues(out)
        return out

    def _quality(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[Any]:
        """Each rule's ``QualityCheckResult``, or, when the table cannot be named, the generic
        ``ValidationIssue`` for it."""
        fqn = self._extract_fqn(resource_spec)
        if not fqn:
            return [
                ValidationIssue(
                    severity="warning",
                    category="quality",
                    message="Cannot run quality checks: unable to resolve table reference",
                    path="contract.dq.rules",
                )
            ]
        # Validate + per-part double-quote the FQN before it reaches SQL.
        # ``_build_sf_table_ref`` fails closed on a malicious
        # database/schema/table so no query is ever issued against an
        # unsafe reference.
        try:
            table_ref = _build_sf_table_ref(fqn)
        except ValueError:
            return [
                ValidationIssue(
                    severity="error",
                    category="quality",
                    message=(
                        "Cannot run quality checks: table reference failed "
                        "identifier validation (refusing to execute query)"
                    ),
                    path="exposes[].binding.location",
                )
            ]
        with self._connect() as conn:
            results = execute_quality_checks(
                rules=rules,
                table_ref=self._as_the_contract_spells(conn, fqn, table_ref, resource_spec, rules),
                execute_fn=conn.execute,
                dialect="snowflake",
                columns=expose_columns(resource_spec),
                fluid_version=self.fluid_version,
            )
        return results

    def _stored_columns(self, conn: Any, fqn: tuple) -> List[str]:
        """The names of the table's columns as Snowflake has them, ``[]`` when they could not
        be read: the rules then ask for the names as the contract writes them."""
        if fqn not in self._stored:
            database, schema, table = (validate_ident(part) for part in fqn)
            try:
                rows = conn.execute(
                    f"SELECT COLUMN_NAME FROM {database}.INFORMATION_SCHEMA.COLUMNS "  # nosec B608
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                    [schema, table],
                )
            except Exception as exc:  # noqa: BLE001 - each rule then reports what it meets
                LOG.debug("snowflake_column_names_not_read: %s", type(exc).__name__)
                return []
            self._stored[fqn] = [str(row[0]) for row in rows or []]
        return self._stored[fqn]

    def _as_the_contract_spells(
        self,
        conn: Any,
        fqn: tuple,
        table_ref: str,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> str:
        """``table_ref``, or a subselect over it that has the columns under the contract's
        spelling.

        A rule asks for ``"loan_id"``, and ``fluid apply``, like every client that quotes no
        name, creates that column as ``LOAN_ID``: Snowflake then knows no such column, and no
        rule ran.
        """
        written = [str(column.get("name") or "") for column in expose_columns(resource_spec)]
        for rule in rules:
            written += rule_columns(rule.get("selector")) if isinstance(rule, dict) else []
        # A name that is no plain identifier is refused by the rule that uses it.
        plain = [name for name in dict.fromkeys(written) if _PLAIN_NAME.fullmatch(name)]
        stored = self._stored_columns(conn, fqn) if plain else []
        found: Dict[str, str] = {}
        for name in plain:
            alike = [s for s in stored if _PLAIN_NAME.fullmatch(s) and s.upper() == name.upper()]
            for spelled in (name, name.upper(), *(alike if len(alike) == 1 else ())):
                if spelled in alike:
                    found[name] = spelled
                    break
        if all(name == spelled for name, spelled in found.items()):
            return table_ref
        columns = ", ".join(f'"{spelled}" AS "{name}"' for name, spelled in found.items())
        return f"(SELECT {columns} FROM {table_ref})"  # nosec B608
