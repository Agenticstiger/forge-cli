# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the lint and the compiler share about a dq rule of ``type: condition``
(``RFC-data-rules.md`` section 1.7).

A condition is a FLUID SQL/1 ``check`` that each covered row satisfies, with a share
(``threshold``, ``operator``) of satisfying rows that must hold, and an optional ``group`` whose
summaries ``check`` reads by name as extra columns of the row. This module holds the caps and
words of the rule, the typed columns its summaries add to an expose's model, and the exact
conversion of the share into the band of violating percent the judge compares. The lint
(:mod:`._lint`) and the compiler (:mod:`._compile`) both read it, so a rule the validator accepts is
the rule the compiler writes.

Standard library only (with :mod:`fluid_build.fluid_sql`).
"""

from __future__ import annotations

import dataclasses
import re
import unicodedata
from decimal import Decimal, localcontext
from typing import Any, Dict, Mapping, Optional, Tuple

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql._types import NUMBER

#: The ``type`` of a dq rule that carries a condition.
TYPE = "condition"
#: The share operators of a condition. ``!=`` is not one: no band says "differs from".
OPERATORS = (">=", ">", "<=", "<", "==")
#: The ODCS operator of the band of violating percent each share operator makes: a satisfied
#: share ``S`` with ``S >= T`` is a violating percent ``100 * (1 - S) <= 100 * (1 - T)``.
BAND_OPERATORS = {
    ">=": "mustBeLessOrEqualTo",
    ">": "mustBeLessThan",
    "<=": "mustBeGreaterOrEqualTo",
    "<": "mustBeGreaterThan",
    "==": "mustBe",
}
MAX_BY = 6
MAX_ORDER_BY = 6
MAX_SUMMARIES = 8
#: A summary name: a letter, then at most 62 letters, digits or underscores (63 characters in
#: all, the longest name PostgreSQL keeps).
SUMMARY_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,62}\Z")
#: How much of a name a message echoes.
SHOWN_CHARS = 80
FUNCTIONS = ("count", "sum", "min", "max")
ROWS = ("all", "before")
#: The longest condition id (characters).
MAX_ID = 128
#: The id grammar of a condition (reports, dbt tests and ODCS rules are keyed by it): a letter,
#: then letters, digits or underscores, at most :data:`MAX_ID` characters in all.
RULE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,127}\Z")
#: The ``orderBy`` kinds: an order the engines agree on (a string's depends on its collation, and
#: a floating-point number's on where the engine puts NaN, so neither is accepted).
ORDER_KINDS = frozenset({NUMBER, "date", "timestamp", "timestamptz"})


def is_condition(rule: Any) -> bool:
    """Whether ``rule`` is a ``contract.dq.rules[]`` entry of type condition."""
    if not isinstance(rule, Mapping):
        return False
    kind = rule.get("type")
    return isinstance(kind, str) and kind.strip().lower() == TYPE


def shown(value: Any) -> str:
    """``value`` as a message quotes it (``repr`` escapes control characters), cut to
    :data:`SHOWN_CHARS` characters: a name a contract wrote is echoed, never copied whole."""
    text = repr(value)
    return text if len(text) <= SHOWN_CHARS else text[: SHOWN_CHARS - 3] + "..."


def folded(name: str) -> str:
    """``name`` as two names compare when they would collide: NFC, case folded."""
    return unicodedata.normalize("NFC", name).casefold()


def threshold_of(rule: Mapping[str, Any]) -> Any:
    """The rule's threshold, 1.0 (every covered row) when it has none."""
    return rule["threshold"] if "threshold" in rule else 1.0


def operator_of(rule: Mapping[str, Any]) -> Any:
    """The rule's share operator, ``>=`` when it has none."""
    return rule["operator"] if "operator" in rule else ">="


def violating_percent(threshold: Any) -> Optional[Decimal]:
    """The percentage of covered rows that may violate when ``threshold`` of them must satisfy:
    ``100 * (1 - threshold)``, exact, from the number's own text; ``None`` for a value that is
    not a finite number from 0 to 1."""
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        return None
    number = Decimal(repr(threshold))
    if not number.is_finite() or number < 0 or number > 1:
        return None
    with localcontext() as ctx:
        ctx.prec = 60
        return (Decimal(1) - number) * 100


def band_digits(percent: Decimal) -> int:
    """The significant digits of ``percent`` (0 has none)."""
    return len(percent.normalize().as_tuple().digits) if percent else 0


def band_value(percent: Decimal) -> Any:
    """``percent`` as the number a band carries: an int when whole, else a float whose
    shortest text is the decimal's (true up to 15 significant digits)."""
    percent = percent.normalize()
    if percent == percent.to_integral_value():
        return int(percent)
    return float(percent)


def summary_column(source: Optional[fs.Column], function: Any, name: str) -> Optional[fs.Column]:
    """The typed column a summary adds to the row: ``count`` a number of scale 0, ``sum``,
    ``min`` and ``max`` their source column's type (SQL's own result types). ``None`` for a
    summary that does not type (the lint says why)."""
    if function == "count":
        return fs.Column(
            name=name,
            declared="integer",
            type=fs.ColumnType(fs.SqlType(NUMBER, 0), declared_scale=True),
        )
    if function not in ("sum", "min", "max") or source is None or source.type is None:
        return None
    return fs.Column(name=name, declared=source.declared, type=source.type, enum=source.enum)


def summary_columns(model: fs.Model, group: Any) -> Dict[str, fs.Column]:
    """The typed columns of every well-formed summary of ``group``, by name (NFC); a summary
    the lint refuses is left out, so a ``check`` that reads it reports an unknown column."""
    out: Dict[str, fs.Column] = {}
    summaries = group.get("summaries") if isinstance(group, Mapping) else None
    if not isinstance(summaries, Mapping):
        return out
    for raw_name, spec in summaries.items():
        if not isinstance(raw_name, str) or not isinstance(spec, Mapping):
            continue
        name = unicodedata.normalize("NFC", raw_name)
        column_name = spec.get("column")
        source = (
            model.columns.get(unicodedata.normalize("NFC", column_name))
            if isinstance(column_name, str)
            else None
        )
        column = summary_column(source, spec.get("function"), name)
        if column is not None:
            out[name] = column
    return out


def with_summaries(model: fs.Model, group: Any) -> Tuple[fs.Model, Dict[str, fs.Column]]:
    """A copy of ``model`` that also holds the summaries of ``group`` as columns, and those
    columns. The expose's own model is not changed."""
    extra = summary_columns(model, group)
    if not extra:
        return model, extra
    return dataclasses.replace(model, columns={**model.columns, **extra}), extra
