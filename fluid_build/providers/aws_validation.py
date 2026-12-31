# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
AWS validation provider.

Implements the ValidationProvider interface for validating FLUID contracts
against actual AWS resources via the Glue Data Catalog (Athena tables)
and optionally Redshift.
"""

from __future__ import annotations

import functools
import logging
import sys
from typing import Any, Dict, List, Optional

from fluid_build.providers.quality_engine import (
    QualityCheckResult,
    expose_columns,
    not_checked_message,
    quality_results_to_issues,
    rule_not_checked,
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

LOG = logging.getLogger("fluid.providers.aws_validation")


# boto3 / botocore are imported on first USE, never at import: importing this
# module (the provider registry once did, via a package scan) must not load an
# SDK. The names below stay readable as module attributes through PEP 562
# ``__getattr__``; ``setattr`` on the module (tests) shadows them, and the code
# reaches them through ``_self`` so a patch is honoured.
_self = sys.modules[__name__]


@functools.lru_cache(maxsize=1)
def _boto3_importable() -> bool:
    """Whether ``import boto3`` works, tried once on first access and cached.

    ``find_spec`` alone says "installed" for a broken install (a missing
    dependency, a bad build), which would skip the install hint downstream.
    """
    try:
        import boto3  # noqa: F401
    except Exception:  # noqa: BLE001 - any failure to import means unavailable
        return False
    return True


def __getattr__(name: str) -> Any:
    if name == "BOTO3_AVAILABLE":
        return _boto3_importable()
    if name == "boto3":
        if not _boto3_importable():
            return None
        import boto3

        return boto3
    if name == "ClientError":
        try:
            from botocore.exceptions import ClientError
        except ImportError as exc:
            # PEP 562: a missing attribute is an AttributeError (``hasattr`` works).
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
        return ClientError
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _client_error() -> type:
    """``botocore``'s ``ClientError``, or a never-raised stand-in without botocore."""
    try:
        return _self.ClientError  # type: ignore[no-any-return,attr-defined]
    except (ImportError, AttributeError):

        class _NoClientError(Exception):
            pass

        return _NoClientError


class AWSValidationProvider(ValidationProvider):
    """Validation provider for AWS (Glue Data Catalog / Athena)."""

    # Glue/Athena type → standard type mapping
    TYPE_MAPPINGS: Dict[str, List[str]] = {
        "STRING": ["STRING", "VARCHAR", "CHAR", "TEXT"],
        "INTEGER": ["INT", "INTEGER", "BIGINT", "SMALLINT", "TINYINT"],
        "FLOAT": ["FLOAT", "DOUBLE", "DECIMAL", "NUMERIC", "REAL"],
        "BOOLEAN": ["BOOLEAN", "BOOL"],
        "TIMESTAMP": ["TIMESTAMP", "DATETIME"],
        "DATE": ["DATE"],
        "BINARY": ["BINARY", "BYTES"],
        "ARRAY": ["ARRAY"],
        "MAP": ["MAP"],
        "STRUCT": ["STRUCT"],
    }

    def __init__(self, config: Dict[str, Any]):
        super().__init__(config)
        self.region = config.get("region", "us-east-1")
        self.profile = config.get("profile")
        self._glue_client = None

    @property
    def provider_name(self) -> str:
        return "aws"

    @property
    def glue_client(self):
        """Lazy-load Glue client."""
        if self._glue_client is None:
            session_kwargs: Dict[str, Any] = {"region_name": self.region}
            if self.profile:
                session_kwargs["profile_name"] = self.profile
            session = _self.boto3.Session(**session_kwargs)
            self._glue_client = session.client("glue")
        return self._glue_client

    def validate_connection(self) -> bool:
        """Test AWS Glue connectivity."""
        try:
            self.glue_client.get_databases(MaxResults=1)
            return True
        except Exception:
            return False

    def get_resource_schema(self, resource_spec: Dict[str, Any]) -> Optional[ResourceSchema]:
        """Retrieve table schema from the Glue Data Catalog."""
        try:
            fqn = self._extract_fqn(resource_spec)
            if not fqn:
                return None

            database, table = fqn

            response = self.glue_client.get_table(
                DatabaseName=database,
                Name=table,
            )

            tbl = response.get("Table", {})
            sd = tbl.get("StorageDescriptor", {})
            columns = sd.get("Columns", [])
            partition_keys = tbl.get("PartitionKeys", [])

            fields: List[FieldSchema] = []
            for col in columns + partition_keys:
                fields.append(
                    FieldSchema(
                        name=col.get("Name", ""),
                        type=col.get("Type", "string").upper(),
                        mode="NULLABLE",
                        description=col.get("Comment"),
                    )
                )

            # Table type
            table_type_raw = tbl.get("TableType", "EXTERNAL_TABLE")
            if "VIEW" in table_type_raw.upper():
                resource_type = ResourceType.VIEW
            else:
                resource_type = ResourceType.TABLE

            fqn_str = f"{database}.{table}"
            params = tbl.get("Parameters", {})

            return ResourceSchema(
                resource_type=resource_type,
                fully_qualified_name=fqn_str,
                fields=fields,
                row_count=int(params["recordCount"]) if "recordCount" in params else None,
                size_bytes=int(params["sizeKey"]) if "sizeKey" in params else None,
                last_modified=str(tbl.get("UpdateTime")) if tbl.get("UpdateTime") else None,
                metadata={
                    "table_type": table_type_raw,
                    "location": sd.get("Location"),
                    "input_format": sd.get("InputFormat"),
                    "output_format": sd.get("OutputFormat"),
                    "serde": sd.get("SerdeInfo", {}).get("SerializationLibrary"),
                    "description": tbl.get("Description"),
                },
            )

        except _client_error() as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code == "EntityNotFoundException":
                return None
            raise Exception(f"Error retrieving AWS Glue table: {str(e)}") from e
        except Exception as e:
            raise Exception(f"Error retrieving AWS Glue table: {str(e)}") from e

    def validate_resource(
        self,
        contract_spec: Dict[str, Any],
        actual_schema: Optional[ResourceSchema],
    ) -> ValidationResult:
        """Validate an AWS resource against the contract."""
        issues: List[ValidationIssue] = []
        resource_name = contract_spec.get("id") or contract_spec.get("exposeId") or "unknown"

        if actual_schema is None:
            fqn = self._extract_fqn(contract_spec)
            fqn_str = "{}.{}".format(*fqn) if fqn else "unknown"
            issues.append(
                ValidationIssue(
                    severity="error",
                    category="missing_resource",
                    message=f"Table '{fqn_str}' does not exist in AWS Glue catalog",
                    path="exposes[].binding.location",
                    expected=fqn_str,
                    actual=None,
                    suggestion="Create the table in the Glue catalog or verify database/table names",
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

        # Row count
        if actual_schema.row_count is not None and actual_schema.row_count == 0:
            issues.append(
                ValidationIssue(
                    severity="warning",
                    category="empty_table",
                    message=f"Table '{actual_schema.fully_qualified_name}' reports 0 rows",
                    path="exposes[].binding.location",
                    expected="> 0 rows",
                    actual="0 rows",
                    suggestion="Verify data has been loaded or Glue crawler has run",
                )
            )

        # SLA thresholds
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
                        suggestion="Check data pipeline or run Glue crawler",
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

    def _extract_fqn(
        self,
        resource_spec: Dict[str, Any],
    ) -> Optional[tuple]:
        """Return (database, table) from a resource spec."""
        binding = resource_spec.get("binding", {})
        location = binding.get("location", {})

        database = location.get("database")
        table = location.get("table")

        # Fallback: location.properties
        if not table:
            props = location.get("properties", {})
            database = props.get("database") or database
            table = props.get("table")

        if not all([database, table]):
            return None
        return (database, table)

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
                        type=f.get("type", "STRING").upper(),
                        mode=mode,
                        description=f.get("description"),
                    )
                )
        return fields

    def run_quality_results(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[QualityCheckResult]:
        """Every rule's result. Athena runs no rule (it needs asynchronous query execution),
        so each one, ``dq.rules[]`` entries and ``quality[]`` expressions alike, is listed
        by id as not executed, at its own severity: one info line for the lot let a rule
        nobody ran read as nothing at all. For a 0.8.0 contract each is instead not checked,
        which is no pass and stops no run."""
        results: List[QualityCheckResult] = []
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rule_id = str(rule.get("id") or "unnamed")
            if reads_as_0_8(self.fluid_version):
                # A rule no engine can check says why it cannot, as everywhere.
                reason, fix = rule_not_checked(
                    rule, expose_columns(resource_spec), self.fluid_version
                ) or (
                    "is on AWS (Athena), where fluid test runs no quality rule yet",
                    "Run the contract on local DuckDB, BigQuery or Databricks, or check the "
                    "rule in Athena yourself",
                )
                results.append(
                    QualityCheckResult(
                        rule_id=rule_id,
                        rule_type=str(rule.get("type") or "").lower(),
                        selector=str(rule.get("selector") or ""),
                        passed=False,
                        not_checked=True,
                        severity=str(rule.get("severity") or "warning"),
                        message=not_checked_message(rule_id, reason, fix),
                    )
                )
                continue
            results.append(
                QualityCheckResult(
                    rule_id=rule_id,
                    rule_type=str(rule.get("type") or "").lower(),
                    selector=str(rule.get("selector") or ""),
                    passed=False,
                    severity=str(rule.get("severity") or "warning"),
                    message=(
                        f"Rule '{rule_id}' was not executed: fluid test runs no quality rule "
                        "on AWS (Athena) yet. Run the contract on local DuckDB, BigQuery or "
                        "Databricks, or check the rule in Athena yourself."
                    ),
                    expected="the rule to run",
                    actual="not executed",
                )
            )
        return results

    def run_quality_checks(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List[ValidationIssue]:
        """The failed results of :meth:`run_quality_results` as issues: every rule."""
        return quality_results_to_issues(self.run_quality_results(resource_spec, rules))
