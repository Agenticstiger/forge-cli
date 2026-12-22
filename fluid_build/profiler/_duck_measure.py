# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table's column metrics, measured where its records are held: in DuckDB.

A read held in DuckDB (:class:`fluid_build.profiler.sources.HeldColumns`) is measured here with
a few aggregate queries over every column at once, instead of bringing each value into Python.
What the queries return is exactly what the Python measure forms from the same records, read
the way the statistics registry reads them:

- a number column of an integer or a ``DECIMAL`` type as the exact rational it holds: each value
  is taken as the whole number ``m = x * 10^s`` (``s`` the type's scale), so every count, sum,
  minimum, maximum and order statistic is exact integer arithmetic;
- a date or timestamp column as whole milliseconds since the epoch, when no value has a digit
  below the millisecond and every year lies in 1 to 9999;
- a category column of a ``BOOLEAN`` or an integer type, or of text that is all ASCII (so that
  the NFC form the registry reads is the text itself).

A column outside those types, or whose values fall outside them, is not measured here: the
caller measures it in Python, where the reader reads or refuses it as before. So is a column
whose sums could leave DuckDB's 128-bit integers (``count * max|m| * 2^b``, or for a mean's
residues ``count * 10^s``, at or above ``2^126``): DuckDB 2 raises on such an overflow, which
would send every column of the table to Python, and DuckDB 1.5 wraps around without a word.

A quantile is DuckDB's ``quantile_disc`` at a level ``k / 2^j``: there it is the
``ceil(level * n)``-th order statistic the registry takes (checked for every ``n`` up to 400 at
1/4, 1/2 and 3/4 on DuckDB 1.5 and 2.0). Other levels are not measured here.

Nothing here decides what is published: the disclosure checks run in Python, on these
aggregates (:class:`fluid_build.profiler.disclosure.SumShape`). The pattern, metrics compiled
into a few shared aggregation queries, follows Deequ's fused analyzers and ibis-profiling.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from fluid_build.profiler import disclosure

__all__ = [
    "ColumnSummary",
    "day_counts",
    "non_null",
    "row_count",
    "number_ends",
    "summarise",
    "unit_counts",
]

_INTEGERS = frozenset(
    {
        "TINYINT",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "HUGEINT",
        "UTINYINT",
        "USMALLINT",
        "UINTEGER",
        "UBIGINT",
    }
)
_DECIMAL = re.compile(r"DECIMAL\((\d+),(\d+)\)\Z")
_TIMES = frozenset({"TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS"})
#: The sums below are formed in DuckDB's HUGEINT. DuckDB 2 raises on an overflow, and DuckDB 1.5
#: wraps around without a word, so a column whose sums could reach this is measured in Python.
_SAFE = 2**126


def sums_fit(count: int, largest: int, scale: int, fractional_bits: int, mean: bool) -> bool:
    """Whether every sum over *count* values of at most *largest* in size (``|m|``, the whole
    number ``x * 10^s``) stays below :data:`_SAFE`: the values', and for a ``mean/1`` their grid
    points' (each at most ``|m| * 2^b``) and their residues' (each below ``10^s``)."""
    if not mean:
        return count * largest < _SAFE
    return (count * largest) << fractional_bits < _SAFE and count * 10**scale < _SAFE


#: How many columns one pair of queries measures. A query's working memory grows faster than its
#: columns (a distinct count and the value lists of each, on every thread): measured on 200,000
#: records of DECIMAL columns, 10 at once peaked near 0.7 GB and 40 near 7.5 GB, so a wide table
#: is measured a few columns at a time, at the cost of a few more scans of the held table.
COLUMNS_PER_QUERY = 4


@dataclass(frozen=True)
class _Plan:
    """How one column is measured: its value as SQL, and what that value means."""

    name: str
    domain: str
    value: str  # the SQL of the value measured (m for a number, milliseconds for a time)
    scale: int = 0  # a number's decimal scale: its value is m / 10^scale
    probe: Optional[str] = None  # SQL true when some value falls outside what is measured here


@dataclass
class ColumnSummary:
    """What the metrics of one column read, as the Python measure would form them."""

    count: int
    distinct: int
    minimum: Any = None
    maximum: Any = None
    total: Any = None
    quantiles: Dict[Fraction, Any] = field(default_factory=dict)
    #: The number of non-null records that hold each of the minimum, maximum and quantiles.
    holders: Dict[Any, int] = field(default_factory=dict)
    #: The shape of the values' sum, for the sum checks.
    shape: Optional[disclosure.SumShape] = None
    #: For a date or timestamp: the non-null records whose milliseconds lie in ``[low, high)``.
    count_between: Optional[Callable[[int, int], int]] = None
    #: ``mean/1``: the shapes of the grid points and the residues, and ``Sx``.
    encoded: Optional[disclosure.SumShape] = None
    residues: Optional[disclosure.SumShape] = None
    grid_sum: Optional[int] = None


#: Integer types whose every value fits a BIGINT; the others are read as HUGEINT.
_SMALL_INTEGERS = _INTEGERS - {"HUGEINT", "UBIGINT"}


def _plan(held: Any, name: str, domain: str) -> Optional[_Plan]:
    """How column *name* of the read *held* is measured in *domain*, or ``None`` to read it in
    Python. The column is named as it is held (:meth:`HeldColumns.sql`), never as the source does.
    """
    if name not in held.types:
        return None
    held_type = held.types[name]
    column = held.sql(name)
    if domain == "number":
        if held_type in _INTEGERS:
            kind = "BIGINT" if held_type in _SMALL_INTEGERS else "HUGEINT"
            return _Plan(name, domain, f"{column}::{kind}")
        found = _DECIMAL.match(held_type)
        if found:
            precision, scale = int(found.group(1)), int(found.group(2))
            if precision <= 18:
                # DECIMAL arithmetic is exact: x * 10^s is the whole number m, cast without
                # rounding; widened first, so the product of up to 18 digits does not overflow.
                value = f"({column}::DECIMAL(38,{scale}) * {10**scale})::BIGINT"
            else:
                # Past 18 digits the product would leave DECIMAL(38): m is the value's own
                # digits, which DuckDB writes with exactly its scale, the point taken out.
                value = f"replace({column}::VARCHAR, '.', '')::HUGEINT"
                # Should the text ever carry other than s digits after its point, the column
                # is measured in Python: the whole number would not be the value times 10^s.
                written = (
                    f"length(split_part({column}::VARCHAR, '.', 2)) <> {scale}"
                    if scale
                    else f"strpos({column}::VARCHAR, '.') > 0"
                )
                return _Plan(name, domain, value, scale, probe=written)
            return _Plan(name, domain, value, scale)
        return None
    if domain == "timestamp":
        if held_type == "DATE":
            return _Plan(
                name,
                domain,
                f"epoch_ms({column}::TIMESTAMP)",
                probe=f"NOT (year({column}) BETWEEN 1 AND 9999)",
            )
        if held_type in _TIMES:
            below = (
                f"epoch_ns({column}) % 1000000 <> 0"
                if held_type == "TIMESTAMP_NS"
                else f"epoch_us({column}) % 1000 <> 0"
            )
            return _Plan(
                name,
                domain,
                # as TIMESTAMP, lossless once the probe has passed: DuckDB 2.0 does not take
                # epoch_ms of a TIMESTAMP_NS
                f"epoch_ms({column}::TIMESTAMP)",
                probe=f"({below}) OR NOT (year({column}) BETWEEN 1 AND 9999)",
            )
        return None
    if domain == "category":
        if held_type == "BOOLEAN" or held_type in _INTEGERS:
            return _Plan(name, domain, column)
        if held_type == "VARCHAR":
            # strlen counts bytes and length characters: equal only for ASCII text.
            return _Plan(name, domain, column, probe=f"strlen({column}) <> length({column})")
        return None
    return None


def projected(plans: Sequence[_Plan]) -> Tuple[str, List[str]]:
    """A ``FROM`` clause that computes each plan's value once, and each value's name in it."""
    names = [f"v{at}" for at in range(len(plans))]
    listed = ", ".join(f"{plan.value} AS {name}" for plan, name in zip(plans, names, strict=True))
    return f"FROM (SELECT {listed} FROM fluid_profile_read)", names


def level_list(levels: Sequence[Fraction]) -> str:
    """*levels* as a DuckDB list of DOUBLE, each parsed from text: a decimal literal would be read
    as a DECIMAL and could land one unit off when the list is widened to DOUBLE."""
    return "[" + ", ".join(f"'{float(level)!r}'::DOUBLE" for level in levels) + "]"


def _is_binary_fraction(level: Fraction) -> bool:
    denominator = level.denominator
    # quantile_disc takes the level as a float and multiplies it by the count: only a level of at
    # most 2^20 in its denominator keeps that product exact.
    return 0 <= level <= 1 and denominator & (denominator - 1) == 0 and denominator <= 2**20


def summarise(
    held: Any,
    columns: Sequence[Tuple[str, str]],
    *,
    levels: Sequence[Fraction],
    fractional_bits: int,
    rule: disclosure.DisclosureRule,
    means: Sequence[str] = (),
) -> Dict[str, ColumnSummary]:
    """The summaries of *columns* (``(name, domain)``) of the read *held* that DuckDB can form.

    *held* is a :class:`fluid_build.profiler.sources.HeldColumns`. *means* names the number
    columns whose ``mean/1`` is formed. A column missing from the result is measured in Python.
    """
    if not all(_is_binary_fraction(level) for level in levels):
        return {}
    plans = [
        plan
        for name, domain in columns
        if not held.converts(name)
        for plan in [_plan(held, name, domain)]
        if plan is not None
    ]
    if not plans:
        return {}
    try:
        plans = _probed(held, plans)
        if not plans:
            return {}
    except Exception:  # noqa: BLE001 - anything DuckDB cannot answer is measured in Python
        return {}
    found: Dict[str, ColumnSummary] = {}
    for at in range(0, len(plans), COLUMNS_PER_QUERY):
        group = plans[at : at + COLUMNS_PER_QUERY]
        try:
            firsts = _first_pass(held, group, levels, rule)
            found.update(
                _second_pass(held, group, firsts, levels, fractional_bits, rule, frozenset(means))
            )
        except Exception:  # noqa: BLE001 - this group's columns are measured in Python
            continue
    return found


def _probed(held: Any, plans: List[_Plan]) -> List[_Plan]:
    """The plans whose values all lie where DuckDB measures them as the registry reads them."""
    probed = [plan for plan in plans if plan.probe]
    if not probed:
        return plans
    found = held.query(
        "SELECT "
        + ", ".join(f"coalesce(bool_or({plan.probe}), false)" for plan in probed)
        + " FROM fluid_profile_read"
    )[0]
    outside = {plan.name for plan, flag in zip(probed, found, strict=True) if flag}
    return [plan for plan in plans if plan.name not in outside]


def _first_pass(
    held: Any, plans: Sequence[_Plan], levels: Sequence[Fraction], rule: disclosure.DisclosureRule
) -> List[Dict[str, Any]]:
    keep = disclosure.shape_keeps(rule)
    quantile_levels = level_list(levels)
    parts: List[str] = []
    widths: List[int] = []
    source, names = projected(plans)
    for plan, v in zip(plans, names, strict=True):
        asked = [f"count({v})", f"count(DISTINCT {v})"]
        if plan.domain != "category":
            asked += [f"min({v})", f"max({v})", f"quantile_disc({v}, {quantile_levels})"]
        if plan.domain == "number":
            asked += [
                f"sum({v})",
                f"count({v}) FILTER (WHERE {v} <> 0)",
                f"sum(abs({v}))",
                f"max(abs({v}), {keep})",
                f"max(abs({v}))",
            ]
        parts += asked
        widths.append(len(asked))
    row = held.query("SELECT " + ", ".join(parts) + " " + source)[0]
    out: List[Dict[str, Any]] = []
    at = 0
    for plan, width in zip(plans, widths, strict=True):
        got = row[at : at + width]
        at += width
        first: Dict[str, Any] = {"count": int(got[0]), "distinct": int(got[1])}
        if plan.domain != "category":
            first["min"], first["max"] = got[2], got[3]
            first["quantiles"] = list(got[4] or [])
        if plan.domain == "number":
            first.update(
                sum=got[5],
                nonzero=int(got[6]),
                abs_sum=got[7],
                largest=tuple(int(x) for x in (got[8] or [])),
                max_abs=got[9],
            )
        out.append(first)
    return out


def _second_pass(
    held: Any,
    plans: Sequence[_Plan],
    firsts: Sequence[Dict[str, Any]],
    levels: Sequence[Fraction],
    fractional_bits: int,
    rule: disclosure.DisclosureRule,
    means: frozenset,
) -> Dict[str, ColumnSummary]:
    keep = disclosure.shape_keeps(rule)
    parts: List[str] = []
    parameters: List[Any] = []
    projection: List[str] = []
    layout: List[Tuple[_Plan, Dict[str, Any], List[Any], bool]] = []
    for plan, first in zip(plans, firsts, strict=True):
        if plan.domain == "number" and first["count"]:
            # Every sum below is at most count * max|m| * 2^b in size: within HUGEINT's range
            # with room for its sign, or the column is measured in Python.
            mean = plan.name in means
            if not sums_fit(
                first["count"], int(first["max_abs"]), plan.scale, fractional_bits, mean
            ):
                continue
        at = len(projection)
        v = f"p{at}"
        projection.append(f"{plan.value} AS {v}")
        ends: List[Any] = []
        if plan.domain != "category" and first["count"]:
            ends = list(dict.fromkeys([first["min"], first["max"], *first["quantiles"]]))
            for end in ends:
                parts.append(f"count(*) FILTER (WHERE {v} = ?)")
                parameters.append(end)
        mean = plan.domain == "number" and plan.name in means and first["count"] > 0
        if mean:
            # BIGINT arithmetic where every product fits it, else HUGEINT (checked above)
            small = int(first["max_abs"]) << fractional_bits < 2**62 and 10**plan.scale < 2**62
            kind = "BIGINT" if small else "HUGEINT"
            unit = f"{10**plan.scale}::{kind}"
            num = f"({plan.value}::{kind} * (1::{kind} << {fractional_bits}))"
            # floor(num / 10^s): DuckDB's // on integers truncates toward zero.
            grid = (
                f"(CASE WHEN {num} >= 0 THEN {num} // {unit} "
                f"ELSE -((-{num} + {unit} - 1) // {unit}) END)"
            )
            e, r = f"e{at}", f"r{at}"
            projection.append(f"{grid} AS {e}")
            parts += [
                f"count({v}) FILTER (WHERE {e} <> 0)",
                f"sum(abs({e}))",
                f"max(abs({e}), {keep})",
                f"sum({e})",
            ]
            if not _grid_keeps_distinct(plan.scale, fractional_bits):
                parts.append(f"count(DISTINCT {e})")
            if plan.scale:
                # a whole number sits on the grid: its residue is 0, and none is formed
                projection.append(f"{num} - {grid} * {unit} AS {r}")
                parts += [
                    f"count({v}) FILTER (WHERE {r} <> 0)",
                    f"count(DISTINCT {r})",
                    f"sum({r})",
                    f"max({r}, {keep})",
                ]
        layout.append((plan, first, ends, mean))
    row: Sequence[Any] = ()
    if parts:
        source = f"FROM (SELECT {', '.join(projection)} FROM fluid_profile_read)"
        row = held.query("SELECT " + ", ".join(parts) + " " + source, parameters)[0]
    summaries: Dict[str, ColumnSummary] = {}
    at = 0
    for plan, first, ends, mean in layout:
        holders = {end: int(row[at + i]) for i, end in enumerate(ends)}
        at += len(ends)
        summary = ColumnSummary(count=first["count"], distinct=first["distinct"])
        if plan.domain == "timestamp":
            summary.count_between = _counter(held, plan.value)
        if plan.domain != "category":
            read = _reader(plan)
            if first["count"]:
                summary.minimum = read(first["min"])
                summary.maximum = read(first["max"])
                # Keyed by the exact level, as the registry keys a quantile.
                summary.quantiles = dict(zip(levels, map(read, first["quantiles"]), strict=True))
            summary.holders = {read(end): count for end, count in holders.items()}
        if plan.domain == "number":
            scale = 10**plan.scale
            summary.total = Fraction(int(first["sum"] or 0), scale)
            summary.shape = disclosure.SumShape(
                contributors=first["nonzero"],
                distinct=first["distinct"],
                total=int(first["abs_sum"] or 0),
                largest=first["largest"],
            )
        if mean:
            nonzero, total, largest, grid_sum = row[at : at + 4]
            at += 4
            if _grid_keeps_distinct(plan.scale, fractional_bits):
                distinct = first["distinct"]
            else:
                distinct = row[at]
                at += 1
            summary.encoded = _shape(nonzero, distinct, total, largest)
            summary.grid_sum = int(grid_sum)
            if plan.scale:
                summary.residues = _shape(*row[at : at + 4])
                at += 4
            else:
                summary.residues = disclosure.SumShape(0, 1, 0, ())
        summaries[plan.name] = summary
    return summaries


def _grid_keeps_distinct(scale: int, fractional_bits: int) -> bool:
    """Whether distinct values ``m / 10^s`` stay distinct on the grid of ``2^-b`` steps.

    Two such values differ by at least ``10^-s``; when that is at least one step, ``2^-b``,
    their grid points ``floor(m * 2^b / 10^s)`` differ too, so the grid holds as many distinct
    points as the column holds distinct values.
    """
    return 10**scale <= 2**fractional_bits


def _counter(held: Any, value: str) -> Callable[[int, int], int]:
    def count_between(low: int, high: int) -> int:
        found = held.query(
            f"SELECT count({value}) FILTER (WHERE {value} >= ? AND {value} < ?) "
            "FROM fluid_profile_read",
            [low, high],
        )
        return int(found[0][0])

    return count_between


def row_count(held: Any) -> int:
    """The records of the held read."""
    (count,) = held.query("SELECT count(*) FROM fluid_profile_read")[0]
    return int(count)


def non_null(held: Any, name: str) -> Optional[int]:
    """The records whose value of column *name* is not null, or ``None`` to count them in
    Python. A null is a null however the column is read, so any column held as it is counts."""
    if held.converts(name) or name not in held.types:
        return None
    try:
        (count,) = held.query(f"SELECT count({held.sql(name)}) FROM fluid_profile_read")[0]
    except Exception:  # noqa: BLE001 - counted in Python instead
        return None
    return int(count)


def number_ends(held: Any, name: str) -> Optional[Tuple[Optional[Fraction], Optional[Fraction]]]:
    """The smallest and largest value of a number column (``(None, None)`` with none), exactly,
    or ``None`` to read the column in Python."""
    if held.converts(name):
        return None
    plan = _plan(held, name, "number")
    if plan is None:
        return None
    try:
        low, high = held.query(
            f"SELECT min({plan.value}), max({plan.value}) FROM fluid_profile_read"
        )[0]
    except Exception:  # noqa: BLE001 - read in Python instead
        return None
    read = _reader(plan)
    return (None, None) if low is None else (read(low), read(high))


def day_counts(held: Any, name: str) -> Optional[Dict[int, int]]:
    """The records of a date or timestamp column on each epoch day, or ``None`` to read it in
    Python (a type or a value DuckDB does not read as the registry does)."""
    return unit_counts(held, name, 86_400_000)


def unit_counts(held: Any, name: str, unit: int) -> Optional[Dict[int, int]]:
    """The records of a date or timestamp column in each ``unit`` milliseconds since the epoch
    (``value // unit``, a floor), or ``None`` to read the column in Python."""
    if held.converts(name):
        return None
    plan = _plan(held, name, "timestamp")
    if plan is None:
        return None
    v = plan.value
    try:
        if _probed(held, [plan]) != [plan]:
            return None
        rows = held.query(
            # floor division: DuckDB's // on integers truncates toward zero
            f"SELECT (CASE WHEN {v} >= 0 THEN {v} // {unit} "
            f"ELSE -((-{v} + {unit - 1}) // {unit}) END) AS slot, count(*) "
            f"FROM fluid_profile_read WHERE {v} IS NOT NULL GROUP BY slot"
        )
    except Exception:  # noqa: BLE001 - read in Python instead
        return None
    return {int(slot): int(count) for slot, count in rows}


def _shape(contributors: Any, distinct: Any, total: Any, largest: Any) -> disclosure.SumShape:
    return disclosure.SumShape(
        int(contributors), int(distinct), int(total or 0), tuple(int(x) for x in largest or ())
    )


def _reader(plan: _Plan) -> Any:
    if plan.domain == "number":
        scale = 10**plan.scale
        return lambda value: Fraction(int(value), scale)
    return int
