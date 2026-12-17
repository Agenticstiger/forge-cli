# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table's declared histograms and quantiles, measured where its records are held: DuckDB.

A fidelity block's ungrouped marginal histogram, quantile (``quantile/1`` and ``quantile/2``) and
level histogram read one column: a number or a timestamp placed on the block's grid, or a
category counted at the block's levels. Each is a handful of counts and one order statistic over
those grid points, so it is counted here with aggregate queries instead of from one Python
mapping per record, and handed to the registry to spell
(:meth:`fluid_build.profiler._stats.StatisticsBackend.measured_from_counts`).

The registry places a number ``x = m / 10^s`` at ``g = floor(m * 2^b / 10^s)`` and a timestamp
of ``m`` milliseconds at ``m * 2^b`` (``s = 0``). That map never decreases, so no grid point is
formed in SQL: the ``j``-th smallest grid point is the grid point of the ``j``-th smallest value,
and ``g < E`` holds exactly when ``m < ceil(E * 10^s / 2^b)``, a threshold computed here in
exact integers. A statistic is measured here only when the reading cannot refuse a record: every
value lies in the declared range, no null meets a block that refuses nulls, every category is one
of the levels. Any other is left to the registry, which refuses it as before, naming the record.
A quantile's witness is the ``ceil(level * k)``-th smallest (``quantile_disc`` at a level
``k / 2^j``, an ordered offset otherwise).
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fluid_build.profiler import _duck_measure

__all__ = ["measure_declared"]


def measure_declared(held: Any, block: Any, backend: Any) -> Dict[int, Any]:
    """The statistics of *block* measured over the held read *held*, by their position.

    A position missing from the result is measured from rows, as before.
    """
    reading_of = getattr(backend, "declared_reading", None)
    if reading_of is None:
        return {}
    wanted: List[Tuple[int, Any, Any]] = []
    for position, statistic in enumerate(block.statistics):
        try:
            reading = reading_of(block, statistic)
        except Exception:  # noqa: BLE001 - a statistic the seam cannot read is measured from rows
            reading = None
        if reading is not None:
            wanted.append((position, statistic, reading))
    if not wanted:
        return {}
    try:
        return _measured(held, block, backend, wanted)
    except Exception:  # noqa: BLE001 - anything DuckDB cannot answer is measured from rows
        return {}


class _Column:
    """One number or timestamp column: its value as SQL and what its first pass found."""

    def __init__(self, plan: Any) -> None:
        self.plan = plan
        self.count = 0
        self.nulls = 0
        self.low: Optional[int] = None  # the smallest and largest m
        self.high: Optional[int] = None
        self.outside = True  # a value DuckDB does not read as the registry does

    def grid(self, m: int, bits: int) -> int:
        """The grid point of the value ``m / 10^s``: ``floor(m * 2^b / 10^s)``."""
        return (m << bits) // 10**self.plan.scale

    def threshold(self, edge: int, bits: int) -> int:
        """The least ``t`` with ``grid(m) < edge`` exactly when ``m < t``."""
        return -((-edge * 10**self.plan.scale) >> bits)

    def usable(self, reading: Any) -> bool:
        """Whether the registry reads every record of the column without a refusal."""
        if self.outside or not self.count or self.low is None or self.high is None:
            return False
        if reading.refuse_null and self.nulls:
            return False
        unit = 10**self.plan.scale
        if reading.lo is not None and Fraction(self.low, unit) < reading.lo:
            return False
        return not (reading.hi is not None and Fraction(self.high, unit) > reading.hi)


def _measured(
    held: Any, block: Any, backend: Any, wanted: Sequence[Tuple[int, Any, Any]]
) -> Dict[int, Any]:
    columns: Dict[str, _Column] = {}
    categories: Dict[str, Any] = {}
    ordered: List[Tuple[int, Any, Any, str]] = []
    for position, statistic, reading in wanted:
        name = statistic.column
        if held.converts(name):
            continue
        plan = _duck_measure._plan(held, name, reading.domain)
        if plan is None:
            continue
        if reading.domain == "category":
            categories[name] = plan
        elif name not in columns:
            columns[name] = _Column(plan)
        ordered.append((position, statistic, reading, name))
    _first_pass(held, list(columns.values()))
    counted = _counted_levels(held, categories)
    usable = [
        (position, statistic, reading, columns[name])
        for position, statistic, reading, name in ordered
        if reading.domain != "category" and columns[name].usable(reading)
    ]
    witnesses = _witnesses(held, usable)
    counts = _counts(held, usable, witnesses)
    found: Dict[int, Any] = {}
    for position, statistic, reading, name in ordered:
        if reading.domain == "category":
            fields = _level_fields(reading, counted.get(name))
        elif columns[name].usable(reading):
            fields = _fields(reading, columns[name], witnesses, counts, position)
        else:
            fields = None
        if fields is not None:
            found[position] = backend.measured_from_counts(block, statistic, fields)
    return found


def _first_pass(held: Any, columns: Sequence[_Column]) -> None:
    """Each column's count, nulls and smallest and largest value, and whether its probe fires."""
    if not columns:
        return
    plans = [column.plan for column in columns]
    source, names = _duck_measure.projected(plans)
    probes = [plan.probe for plan in plans]
    parts: List[str] = []
    for v in names:
        parts += [f"count({v})", f"count(*) - count({v})", f"min({v})", f"max({v})"]
    flags = [
        f"coalesce(bool_or({probe}), false)" for probe in probes if probe is not None
    ]  # the probes read the held columns, so they run over the held table
    row = held.query("SELECT " + ", ".join(parts) + " " + source)[0]
    fired = (
        held.query("SELECT " + ", ".join(flags) + " FROM fluid_profile_read")[0] if flags else ()
    )
    fires = iter(fired)
    for at, column in enumerate(columns):
        count, nulls, low, high = row[at * 4 : at * 4 + 4]
        column.count, column.nulls = int(count), int(nulls)
        if count:
            column.low, column.high = int(low), int(high)
        column.outside = bool(next(fires)) if column.plan.probe is not None else False


def _counted_levels(held: Any, categories: Dict[str, Any]) -> Dict[str, Tuple[Dict[str, int], int]]:
    """For each category column: records per value as the registry names it, and nulls."""
    counted: Dict[str, Tuple[Dict[str, int], int]] = {}
    for name, plan in categories.items():
        probe = plan.probe or "false"
        rows = held.query(
            f"SELECT {plan.value}, count(*), coalesce(bool_or({probe}), false) "
            f"FROM fluid_profile_read GROUP BY 1"
        )
        if any(flag for _, _, flag in rows):
            continue
        by_name: Dict[str, int] = {}
        nulls = 0
        for value, count, _ in rows:
            if value is None:
                nulls += int(count)
                continue
            # as the registry reads a category: a boolean as its word, a whole number as its text
            spelled = ("true" if value else "false") if isinstance(value, bool) else str(value)
            by_name[spelled] = by_name.get(spelled, 0) + int(count)
        counted[name] = (by_name, nulls)
    return counted


def _is_binary_fraction(level: Fraction) -> bool:
    return 0 <= level <= 1 and level.denominator & (level.denominator - 1) == 0


def _index(count: int, level: Fraction) -> int:
    """The 1-based order-statistic index ``ceil(level * count)``, clamped to ``[1, count]``."""
    return min(max(-((-level.numerator * count) // level.denominator), 1), count)


def _witnesses(held: Any, usable: Sequence[Tuple[int, Any, Any, _Column]]) -> Dict[int, int]:
    """Each quantile's witness: the grid point of its column's ``ceil(level * k)``-th value."""
    witnesses: Dict[int, int] = {}
    asked: Dict[str, List[Tuple[int, Fraction, int]]] = {}
    columns: Dict[str, _Column] = {}
    for position, _, reading, column in usable:
        if reading.kind == "quantile" and reading.level is not None:
            asked.setdefault(column.plan.name, []).append(
                (position, reading.level, reading.fractional_bits)
            )
            columns[column.plan.name] = column
    for name, levels in asked.items():
        column = columns[name]
        source, (v,) = _duck_measure.projected([column.plan])
        binary = [each for each in levels if _is_binary_fraction(each[1])]
        if binary:
            listed = "[" + ", ".join(str(float(level)) for _, level, _ in binary) + "]"
            (found,) = held.query(f"SELECT quantile_disc({v}, {listed}) {source}")[0]
            for (position, _, bits), value in zip(binary, found, strict=True):
                witnesses[position] = column.grid(int(value), bits)
        for position, level, bits in levels:
            if _is_binary_fraction(level):
                continue
            offset = _index(column.count, level) - 1
            (value,) = held.query(
                f"SELECT {v} {source} WHERE {v} IS NOT NULL ORDER BY {v} LIMIT 1 OFFSET {offset}"
            )[0]
            witnesses[position] = column.grid(int(value), bits)
    return witnesses


def _counts(
    held: Any, usable: Sequence[Tuple[int, Any, Any, _Column]], witnesses: Dict[int, int]
) -> Dict[Tuple[int, str, int], int]:
    """The records below each grid point the statistics read, in one query over the values."""
    plans: Dict[str, Any] = {}
    asked: List[Tuple[Tuple[int, str, int], str, int]] = []  # key, column, threshold on m
    for position, _, reading, column in usable:
        name, bits = column.plan.name, reading.fractional_bits
        plans.setdefault(name, column.plan)
        if reading.kind == "marginalHistogram":
            for at, edge in enumerate(reading.edges[1:-1], start=1):
                asked.append(((position, "below-edge", at), name, column.threshold(edge, bits)))
        elif reading.kind == "quantile" and position in witnesses:
            witness = witnesses[position]
            asked.append(((position, "below", 0), name, column.threshold(witness, bits)))
            asked.append(((position, "at-or-below", 0), name, column.threshold(witness + 1, bits)))
            if reading.binned:
                index = _bin_index(witness, reading.edges)
                edge = reading.edges[index]
                asked.append(((position, "bin-below", index), name, column.threshold(edge, bits)))
                if index != len(reading.edges) - 2:
                    edge = reading.edges[index + 1]
                    key = (position, "bin-through", index)
                    asked.append((key, name, column.threshold(edge, bits)))
    if not asked:
        return {}
    # Each column's values binned once by the thresholds asked of it: a value's bin is how many
    # thresholds lie at or below it, found by a binary search written as nested CASEs, so one
    # scan counts every threshold of the column.
    by_column: Dict[str, List[int]] = {}
    for _, name, threshold in asked:
        by_column.setdefault(name, []).append(threshold)
    below: Dict[Tuple[str, int], int] = {}
    for name, thresholds in by_column.items():
        ordered = sorted(set(thresholds))
        source, (v,) = _duck_measure.projected([plans[name]])
        rows = held.query(
            f"SELECT {_binned(v, ordered, 0, len(ordered))} AS bin, count(*) {source} "
            f"WHERE {v} IS NOT NULL GROUP BY bin"
        )
        per_bin = [0] * (len(ordered) + 1)
        for bin_, count in rows:
            per_bin[int(bin_)] += int(count)
        running = 0
        for at, threshold in enumerate(ordered):
            running += per_bin[at]
            below[(name, threshold)] = running
    return {key: below[(name, threshold)] for key, name, threshold in asked}


def _binned(v: str, thresholds: Sequence[int], low: int, high: int) -> str:
    """SQL for how many of the sorted *thresholds* lie at or below *v*, searching low..high."""
    if low == high:
        return str(low)
    middle = (low + high) // 2
    return (
        f"CASE WHEN {v} < {thresholds[middle]} THEN {_binned(v, thresholds, low, middle)} "
        f"ELSE {_binned(v, thresholds, middle + 1, high)} END"
    )


def _bin_index(units: int, edges: Sequence[int]) -> int:
    """The bin a grid point falls in: half-open bins, the last closed at the top."""
    last = len(edges) - 2
    for index in range(last + 1):
        if units < edges[index + 1]:
            return index
    return last


def _level_fields(
    reading: Any, found: Optional[Tuple[Dict[str, int], int]]
) -> Optional[Dict[str, Any]]:
    """A level histogram's group quantities, or ``None`` to measure it from rows."""
    if found is None:
        return None
    by_name, nulls = found
    if reading.refuse_null and nulls:
        return None
    slots = {level: slot for slot, level in enumerate(reading.levels)}
    if any(name not in slots for name in by_name):
        return None  # a value outside the declared levels is refused, naming its record
    cells = [0] * len(slots)
    for name, count in by_name.items():
        cells[slots[name]] += count
    k = sum(cells)
    if not k:
        return None
    return {"k": k, "level_counts": tuple(cells)}


def _fields(
    reading: Any,
    column: _Column,
    witnesses: Dict[int, int],
    counts: Dict[Tuple[int, str, int], int],
    position: int,
) -> Optional[Dict[str, Any]]:
    """A histogram's or a quantile's group quantities, or ``None`` to measure it from rows."""
    k = column.count
    if reading.kind == "marginalHistogram":
        inner = len(reading.edges) - 2
        below = [0, *(counts[(position, "below-edge", at)] for at in range(1, inner + 1)), k]
        cells = tuple(below[at + 1] - below[at] for at in range(len(reading.edges) - 1))
        return {"k": k, "bin_counts": cells}
    witness = witnesses.get(position)
    if witness is None:
        return None
    fields: Dict[str, Any] = {
        "k": k,
        "quantile_witness": witness,
        "quantile_below": counts[(position, "below", 0)],
        "quantile_at_or_below": counts[(position, "at-or-below", 0)],
    }
    if reading.binned:
        index = _bin_index(witness, reading.edges)
        last = index == len(reading.edges) - 2
        fields.update(
            quantile_bin=index,
            bin_below=counts[(position, "bin-below", index)],
            bin_through=k if last else counts[(position, "bin-through", index)],
        )
    return fields
