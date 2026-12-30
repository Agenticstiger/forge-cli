# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The readers of a declared rule that every consumer of the rule has to agree on.

``fluid test`` (``providers/quality_engine.py``), the SodaCL exporter, ``fluid profile`` and the
managed Flink lane (``streaming/rules.py``) all read a column's ``range`` and ``enum``
validationRules and a ``valid_values`` rule's list through these functions, so a rule means the
same thing wherever it is judged. The module imports nothing from ``fluid_build``'s providers,
build runners or CLI: it is a leaf, which is what lets ``fluid validate``'s import chain reach
it (``[tool.importlinter]``).
"""

from __future__ import annotations

import math
import re
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build.util.column_type import read_enum_list


def column_constraint(columns: Any, name: str, kind: str) -> Optional[str]:
    """The ``constraint`` of the first ``validationRules[]`` entry of ``kind`` on
    the contract column called ``name`` (case-insensitive), if any."""
    if not isinstance(columns, (list, tuple)) or not isinstance(name, str):
        return None
    for col in columns:
        if not isinstance(col, dict) or str(col.get("name", "")).lower() != name.lower():
            continue
        for entry in col.get("validationRules") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("type") or "").strip().lower() != kind:
                continue
            constraint = entry.get("constraint")
            if isinstance(constraint, str) and constraint.strip():
                return constraint.strip()
    return None


_NUMBER = r"-?\d+(?:\.\d+)?"
_RANGE_BETWEEN = re.compile(rf"^\s*between\s+({_NUMBER})\s+and\s+({_NUMBER})\s*$", re.IGNORECASE)
_RANGE_BOUND = re.compile(rf"^\s*(>=|<=|>|<)\s*({_NUMBER})\s*$")
_RANGE_AND = re.compile(r"\s+and\s+", re.IGNORECASE)


#: The longest number an exact range bound is read from: a longer text is not a bound
#: anyone wrote, and ``Fraction`` refuses an integer past 4,300 digits.
_MOST_RANGE_DIGITS = 1000


def _range_parts(constraint: Any) -> List[Tuple[str, str]]:
    """A ``range`` validationRule as ``(operator, number text)`` pairs; ``[]`` for anything else."""
    if not isinstance(constraint, str):
        return []
    m = _RANGE_BETWEEN.match(constraint)
    if m:
        return [(">=", m.group(1)), ("<=", m.group(2))]
    parts = []
    for part in _RANGE_AND.split(constraint.strip()):
        m = _RANGE_BOUND.match(part)
        if not m:
            return []
        parts.append((m.group(1), m.group(2)))
    return parts


def parse_range(constraint: Any) -> List[Tuple[str, float]]:
    """The bounds of a ``range`` validationRule: ``">= 0"``, ``">= 0 and <= 100"``
    or ``"between 0 and 100"`` (``[]`` for anything else)."""
    bounds = [(operator, float(text)) for operator, text in _range_parts(constraint)]
    # A bound too large for a float would reach SQL as ``inf``: not a number.
    return bounds if all(math.isfinite(n) for _, n in bounds) else []


def parse_range_exact(constraint: Any) -> List[Tuple[str, Fraction]]:
    """:func:`parse_range`'s bounds as exact numbers, for a reader that must not round them.

    ``fluid profile`` cuts a declared range into bins (``profiler/defaults.py``), and a
    float would move an edge. ``[]`` for anything :func:`parse_range` does not read, and
    for a number longer than :data:`_MOST_RANGE_DIGITS`.
    """
    parts = _range_parts(constraint)
    if any(len(text) > _MOST_RANGE_DIGITS for _, text in parts):
        return []
    return [(operator, Fraction(text)) for operator, text in parts]


def valid_values_share(rule: Mapping[str, Any]) -> Optional[Tuple[str, float]]:
    """``(operator, threshold)`` of a ``valid_values`` rule that allows other values, else ``None``.

    The rule then holds when, of the rows in which the column has a value, the share whose value
    is allowed meets the threshold; a column without any value passes. Only ``>=`` (also when the
    rule names no operator) with a number above 0 and below 1, and ``>`` with a number from 0 to
    below 1, read as a share. With anything else (no threshold, 0 with ``>=``, which every column
    would meet, 1.0, another operator, a number outside that range, text, a boolean) every value
    has to be allowed. Every reader of the rule asks here.
    """
    operator = rule.get("operator", ">=")
    threshold = rule.get("threshold")
    if operator not in (">=", ">") or isinstance(threshold, bool):
        return None
    if not isinstance(threshold, (int, float)) or not 0 <= threshold < 1:
        return None
    if threshold == 0 and operator == ">=":
        return None
    return operator, threshold


def extract_valid_values(rule: Dict[str, Any], columns: Any = None) -> List[str]:
    """Allowed values for a ``validity`` / ``valid_values`` rule.

    ``$defs.dqRule`` is ``additionalProperties: false`` and has no
    ``validValues`` key, so schema-valid contracts declare the list inside
    the description: ``"COLUMN valid values: A, B, C."``. An explicit
    ``validValues`` list still wins when present (hand-written files).

    With ``columns`` (the expose's ``contract.schema``), a rule that names no
    values takes them from its column's own ``enum`` validationRule
    (``constraint: "GOOD | ESTIMATED | SUSPECT"``, ``|`` or ``,`` separated):
    that is where a contract already declares them, and where the industry
    packs do.

    Shared by the native engine and the SodaCL exporter so the two cannot
    disagree about which values a rule allows.
    """
    explicit = rule.get("validValues") or []
    if explicit:
        return [str(v) for v in explicit]
    description = rule.get("description") or ""
    if isinstance(description, str) and " valid values:" in description.lower():
        m = re.search(r"valid values:\s*([^.]+)", description, re.IGNORECASE)
        if m:
            values = [v.strip() for v in m.group(1).split(",") if v.strip()]
            if values:
                return values
    enum = column_constraint(columns, rule.get("selector") or "", "enum")
    if enum:
        return read_enum_list(enum, "|,")
    return []
