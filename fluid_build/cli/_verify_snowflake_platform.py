# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` for what a Snowflake Iceberg expose is built on: is the table Iceberg at all.

A build can replace an Iceberg table with a plain one (dbt without a model catalog does), and a
plain table reads like any other in ``INFORMATION_SCHEMA``. ``SHOW ICEBERG TABLES`` lists only
Iceberg tables, so a row there is the proof, and its ``external_volume_name`` and
``catalog_name`` are compared with what the contract and ``fluid apply`` give
(:func:`fluid_build.iac.providers.snowflake_platform.iceberg_storage`).

The result is one ``iceberg`` dimension, merged as the governance dimensions are
(:func:`merge_into`). ``base_location`` is reported and never judged: dbt and the module do
not write the same one.

An expose that declares ``binding.location.region`` also gets a ``region`` dimension: the
account's ``CURRENT_REGION()`` against the declared region, matched as the module's plan-time
check matches it (:func:`fluid_build.iac.providers.snowflake_region.account_region_ids`), so a
product moved to an account in another region is reported.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Mapping, Optional

LOG = logging.getLogger("fluid.cli.verify.snowflake_platform")

Query = Callable[..., Any]

#: The dimensions this module adds.
ICEBERG_DIMENSION = "iceberg"
REGION_DIMENSION = "region"


def _like_pattern(table: str) -> str:
    """``table`` as a ``LIKE`` pattern for itself: ``_`` and ``%`` are wildcards there, so
    each is escaped (the identifier check leaves only ``_``). The row is also matched by
    name, as ``LIKE`` is case-insensitive and an escape is easy to get wrong."""
    return table.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _iceberg_rows(query: Query, database: str, schema: str, table: str) -> List[Mapping[str, Any]]:
    """The ``SHOW ICEBERG TABLES`` row of ``table``: ``name``, ``external_volume_name``,
    ``catalog_name`` and ``base_location``, as dicts.

    The columns are read by name through ``RESULT_SCAN`` of the SHOW, as a position in a SHOW
    result is not a contract.
    """
    from fluid_build.providers._sql_safety import quote_string_literal, validate_ident

    scope = f'"{validate_ident(database)}"."{validate_ident(schema)}"'
    validate_ident(table)
    query(
        f"SHOW ICEBERG TABLES LIKE {quote_string_literal(_like_pattern(table))} IN SCHEMA {scope}"
    )
    rows = query(
        'SELECT "name", "external_volume_name", "catalog_name", "base_location" '
        'FROM TABLE(RESULT_SCAN(LAST_QUERY_ID())) WHERE "name" = %s',
        [table],
    )
    found = [
        dict(
            zip(
                ("name", "external_volume_name", "catalog_name", "base_location"),
                tuple(r),
                strict=False,
            )
        )
        for r in rows or []
    ]
    return [r for r in found if str(r["name"]) == table]


def iceberg_dimension(
    query: Query,
    expose: Mapping[str, Any],
    contract: Mapping[str, Any],
    database: str,
    schema: str,
    table: str,
) -> Optional[Dict[str, Any]]:
    """The ``iceberg`` dimension of a Snowflake Iceberg expose, or ``None`` for any other."""
    from fluid_build.iac.providers.snowflake_platform import (
        SNOWFLAKE_CATALOG,
        iceberg_storage,
        is_snowflake_cataloged,
        is_snowflake_iceberg,
    )

    binding = expose.get("binding")
    if not isinstance(binding, Mapping) or not is_snowflake_iceberg(binding):
        return None
    try:
        rows = _iceberg_rows(query, database, schema, table)
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        return {
            "status": "error",
            "message": f"could not read whether {table} is an Iceberg table{_error_number(exc)}",
        }
    if not rows:
        return {
            "status": "fail",
            "message": f"{table} is not an Iceberg table",
            "fix": "Run fluid apply, and build the table with a dbt model that names its catalog",
        }
    row = rows[0]
    dimension: Dict[str, Any] = {
        "status": "pass",
        "message": f"{table} is an Iceberg table",
        "base_location": row["base_location"],
    }
    if not is_snowflake_cataloged(binding):
        return dimension

    problems: List[str] = []
    storage = iceberg_storage(contract, binding)
    expected_volume = storage.volume.upper() if storage else None
    actual_volume = str(row["external_volume_name"] or "").upper()
    if expected_volume is not None:
        dimension["expected_external_volume"] = expected_volume
        dimension["actual_external_volume"] = actual_volume
        if actual_volume != expected_volume:
            problems.append(
                f"external volume is {actual_volume or 'none'}, the contract expects "
                f"{expected_volume}"
            )
    actual_catalog = str(row["catalog_name"] or "").upper()
    dimension["expected_catalog"] = SNOWFLAKE_CATALOG
    dimension["actual_catalog"] = actual_catalog
    if actual_catalog != SNOWFLAKE_CATALOG:
        problems.append(f"catalog is {actual_catalog or 'none'}, expected {SNOWFLAKE_CATALOG}")
    if problems:
        dimension.update(
            status="fail",
            message=f"{table} is an Iceberg table, but its " + "; its ".join(problems),
            fix="Run fluid apply, then rebuild the table",
        )
    return dimension


def _error_number(exc: BaseException) -> str:
    errno = getattr(exc, "errno", None)
    return f" (Snowflake error {errno})" if isinstance(errno, int) and errno > 0 else ""


def region_dimension(query: Query, expose: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``region`` dimension of a Snowflake expose that declares a region, else ``None``.

    An ``{{ env.NAME }}`` placeholder is filled in from the environment, as verify fills in
    the database, schema and table, except one whose name reads as a secret's. The dimension
    shows the region as the contract writes it; a value filled in only in its canonical
    spelling, when the region tables know it (``snowflake_region.shown_region``). A region that
    still cannot be compared (an unset variable, or text that is no region name) is an
    ``error`` dimension, never a silent skip.
    """
    import re

    from fluid_build.iac.providers.snowflake_region import (
        account_region_ids,
        has_template,
        names_a_secret,
        region_problem,
        shown_region,
    )
    from fluid_build.providers.snowflake.util.config import resolve_env_templates

    binding = expose.get("binding")
    location = binding.get("location") if isinstance(binding, Mapping) else None
    written = location.get("region") if isinstance(location, Mapping) else None
    if written is None or (isinstance(written, str) and not written.strip()):
        return None
    if names_a_secret(written):
        # Never filled in: the value would be shown as the expected region.
        return {
            "status": "error",
            "message": (
                f"binding.location.region is {written!r}, which names a variable that holds a "
                "secret"
            ),
        }
    declared = resolve_env_templates(written)
    if has_template(declared):
        return {
            "status": "error",
            "message": (
                f"binding.location.region is {written!r}, and a variable it names is not set"
            ),
        }
    problem = region_problem(declared)
    if problem is not None and has_template(written):
        # The filled-in value is not echoed: it comes from the environment.
        return {
            "status": "error",
            "message": (
                f"binding.location.region is {written!r}, which is no region name once its "
                "variables are filled in"
            ),
        }
    if problem is not None:
        return {"status": "error", "message": f"binding.location.region is {problem}"}
    declared = declared.strip()
    # Written text is shown as written; a value from the environment only as a known region.
    shown = written.strip()
    if has_template(written):
        shown = shown_region(declared) or shown
    pattern = account_region_ids(declared)
    try:
        rows = query("SELECT CURRENT_REGION()")
    except Exception as exc:  # noqa: BLE001 - the refusal is the result, its text is not shown
        return {
            "status": "error",
            "message": f"could not read the account's region{_error_number(exc)}",
        }
    actual = str(rows[0][0]) if rows and rows[0] and rows[0][0] is not None else ""
    dimension: Dict[str, Any] = {"expected": shown, "actual": actual}
    if actual and re.fullmatch(pattern, actual.upper().rsplit(".", 1)[-1]):
        dimension.update(status="pass", message=f"the account is in {actual}")
        return dimension
    dimension.update(
        status="fail",
        message=(
            f"the account is in {actual or 'a region it did not report'}, the contract "
            f"declares binding.location.region {shown}"
        ),
        fix=(
            f"Point the Snowflake settings at an account in {shown}, or correct "
            "binding.location.region"
        ),
    )
    return dimension


def for_expose(
    query: Query,
    expose: Optional[Mapping[str, Any]],
    contract: Optional[Mapping[str, Any]],
    database: str,
    schema: str,
    table: str,
) -> Dict[str, Dict[str, Any]]:
    """``{"iceberg": ...}`` for a Snowflake Iceberg expose and ``{"region": ...}`` for one that
    declares a region; ``{}`` for any other expose, or when the caller gave none (it verifies
    the table's shape only)."""
    if not expose:
        return {}
    found = {
        ICEBERG_DIMENSION: iceberg_dimension(
            query, expose, contract or {}, database, schema, table
        ),
        REGION_DIMENSION: region_dimension(query, expose),
    }
    out: Dict[str, Dict[str, Any]] = {}
    for name, dimension in found.items():
        if dimension is None:
            continue
        LOG.info("verify_snowflake_platform dimension=%s status=%s", name, dimension["status"])
        out[name] = dimension
    return out


def merge_into(result: Dict[str, Any], dimensions: Mapping[str, Dict[str, Any]]) -> None:
    """Add ``dimensions`` to a verify ``result``: a failed one makes it a CRITICAL mismatch,
    and one that could not be read makes it an error, as a governance dimension does."""
    if not dimensions:
        return
    from fluid_build.cli._verify_dimensions import critical_severity

    result["dimensions"].update(dimensions)
    failed = [
        (str(d.get("message")), str(d.get("fix") or "Run fluid apply"))
        for d in dimensions.values()
        if d.get("status") == "fail"
    ]
    result["severity"] = critical_severity(result["severity"], failed)
    if failed:
        result["status"] = "mismatch"
    unchecked = [str(d.get("message")) for d in dimensions.values() if d.get("status") == "error"]
    if unchecked:
        result["status"] = "error"
        result["error"] = "; ".join(unchecked)


__all__ = [
    "ICEBERG_DIMENSION",
    "REGION_DIMENSION",
    "for_expose",
    "iceberg_dimension",
    "merge_into",
    "region_dimension",
]
