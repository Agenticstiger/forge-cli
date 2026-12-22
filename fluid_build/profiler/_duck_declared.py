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

from dataclasses import dataclass
from fractions import Fraction
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from fluid_build.profiler import _duck_measure, sources

__all__ = ["measure_declared"]


def measure_declared(
    held: Any,
    block: Any,
    backend: Any,
    rule: Any = None,
    listed: Optional[Callable[[Any], Any]] = None,
) -> Dict[int, Any]:
    """The statistics of *block* measured over the held read *held*, by their position.

    A position missing from the result is measured from rows, as before. A ``mean/1`` is
    measured here only with the disclosure *rule* its check reads the shapes of its sums for,
    and *listed*, which measures a statistic from rows should anything read its values.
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
    means = None if rule is None or listed is None else _Means(rule, listed)
    try:
        return _measured(held, block, backend, wanted, means)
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


@dataclass(frozen=True)
class _Means:
    """What a ``mean/1`` counted here needs: the disclosure rule whose shapes its check reads, and
    what measures a statistic from rows, should anything read its values."""

    rule: Any
    listed: Callable[[Any], Any]


def _planned(
    held: Any, wanted: Sequence[Tuple[int, Any, Any]]
) -> Tuple[Dict[str, _Column], Dict[str, Any], List[Tuple[int, Any, Any, str]]]:
    """The number and timestamp columns, the category columns, and each statistic DuckDB can read
    its column for, with that column's name."""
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
    return columns, categories, ordered


def _measured(
    held: Any,
    block: Any,
    backend: Any,
    wanted: Sequence[Tuple[int, Any, Any]],
    means: Optional[_Means] = None,
) -> Dict[int, Any]:
    columns, categories, ordered = _planned(held, wanted)
    _first_pass(held, list(columns.values()))
    counted = _counted_levels(held, categories)
    usable = [
        (position, statistic, reading, columns[name])
        for position, statistic, reading, name in ordered
        if reading.domain != "category" and reading.kind != "mean" and columns[name].usable(reading)
    ]
    witnesses = _witnesses(held, usable)
    counts = _counts(held, usable, witnesses)
    found: Dict[int, Any] = {}
    for position, statistic, reading, name in ordered:
        if reading.domain == "category":
            fields = _level_fields(reading, counted.get(name))
        elif not columns[name].usable(reading):
            fields = None
        elif reading.kind == "mean":
            if means is not None:
                mean = _ungrouped_mean(
                    held, block, backend, statistic, reading, columns[name], means
                )
                if mean is not None:
                    found[position] = mean
            continue
        else:
            fields = _fields(reading, columns[name], witnesses, counts, position)
        if fields is not None:
            found[position] = backend.measured_from_counts(block, statistic, fields)
    return found


def _ungrouped_mean(
    held: Any,
    block: Any,
    backend: Any,
    statistic: Any,
    reading: Any,
    column: _Column,
    means: _Means,
) -> Optional[Any]:
    """An ungrouped ``mean/1`` from its column's grid sums, or ``None`` to measure it from rows
    (a column of no record, or sums past 128-bit integers)."""
    source = f"FROM (SELECT 0 AS g, {column.plan.value} AS v FROM fluid_profile_read)"
    found = _mean_groups(held, column, reading, source, means.rule)
    fields = None if found is None else found.get(0)
    if fields is None:
        return None
    return backend.measured_from_counts(block, statistic, fields, partial(means.listed, statistic))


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
    return _duck_measure._is_binary_fraction(level)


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
            listed = _duck_measure.level_list([level for _, level, _ in binary])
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


# ---------------------------------------------------------------------------
# Statistics the profiler groups (cliques, groupBy and linked asks)
# ---------------------------------------------------------------------------

#: The group id of the records in no group (a null grouping value, a child no parent reaches).
_NO_GROUP = -1


def measure_grouped(
    held: Any,
    block: Any,
    statistic: Any,
    backend: Any,
    rule: Any = None,
    listed: Optional[Callable[[], Any]] = None,
    by: Optional[Tuple[Any, Sequence[str]]] = None,
) -> Optional[Any]:
    """*statistic*, which the profiler groups by a held grouping, measured over the held read
    *held*, or ``None`` to measure it from rows. *by* gives, for a statistic the registry groups
    by a column of the block (``groupBy``), that column's held grouping and the group keys.

    Each group is counted as :func:`measure_declared` counts the one group of an ungrouped
    statistic, with the records of every group read together: a group's id is its grouping's SQL
    (:class:`fluid_build.profiler._duck_related.HeldGroup`), ``-1`` for a record in no group,
    measured as the records left out. A statistic is measured here only when every value of its
    column reads without a refusal, so that no group, and no record left out, could refuse one.
    """
    grouping, labels = (
        (getattr(statistic.grouping, "held", None), getattr(statistic.grouping, "keys", ()))
        if by is None
        else by
    )
    reading_of = getattr(backend, "declared_reading", None)
    if grouping is None or reading_of is None or not hasattr(backend, "measured_keyed_from_counts"):
        return None
    if not held.same_records(grouping.held):
        return None
    try:
        reading = reading_of(block, statistic, keyed=True)
        if reading is None or held.converts(statistic.column):
            return None
        if reading.kind == "mean" and (rule is None or listed is None):
            return None
        fields = _grouped_fields(held, statistic, reading, grouping, rule)
        if fields is None:
            return None
        by_label = {label: at for at, label in enumerate(grouping.labels)}
        asked = {by_label.get(label) for label in labels}
        if None in asked or any(at not in asked for at in fields if at != _NO_GROUP):
            return None  # a group the statistic does not list: measured from rows
        groups = [(label, fields.get(by_label[label])) for label in labels]
        return backend.measured_keyed_from_counts(
            block, statistic, groups, fields.get(_NO_GROUP), listed
        )
    except Exception:  # noqa: BLE001 - anything DuckDB cannot answer is measured from rows
        return None


def _grouped_fields(
    held: Any, statistic: Any, reading: Any, grouping: Any, rule: Any = None
) -> Optional[Dict[int, Dict[str, Any]]]:
    """Each group's quantities by group id (only groups with a record), or ``None``."""
    plan = _duck_measure._plan(held, statistic.column, reading.domain)
    if plan is None:
        return None
    g = f"coalesce({grouping.index}, {_NO_GROUP})"
    if reading.domain == "category":
        return _grouped_levels(held, plan, reading, g, grouping.joins)
    column = _Column(plan)
    _first_pass(held, [column])
    if not column.usable(reading):
        return None
    source = f"FROM (SELECT {g} AS g, {plan.value} AS v FROM fluid_profile_read{grouping.joins})"
    bits = reading.fractional_bits
    if reading.kind == "mean":
        return _mean_groups(held, column, reading, source, rule)
    if reading.kind == "marginalHistogram":
        inner = [column.threshold(edge, bits) for edge in reading.edges[1:-1]]
        if any(abs(threshold) >= _duck_measure._SAFE for threshold in inner):
            return None  # a threshold past 128-bit integers: measured from rows
        rows = held.query(
            f"SELECT g, {_binned('v', inner, 0, len(inner))} AS cell, count(*) {source} "
            "WHERE v IS NOT NULL GROUP BY g, cell"
        )
        cells: Dict[int, List[int]] = {}
        for group, cell, count in rows:
            cells.setdefault(int(group), [0] * (len(reading.edges) - 1))[int(cell)] += int(count)
        return {group: {"k": sum(each), "bin_counts": tuple(each)} for group, each in cells.items()}
    if reading.kind != "quantile" or reading.level is None:
        return None
    return _grouped_quantiles(held, column, reading, source)


def _grouped_levels(
    held: Any, plan: Any, reading: Any, g: str, joins: str
) -> Optional[Dict[int, Dict[str, Any]]]:
    if plan.probe is not None:
        (fired,) = held.query(
            f"SELECT coalesce(bool_or({plan.probe}), false) FROM fluid_profile_read"
        )[0]
        if fired:
            return None
    (nulls,) = held.query(f"SELECT count(*) - count({plan.value}) FROM fluid_profile_read")[0]
    if reading.refuse_null and nulls:
        return None
    rows = held.query(
        f"SELECT {g} AS g, {plan.value} AS v, count(*) FROM fluid_profile_read{joins} "
        f"WHERE {plan.value} IS NOT NULL GROUP BY g, v"
    )
    slots = {level: slot for slot, level in enumerate(reading.levels)}
    cells: Dict[int, List[int]] = {}
    for group, value, count in rows:
        spelled = ("true" if value else "false") if isinstance(value, bool) else str(value)
        if spelled not in slots:
            return None  # a value outside the declared levels is refused, naming its record
        cells.setdefault(int(group), [0] * len(slots))[slots[spelled]] += int(count)
    return {group: {"k": sum(each), "level_counts": tuple(each)} for group, each in cells.items()}


def _grouped_quantiles(
    held: Any, column: _Column, reading: Any, source: str
) -> Optional[Dict[int, Dict[str, Any]]]:
    """Each group's quantile: its witness, the grid point of the ``ceil(level * k)``-th value of
    the group, and the group's records below it, at or below it, and below and through its bin."""
    if not _is_binary_fraction(reading.level):
        return None
    bits = reading.fractional_bits
    listed = _duck_measure.level_list([reading.level])
    rows = held.query(
        f"SELECT g, count(v), quantile_disc(v, {listed}) {source} WHERE v IS NOT NULL GROUP BY g"
    )
    found: Dict[int, Dict[str, Any]] = {}
    thresholds: List[List[Optional[int]]] = [[], [], [], [], []]
    for group, k, (value,) in rows:
        witness = column.grid(int(value), bits)
        index = _bin_index(witness, reading.edges) if reading.binned else 0
        through = (
            column.threshold(reading.edges[index + 1], bits)
            if reading.binned and index != len(reading.edges) - 2
            else None
        )
        below_bin = column.threshold(reading.edges[index], bits) if reading.binned else 0
        for at, threshold in enumerate(
            (column.threshold(witness, bits), column.threshold(witness + 1, bits), below_bin)
        ):
            thresholds[at].append(threshold)
        thresholds[3].append(through)
        thresholds[4].append(int(group))
        found[int(group)] = {"k": int(k), "quantile_witness": witness, "_bin": index}
    if not found:
        return found
    if any(
        threshold is not None and abs(threshold) >= _duck_measure._SAFE
        for listed_ in thresholds[:4]
        for threshold in listed_
    ):
        return None
    moved = sources.hold_rows(
        held, ["HUGEINT", "HUGEINT", "HUGEINT", "HUGEINT", "INTEGER"], thresholds
    )
    counted = held.query(
        f"SELECT s.g, count(*) FILTER (WHERE s.v < {moved}.m0), "
        f"count(*) FILTER (WHERE s.v < {moved}.m1), count(*) FILTER (WHERE s.v < {moved}.m2), "
        f"count(*) FILTER (WHERE s.v < {moved}.m3) "
        f"FROM (SELECT * {source} WHERE v IS NOT NULL) s JOIN {moved} ON {moved}.m4 = s.g "
        "GROUP BY s.g"
    )
    for group, below, at_or_below, bin_below, bin_through in counted:
        fields = found[int(group)]
        index = fields.pop("_bin")
        fields.update(quantile_below=int(below), quantile_at_or_below=int(at_or_below))
        if reading.binned:
            last = index == len(reading.edges) - 2
            fields.update(
                quantile_bin=index,
                bin_below=int(bin_below),
                bin_through=fields["k"] if last else int(bin_through),
            )
    return found


def _mean_groups(
    held: Any, column: _Column, reading: Any, source: str, rule: Any
) -> Optional[Dict[int, Dict[str, Any]]]:
    """Each group's ``mean/1``: ``k``, ``Sx`` (the sum of its values' grid points) and the shapes
    of the sums its check reads, of the values, the grid points and the residues, or ``None``.

    As :func:`fluid_build.profiler._duck_measure.summarise` forms them for a column's
    ``mean/1``: a value ``m / 10^s`` lies at ``e = floor(m * 2^b / 10^s)`` and leaves the residue
    ``m * 2^b - e * 10^s``, all exact integers; a column whose sums could leave DuckDB's 128-bit
    integers (``count * max|m| * 2^b``) is measured from rows.
    """
    from fluid_build.profiler import disclosure

    bits = reading.fractional_bits
    largest = max(abs(column.low or 0), abs(column.high or 0))
    if (column.count * largest) << bits >= _duck_measure._SAFE or 10**column.plan.scale >= (
        _duck_measure._SAFE
    ):
        return None
    keep = disclosure.shape_keeps(rule)
    unit = f"{10**column.plan.scale}::HUGEINT"
    num = f"(v::HUGEINT * (1::HUGEINT << {bits}))"
    grid = (
        f"(CASE WHEN {num} >= 0 THEN {num} // {unit} "
        f"ELSE -((-{num} + {unit} - 1) // {unit}) END)"
    )
    rows = held.query(
        "SELECT g, count(v), sum(e), "
        f"count(v) FILTER (WHERE v <> 0), count(DISTINCT v), sum(abs(v)), max(abs(v), {keep}), "
        f"count(v) FILTER (WHERE e <> 0), count(DISTINCT e), sum(abs(e)), max(abs(e), {keep}), "
        f"count(v) FILTER (WHERE r <> 0), count(DISTINCT r), sum(r), max(r, {keep}) "
        f"FROM (SELECT g, v, {grid} AS e, {num} - {grid} * {unit} AS r "
        f"FROM (SELECT * {source}) WHERE v IS NOT NULL) GROUP BY g"
    )
    found: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        group, k, sum_x = row[0], int(row[1]), int(row[2])
        shapes = tuple(
            _duck_measure._shape(*row[at : at + 4]) for at in (3, 7, 11)
        )  # values, grid points, residues
        found[int(group)] = {"k": k, "sum_x": sum_x, "sums": shapes}
    return found
