# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The schema dimensions every live verifier reports, built from one schema diff.

``fluid verify`` renders a ``structure`` and a ``types`` dimension for each
verified table (``cli/verify.py``). The Glue/Athena and the Databricks
verifiers each compare a live table with the contract, so both build those two
dimensions here, from a diff with ``matching``, ``missing``, ``extra``,
``type_mismatches``, ``total_expected`` and ``total_actual``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple


def critical_severity(
    severity: Dict[str, Any], problems: Sequence[Tuple[str, str]]
) -> Dict[str, Any]:
    """``severity`` raised to CRITICAL with each ``(reason, action)`` of ``problems``; unchanged
    when there is none. A severity that is already CRITICAL keeps its reason and actions."""
    if not problems:
        return severity
    already = severity.get("level") == "CRITICAL"
    actions: List[str] = list(severity.get("actions") or []) if already else []
    return {
        "level": "CRITICAL",
        "impact": "HIGH",
        "symbol": "🔴",
        "remediation": "MANUAL_INTERVENTION_REQUIRED",
        "reason": "; ".join(([severity["reason"]] if already else []) + [p[0] for p in problems]),
        "actions": actions + [p[1] for p in problems],
    }


def schema_dimensions(diff: Mapping[str, Any]) -> Dict[str, Any]:
    """``{"structure": ..., "types": ...}`` for one table's schema diff."""
    return {
        "structure": {
            "status": "pass" if not (diff["missing"] or diff["extra"]) else "fail",
            "matching_fields": diff["matching"],
            "missing_fields": diff["missing"],
            "extra_fields": diff["extra"],
            "total_expected": diff["total_expected"],
            "total_actual": diff["total_actual"],
        },
        "types": {
            "status": "pass" if not diff["type_mismatches"] else "fail",
            "mismatches": diff["type_mismatches"],
        },
    }


__all__ = ["critical_severity", "schema_dimensions"]
