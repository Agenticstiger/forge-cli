# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The audit entries: decimal text, rounding in the strict direction, and the file.

An entry is the shape the privacy statement's ``audits`` list takes: ``name``,
``tool``, ``metric``, ``value``, ``threshold``, ``passesWhen`` and ``result``. A
``value`` and a ``threshold`` are exact decimal strings (no exponent, no plus, no
leading zero). A value is rounded to :data:`PLACES` places in the direction that can
only make a check stricter: up when the check passes at most a threshold, down when it
passes at least one. ``result`` is computed from the rounded value, so a reader that
recomputes it from the entry agrees. The entries are sorted by name.

Standard library only.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, Mapping, Sequence

__all__ = [
    "AT_LEAST",
    "AT_MOST",
    "CHECKS",
    "DECIMAL_PATTERN",
    "DEFAULT_THRESHOLDS",
    "PLACES",
    "decimal_text",
    "entry",
    "parse_threshold",
    "render",
    "round_strictly",
    "with_interval",
]

AT_MOST = "atMost"
AT_LEAST = "atLeast"

#: Decimal places a value is stated to.
PLACES = 3

#: Each check's name and its threshold when ``--threshold`` does not set one. A threshold is
#: a public choice, never derived from the records.
DEFAULT_THRESHOLDS: Mapping[str, str] = {
    "exact-match": "0.01",
    "membership-inference": "0.6",
    "nearest-record": "0.2",
}
CHECKS = tuple(sorted(DEFAULT_THRESHOLDS))

#: The statement schema's decimal pattern: an optional minus sign, whole part without a
#: leading zero, an optional fraction.
DECIMAL_PATTERN = re.compile(r"-?(?=(?:\.?[0-9]){1,1000}$)(0|[1-9][0-9]*)(\.[0-9]+)?")


def parse_threshold(text: str) -> Decimal:
    """*text* as a threshold: a decimal in the schema's spelling, from 0 to 1.

    Raises :class:`ValueError` with a reason that quotes no more than the name asked for.
    """
    if not DECIMAL_PATTERN.fullmatch(text):
        raise ValueError("is not a decimal such as 0.05")
    value = Decimal(text)
    if not Decimal(0) <= value <= Decimal(1):
        raise ValueError("is outside 0 to 1")
    if value != value.quantize(Decimal(1).scaleb(-PLACES)):
        raise ValueError(f"has more than {PLACES} decimal places, the places a value is stated to")
    return value


def decimal_text(value: Decimal) -> str:
    """*value* as the shortest exact decimal string: ``0.5``, ``0``, ``1``."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def round_strictly(value: Fraction, passes_when: str) -> Decimal:
    """*value* to :data:`PLACES` places, up for ``atMost`` and down for ``atLeast``."""
    scaled = value * 10**PLACES
    whole = -((-scaled.numerator) // scaled.denominator)  # ceiling
    if passes_when == AT_LEAST:
        whole = scaled.numerator // scaled.denominator  # floor
    return Decimal(whole).scaleb(-PLACES)


def entry(
    name: str,
    *,
    tool: Mapping[str, str],
    metric: str,
    value: Fraction,
    threshold: Decimal,
    passes_when: str,
) -> Dict[str, Any]:
    """The audit entry for one check, its value rounded as :func:`round_strictly` says."""
    rounded = round_strictly(value, passes_when)
    passed = rounded <= threshold if passes_when == AT_MOST else rounded >= threshold
    return {
        "name": name,
        "tool": {"name": tool["name"], "version": tool["version"]},
        "metric": metric,
        "value": decimal_text(rounded),
        "threshold": decimal_text(threshold),
        "passesWhen": passes_when,
        "result": "passed" if passed else "failed",
    }


def with_interval(
    item: Mapping[str, Any],
    *,
    low: float,
    high: float,
    method: str,
) -> Dict[str, Any]:
    """*item* with ``interval`` and ``verdict`` added: new keys, no key of *item* changed.

    ``interval`` is ``{level, method, low, high}``, the ends decimal text rounded outward (the
    interval only widens) and never narrower than the stated value. ``verdict`` is ``passed``,
    ``failed`` or ``inconclusive`` from where the interval lies against the threshold
    (:func:`fluid_build.profiler.audit.intervals.verdict`); ``result`` stays the verdict of the
    stated value alone, as before.
    """
    from . import intervals

    value, threshold = Decimal(item["value"]), Decimal(item["threshold"])
    lower, upper = intervals.stated(low, high)
    lower, upper = min(lower, value), max(upper, value)
    built = dict(item)
    built["interval"] = {
        "level": intervals.LEVEL,
        "method": method,
        "low": decimal_text(lower),
        "high": decimal_text(upper),
    }
    built["verdict"] = intervals.verdict(lower, upper, threshold, str(item["passesWhen"]))
    return built


def render(entries: Sequence[Mapping[str, Any]]) -> bytes:
    """The file: the entries sorted by name, as JSON."""
    ordered = sorted(entries, key=lambda each: str(each["name"]))
    return (json.dumps(ordered, indent=2, sort_keys=True) + "\n").encode("utf-8")
