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
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build._schema_versions import from_08_on
from fluid_build.util.column_reference import split_reference
from fluid_build.util.column_type import read_enum_list, read_type_enum_levels, split_type_params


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


def read_enum_constraint(constraint: str, fluid_version: Any = None) -> List[str]:
    """The values of an ``enum`` validationRule: split at commas from FLUID 0.8.0 on, as that
    version writes them, and at ``|`` too before."""
    return read_enum_list(constraint, "," if from_08_on(fluid_version) else "|,")


@dataclass(frozen=True)
class Allowed:
    """What a column of a 0.8.0 contract says about its values: a value is allowed when it
    meets all of it. A rule's description and keys outside the schema say nothing."""

    #: The levels of an ``enum(...)`` type, then each ``enum`` validationRule's values.
    lists: Tuple[Tuple[str, ...], ...] = ()
    patterns: Tuple[str, ...] = ()
    #: Each ``range`` validationRule as written, and the bounds of all of them.
    ranges: Tuple[str, ...] = ()
    bounds: Tuple[Tuple[str, float], ...] = ()
    reference: Optional[Tuple[str, str]] = None
    #: Each declaration forge-cli cannot read, named.
    unread: Tuple[str, ...] = ()

    @property
    def readable(self) -> bool:
        return bool(self.lists or self.patterns or self.bounds or self.reference)

    @property
    def one_list(self) -> Optional[Tuple[str, ...]]:
        """The list that says every list, being part of each; ``None`` when none does."""
        return next((a for a in self.lists if all(set(a) <= set(b) for b in self.lists)), None)


def allowed_by_column(columns: Any, name: str) -> Allowed:
    """:class:`Allowed` of the column called ``name``: exact, else in any case."""
    found = [c for c in columns or [] if isinstance(c, Mapping)]
    exact = [c for c in found if c.get("name") == name]
    lists: List[Tuple[str, ...]] = []
    patterns: List[str] = []
    ranges: List[str] = []
    bounds: List[Tuple[str, float]] = []
    reference = None
    unread: List[str] = []
    for column in exact or [c for c in found if str(c.get("name", "")).lower() == name.lower()]:
        declared = column.get("type")
        base, params = split_type_params(str(declared or ""))
        if base.lower() == "enum" and params is not None:
            levels = read_type_enum_levels(declared)
            if levels:
                lists.append(levels)
            else:
                unread.append(f"the type {declared!r}")
        rules = column.get("validationRules")
        for entry in rules if isinstance(rules, list) else []:
            entry = entry if isinstance(entry, Mapping) else {}
            kind = str(entry.get("type") or "").strip().lower()
            constraint = entry.get("constraint")
            text = constraint.strip() if isinstance(constraint, str) else ""
            values = tuple(read_enum_list(text)) if kind == "enum" else ()
            if values:
                lists.append(values)
            elif kind == "regex" and text:
                patterns.append(text)
            elif kind == "range" and parse_range(text):
                ranges.append(text)
                bounds += parse_range(text)
            else:
                unread.append(f"the {kind or 'untyped'} validationRule {constraint!r}")
        labels = column.get("labels")
        target = labels.get("references") if isinstance(labels, Mapping) else None
        if target:
            reference = split_reference(target)
            if reference is None:
                unread.append(f"the labels.references {target!r}")
    return Allowed(
        tuple(lists),
        tuple(patterns),
        tuple(ranges),
        tuple(bounds),
        reference,
        tuple(unread),
    )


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
