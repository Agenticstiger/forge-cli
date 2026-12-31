# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Provider abstraction for contract validation.

This module defines the interface that all validation providers must implement,
enabling extensible validation across different cloud platforms and data systems.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from fluid_build.util.column_type import split_type_params
from fluid_build.util.type_table import TypeShape, type_shape


class ResourceType(Enum):
    """Types of resources that can be validated"""

    TABLE = "table"
    VIEW = "view"
    DATASET = "dataset"
    WAREHOUSE = "warehouse"
    DATABASE = "database"
    SCHEMA = "schema"


@dataclass
class FieldSchema:
    """Schema definition for a field/column"""

    name: str
    type: str
    mode: str = "NULLABLE"
    description: Optional[str] = None

    def __eq__(self, other):
        if not isinstance(other, FieldSchema):
            return False
        return (
            self.name.lower() == other.name.lower()
            and self.type.upper() == other.type.upper()
            and self.mode.upper() == other.mode.upper()
        )


@dataclass
class ResourceSchema:
    """Complete schema for a resource"""

    resource_type: ResourceType
    fully_qualified_name: str
    fields: List[FieldSchema]
    row_count: Optional[int] = None
    size_bytes: Optional[int] = None
    last_modified: Optional[str] = None
    metadata: Dict[str, Any] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}


@dataclass
class ValidationIssue:
    """Represents a validation issue found during validation"""

    severity: str  # "error", "warning", "info"
    category: str  # "missing_resource", "schema_mismatch", "type_mismatch", etc.
    message: str
    path: str  # Path in contract where issue was found
    expected: Optional[Any] = None
    actual: Optional[Any] = None
    suggestion: Optional[str] = None
    documentation_url: Optional[str] = None


@dataclass
class ValidationResult:
    """Result of validating a single resource"""

    resource_name: str
    success: bool
    issues: List[ValidationIssue]
    schema: Optional[ResourceSchema] = None

    @property
    def has_errors(self) -> bool:
        return any(issue.severity == "error" for issue in self.issues)

    @property
    def has_warnings(self) -> bool:
        return any(issue.severity == "warning" for issue in self.issues)


def _as_held(type_text: str) -> str:
    """``type_text`` as a column holds it: an ``enum``, with or without its levels, is a string."""
    return "STRING" if split_type_params(type_text)[0].lower() == "enum" else type_text


class TypeComparison:
    """How a type a contract declares is compared with the type an engine reports.

    A mixin of :class:`ValidationProvider`: a provider changes the comparison through the
    class attributes and the hooks below, and :meth:`compare_schemas` asks it, column by
    column. Provider-specific names stay in the provider's own :meth:`normalize_type`.
    """

    #: Whether this provider's schema read states a column's precision and scale when the
    #: column has them. Where it does, a column that states none has none, and a declaration
    #: the column cannot hold is said so. A provider whose read cannot (Snowflake's query
    #: selects ``DATA_TYPE`` alone) says nothing about what it could not see.
    reports_type_parameters: bool = True

    #: Whether a decimal or a string type is compared by the arguments each side states
    #: (:meth:`compare_field_types`). A provider that canonicalises both sides before it
    #: compares them (Databricks: a bare decimal is ``decimal(10,0)``, a varchar is a string,
    #: as apply creates them) is already exact by name, and keeps that comparison.
    compares_by_shape: bool = True

    #: The precision and scale a decimal type has when its column states none, by the type's
    #: name in upper case (BigQuery's plain NUMERIC is ``(38, 9)``). A declaration equal to them
    #: is no note.
    implicit_decimals: Dict[str, Tuple[int, int]] = {}

    #: Whether the provider's schema read writes a column's arguments into its type text
    #: (BigQuery's ``NUMERIC(12,2)``). The comparison by name then reads that text's bare name,
    #: as it did before the read carried them.
    states_arguments_in_type_text: bool = False

    #: The types an engine reads a decimal as from a file that stores no types (DuckDB reads a
    #: CSV or JSON decimal as DOUBLE, or BIGINT for whole numbers), by the provider's type name.
    decimal_stand_ins: Tuple[str, ...] = ()

    def normalize_reported_type(self, provider_type: str) -> str:
        """:meth:`normalize_type` for a type the engine reports."""
        if self.states_arguments_in_type_text:
            provider_type = provider_type.split("(", 1)[0].strip()
        return self.normalize_type(provider_type)

    def stands_in_for_decimal(self, provider_type: str) -> bool:
        """Whether the type the engine read from a file that stores no types is a number a
        declared decimal can be read as."""
        return self.normalize_type(provider_type) in self.decimal_stand_ins

    def compare_field_types(
        self,
        expected: FieldSchema,
        actual: FieldSchema,
        *,
        inferred_from: Optional[str] = None,
    ) -> Optional[ValidationIssue]:
        """The issue between a declared field type and the type the engine reports, or
        ``None`` when they agree.

        A decimal or a string is compared by what each side states
        (:func:`~fluid_build.util.type_table.type_shape`): precision, scale or length where
        both state them, nothing where the declaration states none, and a note where the
        engine states none. ``inferred_from`` names the kind of file the engine read the
        types from when that format stores none (``csv``): a number then stands in for a
        declared decimal, with a note naming what cannot be checked. Any other pair compares
        as the provider's :meth:`normalize_type` names them. An ``enum``, declared or
        reported, is compared as a string: every platform holds a declared one in a string
        column. An issue of severity ``warning`` or ``info`` is a type accepted with a note;
        ``error`` is a mismatch.
        """
        declared, reported = _as_held(expected.type), _as_held(actual.type)
        wanted, found = (
            (type_shape(declared), type_shape(reported)) if self.compares_by_shape else (None, None)
        )
        if wanted is not None and found is not None and wanted.family == found.family:
            return self._compare_shapes(expected, actual, wanted, found)
        if self.normalize_type(declared) == self.normalize_reported_type(reported):
            return None
        if (
            inferred_from
            and wanted is not None
            and wanted.family == "decimal"
            and self.stands_in_for_decimal(actual.type)
        ):
            if wanted.size is None:
                return None  # a declaration that states no precision loses nothing
            return self._type_issue(
                "info",
                expected,
                actual,
                f"Field '{expected.name}' is declared {expected.type} and read as "
                f"{actual.type}: a {inferred_from} file has no decimal type, so its precision "
                "and scale are not checked",
                "Use a typed format such as parquet to have the declared precision and scale "
                "checked",
            )
        return self._type_issue(
            "error",
            expected,
            actual,
            f"Field '{expected.name}' has incorrect type",
            f"Change field type from {actual.type} to {expected.type}",
        )

    def _compare_shapes(
        self, expected: FieldSchema, actual: FieldSchema, wanted: TypeShape, found: TypeShape
    ) -> Optional[ValidationIssue]:
        """Two types of one family, by the arguments each states."""
        if wanted.size is None:
            return None  # a declaration that states no precision or length matches any
        if wanted.family == "string":
            return self._compare_lengths(expected, actual, wanted, found)
        if found.size is None:
            if self.implicit_decimals.get(actual.type.strip().upper()) == (
                wanted.size,
                wanted.scale,
            ):
                return None  # the declaration is what the column holds
            if not self.reports_type_parameters:
                return None
            return self._type_issue(
                "warning",
                expected,
                actual,
                f"Field '{expected.name}' is declared {expected.type} but the table reports "
                "no precision or scale",
                f"Declare the column with the precision and scale of {expected.type}, "
                "or declare the contract type without them",
            )
        if (wanted.size, wanted.scale) == (found.size, found.scale):
            return None
        return self._type_issue(
            "error",
            expected,
            actual,
            f"Field '{expected.name}' has incorrect precision or scale",
            f"Change the column to {expected.type}, "
            f"or declare the type the table holds ({actual.type})",
        )

    def _compare_lengths(
        self, expected: FieldSchema, actual: FieldSchema, wanted: TypeShape, found: TypeShape
    ) -> Optional[ValidationIssue]:
        """A declared string length against the length the engine reports, if it does."""
        if found.size == wanted.size:
            return None
        if found.size is None and not self.reports_type_parameters:
            return None
        if found.size is not None and found.size < wanted.size:
            return self._type_issue(
                "error",
                expected,
                actual,
                f"Field '{expected.name}' is shorter than the contract declares",
                f"Widen the column to {expected.type}, or declare {actual.type}",
            )
        holds = "reports no length" if found.size is None else f"allows {actual.type}"
        return self._type_issue(
            "info",
            expected,
            actual,
            f"Field '{expected.name}' is declared {expected.type} but the table {holds}, "
            "so the declared length is not enforced",
            f"Declare the column as {expected.type} if the length must hold",
        )

    @staticmethod
    def _type_issue(
        severity: str, expected: FieldSchema, actual: FieldSchema, message: str, suggestion: str
    ) -> ValidationIssue:
        return ValidationIssue(
            severity=severity,
            category="type_mismatch",
            message=message,
            path=f"fields.{expected.name}.type",
            expected=expected.type,
            actual=actual.type,
            suggestion=suggestion,
        )


class ValidationProvider(TypeComparison, ABC):
    """
    Abstract base class for all validation providers.

    Each cloud platform (GCP, Snowflake, AWS, Azure, etc.) should implement
    this interface to enable contract validation for their specific platform.
    """

    #: The ``fluidVersion`` of the contract whose rules are run, set by the caller: from 0.8.0 a
    #: rule is read as that version defines it (``util/dq_checks.py::reading_of``).
    fluid_version: Optional[str] = None

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize the provider with configuration.

        Args:
            config: Provider-specific configuration (project_id, account, etc.)
        """
        self.config = config

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Return the name of this provider (e.g., 'gcp', 'snowflake')"""
        pass

    @abstractmethod
    def validate_connection(self) -> bool:
        """
        Test connection to the provider.

        Returns:
            True if connection is successful, False otherwise
        """
        pass

    def resource_refusal(self, resource_spec: Dict[str, Any]) -> Optional[str]:
        """Why this provider may not look at the resource the contract names, or ``None``.

        Only the local provider refuses one, and its caller asks before it looks. The answer must
        not say whether the resource is there.
        """
        return None

    @abstractmethod
    def get_resource_schema(self, resource_spec: Dict[str, Any]) -> Optional[ResourceSchema]:
        """
        Retrieve the actual schema of a resource from the provider.

        Args:
            resource_spec: Resource specification from the contract

        Returns:
            ResourceSchema if resource exists, None if not found

        Raises:
            Exception: If there's an error accessing the provider
        """
        pass

    @abstractmethod
    def validate_resource(
        self, contract_spec: Dict[str, Any], actual_schema: Optional[ResourceSchema]
    ) -> ValidationResult:
        """
        Validate a resource against its contract specification.

        Args:
            contract_spec: Expected resource specification from contract
            actual_schema: Actual schema retrieved from provider (or None if not found)

        Returns:
            ValidationResult containing all validation issues
        """
        pass

    def normalize_type(self, provider_type: str) -> str:
        """
        Normalize provider-specific type to standard type.

        Args:
            provider_type: Provider-specific type name

        Returns:
            Normalized type name
        """
        # Common type aliases - override for provider-specific mappings
        type_upper = provider_type.upper()

        # Handle common aliases
        aliases = {
            "VARCHAR": "STRING",
            "TEXT": "STRING",
            "INT": "INTEGER",
            "BIGINT": "INTEGER",
            "SMALLINT": "INTEGER",
            "BOOL": "BOOLEAN",
            "DOUBLE": "FLOAT",
        }

        return aliases.get(type_upper, type_upper)

    def compare_schemas(
        self,
        expected: List[FieldSchema],
        actual: List[FieldSchema],
        *,
        inferred_from: Optional[str] = None,
    ) -> List[ValidationIssue]:
        """
        Compare expected and actual schemas, returning validation issues.

        Args:
            expected: Expected field schemas from contract
            actual: Actual field schemas from provider
            inferred_from: The kind of file the actual types were read from, when that
                format stores no types (see :meth:`compare_field_types`)

        Returns:
            List of validation issues found
        """
        issues = []

        # Create lookup maps
        expected_map = {f.name.lower(): f for f in expected}
        actual_map = {f.name.lower(): f for f in actual}

        # Check for missing fields
        for field_name, expected_field in expected_map.items():
            if field_name not in actual_map:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        category="missing_field",
                        message=f"Field '{expected_field.name}' is missing from actual schema",
                        path=f"fields.{expected_field.name}",
                        expected=expected_field.name,
                        actual=None,
                        suggestion=f"Add field '{expected_field.name}' of type {expected_field.type} to the table",
                    )
                )
            else:
                # Check field properties
                actual_field = actual_map[field_name]

                # Type mismatch
                type_issue = self.compare_field_types(
                    expected_field, actual_field, inferred_from=inferred_from
                )
                if type_issue is not None:
                    issues.append(type_issue)

                # Mode mismatch (nullable vs required)
                if expected_field.mode.upper() != actual_field.mode.upper():
                    severity = "warning"  # Mode mismatches are typically warnings
                    issues.append(
                        ValidationIssue(
                            severity=severity,
                            category="mode_mismatch",
                            message=f"Field '{expected_field.name}' has incorrect mode",
                            path=f"fields.{expected_field.name}.mode",
                            expected=expected_field.mode,
                            actual=actual_field.mode,
                            suggestion=f"Change field mode from {actual_field.mode} to {expected_field.mode}",
                        )
                    )

        # Check for extra fields (info level)
        for field_name, actual_field in actual_map.items():
            if field_name not in expected_map:
                issues.append(
                    ValidationIssue(
                        severity="info",
                        category="extra_field",
                        message=f"Field '{actual_field.name}' exists in actual schema but not in contract",
                        path=f"fields.{actual_field.name}",
                        expected=None,
                        actual=actual_field.name,
                        suggestion=f"Consider adding field '{actual_field.name}' to the contract if it's part of the API",
                    )
                )

        return issues

    def create_resource_identifier(self, resource_spec: Dict[str, Any]) -> str:
        """
        Create a fully qualified resource identifier from resource spec.

        Args:
            resource_spec: Resource specification from contract

        Returns:
            Fully qualified resource name
        """
        # Default implementation - override for provider-specific formatting
        binding = resource_spec.get("binding", {})
        resource = binding.get("resource", {})

        if isinstance(resource, str):
            return resource

        # Try common patterns
        dataset = resource.get("dataset") or resource.get("database") or resource.get("schema")
        table = resource.get("table") or resource.get("view")

        if dataset and table:
            return f"{dataset}.{table}"

        return resource.get("name", "unknown")

    def run_quality_checks(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> List["ValidationIssue"]:
        """
        Execute data quality rules against a live resource.

        Override in subclasses that support SQL-based quality checks.
        The default implementation returns a warning that DQ checks are
        not supported by this provider.

        Args:
            resource_spec: Expose spec from the contract.
            rules: List of DQ rule dicts from ``contract.dq.rules``.

        Returns:
            List of ValidationIssue for any failing checks.
        """
        return [
            ValidationIssue(
                severity="info",
                category="quality",
                message=f"Quality check execution not supported by '{self.provider_name}' provider",
                path="contract.dq.rules",
            )
        ]

    def run_quality_results(
        self,
        resource_spec: Dict[str, Any],
        rules: List[Dict[str, Any]],
    ) -> Optional[List[Any]]:
        """Every rule's ``QualityCheckResult``, the passing ones included.

        ``None`` (the default) means this provider reports failures only,
        through :meth:`run_quality_checks`. A provider that returns the full
        list lets a report record what each passing rule measured, too.
        """
        return None

    def run_invariants(self, contract: Dict[str, Any]) -> Optional[List[Any]]:
        """One ``QualityCheckResult`` for each rule about valid data the contract declares
        (``contract.invariants[]`` and the column rules ``compile_rules`` writes), judged on
        this platform's data.

        ``None`` (the default) means this provider cannot judge them; ``fluid test`` then lists
        each rule as not executed at its severity."""
        return None
