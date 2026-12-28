# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/opds/validator.py
"""
OPDS JSON Schema Validator

Validates OPDS artifacts against the official OPDS v4.1 JSON Schema.

**OPDS** is fluid's disambiguating name for the Linux Foundation / ODPI
**Open Data Product Specification** v4.1. Upstream abbreviates it *ODPS*, but
that acronym also fits Bitol's *Open Data Product Standard* (this repo's
``providers/odps_standard/``); fluid uses **OPDS** for the LF/ODPI spec so the
three data-product standards stay unambiguous: ``OPDS`` (LF/ODPI Specification),
``ODPS-Bitol`` (Bitol Standard), ``ODCS`` (Bitol Contract Standard).

The schema is VENDORED alongside this module (``opds-schema-v4.1.0.json``),
copied verbatim from the upstream specification repository
github.com/Open-Data-Product-Initiative/v4.1 (``source/schema/odps.json``).

Provenance of the vendored file:

* URL: https://github.com/Open-Data-Product-Initiative/v4.1/blob/79ac90cff7d982fafe2090603e95042828f0d205/source/schema/odps.json
* Commit: ``79ac90cff7d982fafe2090603e95042828f0d205`` ("Align ODPS 4.1 schema
  representations"), committed 2026-10-22
* License: Apache-2.0 (as the upstream repository)
* sha256: ``7f6a1cb0ad1e22fb24d8cdab94d0aa11113206f76981e016d907ab0bdd00a66e``,
  pinned by ``tests/test_odps_vendored_schema.py``

``opds-schema-v4.3-draft.json`` is the schema of the 4.3 **development draft**, not released,
vendored unchanged from ``drafts/semantics/schema/odps.json`` of
github.com/Open-Data-Product-Initiative/semantics (Apache-2.0):

* Commit: ``c5bb79f07658ec7f7a3cb13f3e27dd26df3e6de8`` (2026-12-22).
* sha256: ``ce3cf8c0a13c847c23f5c1d128eef64606d6a0e2d5fca5d6d0ccc5236744f4f3``, pinned by
  ``tests/test_odps_vendored_schema.py``.

``opds-schema-v4.2.0.json`` is the schema of ODPS 4.2, vendored the same way:

* URL: https://opendataproducts.org/v4.2/schema/odps.json (fetched 2026-12-18)
* sha256: ``c34b7f0f6083384c1fd461649b31b7330504cbce97915f5bb820a5ebe37aee19``, pinned by
  ``tests/test_odps_vendored_schema.py``

Documents are checked with format checking on (``uri``, ``email``, ``date``).
Vendoring — rather than fetching the schema over the network at validation
time — keeps validation deterministic, offline-capable, and pinned to a known
schema version. This mirrors how the ODCS provider bundles
``odcs-schema-v3.1.0.json``.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

LOG = logging.getLogger(__name__)

# In-memory parsed-schema cache, keyed by OPDS version.
_SCHEMA_CACHE: Dict[str, Dict[str, Any]] = {}


def _bundled_schema_candidates(version: str) -> List[str]:
    """Candidate vendored-schema filenames for a requested ``version``.

    The vendored file is pinned to the full semver (``opds-schema-v4.1.0.json``,
    mirroring the ODCS sibling ``odcs-schema-v3.1.0.json``), but callers pass
    the marketing version ``"4.1"``. Try the exact version first, then the
    ``.0`` patch-normalised form so ``validate_against_opds_schema("4.1")``
    resolves the ``v4.1.0`` file.
    """
    seen: List[str] = []
    for cand in (f"opds-schema-v{version}.json", f"opds-schema-v{version}.0.json"):
        if cand not in seen:
            seen.append(cand)
    return seen


def _load_bundled_schema(version: str) -> Optional[Dict[str, Any]]:
    """Load the vendored OPDS JSON Schema for ``version`` from disk.

    Returns ``None`` when no schema is bundled for that version — the caller
    then falls back to basic structural validation.
    """
    if version in _SCHEMA_CACHE:
        return _SCHEMA_CACHE[version]
    here = Path(__file__).parent
    schema_path = next(
        (here / name for name in _bundled_schema_candidates(version) if (here / name).is_file()),
        None,
    )
    if schema_path is None:
        LOG.debug("opds_schema_not_bundled", extra={"version": version})
        return None
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:  # pragma: no cover - defensive
        LOG.error("opds_schema_load_failed", extra={"version": version, "error": str(e)})
        return None
    _SCHEMA_CACHE[version] = schema
    return schema


_URI_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.\-]*:"  # scheme
    r"(?:[A-Za-z0-9\-._~!$&'()*+,;=:@/?#\[\]]|%[0-9A-Fa-f]{2})*"  # RFC 3986 characters
)


def _is_uri(instance: object) -> bool:
    """RFC 3986 URI with a scheme: ``s3://b/k`` is one, ``data/x.parquet`` is not."""
    return not isinstance(instance, str) or _URI_RE.fullmatch(instance) is not None


def _format_checker() -> Any:
    """``jsonschema.FormatChecker`` whose ``uri`` is forge's own check.

    jsonschema checks ``uri`` only when ``rfc3987`` or ``rfc3986-validator`` is
    installed, and the two disagree on edge cases. The exporter decides what
    to write with :func:`is_uri`, so the same check is registered here whatever
    is installed: validation and export agree on every install.
    """
    import jsonschema

    checker = jsonschema.FormatChecker()
    checker.checks("uri")(_is_uri)
    return checker


def conforms(value: object, fmt: str) -> bool:
    """True when ``value`` passes the schema ``format`` ``fmt`` (``email``,
    ``uri``, ``date``), as the validator checks it."""
    return _format_checker().conforms(value, fmt)


def is_uri(value: object) -> bool:
    """True when ``value`` is a string the schema's ``format: uri`` accepts."""
    return isinstance(value, str) and _URI_RE.fullmatch(value) is not None


def validate_against_opds_schema(
    opds_data: Dict[str, Any], version: str = "4.1"
) -> Tuple[bool, Optional[List[str]], str]:
    """
    Validate OPDS data against the vendored official JSON Schema.

    Args:
        opds_data: OPDS data dictionary to validate
        version: OPDS version (selects the bundled ``odps-schema-v{version}.json``)

    Returns:
        ``(is_valid, errors, validation_type)`` — ``validation_type`` is
        ``"full_schema"`` when the bundled JSON Schema was applied, or
        ``"basic"`` when it fell back to structural validation (jsonschema
        not installed, or no schema bundled for ``version``).
    """
    try:
        import jsonschema
    except ImportError:
        LOG.warning(
            "jsonschema not installed - falling back to basic OPDS validation. "
            "Install with: pip install jsonschema"
        )
        valid, errors = _basic_validation(opds_data, version)
        return valid, errors, "basic"

    schema = _load_bundled_schema(version)
    if schema is None:
        valid, errors = _basic_validation(opds_data, version)
        return valid, errors, "basic"

    from fluid_build.schema_manager import schema_validator

    try:
        # The dialect the schema declares (v4.1: 2020-12, also the default),
        # with a pattern's "$" read as the end of the value, as ECMA-262 does.
        # The patternProperties language-code keys (^[a-z]{2}$) keep
        # jsonschema's own re.search; see schema_manager.schema_validator.
        validator = schema_validator(schema, default=jsonschema.Draft202012Validator)
        # ``format`` is an annotation unless a checker is given, so a path in
        # ``accessURL`` or ``email: ""`` passed. Rebuild the validator, same
        # class and schema, with the format checker.
        validator = type(validator)(schema, format_checker=_format_checker())
        errors = list(validator.iter_errors(opds_data))

        if errors:
            error_messages: List[str] = []
            for error in errors[:10]:  # Limit to first 10 errors
                path = ".".join(str(p) for p in error.path) if error.path else "root"
                error_messages.append(f"{path}: {error.message}")
            if len(errors) > 10:
                error_messages.append(f"... and {len(errors) - 10} more errors")
            LOG.debug(
                "opds_validation_failed",
                extra={"version": version, "error_count": len(errors)},
            )
            return False, error_messages, "full_schema"

        LOG.debug("opds_validation_success", extra={"version": version})
        return True, None, "full_schema"

    except jsonschema.SchemaError as e:
        LOG.error("opds_schema_invalid", extra={"error": str(e)})
        return False, [f"Schema validation error: {e}"], "full_schema"
    except Exception as e:  # pragma: no cover - defensive
        LOG.error("opds_validation_error", extra={"error": str(e)})
        valid, errors_basic = _basic_validation(opds_data, version)
        return valid, errors_basic, "basic"


def _basic_validation(opds_data: Dict[str, Any], version: str) -> Tuple[bool, Optional[List[str]]]:
    """
    Perform basic structural validation without full JSON schema.

    Args:
        opds_data: OPDS data dictionary
        version: OPDS version

    Returns:
        Tuple of (is_valid, list_of_errors)
    """
    errors = []

    # Check for required top-level fields based on the OPDS v4.1 schema, whose
    # ``product.details`` structure 4.2 keeps
    if version in ("4.1", "4.2", "4.3-draft"):
        # OPDS v4.1 and v4.2 use nested structure: schema, version, product
        if "product" in opds_data:
            product = opds_data["product"]

            # Check for details section
            if "details" not in product:
                errors.append("Missing required field: product.details")
            else:
                details = product["details"]
                # Details should have at least one language code
                if not details or not any(isinstance(v, dict) for v in details.values()):
                    errors.append(
                        "product.details must contain at least one language-specific detail block"
                    )
                else:
                    # Check first language block for required fields
                    for lang_code, lang_details in details.items():
                        if isinstance(lang_details, dict):
                            required_in_details = [
                                "name",
                                "productID",
                                "visibility",
                                "status",
                                "type",
                            ]
                            for field in required_in_details:
                                if field not in lang_details:
                                    errors.append(
                                        f"Missing required field in product.details.{lang_code}: {field}"
                                    )
                            break  # Only check first language block
        else:
            # Fallback: Check legacy format fields
            required_fields = ["dataProductId", "dataProductName", "dataProductDescription"]
            for field in required_fields:
                if field not in opds_data:
                    errors.append(f"Missing required field: {field}")

        # Check recommended fields
        if "version" not in opds_data:
            LOG.warning("opds_missing_version", extra={"detail": "OPDS version field recommended"})

        if "schema" not in opds_data and "$schema" not in opds_data:
            LOG.warning("opds_missing_schema", extra={"detail": "Schema reference recommended"})

    if errors:
        return False, errors

    return True, None


def validate_opds_structure(
    opds_data: Dict[str, Any],
    version: str = "4.1",
    use_full_schema: bool = True,
) -> Dict[str, Any]:
    """
    Validate OPDS data structure and return detailed results.

    Full JSON-Schema validation runs against the vendored official OPDS
    schema (``odps-schema-v{version}.json``) when ``use_full_schema`` is set
    and a schema is bundled for ``version``; otherwise basic structural
    validation runs.

    Args:
        opds_data: OPDS data dictionary to validate
        version: OPDS version (default: "4.1")
        use_full_schema: Whether to attempt full JSON schema validation

    Returns:
        Dictionary with validation results:
        {
            "valid": bool,
            "errors": List[str] or None,
            "validation_type": "full_schema" | "basic",
            "version": str
        }
    """
    if use_full_schema:
        valid, errors, validation_type = validate_against_opds_schema(opds_data, version)
        return {
            "valid": valid,
            "errors": errors,
            "validation_type": validation_type,
            "version": version,
        }

    valid, errors = _basic_validation(opds_data, version)
    return {"valid": valid, "errors": errors, "validation_type": "basic", "version": version}


def clear_schema_cache() -> None:
    """Clear the in-memory parsed-schema cache (useful for tests)."""
    _SCHEMA_CACHE.clear()
    LOG.info("opds_schema_cache_cleared")
