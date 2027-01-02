# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
FLUID Contract Validation Command

Validates that exposed data products match their contract specifications.
Ensures compliance with the FLUID specification by verifying:
- Schema consistency between contract and actual data
- Data types and field definitions
- Quality metrics and SLAs
- Access patterns and bindings
- Provider-specific configurations

This command connects to the actual deployed resources (BigQuery, Snowflake, etc.)
and validates that they match what's declared in the FLUID contract.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import logging
import os
import re
import stat
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from fluid_build.cli.console import cprint, cprint_json, cprint_literal, literal_text, success
from fluid_build.cli.console import error as console_error

# Rich imports for enhanced output
try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    RICH_AVAILABLE = True
except ImportError:
    RICH_AVAILABLE = False

from .._schema_versions import from_08_on
from ..providers.validation_cache import ValidationCache, ValidationResultHistory
from ..providers.validation_provider import ValidationProvider
from ..severity import is_error as _is_error_severity
from ..severity import is_warning as _is_warning_severity
from ..util.masked_values import mask_printed
from ._common import CLIError, load_contract_with_overlay, write_report

if TYPE_CHECKING:  # resolve annotation names for ruff/type-checkers only
    from ..schema_manager import FluidSchemaManager


# NOTE: ``schema_manager`` pulls in ``jsonschema`` (a heavy dependency). It is
# imported lazily via ``__getattr__`` below so it stays off the ``fluid --help``
# / ``build_parser()`` cold path — ``add_parser`` / ``register`` only need
# argparse. The runtime use site resolves via
# ``import fluid_build.cli.contract_validation as _self; _self.FluidSchemaManager``
# so the ``patch("…cli.contract_validation.FluidSchemaManager")`` test seam keeps
# working.
def __getattr__(name: str):
    """Lazily resolve ``FluidSchemaManager`` (PEP 562)."""
    if name == "FluidSchemaManager":
        from fluid_build.schema_manager import FluidSchemaManager

        return FluidSchemaManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Validation providers pull heavy cloud SDKs at import time
# (google-cloud-bigquery drags in pandas; snowflake-connector; boto3).
# Importing them at module load made every ``fluid --help`` import ~2.5k
# modules and take ~0.85s. Detect availability cheaply from distribution
# metadata (no package import) and import the provider class lazily at the
# point of use. The ``*_AVAILABLE`` flags stay module-level so they remain
# patchable in tests and back-compatible.
def _dist_installed(dist_name: str) -> bool:
    try:
        importlib.metadata.version(dist_name)
        return True
    except importlib.metadata.PackageNotFoundError:
        return False


BIGQUERY_AVAILABLE = _dist_installed("google-cloud-bigquery")
SNOWFLAKE_VALIDATION_AVAILABLE = _dist_installed("snowflake-connector-python")
AWS_VALIDATION_AVAILABLE = _dist_installed("boto3")
LOCAL_VALIDATION_AVAILABLE = _dist_installed("duckdb")
DATABRICKS_VALIDATION_AVAILABLE = _dist_installed("databricks-sdk")

#: Known platforms with no live validation provider: ``(warning, suggestion)``.
_NO_LIVE_VALIDATION = {
    # `fluid validate` accepts `azure` (the schema enum lists it) although there is
    # no azure provider: say so as a warning, so the two commands agree.
    "azure": (
        "Platform 'azure' has no provider, so it was not validated",
        "Supported providers: aws, databricks, gcp, local, snowflake (see `fluid providers`).",
    ),
}

#: The platforms a live validation provider reads.
_LIVE_VALIDATION = ("gcp", "snowflake", "aws", "local", "databricks")

LOG = logging.getLogger("fluid.cli.contract_validation")

_KEPT_BY_REDSHIFT = (
    "Table not checked: Redshift Serverless keeps it, and the AWS validation provider reads Glue"
)
COMMAND = "contract-validation"


def _rule_kind(rule: Any) -> str:
    """A ``dq.rules[]`` entry's ``type``, lower-cased ("" when it has none)."""
    kind = rule.get("type") if isinstance(rule, dict) else None
    return kind.strip().lower() if isinstance(kind, str) else ""


@dataclass
class ValidationIssue:
    """Represents a validation issue found during contract validation."""

    severity: str  # 'error', 'warning', 'info'
    category: str  # 'schema', 'binding', 'quality', 'metadata'
    message: str
    path: str
    expected: Optional[Any] = None
    actual: Optional[Any] = None
    suggestion: Optional[str] = None
    documentation_url: Optional[str] = None

    def __str__(self) -> str:
        result = f"[{self.severity.upper()}] {self.category}: {self.message}"
        if self.path:
            result += f"\n  Path: {self.path}"
        if self.expected is not None:
            result += f"\n  Expected: {self.expected}"
        if self.actual is not None:
            result += f"\n  Actual: {self.actual}"
        if self.suggestion:
            result += f"\n  💡 Suggestion: {self.suggestion}"
        if self.documentation_url:
            result += f"\n  📚 Docs: {self.documentation_url}"
        return result


@dataclass
class CheckOutcome:
    """A named check that actually executed, and whether it passed.

    ``ValidationIssue`` only ever describes something that went *wrong*,
    so a report made of issues alone cannot distinguish "ran and passed"
    from "never ran". ``CheckOutcome`` records the executed checks —
    today the per-rule data-quality gates — so ``checks_passed`` counts
    passing checks and machine-readable reports (JUnit) can emit one
    test case per rule instead of one per issue category.
    """

    name: str
    category: str
    passed: bool
    severity: str = "error"
    message: str = ""
    expected: Optional[Any] = None
    actual: Optional[Any] = None
    #: The data-quality rule this outcome is for (``dq.rules[].id`` / ``.type``)
    #: and the expose it ran against, so a results table can key on them.
    rule_id: Optional[str] = None
    rule_type: Optional[str] = None
    expose_id: Optional[str] = None
    #: The rule states nothing to compare the data with: neither passed (``passed`` is False)
    #: nor failed.
    not_checked: bool = False
    #: Neither passed nor failed either (a 0.8.0 contract): the data held nothing to measure.
    nothing_to_measure: bool = False


@dataclass
class ValidationReport:
    """Complete validation report for a FLUID contract."""

    contract_path: str
    contract_id: str
    contract_version: str
    validation_time: datetime
    duration: float
    issues: List[ValidationIssue] = field(default_factory=list)
    exposes_validated: int = 0
    consumes_validated: int = 0
    checks_passed: int = 0
    checks_failed: int = 0
    provider_name: Optional[str] = None
    checks: List[CheckOutcome] = field(default_factory=list)
    #: False when ``--no-data`` skipped every live-resource check, so
    #: renderers can say SKIPPED instead of asserting a green tick for a
    #: check that never ran.
    data_checks_performed: bool = True
    #: How many exposes had their live resource compared with the contract. ``None`` when
    #: not counted; 0 means no live check reached a table (an incomplete location, a
    #: failed connection), so the live rows are reported as not checked.
    resources_compared: Optional[int] = None

    def add_issue(
        self,
        severity: str,
        category: str,
        message: str,
        path: str = "",
        expected: Any = None,
        actual: Any = None,
        suggestion: Optional[str] = None,
        documentation_url: Optional[str] = None,
    ) -> None:
        """Add a validation issue to the report."""
        from .._written_places import said

        message, path, suggestion = said((message, path, suggestion))
        issue = ValidationIssue(
            severity=severity,
            category=category,
            message=message,
            path=path,
            expected=expected,
            actual=actual,
            suggestion=suggestion,
            documentation_url=documentation_url,
        )
        self.issues.append(issue)
        # Only failures move the counters. Counting every non-error issue
        # as a "passed check" made the metric read *count of advisory
        # issues* — a report with more problems reported more passes,
        # and a failed ``critical`` DQ rule landed in ``checks_passed``.
        if _is_error_severity(severity):
            self.checks_failed += 1

    def record_check(self, outcome: CheckOutcome) -> None:
        """Record a named check that actually ran.

        Failures at error severity are already counted by
        :meth:`add_issue` (the caller emits the matching issue), so only
        non-error failures are counted here — that way every failed
        check lands in ``checks_failed`` exactly once.
        """
        self.checks.append(outcome)
        if outcome.not_checked or outcome.nothing_to_measure:
            return
        if outcome.passed:
            self.checks_passed += 1
        elif not _is_error_severity(outcome.severity):
            self.checks_failed += 1

    @property
    def checks_not_checked(self) -> int:
        """How many rules are neither passed nor failed (:attr:`CheckOutcome.not_checked`)."""
        return sum(1 for c in self.checks if c.not_checked)

    @property
    def checks_nothing_to_measure(self) -> int:
        """How many rules had nothing to measure (:attr:`CheckOutcome.nothing_to_measure`)."""
        return sum(1 for c in self.checks if c.nothing_to_measure)

    def get_errors(self) -> List[ValidationIssue]:
        return [i for i in self.issues if _is_error_severity(i.severity)]

    def get_warnings(self) -> List[ValidationIssue]:
        return [i for i in self.issues if _is_warning_severity(i.severity)]

    def is_valid(self) -> bool:
        return len(self.get_errors()) == 0

    def get_summary(self) -> str:
        """Get a human-readable summary of the validation."""
        status = "✅ VALID" if self.is_valid() else "❌ INVALID"
        errors = len(self.get_errors())
        warnings = len(self.get_warnings())

        summary = f"{status}: {self.contract_id} v{self.contract_version}\n"
        summary += f"Validated {self.exposes_validated} exposed data product(s)\n"
        summary += f"Validated {self.consumes_validated} consumed data product(s)\n"
        summary += f"{self.checks_passed} checks passed, {self.checks_failed} checks failed"
        if self.checks_not_checked:
            summary += f", {self.checks_not_checked} not checked"
        if self.checks_nothing_to_measure:
            summary += f", {self.checks_nothing_to_measure} nothing to measure"
        summary += "\n"
        summary += f"{errors} error(s), {warnings} warning(s)\n"
        summary += f"Completed in {self.duration:.2f}s"
        return summary


def _report_iceberg_written_elsewhere(
    report: "ValidationReport", contract: Any, expose: Dict[str, Any], path: str
) -> bool:
    """Report a local Iceberg expose that another engine writes as not checked.

    The local provider reads the file it lands. A table a Spark build writes through its catalog
    has no such file, so looking for one would report the table as missing.
    """
    from ..providers.local.planner import local_iceberg_written_elsewhere

    why = local_iceberg_written_elsewhere(contract, expose)
    if why:
        expose_id = expose.get("id") or expose.get("exposeId") or "unknown"
        report.add_issue("info", "binding", f"Table not checked: {expose_id} is {why}", path)
    return bool(why)


class ContractValidator:
    """Validates FLUID contracts against actual deployed resources."""

    def __init__(
        self,
        contract_path: Path,
        env: Optional[str] = None,
        provider_name: Optional[str] = None,
        project: Optional[str] = None,
        region: Optional[str] = None,
        strict: bool = False,
        check_data: bool = True,
        use_cache: bool = False,
        cache_ttl: int = 3600,
        cache_clear: bool = False,
        track_history: bool = True,
        check_drift: bool = False,
        server: Optional[str] = None,
        logger: Optional[logging.Logger] = None,
    ):
        self.contract_path = contract_path
        self.env = env
        self.provider_name = provider_name
        self.project = project
        self.region = region
        self.server = server
        self.strict = strict
        self.check_data = check_data
        self.logger = logger or LOG
        self.contract: Optional[Dict[str, Any]] = None
        self.report: Optional[ValidationReport] = None

        # A resource's schema is read live unless the caller opts in to the cache: a cached
        # schema can predate a change to the table, so a column dropped since it was read would
        # still match. --cache-clear empties the cache whether or not this run uses it.
        self.use_cache = use_cache
        self.cache = ValidationCache(ttl=cache_ttl) if use_cache else None
        if cache_clear:
            (self.cache or ValidationCache(ttl=cache_ttl)).clear()
            self.logger.info("Cache cleared")

        # Initialize history tracking
        self.track_history = track_history
        self.check_drift = check_drift
        self.history = ValidationResultHistory() if track_history else None

        # Provider instance
        self.validation_provider: Optional[ValidationProvider] = None

    def validate(self) -> ValidationReport:
        """Execute comprehensive contract validation."""
        start_time = time.time()

        # Load contract. A positional overlay patch that lands on another
        # entry is only logged by the loader; collect it, so it is reported
        # as a warning below and ``--strict`` fails on it.
        from fluid_build.loader import collect_overlay_warnings

        try:
            with collect_overlay_warnings() as overlay_warnings:
                self.contract = load_contract_with_overlay(
                    str(self.contract_path), self.env, self.logger
                )
        except FileNotFoundError:
            from .core import ContractNotFoundError

            raise ContractNotFoundError(str(self.contract_path))
        except CLIError:
            # It says what is wrong and what to do. As a contract that did not load it would
            # get the advice for a damaged file.
            raise
        except Exception as e:
            LOG.error(f"Failed to load contract: {e}")
            from .core import ContractLoadError

            raise ContractLoadError(str(self.contract_path), str(e))

        # ``{{ env.VAR }}`` in binding.location is the shipped convention
        # for Snowflake contracts (see examples/snowflake/smoke). plan,
        # apply, verify and publish all resolve it; validation did not,
        # so the raw placeholder text was quoted straight into a
        # Snowflake identifier and a live table was reported missing as
        # `"{{ env.SNOWFLAKE_DATABASE }}"."{{ env.SNOWFLAKE_SCHEMA }}"."T"`.
        # Sensitive-looking placeholders are left literal by the helper.
        from .._contract_loader import resolve_contract_env_templates

        self.contract = resolve_contract_env_templates(self.contract)

        # Initialize report
        contract_id = self.contract.get("id", "unknown")
        from ..util.contract import get_contract_version

        contract_version = get_contract_version(self.contract) or "0.0.0"

        self.report = ValidationReport(
            contract_path=str(self.contract_path),
            contract_id=contract_id,
            contract_version=contract_version,
            validation_time=datetime.now(),
            duration=0.0,
            data_checks_performed=self.check_data,
            resources_compared=0,
        )
        # The message already names the fix.
        for warning in overlay_warnings:
            self.report.add_issue("warning", "overlay", warning.message)

        # Step 1: Validate contract syntax against schema
        self._validate_contract_schema()

        # Step 1b: Structural type sanity — top-level container fields must
        # be the right JSON type before the per-field validators iterate
        # them (otherwise a string ``exposes`` crashes with AttributeError).
        self._validate_structural_types()

        # Step 2: Detect and validate provider
        self._detect_and_validate_provider()

        # Step 3: Validate exposed data products
        self._validate_exposes()

        # Step 3b: the contract's rules about valid data (``contract.invariants[]`` and the
        # column rules written beside them), judged across the exposes they read.
        self._validate_invariants()

        # Step 4: Validate consumed data products (references)
        self._validate_consumes()

        # Step 5: Validate quality metrics and SLAs
        self._validate_quality_specs()

        # Step 6: Validate metadata and governance
        self._validate_metadata()

        # Release the provider's live connection (Snowflake holds ONE shared
        # session for the whole run — see SnowflakeValidationProvider._connect)
        # so a long-lived embedder isn't left with an open warehouse session.
        self._close_validation_provider()

        # Finalize report
        self.report.duration = time.time() - start_time

        return self.report

    def _close_validation_provider(self) -> None:
        """Close the validation provider's connection if it holds one.

        ``close`` is optional on the ``ValidationProvider`` surface (only the
        connection-holding providers implement it), so this is a duck-typed
        best-effort call — a provider without it, or one that raises on
        teardown, must never fail the validation run.
        """
        close = getattr(self.validation_provider, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception as exc:  # noqa: BLE001 - teardown must not fail the run
            LOG.debug("validation_provider_close_failed: %s", exc)

    def _validate_contract_schema(self) -> None:
        """Validate contract against FLUID schema."""
        LOG.info("Validating contract against FLUID schema...")

        try:
            import fluid_build.cli.contract_validation as _self

            schema_manager = _self.FluidSchemaManager()
            result = schema_manager.validate_contract(self.contract)

            if not result.is_valid:
                for err in result.errors:
                    self._add_schema_issue("error", err)

            for warn in result.warnings:
                self._add_schema_issue("warning", warn)

        except Exception as e:
            self._add_schema_issue("error", f"Schema validation failed: {e}")

    def _as_written(self, place: str, name: Any) -> Any:
        """``name``, which the contract holds at ``place``, as its author wrote it: a message quotes
        ``{{ env.NAME }}`` and not what the variable held. Not for an address: that one says where
        the run looked."""
        from ..util.env_templates import text_as_written

        return text_as_written(place, name, getattr(self, "contract", None) or {})

    @property
    def _platform_shown(self) -> str:
        """The platform as a message names it (:meth:`_detect_and_validate_provider`)."""
        return getattr(self.report, "provider_name", None) or self.provider_name or "unknown"

    def _add_schema_issue(self, severity: str, message: str) -> None:
        """A finding of the schema check. It judges the contract with its variables filled in, and
        quotes a ``{{ env.NAME }}`` as the contract writes it."""
        from ..util.env_templates import message_as_written

        self.report.add_issue(severity, "schema", message_as_written(message, self.contract), "")

    def _validate_structural_types(self) -> None:
        """Check top-level container fields are the expected JSON type.

        A contract whose ``exposes`` / ``builds`` / ``consumes`` is a bare
        string (or any non-list) — or whose ``metadata`` is a non-object —
        would otherwise crash the per-field validators with an opaque
        ``AttributeError`` ("'str' object has no attribute 'get'"),
        surfaced as a useless ``cli_unhandled_exception``. Emit a clear
        schema error here instead, then the downstream validators skip
        the malformed field gracefully (see ``_iter_objects``).
        """
        array_fields = ("exposes", "builds", "consumes")
        for fld in array_fields:
            value = self.contract.get(fld)
            if value is not None and not isinstance(value, list):
                self.report.add_issue(
                    "error",
                    "schema",
                    f"'{fld}' must be an array, got {type(value).__name__}",
                    fld,
                )

        metadata = self.contract.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            self.report.add_issue(
                "error",
                "schema",
                f"'metadata' must be an object, got {type(metadata).__name__}",
                "metadata",
            )

    def _iter_objects(self, field: str) -> List[Dict[str, Any]]:
        """Return ``contract[field]`` as a list of dict entries, defensively.

        Returns ``[]`` when the field is absent or not a list; skips any
        non-dict entries. This keeps every ``for x in contract[field]``
        loop from blowing up on a malformed contract (``exposes`` as a
        string, ``builds`` as a number, list-of-strings, ...).
        ``_validate_structural_types`` has already emitted the proper
        schema error for the malformed shape.
        """
        value = self.contract.get(field)
        if not isinstance(value, list):
            return []
        return [entry for entry in value if isinstance(entry, dict)]

    def _reference_scope(self) -> Any:
        """The products this contract's reference rules may read: itself, its ``consumes[]``
        and the operator's allow list (``util.column_reference.ReferenceScope``)."""
        from ..util.column_reference import ReferenceScope

        return ReferenceScope.of(self.contract)

    def _detect_and_validate_provider(self) -> None:
        """Detect provider from contract and validate configuration."""
        LOG.info("Detecting and validating provider configuration...")

        # Try to detect provider from exposes
        detected_provider = None
        detected_project = None
        place = "binding.platform"

        # ``exposes`` / ``builds`` must be arrays of objects. A contract
        # where ``exposes`` is a bare string would otherwise make
        # ``for expose in <str>`` iterate characters and ``"c".get(...)``
        # raise ``AttributeError`` — surfaced as a useless
        # ``cli_unhandled_exception``. Skip detection on malformed input;
        # ``_validate_exposes`` emits the proper schema error.
        for index, expose in enumerate(self._iter_objects("exposes")):
            binding = expose.get("binding", {})
            if isinstance(binding, dict) and "platform" in binding:
                detected_provider = binding["platform"]
                place = f"exposes[{index}].binding.platform"
                location = binding.get("location", {})
                if isinstance(location, dict):
                    detected_project = location.get("project") or location.get(
                        "properties", {}
                    ).get("project")
                break

        # Fallback to builds section
        if not detected_provider:
            for index, build in enumerate(self._iter_objects("builds")):
                execution = build.get("execution", {})
                runtime = execution.get("runtime", {}) if isinstance(execution, dict) else {}
                if isinstance(runtime, dict) and "platform" in runtime:
                    detected_provider = runtime["platform"]
                    place = f"builds[{index}].execution.runtime.platform"
                    break

        if not detected_provider:
            self.report.add_issue(
                "warning",
                "binding",
                "No provider platform detected in contract",
                "exposes[].binding.platform or builds[].execution.runtime.platform",
            )
            return

        # Use detected or override with CLI args
        name = self.provider_name or detected_provider
        self.provider_name = name
        self.project = self.project or detected_project
        if name == detected_provider and name not in (*_LIVE_VALIDATION, *_NO_LIVE_VALIDATION):
            name = self._as_written(place, name)

        LOG.info(f"Detected provider: {name}, project: {self.project}")
        self.report.provider_name = name

        # Instantiate the appropriate validation provider
        provider_config = {"project_id": self.project, "region": self.region}

        if self.provider_name == "gcp":
            if not BIGQUERY_AVAILABLE:
                self.report.add_issue(
                    "error",
                    "binding",
                    "google-cloud-bigquery package is required for GCP validation",
                    "binding.platform",
                    suggestion="Install it with: pip install google-cloud-bigquery",
                )
                return
            # --server can override the GCP project
            if self.server:
                provider_config["project_id"] = self.server
            from ..providers.bigquery_validation import BigQueryValidationProvider

            self.validation_provider = BigQueryValidationProvider(provider_config)
        elif self.provider_name == "snowflake":
            if not SNOWFLAKE_VALIDATION_AVAILABLE:
                self.report.add_issue(
                    "error",
                    "binding",
                    "snowflake-connector-python package is required for Snowflake validation",
                    "binding.platform",
                    suggestion="Install it with: pip install snowflake-connector-python",
                )
                return
            # Build Snowflake config from contract bindings + CLI overrides
            sf_config = self._build_snowflake_config()
            from ..providers.snowflake_validation import SnowflakeValidationProvider

            self.validation_provider = SnowflakeValidationProvider(sf_config)
        elif self.provider_name == "aws":
            if not AWS_VALIDATION_AVAILABLE:
                self.report.add_issue(
                    "error",
                    "binding",
                    "boto3 package is required for AWS validation",
                    "binding.platform",
                    suggestion="Install it with: pip install boto3",
                )
                return
            from ..providers.aws_validation import AWSValidationProvider
            from ._diff_live import _aws_region

            # --region, else where ``fluid apply`` puts the tables (the bindings' region,
            # else the environment's).
            aws_config = {"region": self.region or _aws_region(self.contract or {}) or "us-east-1"}

            self.validation_provider = AWSValidationProvider(aws_config)
        elif self.provider_name == "local":
            if not LOCAL_VALIDATION_AVAILABLE:
                self.report.add_issue(
                    "error",
                    "binding",
                    "duckdb package is required for local validation",
                    "binding.platform",
                    suggestion="Install it with: pip install 'duckdb>=1.5,<3'",
                )
                return
            # The folder ``fluid verify`` and ``fluid diff`` anchor a local output at: the source
            # contract's, also for a bundle and for a contract file that is a link.
            from .._contract_loader import source_contract_dir
            from ..providers.local_validation import LocalValidationProvider

            base_dir = "."
            if self.contract_path:
                folder = self.contract_path.parent
                source = source_contract_dir(self.contract_path, LOG)
                # The same folder is named as the caller named it, so a report shows the path the
                # contract gives and not the machine's.
                base_dir = str(folder if folder.resolve() == source.resolve() else source)

            self.validation_provider = LocalValidationProvider(
                {
                    "base_dir": base_dir,
                    "env": self.env,
                    "reference_scope": self._reference_scope(),
                    "contract": self.contract,
                }
            )
        elif self.provider_name == "databricks":
            if not DATABRICKS_VALIDATION_AVAILABLE:
                self.report.add_issue(
                    "error",
                    "binding",
                    "databricks-sdk package is required for Databricks validation",
                    "binding.platform",
                    suggestion="Install it with: pip install 'data-product-forge[databricks]'",
                )
                return
            from ..providers.databricks_validation import DatabricksValidationProvider

            # Host, credentials and the SQL warehouse come from the
            # environment (DATABRICKS_HOST, DATABRICKS_WAREHOUSE_ID), as for
            # `fluid apply`; the contract names neither.
            self.validation_provider = DatabricksValidationProvider(
                {"reference_scope": self._reference_scope()}
            )
        elif self.provider_name in _NO_LIVE_VALIDATION:
            message, suggestion = _NO_LIVE_VALIDATION[self.provider_name]
            self.report.add_issue(
                "warning", "binding", message, "binding.platform", suggestion=suggestion
            )
            return
        else:
            from fluid_build.providers import BUILTIN_PROVIDERS, registered_provider_names

            try:
                supported = registered_provider_names()
            except Exception:  # noqa: BLE001 - the message must still render
                supported = sorted(BUILTIN_PROVIDERS)
            self.report.add_issue(
                "error",
                "binding",
                f"Unknown provider '{name}'",
                "binding.platform",
                suggestion=f"Valid providers are: {', '.join(supported)}",
                documentation_url="https://agenticstiger.github.io/forge_docs/cli/providers.html",
            )
            return

        # Test provider connection
        try:
            if not self.validation_provider.validate_connection():
                self.report.add_issue(
                    "error",
                    "connection",
                    f"Failed to connect to {self.provider_name}",
                    "binding.platform",
                    suggestion="Check your credentials and network connectivity. For GCP, ensure GOOGLE_APPLICATION_CREDENTIALS is set or run 'gcloud auth application-default login'",
                    documentation_url="https://agenticstiger.github.io/forge_docs/cli/validate.html",
                )
        except Exception as e:
            self.report.add_issue(
                "error",
                "connection",
                f"Error connecting to {self.provider_name}: {str(e)}",
                "binding.platform",
                suggestion="Verify provider credentials are configured correctly and you have necessary permissions",
                documentation_url="https://agenticstiger.github.io/forge_docs/advanced/production-troubleshooting.html",
            )

    def _validate_exposes(self) -> None:
        """Validate all exposed data products against actual resources."""
        LOG.info("Validating exposed data products...")

        raw_exposes = self.contract.get("exposes")
        # ``exposes`` as a non-list (string / number / object) is a schema
        # error already reported by ``_validate_structural_types`` — bail
        # out here rather than crashing with AttributeError on iteration.
        if raw_exposes is not None and not isinstance(raw_exposes, list):
            return

        exposes = self._iter_objects("exposes")
        if not exposes:
            self.report.add_issue(
                "warning", "metadata", "No data products exposed in contract", "exposes"
            )
            return

        # Duplicate-exposeId guard. Two exposes sharing the same
        # ``exposeId`` (or ``id`` alias) silently collapse into a single
        # action at ``fluid plan`` time — straight data loss. The JSON
        # schema does not enforce array-element uniqueness, so detect it
        # here and emit a hard error so ``fluid validate`` rejects it.
        self._check_duplicate_expose_ids(exposes)

        for idx, expose in enumerate(exposes):
            self._validate_single_expose(expose, idx)
            self.report.exposes_validated += 1

    def _check_duplicate_expose_ids(self, exposes: List[Dict[str, Any]]) -> None:
        """Emit an error for any ``exposeId`` (or ``id`` alias) used twice.

        Also covers the top-level ``id`` field: a contract whose top-level
        ``id`` collides with one of its own expose identifiers is a sign
        of a copy-paste error and is reported as a warning.
        """
        seen: Dict[str, int] = {}
        for idx, expose in enumerate(exposes):
            # FLUID DSL accepts both ``exposeId`` and the ``id`` alias.
            expose_id = expose.get("exposeId") or expose.get("id")
            if not isinstance(expose_id, str) or not expose_id:
                continue
            if expose_id in seen:
                self.report.add_issue(
                    "error",
                    "schema",
                    (
                        f"Duplicate exposeId {expose_id!r} — exposes[{seen[expose_id]}] "
                        f"and exposes[{idx}] share the same identifier. Each "
                        "exposed data product must have a unique exposeId; "
                        "duplicates silently collapse into one action at plan "
                        "time (data loss)."
                    ),
                    f"exposes[{idx}].exposeId",
                )
            else:
                seen[expose_id] = idx

        # Cross-check the contract's top-level ``id`` against expose ids.
        top_id = self.contract.get("id")
        if isinstance(top_id, str) and top_id and top_id in seen:
            self.report.add_issue(
                "warning",
                "schema",
                (
                    f"Top-level contract id {top_id!r} collides with "
                    f"exposes[{seen[top_id]}].exposeId — likely a copy-paste "
                    "error."
                ),
                "id",
            )

    #: The fields each exposed data product needs, by kind (``None``: every other kind). A
    #: data_profile has no schema: it serves the profile state format, and ``fluid
    #: validate`` checks its profile block.
    _REQUIRED_FIELDS: Dict[Any, List[str]] = {
        None: ["id", "type", "binding", "schema"],
        "data_profile": ["id", "type", "binding"],
    }

    def _profile_not_checked(self, expose: Dict[str, Any], expose_id: str, path: str) -> bool:
        """Report a data profile as not checked: its location holds profile states, not a
        table or a file of rows, so the resource probe would misread it either way."""
        if expose.get("type") != "data_profile":
            return False
        self.report.add_issue(
            "info",
            "resource",
            f"Data profile not checked: {expose_id} holds profile states, which the "
            "resource check does not read",
            path,
        )
        return True

    def _validate_single_expose(self, expose: Dict[str, Any], idx: int) -> None:
        """Validate a single exposed data product."""
        # Support FLUID DSL aliases: exposeId -> id, kind -> type, contract.schema -> schema
        if "id" not in expose and "exposeId" in expose:
            expose = dict(expose, id=expose["exposeId"])
        if "type" not in expose and "kind" in expose:
            expose = dict(expose, type=expose["kind"])
        if (
            "schema" not in expose
            and "contract" in expose
            and "schema" in expose.get("contract", {})
        ):
            expose = dict(expose, schema=expose["contract"]["schema"])

        expose_id = expose.get("id", f"expose_{idx}")
        path_prefix = f"exposes[{idx}]"

        LOG.debug(f"Validating expose: {expose_id}")

        # Validate required fields (a data_profile has no schema: _REQUIRED_FIELDS)
        kind = expose.get("type")
        required_fields = self._REQUIRED_FIELDS["data_profile" if kind == "data_profile" else None]
        for field in required_fields:
            if field not in expose:
                self.report.add_issue(
                    "error",
                    "schema",
                    f"Missing required field '{field}' in exposed data product",
                    f"{path_prefix}.{field}",
                )

        # Validate binding
        binding = expose.get("binding", {})
        if binding:
            self._validate_binding(binding, f"{path_prefix}.binding", expose_id)

        # Validate schema definition
        schema = expose.get("schema", [])
        if schema:
            self._validate_schema_definition(schema, f"{path_prefix}.schema", expose_id)

        # Run data-quality checks if DQ rules defined and provider available
        dq_rules = expose.get("dq", {}).get("rules", [])
        # Also check nested contract.dq.rules pattern
        if not dq_rules:
            dq_rules = expose.get("contract", {}).get("dq", {}).get("rules", [])
        # A ``schema`` rule ("the table conforms to the contract schema") is
        # decided by the live column comparison below, not by a query.
        schema_rules: List[Dict[str, Any]] = []
        if isinstance(dq_rules, list):
            schema_rules = [r for r in dq_rules if _rule_kind(r) == "schema"]
            # A ``condition`` is judged with the declared rules about valid data
            # (``_validate_invariants``), under its own id: the typed engine never reads it.
            dq_rules = [r for r in dq_rules if _rule_kind(r) not in ("schema", "condition")]
        # ``contract.quality[]`` expressions run through the same provider call as the dq rules
        # (rules of ``type: expression``), so counts, ``checks[]`` and junit stay one path.
        expression_rules = self._expression_rules(expose, expose_id, path_prefix)
        dq_rules = list(dq_rules) if isinstance(dq_rules, list) else []
        # The live checks read the table the binding names, as ``fluid apply`` created it.
        on_bigquery = self.provider_name == "gcp" and self.check_data
        live = self._bigquery_live_expose(expose) if on_bigquery else expose
        if (dq_rules or expression_rules) and self.validation_provider and self.check_data:
            self._run_expose_quality_checks(live, dq_rules + expression_rules, path_prefix)

        # Validate against actual resource (if provider available)
        if (
            self.check_data
            and self.provider_name
            and not self._profile_not_checked(expose, expose_id, path_prefix)
        ):
            first = len(self.report.issues)
            compared = self._validate_against_actual_resource(live, path_prefix)
            if compared and self.report.resources_compared is not None:
                self.report.resources_compared += 1
            if schema_rules and self.validation_provider:
                self._decide_schema_rules(
                    expose_id,
                    schema_rules,
                    self.report.issues[first:],
                    compared,
                    path_prefix,
                    live,
                )

    #: Why ``contract.quality[]`` expressions are not run on a platform whose own provider
    #: does not run them (the others report each rule themselves).
    _EXPRESSIONS_HELD = {
        "snowflake": (
            "Snowflake is on hold, so no quality[] expression or invariant is run there",
            "Run this contract on local DuckDB, BigQuery or Databricks until Snowflake "
            "checks are enabled",
        ),
    }

    def _expression_rules(
        self, expose: Dict[str, Any], expose_id: str, path_prefix: str
    ) -> List[Dict[str, Any]]:
        """``exposes[].contract.quality[]`` as rules for the provider, or ``[]`` when the
        expose has none or this run cannot hand them to a provider: those are recorded as not
        executed, at each rule's severity, so a declared rule never reads green unrun."""
        if not self.check_data:
            return []
        from fluid_build.providers.quality_expressions import quality_rules_of

        rules = quality_rules_of(expose)
        if not rules:
            return []
        held = self._EXPRESSIONS_HELD.get(self.provider_name or "")
        if held is None and self.validation_provider is not None:
            return rules
        reason, fix = held or (
            f"there is no live check for the {self._platform_shown} platform",
            "Run this contract where `fluid test` can reach the data",
        )
        from fluid_build.util.dq_checks import reads_as_0_8

        # From 0.8.0 a rule that cannot be checked is no pass and stops no run.
        of_0_8 = reads_as_0_8((getattr(self, "contract", None) or {}).get("fluidVersion"))
        for rule in rules:
            if not of_0_8:
                self._record_not_executed(
                    expose_id,
                    rule,
                    f"Rule '{rule['id']}' was not executed: {reason}. {fix}.",
                    path_prefix,
                )
                continue
            self.report.record_check(
                CheckOutcome(
                    name=f"{expose_id}.{rule['id']}",
                    category="quality",
                    passed=False,
                    not_checked=True,
                    severity=rule.get("severity", "error"),
                    message=f"Rule '{rule['id']}' was not checked: {reason}. {fix}.",
                    rule_id=str(rule["id"]),
                    rule_type="expression",
                    expose_id=expose_id,
                )
            )
        return []

    def _validate_invariants(self) -> None:
        """Judge every rule about valid data the contract declares, or list each one as not
        executed at its own severity when this run cannot judge it."""
        if not self.check_data or not isinstance(self.contract, dict):
            return
        from fluid_build.providers import quality_invariants as qi

        try:
            rules = qi.declared_rules(self.contract)
        except Exception as exc:  # noqa: BLE001 - reported by class
            self.report.add_issue(
                "error",
                "quality",
                f"The contract's invariants could not be read ({type(exc).__name__})",
                f"exposes[].{self._rules_about_data()}",
                suggestion="Run fluid validate on the contract",
            )
            return
        if not rules:
            return
        held = self._EXPRESSIONS_HELD.get(self.provider_name or "")
        results = None
        if held is None and self.validation_provider is None:
            held = (
                f"there is no live check for the {self._platform_shown} platform",
                "Run this contract where `fluid test` can reach the data",
            )
        if held is None:
            try:
                results = self.validation_provider.run_invariants(self.contract)
            except Exception as exc:  # noqa: BLE001 - reported by class, never by the engine's text
                LOG.warning("Invariant check failed (%s)", type(exc).__name__)
                held = (
                    f"the {self.provider_name} check failed ({type(exc).__name__}); the "
                    "engine's own error text is not shown because it can quote data values",
                    "Check provider credentials and the bound tables",
                )
            else:
                if results is None:
                    held = (
                        f"fluid test does not judge them on {self.provider_name} yet",
                        "Run this contract on local DuckDB, BigQuery or Databricks, or check "
                        "the rule where it can run",
                    )
        if results is None:
            results = qi.not_executed_results(self.contract, *(held or ("", "")))
        from fluid_build.data_rules._judge import rule_keys

        by_key = dict(zip(rule_keys(rules), rules, strict=True))
        # A provider that answers for fewer rules than the contract declares must not make the
        # rest vanish: each one it left out is listed as not executed.
        answered = {r.rule_id for r in results}
        if any(key not in answered for key in by_key):
            results = list(results) + [
                r
                for r in qi.not_executed_results(
                    self.contract,
                    "the provider returned no result for it",
                    "Run fluid test again, or report this",
                )
                if r.rule_id not in answered
            ]
        for result in results:
            rule = by_key.get(result.rule_id)
            expose_id = rule.expose if rule is not None else None
            name = f"{expose_id}.{result.rule_id}" if expose_id else str(result.rule_id)
            is_condition = rule is not None and rule.kind == "condition"
            if not result.passed:
                self.report.add_issue(
                    result.severity,
                    "quality",
                    result.message,
                    self._place_of_rule(rule, result.rule_id),
                    expected=result.expected,
                    actual=result.actual,
                )
            self.report.record_check(
                CheckOutcome(
                    name=name,
                    category="quality",
                    passed=bool(result.passed),
                    severity=result.severity,
                    message=result.message,
                    expected=result.expected,
                    actual=result.actual,
                    rule_id=str(result.rule_id),
                    rule_type="condition" if is_condition else "invariant",
                    expose_id=expose_id,
                )
            )

    def _rules_about_data(self) -> str:
        """The place in an output that holds its rules about valid data."""
        from fluid_build._forge_extensions import DATA_RULES

        of_08 = from_08_on((self.contract or {}).get("fluidVersion"))
        return f"extensions.{DATA_RULES}" if of_08 else "contract.invariants"

    def _place_of_rule(self, rule: Any, rule_id: Any) -> str:
        """Where the output holds ``rule``, one about valid data: the list it is in and its id.
        From 0.8 on that is the extension, and what stands in no list has its place alone."""
        if rule is None or not from_08_on((self.contract or {}).get("fluidVersion")):
            is_condition = rule is not None and rule.kind == "condition"
            return f"{'contract.dq.rules' if is_condition else 'contract.invariants'}.{rule_id}"
        from fluid_build._written_places import place

        below_the_output = place(self.contract, *rule.path).partition(".")[2]
        return re.sub(r"\[\d+\]$", lambda _entry: f".{rule_id}", below_the_output)

    def _record_not_executed(
        self, expose_id: str, rule: Dict[str, Any], message: str, path_prefix: str
    ) -> None:
        """One failed, not-executed check for ``rule`` at its own severity."""
        severity = rule.get("severity", "error")
        expected = "a condition over this expose's columns that every row satisfies"
        self.report.add_issue(
            severity,
            "quality",
            message,
            f"{path_prefix}.contract.quality.{rule['id']}",
            expected=expected,
            actual="not executed",
        )
        self.report.record_check(
            CheckOutcome(
                name=f"{expose_id}.{rule['id']}",
                category="quality",
                passed=False,
                severity=severity,
                message=message,
                expected=expected,
                actual="not executed",
                rule_id=str(rule["id"]),
                rule_type="expression",
                expose_id=expose_id,
            )
        )

    def _validate_binding(self, binding: Dict[str, Any], path: str, expose_id: str) -> None:
        """Validate binding configuration."""
        # Check required binding fields
        if "platform" not in binding:
            self.report.add_issue(
                "error", "binding", f"Missing 'platform' in binding for {expose_id}", path
            )

        # ``format`` and ``properties`` are siblings of ``location`` on
        # ``binding``, not members of it — ``$defs.bindingLocation`` is
        # ``additionalProperties: false`` and defines neither, so a
        # contract can never satisfy a check for ``location.format``.
        # Looking in the wrong place emitted two unsatisfiable warnings
        # for every expose, which made ``--strict`` impossible to pass.
        if "format" not in binding:
            self.report.add_issue(
                "warning",
                "binding",
                f"Missing 'format' in binding for {expose_id}",
                f"{path}.format",
            )

        if "location" not in binding:
            self.report.add_issue(
                "error", "binding", f"Missing 'location' in binding for {expose_id}", path
            )
        else:
            # A non-object location/properties is a schema error the
            # jsonschema pass already reported; treat it as empty rather
            # than doing a substring ``in`` test against a string.
            location = binding["location"]
            if not isinstance(location, dict):
                location = {}

            # GCP addresses tables via binding.properties (the FLUID
            # pattern) or directly on binding.location.
            props = binding.get("properties")
            if not isinstance(props, dict):
                props = {}
            if self.provider_name == "gcp":
                for prop in ("project", "dataset", "table"):
                    if prop not in props and prop not in location:
                        self.report.add_issue(
                            "error",
                            "binding",
                            f"Missing required property '{prop}' for GCP binding",
                            f"{path}.location.{prop}",
                        )

    def _run_expose_quality_checks(
        self,
        expose: Dict[str, Any],
        rules: List[Dict[str, Any]],
        path_prefix: str,
    ) -> None:
        """Execute data-quality rules against the live resource via the provider."""
        expose_id = expose.get("id", "unknown")
        LOG.debug("Running %d quality checks for %s", len(rules), expose_id)
        # A provider that hands back every rule's result (passes included)
        # lets each outcome carry what was measured, not only the failures.
        # ``ValidationProvider.run_quality_results`` answers ``None`` for a
        # provider that only reports failures.
        run_results = getattr(self.validation_provider, "run_quality_results", None)
        contract = getattr(self, "contract", None) or {}
        if self.validation_provider is not None:
            self.validation_provider.fluid_version = contract.get("fluidVersion")
        results = None
        try:
            if callable(run_results):
                results = run_results(expose, rules)
            if isinstance(results, list):
                from fluid_build.providers.quality_engine import quality_results_to_issues

                issues = quality_results_to_issues(results)
            else:
                results = None
                issues = self.validation_provider.run_quality_checks(expose, rules)
        except Exception as exc:  # noqa: BLE001 - reported by class, never by the engine's text
            # A warehouse's error text can quote a data value, so only its class is kept.
            LOG.warning("Quality check execution failed for %s (%s)", expose_id, type(exc).__name__)
            self.report.add_issue(
                "error",
                "quality",
                f"Quality check execution failed ({type(exc).__name__}); the engine's own error "
                "text is not shown because it can quote data values",
                f"{path_prefix}.dq",
                suggestion="Check provider credentials, the bound table, and the DQ rule syntax",
            )
            for rule in rules:
                if isinstance(rule, dict) and rule.get("type") == "expression":
                    self._record_not_executed(
                        expose_id,
                        rule,
                        f"Rule '{rule['id']}' was not executed: the quality check for this "
                        f"expose failed ({type(exc).__name__}).",
                        path_prefix,
                    )
            return

        for issue in issues:
            # Provider paths are already rooted at ``contract.dq.rules``;
            # inserting another ``.dq`` produced the doubled
            # ``exposes[0].dq.contract.dq.rules.<id>``. ``expected`` and
            # ``actual`` carry the measured value and the threshold and
            # were being dropped on the floor by a positional call.
            issue_path = f"{path_prefix}.{issue.path}" if issue.path else f"{path_prefix}.dq"
            self.report.add_issue(
                issue.severity,
                issue.category,
                issue.message,
                issue_path,
                expected=issue.expected,
                actual=issue.actual,
                suggestion=issue.suggestion,
                documentation_url=issue.documentation_url,
            )

        self._record_quality_outcomes(expose_id, rules, issues, results, path_prefix)

    def _decide_schema_rules(
        self,
        expose_id: str,
        rules: List[Dict[str, Any]],
        resource_issues: List[ValidationIssue],
        compared: bool,
        path_prefix: str,
        expose: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Decide each ``schema`` rule from the live column comparison.

        It passes when every contract column is in the table with its type
        (the comparison's errors are a missing column or a changed type; an
        extra column or a nullability difference does not break the rule). A
        comparison that could not run is a failed rule, not a pass. With no contract column
        there is nothing to compare, so a rule that would pass is not checked.
        """
        from fluid_build.providers import quality_engine as engine

        columns = engine.expose_columns(expose)
        missing_table = any(i.category == "missing_resource" for i in resource_issues)
        in_redshift = any(i.message == _KEPT_BY_REDSHIFT for i in resource_issues)
        # A schema --cache supplied can predate a change to the table: the outcome says so.
        cached = [i for i in resource_issues if i.category == "cache"]
        from_cache = (
            f" (schema read from the cache, written {cached[0].actual}s ago, --cache)"
            if cached
            else ""
        )
        broken = [
            i
            for i in resource_issues
            if i.category in ("missing_field", "type_mismatch") and _is_error_severity(i.severity)
        ]
        expected = "every contract column, with its type"
        for rule in rules:
            if not isinstance(rule, dict) or not rule.get("id"):
                continue
            rule_id = str(rule["id"])
            severity = rule.get("severity", "error")
            if missing_table:
                passed, actual = False, "table does not exist"
                message = f"Rule '{rule_id}': the table does not exist, so no column could conform"
            elif in_redshift:
                passed, actual = False, "not executed"
                message = (
                    f"Rule '{rule_id}' is a schema rule, but the table is in Redshift Serverless "
                    "and forge-cli does not read its columns there, so it was not checked. Set "
                    "severity: warn on the rule, or take it out of this expose"
                )
            elif not compared:
                passed, actual = False, "not executed"
                message = (
                    f"Rule '{rule_id}' is a schema rule, but the live table's columns could "
                    "not be read, so it was not checked"
                )
            elif broken:
                gone = sum(1 for i in broken if i.category == "missing_field")
                actual = f"{gone} column(s) missing, {len(broken) - gone} type change(s)"
                passed = False
                message = f"Rule '{rule_id}': the table does not conform to the contract ({actual})"
            else:
                passed, actual = True, "all contract columns match"
                message = "Schema conforms to the contract"
            version = (getattr(self, "contract", None) or {}).get("fluidVersion")
            skipped = engine.rule_not_checked(rule, columns, version) if passed else None
            if skipped is not None:
                passed, message = False, engine.not_checked_message(rule_id, *skipped)
            message += from_cache
            if not passed and skipped is None:
                self.report.add_issue(
                    severity,
                    "quality",
                    message,
                    f"{path_prefix}.contract.dq.rules.{rule_id}",
                    expected=expected,
                    actual=actual,
                )
            self.report.record_check(
                CheckOutcome(
                    name=f"{expose_id}.{rule_id}",
                    category="quality",
                    passed=passed,
                    not_checked=skipped is not None,
                    severity=severity,
                    message=message,
                    expected=expected,
                    actual=actual,
                    rule_id=rule_id,
                    rule_type="schema",
                    expose_id=expose_id,
                )
            )

    def _record_quality_outcomes(
        self,
        expose_id: str,
        rules: List[Dict[str, Any]],
        issues: List[Any],
        results: Optional[List[Any]] = None,
        path_prefix: str = "",
    ) -> None:
        """Record one :class:`CheckOutcome` per DQ rule that actually ran.

        ``ValidationProvider.run_quality_checks`` returns one issue per
        rule that did *not* pass, with ``path`` ending in the rule id
        (see ``quality_engine.quality_results_to_issues``). Rules with no
        matching issue therefore ran and passed.

        A provider that could not execute the rules at all (missing
        table reference, unsupported provider) returns generic issues
        whose path carries no rule id. In that case nothing is recorded
        as passing — inferring passes from an unexecuted batch is
        exactly the false claim this accounting exists to prevent.
        """
        declared = [r.get("id") for r in rules if isinstance(r, dict) and r.get("id")]
        if not declared:
            return

        if results is not None:
            self._record_result_outcomes(expose_id, rules, results, path_prefix)
            return

        from fluid_build.providers import quality_engine as engine

        by_rule: Dict[str, Any] = {}
        for issue in issues:
            path = getattr(issue, "path", "") or ""
            rule_id = path.rsplit(".", 1)[-1]
            # An issue belongs to a rule only through ``...dq.rules.<id>`` or
            # ``...quality.<id>``: a generic path such as ``contract.dq.rules`` must not be read
            # as the rule named ``rules``.
            owned = any(
                f".{kind}.{rule_id}" in path or path.startswith(f"{kind}.{rule_id}")
                for kind in ("dq.rules", "quality")
            ) and not path.endswith(("contract.dq.rules", "dq.rules", "binding.location"))
            if rule_id in declared and owned:
                by_rule[rule_id] = issue
            else:
                # Un-attributable issue → the batch did not run per-rule.
                self._record_unread_expressions(expose_id, rules, path_prefix)
                return

        for rule in rules:
            if not isinstance(rule, dict):
                continue
            rule_id = rule.get("id")
            if not rule_id:
                continue
            issue = by_rule.get(rule_id)
            if issue is None:
                outcome = CheckOutcome(
                    name=f"{expose_id}.{rule_id}",
                    category="quality",
                    passed=True,
                    severity=rule.get("severity", "error"),
                    message=(
                        f"Rule '{rule_id}' holds on every row"
                        if _rule_kind(rule) == "expression"
                        else f"{rule.get('type', 'rule')} check passed for "
                        f"'{rule.get('selector', '')}'"
                    ),
                    rule_id=str(rule_id),
                    rule_type=_rule_kind(rule) or None,
                    expose_id=expose_id,
                )
                # A provider that reports failures only raised none for a rule it did not check.
                version = (getattr(self, "contract", None) or {}).get("fluidVersion")
                skipped = engine.rule_not_checked(rule, fluid_version=version)
                if skipped is not None:
                    outcome = replace(
                        outcome,
                        passed=False,
                        not_checked=True,
                        message=engine.not_checked_message(rule_id, *skipped),
                    )
            else:
                outcome = CheckOutcome(
                    name=f"{expose_id}.{rule_id}",
                    category="quality",
                    passed=False,
                    severity=issue.severity or rule.get("severity", "error"),
                    message=issue.message,
                    expected=issue.expected,
                    actual=issue.actual,
                    rule_id=str(rule_id),
                    rule_type=_rule_kind(rule) or None,
                    expose_id=expose_id,
                )
            self.report.record_check(outcome)

    def _record_unread_expressions(
        self, expose_id: str, rules: List[Dict[str, Any]], path_prefix: str
    ) -> None:
        """A rule of ``contract.quality[]`` the batch could not read the data for is still listed,
        as not executed at its own severity."""
        for rule in rules:
            if isinstance(rule, dict) and rule.get("type") == "expression":
                self._record_not_executed(
                    expose_id,
                    rule,
                    f"Rule '{rule['id']}' was not executed: the check could not read "
                    "this expose's data (see the issue above). Fix that first.",
                    path_prefix,
                )

    def _record_result_outcomes(
        self,
        expose_id: str,
        rules: List[Dict[str, Any]],
        results: List[Any],
        path_prefix: str = "",
    ) -> None:
        """One :class:`CheckOutcome` per rule from the provider's full results, so a
        passing rule carries what was measured too."""
        # Results come back in rule order; a queue per id pairs the n-th rule
        # with an id with the n-th result for it, so two rules sharing an id
        # cannot hide one's failure behind the other's pass.
        queues: Dict[Any, List[Any]] = {}
        for result in results:
            queues.setdefault(getattr(result, "rule_id", None), []).append(result)
        for rule in rules:
            if not isinstance(rule, dict) or not rule.get("id"):
                continue
            queue = queues.get(rule["id"])
            if not queue:
                # A provider that answered for fewer rules than it was given: this one is
                # listed as not executed, never left out.
                self._record_not_executed(
                    expose_id,
                    rule,
                    f"Rule '{rule['id']}' was not executed: the provider returned no result "
                    "for it.",
                    path_prefix,
                )
                continue
            result = queue.pop(0)
            self.report.record_check(
                CheckOutcome(
                    name=f"{expose_id}.{rule['id']}",
                    category="quality",
                    passed=bool(result.passed),
                    not_checked=bool(getattr(result, "not_checked", False)),
                    nothing_to_measure=getattr(result, "nothing_to_measure", False) is True,
                    severity=result.severity or rule.get("severity", "error"),
                    message=result.message,
                    expected=result.expected,
                    actual=result.actual,
                    rule_id=str(rule["id"]),
                    rule_type=result.rule_type or _rule_kind(rule) or None,
                    expose_id=expose_id,
                )
            )

    def _validate_schema_definition(
        self, schema: List[Dict[str, Any]], path: str, expose_id: str
    ) -> None:
        """Validate schema definition structure."""
        if not schema:
            self.report.add_issue("warning", "schema", f"Empty schema for {expose_id}", path)
            return

        for idx, column in enumerate(schema):
            col_path = f"{path}[{idx}]"

            # Validate column has required fields
            if "name" not in column:
                self.report.add_issue(
                    "error", "schema", "Missing 'name' in column definition", col_path
                )

            if "type" not in column:
                self.report.add_issue(
                    "error", "schema", "Missing 'type' in column definition", col_path
                )

            # Validate column type is valid
            valid_types = [
                "VARCHAR",
                "STRING",
                "TEXT",
                "INT",
                "INTEGER",
                "BIGINT",
                "SMALLINT",
                "FLOAT",
                "DOUBLE",
                "DECIMAL",
                "NUMERIC",
                "BOOL",
                "BOOLEAN",
                "DATE",
                "DATETIME",
                "TIMESTAMP",
                "TIME",
                "JSON",
                "JSONB",
                "ARRAY",
                "STRUCT",
                "BYTES",
                "BINARY",
                "ENUM",
            ]

            declared = column.get("type", "")
            col_type = declared.upper()
            # The name decides, not the arguments: decimal(12,2) and varchar(255) are standard.
            from fluid_build.util.type_table import split_parameterized

            if col_type and split_parameterized(col_type)[0] not in valid_types:
                place = f"{path.removesuffix('schema')}contract.schema[{idx}].type"
                written = self._as_written(place, declared)
                shown = col_type if written == declared else written
                self.report.add_issue(
                    "warning",
                    "schema",
                    f"Non-standard column type '{shown}' in {expose_id}",
                    f"{col_path}.type",
                )

    def _validate_against_actual_resource(self, expose: Dict[str, Any], path: str) -> bool:
        """Validate contract schema against actual deployed resource.

        Returns whether the live columns were compared with the contract (a
        ``schema`` data-quality rule is decided by that comparison).
        """
        expose_id = expose.get("id") or expose.get("exposeId") or "unknown"

        LOG.debug("Validating actual resource for %s", expose_id)

        # Provider-specific validation
        if self.provider_name == "gcp":
            location = (expose.get("binding") or {}).get("location") or {}
            legacy = location.get("properties")
            legacy = legacy if isinstance(legacy, dict) else {}
            named = {k: location.get(k) or legacy.get(k) for k in ("project", "dataset", "table")}
            props = {key: value for key, value in named.items() if value}
            return self._validate_bigquery_resource(expose, path, props)
        elif self.provider_name == "aws" and (
            self._iceberg_outside_glue(expose, path) or self._kept_by_redshift(expose, path)
        ):
            return False
        elif self.provider_name == "local" and _report_iceberg_written_elsewhere(
            self.report, self.contract, expose, path
        ):
            return False
        elif self.provider_name in ("snowflake", "aws", "local", "databricks"):
            return self._validate_generic_resource(expose, path)
        else:
            LOG.debug("Provider '%s' resource validation not yet implemented", self.provider_name)
        return False

    def _bigquery_live_expose(self, expose: Dict[str, Any]) -> Dict[str, Any]:
        """``expose`` with ``binding.location`` naming the BigQuery table ``fluid apply`` creates.

        The 0.7 schemas put ``project``, ``dataset`` and ``table`` directly under
        ``binding.location``. They are read as ``fluid verify`` reads them: ``{{ env.* }}``
        resolved, and a dataset or table the location leaves out named by the IaC's own
        helpers. An older contract's ``location.properties`` block is read after the flat keys.
        A location with no project takes ``--server``, then the detected project. A template
        whose variable is unset, or a location that is not a mapping, leaves the expose as it
        is, so the check reports the location instead of stopping the run.
        """
        from fluid_build.build_runners._bigquery_load import bigquery_load_target
        from fluid_build.cli._verify_athena import _resolved_binding
        from fluid_build.util.env_templates import EnvTemplateError

        try:
            binding = _resolved_binding(expose.get("binding", {}))
            location = dict(binding.get("location") or {})
            target = bigquery_load_target(binding, expose) or {}
        except (EnvTemplateError, TypeError, ValueError) as exc:
            LOG.debug("BigQuery location left as written: %s", type(exc).__name__)
            return expose
        legacy = location.get("properties")
        legacy = legacy if isinstance(legacy, dict) else {}
        named = {
            "project": location.get("project")
            or legacy.get("project")
            or self.server
            or self.project
            or target.get("project"),
            "dataset": location.get("dataset") or legacy.get("dataset") or target.get("dataset"),
            "table": location.get("table") or legacy.get("table") or target.get("table"),
        }
        location.update({key: value for key, value in named.items() if value})
        return {**expose, "binding": {**binding, "location": location}}

    def _validate_bigquery_resource(
        self, expose: Dict[str, Any], path: str, props: Dict[str, Any]
    ) -> bool:
        """Validate against actual BigQuery table using provider abstraction.

        Returns whether the live columns were compared with the contract.
        """
        if not self.validation_provider:
            self.report.add_issue(
                "warning",
                "binding",
                "No validation provider initialized, skipping resource validation",
                path,
            )
            return False

        project = props.get("project", self.project)
        dataset = props.get("dataset")
        table = props.get("table")

        if not all([project, dataset, table]):
            missing = []
            if not project:
                missing.append("project")
            if not dataset:
                missing.append("dataset")
            if not table:
                missing.append("table")

            self.report.add_issue(
                "error",
                "binding",
                f"Incomplete BigQuery location: missing {', '.join(missing)}",
                f"{path}.binding.location",
                suggestion=f"Add {', '.join(missing)} to binding.location",
                documentation_url="https://agenticstiger.github.io/forge_docs/providers/gcp.html",
            )
            return False

        table_fqn = f"{project}.{dataset}.{table}"

        try:
            actual_schema = self._resource_schema(expose, table_fqn, path)

            # Validate the resource using the provider
            result = self.validation_provider.validate_resource(expose, actual_schema)

            # Convert provider validation issues to report issues
            for issue in result.issues:
                # Enhanced error messages with suggestions and documentation
                self.report.add_issue(
                    severity=issue.severity,
                    category=issue.category,
                    message=issue.message,
                    path=issue.path or path,
                    expected=issue.expected,
                    actual=issue.actual,
                    suggestion=issue.suggestion,
                    documentation_url=issue.documentation_url,
                )

            # Track history if enabled
            if self.history:
                try:
                    self.history.record_validation(
                        contract_path=str(self.contract_path),
                        result=result,
                        provider=self.provider_name,
                    )
                except Exception as e:
                    LOG.warning(f"Failed to record validation history: {e}")

            # Check for drift if requested
            if self.check_drift and self.history:
                resource_name = expose.get("id") or expose.get("name") or table
                try:
                    drift_result = self.history.detect_drift(
                        contract_path=str(self.contract_path), resource_name=resource_name
                    )

                    if drift_result["drift_detected"]:
                        drift_type = drift_result.get("type", "unknown")
                        drift_msg = drift_result["message"]

                        # Add detailed drift information
                        if drift_type == "degradation":
                            suggestion = f"Investigate why error count increased from {drift_result.get('previous_errors', 0)} to {drift_result.get('current_errors', 0)}"
                        elif drift_type == "new_issues":
                            new_cats = drift_result.get("new_categories", [])
                            suggestion = f"New issue categories detected: {', '.join(new_cats)}. Review recent schema changes."
                        else:
                            suggestion = "Review validation history to understand the drift"

                        self.report.add_issue(
                            "warning",
                            "drift",
                            f"Validation drift detected: {drift_msg}",
                            path,
                            suggestion=suggestion,
                            documentation_url="https://agenticstiger.github.io/forge_docs/cli/contract-validation.html",
                        )
                        LOG.warning(f"⚠️  Drift detected for {resource_name}: {drift_msg}")
                except Exception as e:
                    LOG.warning(f"Failed to check drift: {e}")

            # Log success
            if result.success:
                LOG.info(f"✅ Resource '{table_fqn}' validated successfully")
            else:
                LOG.warning(f"⚠️  Resource '{table_fqn}' validation found issues")
            return True

        except Exception as e:
            self.report.add_issue(
                "error",
                "binding",
                f"Failed to validate resource: {str(e)}",
                path,
                suggestion="Check provider credentials and network connectivity",
                documentation_url="https://agenticstiger.github.io/forge_docs/advanced/production-troubleshooting.html",
            )
            return False

    def _iceberg_outside_glue(self, expose: Dict[str, Any], path: str) -> bool:
        """Report an Iceberg table cataloged outside Glue as not checked.

        The AWS provider reads AWS Glue, and a Lakekeeper/REST/Polaris table is
        not there: ``fluid apply`` creates no Glue table for it. Looking it up
        anyway would fail every such contract with "does not exist in AWS Glue
        catalog". Say what was not checked, and why, instead.
        """
        from fluid_build.providers._iceberg_catalog import (
            binding_catalog_kind,
            is_glue_cataloged,
        )

        binding = expose.get("binding")
        if not isinstance(binding, dict) or is_glue_cataloged(binding):
            return False
        self.report.add_issue(
            "info",
            "binding",
            f"Table not checked: it lives in Iceberg catalog "
            f"'{binding_catalog_kind(binding)}', not AWS Glue, and the AWS "
            "validation provider reads Glue",
            path,
        )
        return True

    def _kept_by_redshift(self, expose: Dict[str, Any], path: str) -> bool:
        """Report a table that Redshift Serverless keeps as not checked: ``fluid apply`` creates
        no Glue table for it, and Glue is what the AWS provider reads."""
        from fluid_build.iac.providers.aws_redshift import keeps_table

        if not keeps_table(self.contract or {}, expose):
            return False
        self.report.add_issue(
            "info",
            "binding",
            _KEPT_BY_REDSHIFT,
            path,
        )
        return True

    def _validate_generic_resource(self, expose: Dict[str, Any], path: str) -> bool:
        """Validate a resource with the active validation provider (Snowflake, AWS,
        local, Databricks). Returns whether the comparison ran."""
        if not self.validation_provider:
            self.report.add_issue(
                "warning",
                "binding",
                "No validation provider initialized, skipping resource validation",
                path,
            )
            return False

        expose_id = expose.get("id") or expose.get("exposeId") or "unknown"

        try:
            refused = self.validation_provider.resource_refusal(expose)
            if isinstance(refused, str):
                self.report.add_issue("error", "binding", refused, f"{path}.binding.location")
                return False
            actual_schema = self._resource_schema(
                expose, self._resource_cache_key(expose, expose_id), path
            )

            # Validate
            result = self.validation_provider.validate_resource(expose, actual_schema)

            for issue in result.issues:
                self.report.add_issue(
                    severity=issue.severity,
                    category=issue.category,
                    message=issue.message,
                    path=issue.path or path,
                    expected=issue.expected,
                    actual=issue.actual,
                    suggestion=issue.suggestion,
                    documentation_url=issue.documentation_url,
                )

            # History tracking
            if self.history:
                try:
                    self.history.record_validation(
                        contract_path=str(self.contract_path),
                        result=result,
                        provider=self.provider_name,
                    )
                except Exception as e:
                    LOG.warning("Failed to record validation history: %s", e)

            # Drift detection
            if self.check_drift and self.history:
                resource_name = expose.get("id") or expose.get("name") or expose_id
                try:
                    drift_result = self.history.detect_drift(
                        contract_path=str(self.contract_path),
                        resource_name=resource_name,
                    )
                    if drift_result["drift_detected"]:
                        self.report.add_issue(
                            "warning",
                            "drift",
                            "Validation drift detected: {}".format(drift_result["message"]),
                            path,
                            suggestion="Review validation history to understand the drift",
                            documentation_url="https://agenticstiger.github.io/forge_docs/cli/contract-validation.html",
                        )
                except Exception as e:
                    LOG.warning("Failed to check drift: %s", e)

            if result.success:
                LOG.info("Resource '%s' validated successfully", expose_id)
            else:
                LOG.warning("Resource '%s' validation found issues", expose_id)
            return True

        except Exception as e:
            self.report.add_issue(
                "error",
                "binding",
                f"Failed to validate resource: {str(e)}",
                path,
                suggestion="Check provider credentials and connectivity",
            )
            return False

    def _local_file_identity(self, expose: Dict[str, Any]) -> Optional[str]:
        """The file a local binding reads: its resolved path, size, inode and times.

        The modification time alone is not enough: ``cp -p``, ``rsync -t`` and ``tar`` restore
        it, and a coarse file system keeps one for a second or two. A file that is replaced has
        another inode, and one that is written in place has another change time, which no
        ``utime`` sets.

        ``None`` when no single file answers (a pattern, a folder, a file that is not there, a
        path the contract cannot resolve): nothing then says when what is read has changed, so it
        is read each time, and the provider reports what it cannot read.
        """
        resolve = getattr(self.validation_provider, "_resolve_path", None)
        if not callable(resolve):
            return None
        try:
            resolved = resolve(expose)
            if not isinstance(resolved, (str, os.PathLike)) or not resolved:
                return None
            path = Path(resolved)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                return None
            return (
                f"{path.resolve()}|{info.st_size}|{info.st_mtime_ns}|{info.st_ino}"
                f"|{info.st_ctime_ns}"
            )
        except Exception:  # noqa: BLE001 - the key is never the reason a validation fails
            return None

    def _resource_schema(self, expose: Dict[str, Any], cache_key: Optional[str], path: str) -> Any:
        """The bound resource's schema: read live, or with ``--cache`` from an entry written in
        the last ``--cache-ttl`` seconds.

        A schema the cache answers is reported, with its age, as a ``cache`` info issue: the
        table may have changed since, so the checks it answered say where their schema came
        from. Databricks is always read live: its columns are a free metadata read, and a
        cached row count would report an hour-old table (and write it to a results table) after
        a build changed it. ``cache_key`` is never printed: for a local file it holds the
        file's absolute path.
        """
        cache = None if self.provider_name == "databricks" else self.cache
        if cache and cache_key:
            cached, age = cache.get_schema_and_age(cache_key, self.provider_name)
            if cached is not None:
                age = max(age or 0.0, 0.0)  # a clock set back reads as now, never as negative
                self.report.add_issue(
                    "info",
                    "cache",
                    f"Schema read from the cache, written {age:.0f}s ago (--cache)",
                    path,
                    actual=round(age),
                    suggestion="Run without --cache to read the schema live",
                )
                return cached
        schema = self.validation_provider.get_resource_schema(expose)
        if cache and cache_key and schema:
            cache.set_schema(cache_key, self.provider_name, schema)
        return schema

    def _resource_cache_key(self, expose: Dict[str, Any], expose_id: str) -> Optional[str]:
        """Cache identity for an expose's bound resource, ``None`` when it is not cacheable.

        The key must identify the *resource*, not the contract's label
        for it. Keying on ``provider:exposeId`` meant two contracts that
        happen to share an ``exposeId`` shared a cache entry, so a
        contract pointing at a table that does not exist was validated
        against another table's cached schema and reported "Resource
        exists / All fields match" with exit 0.

        A local file is named by a path relative to its contract, which is no
        identity across projects: two contracts that bind ``data.parquet``
        shared an entry, and a file that was rewritten kept its schema for
        the hour. It is keyed by the file it resolves to, its size, inode and
        times, and one that no single file answers is not cached.

        Falls back to the expose id only when the binding carries no
        addressable location at all (there is nothing better to key on,
        and no schema will have been fetched for it either).
        """
        binding = expose.get("binding", {})
        location = binding.get("location", {}) if isinstance(binding, dict) else {}
        props = binding.get("properties", {}) if isinstance(binding, dict) else {}
        if not isinstance(location, dict):
            location = {}
        if not isinstance(props, dict):
            props = {}

        # A binding may omit database/schema and inherit them from the
        # provider connection (SNOWFLAKE_DATABASE / SNOWFLAKE_SCHEMA).
        # Those defaults are part of the resource's identity: the same
        # table name under two different databases is two tables.
        defaults = {
            "database": getattr(self.validation_provider, "database", None),
            "schema": getattr(self.validation_provider, "schema", None),
            "project": getattr(self.validation_provider, "project_id", None),
        }

        local_file = None
        if self.provider_name == "local":
            local_file = self._local_file_identity(expose)
            if local_file is None:
                return None

        # Ordered from broadest scope to narrowest so the joined key
        # reads like a fully-qualified name for every provider shape
        # (warehouse: database/schema/table, BigQuery: project/dataset/
        # table, object store: bucket/path, streaming: topic/stream).
        parts = [
            (
                local_file
                if k == "path" and local_file
                else location.get(k) or props.get(k) or defaults.get(k)
            )
            for k in (
                "account",
                "project",
                "database",
                "dataset",
                "bucket",
                "schema",
                "namespace",
                "table",
                "path",
                "topic",
                "stream",
            )
        ]
        fqn = ".".join(str(p) for p in parts if p)
        if local_file:
            # A local schema holds the null counts of the columns this contract requires.
            asked = self.validation_provider.required_columns(expose)
            fqn = f"{fqn}|{json.dumps(sorted(asked.items()))}"
        return f"{self.provider_name}:{fqn or expose_id}"

    def _build_snowflake_config(self) -> Dict[str, Any]:
        """Build Snowflake provider config from contract bindings + env vars."""
        from fluid_build.providers.snowflake.util.config import resolve_snowflake_settings

        return resolve_snowflake_settings(
            contract=self.contract,
            account=self.server,
            project_root=self.contract_path.parent if self.contract_path else None,
            environment=self.env,
        )

    def _validate_consumes(self) -> None:
        """Validate consumed data products (dependencies)."""
        LOG.info("Validating consumed data products...")

        raw_consumes = self.contract.get("consumes")
        # Non-list ``consumes`` is a schema error already reported by
        # ``_validate_structural_types`` — skip rather than crash.
        if raw_consumes is not None and not isinstance(raw_consumes, list):
            return

        consumes = self._iter_objects("consumes")
        if not consumes:
            LOG.debug("No consumed data products declared")
            return

        for idx, consume in enumerate(consumes):
            consume_id = consume.get("id", f"consume_{idx}")
            # Accept FLUID DSL format (productId+exposeId) OR legacy ref field
            consume_ref = consume.get("ref") or consume.get("productId") or consume.get("provider")

            path = f"consumes[{idx}]"

            if not consume_ref:
                self.report.add_issue(
                    "error",
                    "metadata",
                    f"Missing 'ref' for consumed data product '{consume_id}'",
                    f"{path}.ref",
                )
            else:
                # Could validate that ref is resolvable, but that requires catalog access
                LOG.debug(f"Consume {consume_id} references: {consume_ref}")

            self.report.consumes_validated += 1

    def _validate_quality_specs(self) -> None:
        """Validate quality specifications and SLAs."""
        LOG.info("Validating quality specifications...")

        quality = self.contract.get("quality", {})
        if not isinstance(quality, dict):
            quality = {}

        if not quality:
            # DQ rules live on the expose (``exposes[].contract.dq.rules``
            # or ``exposes[].dq.rules``) — the root ``quality`` key is not
            # a property of any 0.7.x schema and the root is
            # ``additionalProperties: false``, so it can never be set.
            # Reporting "No quality specifications defined" off that key
            # fired on 100% of contracts, including runs that had just
            # executed (and failed) live DQ rules.
            if not self._declared_dq_rule_count():
                self.report.add_issue(
                    "info",
                    "quality",
                    "No data-quality rules declared on any expose",
                    "exposes[].contract.dq.rules",
                    suggestion=(
                        "Add rules under exposes[].contract.dq.rules to have "
                        "`fluid test` check this product against live data"
                    ),
                )
            return

        # Validate SLA if present
        sla = quality.get("sla", {})
        if sla:
            if "freshness" in sla:
                freshness = sla["freshness"]
                if not isinstance(freshness, str):
                    self.report.add_issue(
                        "warning",
                        "quality",
                        "SLA freshness should be a string (e.g., '1h', '1d')",
                        "quality.sla.freshness",
                    )

        # Validate tests if present
        tests = quality.get("tests", [])
        for idx, test in enumerate(tests):
            if "name" not in test:
                self.report.add_issue(
                    "warning",
                    "quality",
                    f"Test at index {idx} missing 'name'",
                    f"quality.tests[{idx}]",
                )

    def _declared_dq_rule_count(self) -> int:
        """Total DQ rules declared across every expose in the contract."""
        total = 0
        for expose in self._iter_objects("exposes"):
            rules = expose.get("dq", {})
            rules = rules.get("rules", []) if isinstance(rules, dict) else []
            if not rules:
                contract_block = expose.get("contract", {})
                dq = contract_block.get("dq", {}) if isinstance(contract_block, dict) else {}
                rules = dq.get("rules", []) if isinstance(dq, dict) else []
            if isinstance(rules, list):
                # A condition is counted below, with the declared rules about valid data.
                total += len([r for r in rules if _rule_kind(r) != "condition"])
            from fluid_build.providers.quality_expressions import quality_rules_of

            total += len(quality_rules_of(expose))
        from fluid_build.providers.quality_invariants import declared_rules

        try:
            total += len(declared_rules(self.contract or {}))
        except Exception:  # noqa: BLE001 - counted as none; _validate_invariants reports it
            pass
        return total

    def _validate_metadata(self) -> None:
        """Validate metadata and governance fields."""
        LOG.info("Validating metadata and governance...")

        metadata = self.contract.get("metadata", {})

        # A non-object ``metadata`` is a schema error already reported by
        # ``_validate_structural_types``; bail out rather than crash on
        # ``metadata.get(...)`` for a string/list value.
        if metadata is not None and not isinstance(metadata, dict):
            return

        # ``domain`` is a *root* key — ``metadata`` is
        # ``additionalProperties: false`` and does not define it, so
        # checking ``metadata.domain`` produced advice that makes
        # ``fluid validate`` fail if it is followed.
        if not self.contract.get("domain"):
            self.report.add_issue(
                "info",
                "metadata",
                "Recommended field 'domain' not present",
                "domain",
                suggestion="Set the top-level `domain:` key (e.g. domain: finance)",
            )

        if not metadata:
            self.report.add_issue("warning", "metadata", "No metadata section defined", "metadata")
            return

        # Check recommended metadata fields.
        for fld in ("owner", "layer", "tags"):
            if fld not in metadata:
                self.report.add_issue(
                    "info",
                    "metadata",
                    f"Recommended metadata field '{fld}' not present",
                    f"metadata.{fld}",
                )

        # Validate layer if present
        layer = metadata.get("layer")
        if layer:
            valid_layers = ["Bronze", "Silver", "Gold", "Platinum"]
            if layer not in valid_layers:
                self.report.add_issue(
                    "warning",
                    "metadata",
                    f"Layer '{self._as_written('metadata.layer', layer)}' not in standard set: "
                    f"{valid_layers}",
                    "metadata.layer",
                )


def register(subparsers: argparse._SubParsersAction) -> None:
    """Register the contract-validation command."""
    p = subparsers.add_parser(
        COMMAND,
        help="Validate contract compliance with actual deployed resources",
        description="""
        Validates that exposed data products match their FLUID contract specifications.
        
        This command performs comprehensive validation:
        - Contract syntax validation against FLUID schema
        - Schema consistency between contract and actual data
        - Data types and field definitions
        - Quality metrics and SLAs
        - Access patterns and bindings
        - Provider-specific configurations
        
        Connects to actual deployed resources (BigQuery, Snowflake, etc.)
        to ensure contract accuracy and compliance.
        """,
        epilog="""
Examples:
  # Validate contract against deployed resources
  fluid contract-validation contract.fluid.yaml
  
  # Validate with specific environment
  fluid contract-validation contract.fluid.yaml --env prod
  
  # Validate with explicit provider and project
  fluid contract-validation contract.fluid.yaml --provider gcp --project my-project
  
  # Strict validation (warnings as errors)
  fluid contract-validation contract.fluid.yaml --strict
  
  # Skip data validation, only check contract structure
  fluid contract-validation contract.fluid.yaml --no-data
  
  # Output report as JSON
  fluid contract-validation contract.fluid.yaml --output-format json
        """,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    # Required arguments
    p.add_argument("contract", help="Path to contract.fluid.(yaml|json)")

    # Optional arguments
    p.add_argument("--env", help="Environment overlay (dev/test/prod)")

    p.add_argument(
        "--provider",
        help="Override provider platform (aws, databricks, gcp, local, snowflake; see `fluid providers`)",
    )

    p.add_argument("--project", help="Override project/account ID")

    p.add_argument("--region", help="Override region/location")

    p.add_argument("--strict", action="store_true", default=False, help="Treat warnings as errors")

    p.add_argument(
        "--no-data",
        action="store_true",
        default=False,
        help="Skip data validation checks (structure only)",
    )

    p.add_argument(
        "--output-format",
        choices=["text", "json"],
        default="text",
        help="Output format for validation report",
    )

    p.add_argument("--output-file", help="Write validation report to file")

    # Caching arguments
    p.add_argument(
        "--cache",
        action="store_true",
        default=False,
        help=(
            "Reuse a resource schema read in the last --cache-ttl seconds instead of reading it "
            "live; the report says which checks a cached schema answered (default: off)"
        ),
    )

    p.add_argument(
        "--no-cache",
        dest="cache",
        action="store_false",
        help="Read every resource schema live (the default)",
    )

    p.add_argument(
        "--cache-ttl",
        type=int,
        default=3600,
        help="With --cache, how old a cached schema may be, in seconds (default: 3600 = 1 hour)",
    )

    p.add_argument(
        "--cache-clear", action="store_true", help="Clear validation cache before running"
    )

    p.add_argument("--cache-stats", action="store_true", help="Show cache statistics")

    # History and drift detection
    p.add_argument(
        "--track-history",
        action="store_true",
        default=True,
        help="Track validation history for drift detection (default: enabled)",
    )

    p.add_argument(
        "--check-drift",
        action="store_true",
        help="Check for validation drift compared to historical results",
    )

    p.set_defaults(cmd=COMMAND, func=run)


def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    """Execute the contract-validation command."""
    contract_path = Path(args.contract)

    if not contract_path.exists():
        console_error(f"Contract file not found: {contract_path}")
        return 1

    # Handle cache stats request
    if hasattr(args, "cache_stats") and args.cache_stats:
        cache = ValidationCache(ttl=args.cache_ttl)
        stats = cache.get_cache_stats()
        cprint("\n📊 Cache Statistics")
        cprint("=" * 50)
        cprint(f"Total entries: {stats['total_entries']}")
        cprint(f"Fresh entries: {stats['fresh_entries']}")
        cprint(f"Stale entries: {stats['stale_entries']}")
        cprint(f"Total size: {stats['total_size_bytes']:,} bytes")
        cprint(f"Cache directory: {stats['cache_dir']}")
        cprint(f"TTL: {stats['ttl_seconds']} seconds")
        return 0

    cprint(f"Validating FLUID contract: {contract_path}")

    # Create validator
    validator = ContractValidator(
        contract_path=contract_path,
        env=getattr(args, "env", None),
        provider_name=getattr(args, "provider", None),
        project=getattr(args, "project", None),
        region=getattr(args, "region", None),
        strict=getattr(args, "strict", False),
        check_data=not getattr(args, "no_data", False),
        use_cache=getattr(args, "cache", False),
        cache_ttl=getattr(args, "cache_ttl", 3600),
        cache_clear=getattr(args, "cache_clear", False),
        track_history=getattr(args, "track_history", True),
        check_drift=getattr(args, "check_drift", False),
        logger=logger,
    )

    # Execute validation
    try:
        # Masked once, here: both renderers and the report file read this copy.
        report = mask_printed(validator.validate())
    except Exception as e:
        console_error(f"Validation failed: {e}")
        # ``_errors.py``: no raw stack trace in what a user sees unless --debug is set.
        LOG.debug("contract_validation_error", exc_info=True)
        return 1

    # Output report
    if args.output_format == "json":
        output_json_report(report, args.output_file)
    else:
        output_text_report(report, args.output_file)

    # Return exit code
    if not report.is_valid():
        return 1

    if args.strict and report.get_warnings():
        console_error("Validation failed: warnings treated as errors (--strict mode)")
        return 1

    return 0


def output_text_report(report: ValidationReport, output_file: Optional[str] = None) -> None:
    """Output validation report in text format."""
    if RICH_AVAILABLE:
        output_rich_report(report, output_file)
    else:
        output_plain_report(report, output_file)


def output_rich_report(report: ValidationReport, output_file: Optional[str] = None) -> None:
    """Output validation report using Rich formatting.

    The contract's own values (its id and version, every issue message and
    path, a rule's severity) go in through ``literal_text``, never as markup:
    an id holding ``[/]`` raised ``MarkupError``, and a JSON Schema
    ``pattern`` lost its ``[a-z0-9]`` classes.
    """
    console = Console()

    # Summary panel
    status_color = "green" if report.is_valid() else "red"
    status_icon = "✅" if report.is_valid() else "❌"

    results_text = f"{report.checks_passed} passed, {report.checks_failed} failed"
    if report.checks_not_checked:
        results_text += f", {report.checks_not_checked} not checked"
    if report.checks_nothing_to_measure:
        results_text += f", {report.checks_nothing_to_measure} nothing to measure"
    summary_text = Text.assemble(
        literal_text(f"{status_icon} Contract Validation: {report.contract_id}", "bold"),
        literal_text(f"\nVersion: {report.contract_version}"),
        f"\nValidated: {report.exposes_validated} exposed, {report.consumes_validated} consumed",
        f"\nResults: {results_text}",
        f"\nDuration: {report.duration:.2f}s",
    )

    console.print(Panel(summary_text, title="Validation Summary", border_style=status_color))

    # Issues table
    if report.issues:
        table = Table(title="Validation Issues", show_header=True)
        table.add_column("Severity", style="bold")
        table.add_column("Category")
        table.add_column("Message", overflow="fold")
        table.add_column("Path", style="dim")

        for issue in report.issues:
            severity_style = {
                "error": "[red]ERROR[/red]",
                "warning": "[yellow]WARNING[/yellow]",
                "info": "[blue]INFO[/blue]",
            }.get(issue.severity) or literal_text(issue.severity.upper())

            table.add_row(
                severity_style,
                issue.category,
                literal_text(issue.message),
                literal_text(issue.path or ""),
            )

        console.print(table)
    else:
        console.print("[green]✅ No issues found - contract is valid![/green]")

    # Save to file if requested
    if output_file:
        parts = [report.get_summary(), *(str(issue) for issue in report.issues)]
        write_report(output_file, "".join(part + "\n\n" for part in parts))
        success(f"Report saved to: {output_file}")


def output_plain_report(report: ValidationReport, output_file: Optional[str] = None) -> None:
    """Output validation report in plain text format."""
    output = []
    output.append("=" * 60)
    output.append(report.get_summary())
    output.append("=" * 60)
    output.append("")

    if report.issues:
        output.append("Issues:")
        output.append("-" * 60)
        for issue in report.issues:
            output.append(str(issue))
            output.append("")
    else:
        output.append("✅ No issues found - contract is valid!")

    report_text = "\n".join(output)

    if output_file:
        write_report(output_file, report_text)
        success(f"Report saved to: {output_file}")
    else:
        # The report quotes contract text; as markup, the console's Rich-less
        # fallback strips an ``exposes[orders]``-style ``[word]`` as a style tag.
        cprint_literal(report_text)


def output_json_report(report: ValidationReport, output_file: Optional[str] = None) -> None:
    """Output validation report in JSON format."""
    report_dict = {
        "contract_path": report.contract_path,
        "contract_id": report.contract_id,
        "contract_version": report.contract_version,
        "validation_time": report.validation_time.isoformat(),
        "duration": report.duration,
        "is_valid": report.is_valid(),
        "exposes_validated": report.exposes_validated,
        "consumes_validated": report.consumes_validated,
        "checks_passed": report.checks_passed,
        "checks_failed": report.checks_failed,
        "error_count": len(report.get_errors()),
        "warning_count": len(report.get_warnings()),
        "issues": [
            {
                "severity": issue.severity,
                "category": issue.category,
                "message": issue.message,
                "path": issue.path,
                "expected": issue.expected,
                "actual": issue.actual,
                "suggestion": issue.suggestion,
                "documentation_url": issue.documentation_url,
            }
            for issue in report.issues
        ],
    }

    if report.checks_not_checked:
        report_dict["checks_not_checked"] = report.checks_not_checked
    if report.checks_nothing_to_measure:
        report_dict["checks_nothing_to_measure"] = report.checks_nothing_to_measure

    json_output = json.dumps(report_dict, indent=2)

    if output_file:
        write_report(output_file, json_output)
        success(f"Report saved to: {output_file}")
    else:
        cprint_json(json_output)
