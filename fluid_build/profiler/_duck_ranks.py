# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column pair's rank correlations, counted where its records are held: in DuckDB.

``kendallTau/1`` and ``spearmanRho/1`` (:mod:`fluid_build.profiler.ranks`) read each record whose
two values are known, both floored onto the profile's grid. Both depend on the grid points only
through their order and their ties, so they are formed from the pair's cells: each distinct pair
of grid points with the records that hold it, counted in one ``GROUP BY`` over the held read
instead of bringing every value into Python. From the cells:

- ``S``, the sum over every pair of records of ``sign(x_i - x_j) * sign(y_i - y_j)``, is the
  Fenwick walk of :func:`flux_stats.rank_correlation.kendall_s`, taken over the cells, each
  weighted by its records: a pair of records in one cell, or with one ``x``, adds zero;
- ``A4`` is the sum over the records of ``(2 R_x - (n + 1)) (2 R_y - (n + 1))``, the mid-ranks'
  doubled centred values, and a record's mid-rank is its value's: ``2 R - (n + 1)`` is
  ``2 b + t - n`` for a value that ``t`` records hold and ``b`` records lie below.

A column is read in DuckDB only where its grid points are exact (the types and probes of
:func:`fluid_build.profiler._duck_measure._plan`): a whole number, a ``DECIMAL``, or a date or a
timestamp in whole milliseconds. Its value stands for its grid point wherever the grid keeps
distinct values distinct (a whole number, a date, a decimal whose step is at least the grid's);
otherwise the grid point ``floor(m * 2^b / 10^s)`` is formed in exact integers, and a column whose
products could leave DuckDB's 128-bit integers is read in Python. Any other pair, or any failure,
is formed from the values in Python, as before. The SQL names held columns by their held aliases
and holds only integers this module forms; no text from a contract or a record enters it.

Weighted Kendall with ties follows Vigna, "A Weighted Correlation Index for Rankings with Ties"
(arXiv:1404.3325); the push-down of a rank pass into one aggregate follows ibis-profiling.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from fluid_build.profiler import _duck_measure

__all__ = ["kendall_s_cells", "pair_cells", "spearman_a4_cells"]

#: A pair's cells: ``(x, y, records)``, each distinct pair of grid points once.
Cell = Tuple[int, int, int]


def pair_cells(
    held: Any, first: str, second: str, domains: Dict[str, str], fractional_bits: int
) -> Optional[List[Cell]]:
    """The cells of the column pair (*first*, *second*) of the held read *held*, or ``None`` to
    form the pair in Python. *domains* are the domains the profile reads the columns in."""
    plans = []
    for name in (first, second):
        if held.converts(name):
            return None
        plan = _duck_measure._plan(held, name, domains[name])
        if plan is None or plan.domain not in ("number", "timestamp"):
            return None
        plans.append(plan)
    try:
        return _cells(held, plans, fractional_bits)
    except Exception:  # noqa: BLE001 - anything DuckDB cannot answer is formed in Python
        return None


def _cells(held: Any, plans: Sequence[Any], fractional_bits: int) -> Optional[List[Cell]]:
    values = [f"{plan.value} AS v{at}" for at, plan in enumerate(plans)]
    probed = [at for at, plan in enumerate(plans) if plan.probe]
    flags = [f"({plans[at].probe}) AS f{at}" for at in probed]
    source = f"FROM (SELECT {', '.join([*values, *flags])} FROM fluid_profile_read)"
    both = "v0 IS NOT NULL AND v1 IS NOT NULL"
    asked = [f"max(abs(v{at})) FILTER (WHERE {both})" for at in range(2)]
    # Every value of each column is read as the registry reads it, a probe over all of them.
    asked += [f"coalesce(bool_or(f{at}), false)" for at in probed]
    row = held.query("SELECT " + ", ".join(asked) + " " + source)[0]
    if any(row[2:]):
        return None  # a value DuckDB does not read as the registry does
    points = []
    for at, (plan, largest) in enumerate(zip(plans, row[:2], strict=True)):
        point = _point(plan, f"v{at}", int(largest or 0), fractional_bits)
        if point is None:
            return None
        points.append(point)
    rows = held.query(
        f"SELECT {points[0]} AS gx, {points[1]} AS gy, count(*) {source} WHERE {both} "
        "GROUP BY gx, gy ORDER BY gx, gy"
    )
    return [(int(gx), int(gy), int(count)) for gx, gy, count in rows]


def _point(plan: Any, v: str, largest: int, fractional_bits: int) -> Optional[str]:
    """SQL for the grid point of the value *v*, or one in the same order with the same ties.

    ``None`` when the grid point could leave DuckDB's 128-bit integers.
    """
    if plan.domain == "timestamp" or not plan.scale:
        return v  # m * 2^b keeps the order and the ties of m
    if 10**plan.scale <= 2**fractional_bits:
        return v  # distinct values stay distinct on the grid (_grid_keeps_distinct)
    if largest << fractional_bits >= _duck_measure._SAFE:
        return None
    unit = f"{10**plan.scale}::HUGEINT"
    num = f"({v}::HUGEINT * (1::HUGEINT << {fractional_bits}))"
    # floor(num / 10^s): DuckDB's // on integers truncates toward zero
    return (
        f"(CASE WHEN {num} >= 0 THEN {num} // {unit} ELSE -((-{num} + {unit} - 1) // {unit}) END)"
    )


def kendall_s_cells(cells: Sequence[Cell]) -> int:
    """``S`` over the records the *cells* hold, each cell ``(x, y, records)``, exactly.

    The walk of :func:`flux_stats.rank_correlation.kendall_s`: the cells in groups of equal ``x``,
    each compared with every record of a smaller ``x`` through a Fenwick tree over the ranks of
    ``y``, a cell counting as many times as it has records.
    """
    ranks = {value: at for at, value in enumerate(sorted({y for _, y, _ in cells}), 1)}
    size = len(ranks)
    tree = [0] * (size + 1)

    def prefix(position: int) -> int:
        total = 0
        while position > 0:
            total += tree[position]
            position -= position & -position
        return total

    ordered = sorted(cells)
    total = seen = start = 0
    while start < len(ordered):
        stop = start
        while stop < len(ordered) and ordered[stop][0] == ordered[start][0]:
            stop += 1
        for _, y, count in ordered[start:stop]:
            rank = ranks[y]
            below = prefix(rank - 1)
            above = seen - prefix(rank)
            total += count * (below - above)
        for _, y, count in ordered[start:stop]:
            position = ranks[y]
            while position <= size:
                tree[position] += count
                position += position & -position
            seen += count
        start = stop
    return total


def _doubled_centred(counts: Dict[int, int], n: int) -> Dict[int, int]:
    """``2 R - (n + 1)`` of each value, ``R`` its mid-rank, from the records each value holds."""
    found: Dict[int, int] = {}
    below = 0
    for value in sorted(counts):
        held = counts[value]
        found[value] = 2 * below + held - n
        below += held
    return found


def spearman_a4_cells(cells: Sequence[Cell]) -> int:
    """``A4`` over the records the *cells* hold, each cell ``(x, y, records)``, exactly."""
    n = sum(count for _, _, count in cells)
    xs: Dict[int, int] = {}
    ys: Dict[int, int] = {}
    for x, y, count in cells:
        xs[x] = xs.get(x, 0) + count
        ys[y] = ys.get(y, 0) + count
    dx, dy = _doubled_centred(xs, n), _doubled_centred(ys, n)
    return sum(count * dx[x] * dy[y] for x, y, count in cells)
