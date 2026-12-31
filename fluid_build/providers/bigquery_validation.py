# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Google Cloud Platform BigQuery validation provider.

Implements the ValidationProvider interface for validating FLUID contracts
against actual BigQuery resources.
"""

from __future__ import annotations

import shlex
import sys
from typing import TYPE_CHECKING, Any, Dict, List, Optional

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

if TYPE_CHECKING:
    from google.cloud import bigquery

# ``google.cloud.bigquery`` / ``google.api_core`` are imported on first USE, never
# at import: importing this module must not load a cloud SDK. They stay readable
# as ``bigquery`` / ``google_exceptions`` module attributes (PEP 562); a ``setattr``
# on the module (tests) shadows them, and code reaches them through ``_self``.
_self = sys.modules[__name__]


def __getattr__(name: str) -> Any:
    try:
        if name == "bigquery":
            from google.cloud import bigquery

            return bigquery
        if name == "google_exceptions":
            from google.api_core import exceptions

            return exceptions
    except ImportError as exc:
        # PEP 562: an absent SDK is a missing attribute, so ``hasattr`` is False.
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _split_table_id(table_id: str) -> List[str]:
    """The parts of ``[project.]dataset.table``. The dots before the colon of a domain-scoped
    project (``example.com:my-project``) belong to the project."""
    domain, colon, rest = table_id.rpartition(":")
    parts = rest.split(".")
    return [domain + colon + parts[0], *parts[1:]]


def _build_bq_table_ref(fqn: str, default_project: Optional[str]) -> str:
    """:func:`_quoted_table` of a ``[project.]dataset.table`` written as one string."""
    return _quoted_table(_split_table_id(fqn), default_project)


def _quoted_table(parts: List[str], default_project: Optional[str]) -> str:
    """The ``project.dataset.table`` reference of ``parts``, each quoted on its own.

    Each part is validated first (``gcp/util/names.py``, the rule the planner and ``fluid
    rollback`` use), as the contract holds it: a colon or a dot in one field never moves the
    border to the next. Raises ``ValueError`` (fail-closed) on anything else.
    """
    from fluid_build.providers.gcp.util.names import (
        validate_bq_dataset,
        validate_bq_project,
        validate_bq_table,
    )

    if len(parts) == 2:
        if default_project is None:
            raise ValueError(f"Cannot resolve project for BigQuery table reference: {parts!r}")
        parts = [default_project, *parts]
    if len(parts) != 3:
        raise ValueError(f"Invalid BigQuery table reference: {parts!r}")
    project, dataset, table = parts
    return (
        f"`{validate_bq_project(project)}`."
        f"`{validate_bq_dataset(dataset)}`."
        f"`{validate_bq_table(table)}`"
    )


def _create_command(table_id: Optional[str]) -> str:
    """The ``bq`` command that creates the table. ``bq`` reads the project of an id up to its
    last colon, so a domain-scoped one is written ``example.com:my-project:dataset.table``."""
    written, parts = str(table_id), _split_table_id(str(table_id))
    if len(parts) == 3 and ":" in parts[0]:
        written = f"{parts[0]}:{parts[1]}.{parts[2]}"
    return f"bq mk --table {shlex.quote(written)}"


def _field_type_text(field: Any) -> str:
    """A schema field's type as the table states it: ``NUMERIC(12,2)`` for a decimal that
    has a precision (and a scale, unless it is 0, which the API leaves out), ``STRING(10)``
    for a string with a maximum length, else the bare type name. A field that states none
    reads as its bare name, and so does a client's field with no such attributes."""
    name = field.field_type
    kind = str(name).upper()
    precision = getattr(field, "precision", None)
    if kind in ("NUMERIC", "BIGNUMERIC") and precision is not None:
        scale = getattr(field, "scale", None)
        return f"{name}({precision})" if scale is None else f"{name}({precision},{scale})"
    max_length = getattr(field, "max_length", None)
    if kind == "STRING" and max_length is not None:
        return f"{name}({max_length})"
    return name


class BigQueryValidationProvider(ValidationProvider):
    """Validation provider for Google Cloud BigQuery"""

    # The default precision and scale of a column that states none (the "Data types" page:
    # NUMERIC has 38 digits and a scale of 9, BIGNUMERIC 76 digits and a scale of 38).
    implicit_decimals = {"NUMERIC": (38, 9), "BIGNUMERIC": (76, 38)}
    # ``get_resource_schema`` writes ``NUMERIC(12,2)`` and ``STRING(10)``; the type table lumps
    # NUMERIC with FLOAT64 by name, as it did before the read carried the arguments.
    states_arguments_in_type_text = True

    # Type mapping from BigQuery types to standard types
    TYPE_MAPPINGS = {
        "STRING": ["VARCHAR", "CHAR", "TEXT"],
        "INTEGER": ["INT", "INT64", "BIGINT"],
        "FLOAT": ["FLOAT64", "DOUBLE", "DECIMAL", "NUMERIC"],
        "BOOLEAN": ["BOOL"],
        "TIMESTAMP": ["DATETIME"],
        "DATE": ["DATE"],
        "TIME": ["TIME"],
        "BYTES": ["BINARY"],
        "RECORD": ["STRUCT"],
        "ARRAY": ["REPEATED"],
    }

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize BigQuery validation provider.

        Args:
            config: Configuration containing:
                - project_id: GCP project ID
                - location: Optional BigQuery location/region
        """
        super().__init__(config)
        self.project_id = config.get("project_id")
        self.location = config.get("location", "US")
        self._client = None

    @property
    def provider_name(self) -> str:
        return "gcp"

    @property
    def client(self) -> bigquery.Client:
        """Lazy-load BigQuery client"""
        if self._client is None:
            # Anonymous against an emulator (``BIGQUERY_EMULATOR_HOST``), as ``fluid verify``.
            from fluid_build.build_runners._bigquery_load import bigquery_client

            self._client = bigquery_client(_self.bigquery, self.project_id)
        return self._client

    def validate_connection(self) -> bool:
        """Test BigQuery connection"""
        try:
            # Try to list datasets (minimal operation)
            list(self.client.list_datasets(max_results=1))
            return True
        except Exception:
            return False

    def get_resource_schema(self, resource_spec: Dict[str, Any]) -> Optional[ResourceSchema]:
        """
        Retrieve BigQuery table schema.

        Args:
            resource_spec: Resource specification with binding.resource containing:
                - dataset: Dataset name
                - table: Table name

        Returns:
            ResourceSchema if table exists, None otherwise
        """
        try:
            # Extract table reference
            table_fqn = self._extract_table_fqn(resource_spec)
            if not table_fqn:
                return None

            # Get table reference
            table_ref = self.client.get_table(table_fqn)

            # Convert BigQuery schema to FieldSchema list
            fields = []
            for field in table_ref.schema:
                fields.append(
                    FieldSchema(
                        name=field.name,
                        type=_field_type_text(field),
                        mode=field.mode,
                        description=field.description,
                    )
                )

            # Create ResourceSchema
            return ResourceSchema(
                resource_type=ResourceType.TABLE,
                fully_qualified_name=table_fqn,
                fields=fields,
                row_count=table_ref.num_rows,
                size_bytes=table_ref.num_bytes,
                last_modified=table_ref.modified.isoformat() if table_ref.modified else None,
                metadata={
                    "table_type": table_ref.table_type,
                    "location": table_ref.location,
                    "created": table_ref.created.isoformat() if table_ref.created else None,
                    "description": table_ref.description,
                },
            )

        except _self.google_exceptions.NotFound:
            return None
        except Exception as e:
            # Re-raise with more context
            raise Exception(f"Error retrieving BigQuery schema: {str(e)}") from e

    def validate_resource(
        self, contract_spec: Dict[str, Any], actual_schema: Optional[ResourceSchema]
    ) -> ValidationResult:
        """
        Validate BigQuery resource against contract.

        Args:
            contract_spec: Expected resource specification from contract
            actual_schema: Actual schema from BigQuery (or None if not found)

        Returns:
            ValidationResult with all validation issues
        """
        issues = []
        resource_name = self._get_resource_name(contract_spec)

        # Check if resource exists
        if actual_schema is None:
            table_fqn = self._extract_table_fqn(contract_spec)
            issues.append(
                ValidationIssue(
                    severity="error",
                    category="missing_resource",
                    message=f"Table '{table_fqn}' does not exist in BigQuery",
                    path="exposes[].binding.resource",
                    expected=table_fqn,
                    actual=None,
                    suggestion=f"Create the table using: {_create_command(table_fqn)}",
                    documentation_url="https://cloud.google.com/bigquery/docs/tables",
                )
            )

            return ValidationResult(
                resource_name=resource_name, success=False, issues=issues, schema=None
            )

        # Extract expected schema from contract
        expected_fields = self._extract_expected_fields(contract_spec)

        if expected_fields:
            # Compare schemas
            schema_issues = self.compare_schemas(expected_fields, actual_schema.fields)
            issues.extend(schema_issues)

        # Validate row count
        if actual_schema.row_count == 0:
            issues.append(
                ValidationIssue(
                    severity="warning",
                    category="empty_table",
                    message=f"Table '{actual_schema.fully_qualified_name}' has no rows",
                    path="exposes[].binding.resource",
                    expected="> 0 rows",
                    actual="0 rows",
                    suggestion="Verify that data has been loaded into the table",
                )
            )

        # Check for quality SLA if specified
        sla = contract_spec.get("sla", {})
        if "row_count_min" in sla:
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
        """
        Normalize BigQuery type to standard type.

        Args:
            provider_type: BigQuery type name

        Returns:
            Normalized type name
        """
        provider_type_upper = provider_type.upper()

        # Check if it's already a standard type
        for standard_type, variants in self.TYPE_MAPPINGS.items():
            if provider_type_upper == standard_type or provider_type_upper in variants:
                return standard_type

        return provider_type_upper

    def _extract_table_fqn(self, resource_spec: Dict[str, Any]) -> Optional[str]:
        """Extract fully qualified table name from resource spec"""
        parts = self._table_parts(resource_spec)
        return ".".join(parts) if parts else None

    def _table_parts(self, resource_spec: Dict[str, Any]) -> Optional[List[str]]:
        """``[project, dataset, table]`` of a resource spec, or what its ``resource`` names."""
        binding = resource_spec.get("binding", {})
        location = binding.get("location", {})

        # The flat location the 0.7 schemas define, then an older ``location.properties``.
        for named in (location, location.get("properties") or {}):
            dataset = named.get("dataset")
            table = named.get("table")
            if dataset and table:
                return [str(named.get("project") or self.project_id), str(dataset), str(table)]

        # Fallback: Try binding.resource pattern
        resource = binding.get("resource", {})

        if isinstance(resource, str):
            # If resource is a string, assume it's already FQN or table name
            if "." in resource:
                return _split_table_id(resource)
            return [str(self.project_id), resource]

        # Extract components from resource dict
        dataset = resource.get("dataset")
        table = resource.get("table")

        if dataset and table:
            return [str(self.project_id), str(dataset), str(table)]

        return None

    def _get_resource_name(self, resource_spec: Dict[str, Any]) -> str:
        """Get display name for resource"""
        return resource_spec.get("id") or resource_spec.get("name") or "unknown"

    def _extract_expected_fields(self, resource_spec: Dict[str, Any]) -> List[FieldSchema]:
        """Extract expected field schemas from contract"""
        fields = []

        # Schema is directly in the expose/resource spec
        schema_fields = resource_spec.get("schema", [])

        # Also check dataset.table.fields pattern for backward compatibility
        if not schema_fields:
            dataset = resource_spec.get("dataset", {})
            table_spec = dataset.get("table", {})
            schema_fields = table_spec.get("fields", [])

        for field in schema_fields:
            if isinstance(field, dict):
                # 'mode', 'nullable', or the 0.7 schemas' 'required', as the other providers read it
                mode = field.get("mode", "NULLABLE")
                if "nullable" in field:
                    mode = "NULLABLE" if field["nullable"] else "REQUIRED"
                if "required" in field:
                    mode = "REQUIRED" if field["required"] else "NULLABLE"

                fields.append(
                    FieldSchema(
                        name=field.get("name", ""),
                        type=field.get("type", "STRING"),
                        mode=mode,
                        description=field.get("description"),
                    )
                )

        return fields

    def run_quality_results(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> Optional[List[Any]]:
        """Every rule's result, passes included, so a report pairs each result with its own rule.
        ``None`` when the table could not be named: the generic issue of
        :meth:`run_quality_checks` then says so."""
        out = self._quality(resource_spec, rules)
        return out if out and all(isinstance(r, QualityCheckResult) for r in out) else None

    def run_quality_checks(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[ValidationIssue]:
        """Execute DQ rules against BigQuery via SQL."""
        out = self._quality(resource_spec, rules)
        if out and all(isinstance(r, QualityCheckResult) for r in out):
            return quality_results_to_issues(out)
        return out

    def _quality(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[Any]:
        """Execute DQ rules against BigQuery via SQL: every rule's ``QualityCheckResult``, or, when
        the table cannot be named, the generic ``ValidationIssue`` for it."""
        parts = self._table_parts(resource_spec)
        if not parts:
            return [
                ValidationIssue(
                    severity="warning",
                    category="quality",
                    message="Cannot run quality checks: unable to resolve table reference",
                    path="contract.dq.rules",
                )
            ]
        # Validate + per-part backtick-quote the FQN before it reaches SQL.
        # ``_quoted_table`` fails closed on a malicious project/dataset/
        # table so no query is ever issued against an unsafe reference.
        try:
            table_ref = _quoted_table(parts, self.project_id)
        except ValueError:
            return [
                ValidationIssue(
                    severity="error",
                    category="quality",
                    message=(
                        "Cannot run quality checks: table reference failed "
                        "identifier validation (refusing to execute query)"
                    ),
                    path="exposes[].binding.resource",
                )
            ]

        def _exec(sql):
            rows = self.client.query(sql).result()
            return [tuple(row.values()) for row in rows]

        results = execute_quality_checks(
            rules=rules,
            table_ref=table_ref,
            execute_fn=_exec,
            dialect="bigquery",
            columns=expose_columns(resource_spec),
            expression_execute_fn=self._run_capped,
            fluid_version=self.fluid_version,
        )
        return results

    def _run_capped(self, sql: str) -> List[Any]:
        """Run ``sql`` for a rule's contract-supplied expression or invariant: the job may bill
        at most MAX_BYTES_BILLED (a larger job fails and nothing is charged) and runs at most
        STATEMENT_TIMEOUT_SECONDS, both as BigQuery's own job settings."""
        from fluid_build.providers.quality_expressions import (
            MAX_BYTES_BILLED,
            STATEMENT_TIMEOUT_SECONDS,
        )

        job_config = _self.bigquery.QueryJobConfig(
            maximum_bytes_billed=MAX_BYTES_BILLED,
            job_timeout_ms=int(STATEMENT_TIMEOUT_SECONDS * 1000),
        )
        job = self.client.query(sql, job_config=job_config)
        return [tuple(row.values()) for row in job.result(timeout=STATEMENT_TIMEOUT_SECONDS)]

    def run_invariants(self, contract: Dict[str, Any]) -> Optional[List[Any]]:
        """Judge the contract's rules about valid data in BigQuery: each expose bound to a
        BigQuery table is that table (validated and quoted part by part); an expose bound
        elsewhere has none, so a rule that reads it is listed as not executed."""
        from fluid_build.providers import quality_invariants as qi

        if not qi.declared_rules(contract):
            return []
        table_of: Dict[str, str] = {}
        for expose in contract.get("exposes") or []:
            if not isinstance(expose, dict) or not isinstance(expose.get("exposeId"), str):
                continue
            binding = expose.get("binding")
            if not isinstance(binding, dict) or binding.get("platform") != "gcp":
                continue
            try:
                parts = self._table_parts(expose)
                if not parts:
                    continue
                table_of[expose["exposeId"]] = _quoted_table(parts, self.project_id)
            except (AttributeError, TypeError, ValueError):
                continue  # an unsafe reference gets no table, so no query is written for it
        return qi.judge(
            qi.StatementConnection(self._run_capped),
            contract,
            dialect="bigquery",
            table_of=table_of,
        )
