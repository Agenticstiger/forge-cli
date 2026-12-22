# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Groupings and children per parent, counted where the records are held: in DuckDB.

A request's groupings (:mod:`fluid_build.profiler.grouped`) place each row of a table in a group:
the level of a category column, the bin of a number or a timestamp column, or the group of the
parent row a child row's key reaches. A relationship's children per parent counts, for each
parent row, the child rows whose key equals its own. In Python each is a pass over every row,
with every value read by the registry. For a read held in DuckDB
(:class:`fluid_build.profiler.sources.HeldColumns`) each is SQL over the held table instead:

- a :class:`HeldGroup` is the SQL of each row's group, as an index into its labels (the group
  keys, which the contract fixes), with the joins it needs; a row in no group has none;
- a link joins the child's rows to a relation formed in the parent's read, each parent key with
  the one group its rows agree on (none when they disagree), and moved into the child's read
  (:meth:`HeldColumns.hold_rows`);
- children per parent joins the parent's rows to the child rows counted per key, moved the same
  way, and counts the parents of each group in each bin.

A grouping or a count is formed here only where its values read in DuckDB exactly as the registry
reads them (:func:`fluid_build.profiler._duck_measure._plan`), every category value is a declared
level, and two keys are equal in DuckDB exactly when the registry reads them equal: the same
domain, the same scale, the same kind of category. Anything else, or any failure, is formed in
Python as before, where a refusal names its record. The SQL holds the held aliases, integers this
module forms and names of relations it holds; a value from a record or a contract enters only as a
bound parameter.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, overload

from fluid_build.profiler import _duck_declared, _duck_measure

__all__ = [
    "Children",
    "HeldGroup",
    "bin_group",
    "children",
    "exact_keys",
    "level_group",
    "link_group",
]

_TABLE = "fluid_profile_read"


@dataclass(frozen=True)
class HeldGroup:
    """Each row's group in a held read, as SQL.

    ``index`` is SQL for the position of each row's group in ``labels``, ``NULL`` for a row in no
    group, over ``FROM fluid_profile_read`` followed by ``joins``.
    """

    held: Any
    index: str
    labels: Tuple[str, ...]
    joins: str = ""

    def present(self) -> List[str]:
        """The labels of the groups some row is in."""
        rows = self.held.query(
            f"SELECT DISTINCT {self.index} AS slot FROM {_TABLE}{self.joins} "
            "WHERE slot IS NOT NULL"
        )
        return [self.labels[int(slot)] for (slot,) in rows]

    def assigned(self) -> "Assigned":
        """Each row's group key, or ``None``, in the read's order, brought into Python when asked."""
        return Assigned(self)


class Assigned(Sequence[Optional[str]]):
    """The group key of each row of a :class:`HeldGroup`, fetched the first time one is asked."""

    def __init__(self, group: HeldGroup) -> None:
        self._group = group
        self._keys: Optional[Tuple[Optional[str], ...]] = None

    def _fetched(self) -> Tuple[Optional[str], ...]:
        if self._keys is None:
            group = self._group
            rows = group.held.query(
                f"SELECT {group.index} FROM {_TABLE}{group.joins} ORDER BY {_TABLE}.rowid"
            )
            labels = group.labels
            self._keys = tuple(None if at is None else labels[int(at)] for (at,) in rows)
        return self._keys

    @overload
    def __getitem__(self, at: int) -> Optional[str]: ...

    @overload
    def __getitem__(self, at: slice) -> Sequence[Optional[str]]: ...

    def __getitem__(self, at: Any) -> Any:
        return self._fetched()[at]

    def __iter__(self) -> Iterator[Optional[str]]:
        return iter(self._fetched())

    def __len__(self) -> int:
        return len(self._fetched())


# ---------------------------------------------------------------------------
# Groupings
# ---------------------------------------------------------------------------


def _usable(held: Any, name: str, domain: str) -> Optional[Any]:
    """The plan of column *name* read in *domain*, if every value reads exactly in DuckDB."""
    if held.converts(name):
        return None
    plan = _duck_measure._plan(held, name, domain)
    if plan is None:
        return None
    if plan.probe is not None:
        (fired,) = held.query(f"SELECT coalesce(bool_or({plan.probe}), false) FROM {_TABLE}")[0]
        if fired:
            return None
    return plan


def _spelled(value: Any) -> str:
    """A category value as the registry names it: a boolean as its word, a number as its text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _category_type(held: Any, name: str) -> str:
    """The type a category column's values are moved as: text, a boolean or a whole number."""
    held_type = held.types[name]
    if held_type == "VARCHAR":
        return "VARCHAR"
    if held_type == "BOOLEAN":
        return "BOOLEAN"
    return "HUGEINT"


def level_group(held: Any, name: str, domain: str, levels: Sequence[str]) -> Optional[HeldGroup]:
    """Each row's level of the category column *name*, the groups *levels* sorted, or ``None``.

    ``None`` too when a value is none of *levels*: the grouping is then formed in Python, which
    refuses the record.
    """
    if domain != "category":
        return None
    try:
        plan = _usable(held, name, domain)
        if plan is None:
            return None
        labels = tuple(sorted(levels))
        slots = {level: at for at, level in enumerate(labels)}
        present = [
            value
            for (value,) in held.query(
                f"SELECT DISTINCT {plan.value} FROM {_TABLE} WHERE {plan.value} IS NOT NULL"
            )
        ]
        if any(_spelled(value) not in slots for value in present):
            return None
        moved = held.hold_rows(
            [_category_type(held, name), "INTEGER"],
            [present, [slots[_spelled(value)] for value in present]],
        )
    except Exception:  # noqa: BLE001 - anything DuckDB cannot answer is formed in Python
        return None
    joins = f" LEFT JOIN {moved} ON {moved}.m0 = {plan.value}"
    return HeldGroup(held, f"{moved}.m1", labels, joins)


def bin_group(
    held: Any, name: str, domain: str, bins: Sequence[str], fractional_bits: int
) -> Optional[HeldGroup]:
    """Each row's bin of the number or timestamp column *name*, keyed by its lower edge.

    The bin is the registry's (:meth:`StatisticsBackend.bin_cells`): how many of the inner edges,
    on the grid, lie at or below the value's grid point. A grid point ``floor(m * 2^b / 10^s)``
    reaches an edge ``E`` exactly when ``m`` reaches ``ceil(E * 10^s / 2^b)``, so the edges become
    thresholds on the held value, and no grid point is formed in SQL.
    """
    if domain not in ("number", "timestamp"):
        return None
    try:
        plan = _usable(held, name, domain)
        if plan is None:
            return None
        column = _duck_declared._Column(plan)
        inner = []
        for edge in bins[1:-1]:
            exact = Fraction(edge)
            units = (exact.numerator << fractional_bits) // exact.denominator
            inner.append(column.threshold(units, fractional_bits))
        if any(abs(threshold) >= _duck_measure._SAFE for threshold in inner):
            return None
    except Exception:  # noqa: BLE001 - formed in Python
        return None
    index = _duck_declared._binned(plan.value, inner, 0, len(inner))
    labels = tuple(bins)
    return HeldGroup(held, f"(CASE WHEN {plan.value} IS NULL THEN NULL ELSE {index} END)", labels)


def _key_plans(
    held: Any, names: Sequence[str], domains: Mapping[str, str]
) -> Optional[List[Tuple[Any, str]]]:
    """Each key part's plan and the type it is moved as, or ``None`` to read the keys in Python."""
    found: List[Tuple[Any, str]] = []
    for name in names:
        domain = domains.get(name)
        if domain is None:
            return None
        plan = _usable(held, name, domain)
        if plan is None:
            return None
        if domain == "category":
            moved = _category_type(held, name)
        elif domain == "number":
            moved = "HUGEINT"
        else:
            moved = "BIGINT"
        found.append((plan, moved))
    return found


def exact_keys(held: Any, names: Sequence[str], plan: Any) -> bool:
    """Whether each key part over *names* of the read *held* (a table read by *plan*, its
    :class:`~fluid_build.profiler.runner.ExposePlan`) reads in DuckDB exactly as the registry
    reads it, so that the registry can refuse none of them."""
    from fluid_build.profiler import sources

    if not isinstance(held, sources.HeldColumns):
        return False
    try:
        domains = {column.name: column.domain for column in plan.columns}
        return _key_plans(held, names, domains) is not None
    except Exception:  # noqa: BLE001 - read in Python, where a refusal names its record
        return False


def _alike(first: Sequence[Tuple[Any, str]], second: Sequence[Tuple[Any, str]]) -> bool:
    """Whether two keys are equal in DuckDB exactly when the registry reads them equal."""
    if len(first) != len(second):
        return False
    for (one, moved_one), (other, moved_other) in zip(first, second, strict=True):
        if one.domain != other.domain or moved_one != moved_other:
            return False
        if one.domain == "number" and one.scale != other.scale:
            return False
    return True


def _keys_known(plans: Sequence[Tuple[Any, str]]) -> str:
    return " AND ".join(f"{plan.value} IS NOT NULL" for plan, _ in plans)


def _joined_on(moved: str, plans: Sequence[Tuple[Any, str]]) -> str:
    return " AND ".join(f"{moved}.m{at} = {plan.value}" for at, (plan, _) in enumerate(plans))


def link_group(
    child: Any,
    child_columns: Sequence[str],
    child_domains: Mapping[str, str],
    parent: Any,
    parent_columns: Sequence[str],
    parent_domains: Mapping[str, str],
    parent_group: HeldGroup,
) -> Optional[HeldGroup]:
    """Each child row's group: that of the parent rows its key reaches, when they all agree.

    As :func:`fluid_build.profiler.grouped.link_assignment`: a child with a null key part, or a
    key no parent holds, is in no group, and so is one whose parents are not all in one group.
    """
    if parent_group.held is not parent:
        return None
    try:
        child_plans = _key_plans(child, child_columns, child_domains)
        parent_plans = _key_plans(parent, parent_columns, parent_domains)
        if child_plans is None or parent_plans is None or not _alike(child_plans, parent_plans):
            return None
        keys = ", ".join(f"{plan.value} AS k{at}" for at, (plan, _) in enumerate(parent_plans))
        listed = ", ".join(f"k{at}" for at in range(len(parent_plans)))
        rows = parent.query(
            f"SELECT {listed}, CASE WHEN count(DISTINCT g) = 1 AND count(g) = count(*) "
            f"THEN min(g) END FROM (SELECT {keys}, {parent_group.index} AS g "
            f"FROM {_TABLE}{parent_group.joins} WHERE {_keys_known(parent_plans)}) "
            f"GROUP BY {listed}"
        )
        width = len(parent_plans)
        moved = child.hold_rows(
            [kind for _, kind in parent_plans] + ["INTEGER"],
            [[row[at] for row in rows] for at in range(width + 1)],
        )
    except Exception:  # noqa: BLE001 - formed in Python
        return None
    joins = f" LEFT JOIN {moved} ON {_joined_on(moved, child_plans)}"
    return HeldGroup(child, f"{moved}.m{width}", parent_group.labels, joins)


# ---------------------------------------------------------------------------
# Children per parent
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Counted:
    """The parents of one group: how many are in each bin of their number of children, their
    children together, and how many have a null key part (a parent no child row can reach)."""

    cells: Tuple[int, ...]
    children: int
    unkeyed: int

    @property
    def parents(self) -> int:
        return sum(self.cells)


@dataclass(frozen=True)
class Children:
    """A relationship's parents counted by their children: all of them, then each grouping's
    groups by label and the parents in no group of it (``None`` when every parent is in one)."""

    whole: Counted
    groups: Tuple[Tuple[Dict[str, Counted], Optional[Counted]], ...]


def children(
    parent: Any,
    parent_columns: Sequence[str],
    parent_domains: Mapping[str, str],
    child: Any,
    child_columns: Sequence[str],
    child_domains: Mapping[str, str],
    edges: Sequence[int],
    groupings: Sequence[HeldGroup] = (),
) -> Optional[Children]:
    """Each parent row's children, counted into the bins *edges* (whole numbers), all parents
    together and grouped by each of *groupings* (held groups of the parent's read), or ``None``
    to count them in Python.

    A parent's children are the child rows whose key equals its own; a parent with a null key
    part has none, as a child with one reaches no parent. A count's bin is how many of the inner
    edges lie at or below it, the last bin closed at the top.
    """
    if any(group.held is not parent for group in groupings):
        return None
    try:
        child_plans = _key_plans(child, child_columns, child_domains)
        parent_plans = _key_plans(parent, parent_columns, parent_domains)
        if child_plans is None or parent_plans is None or not _alike(child_plans, parent_plans):
            return None
        keys = ", ".join(f"{plan.value} AS k{at}" for at, (plan, _) in enumerate(child_plans))
        listed = ", ".join(f"k{at}" for at in range(len(child_plans)))
        rows = child.query(
            f"SELECT {listed}, count(*) FROM (SELECT {keys} FROM {_TABLE} "
            f"WHERE {_keys_known(child_plans)}) GROUP BY {listed}"
        )
        width = len(child_plans)
        moved = parent.hold_rows(
            [kind for _, kind in parent_plans] + ["BIGINT"],
            [[row[at] for row in rows] for at in range(width + 1)],
        )
        cells = len(edges) - 1
        whole = _counted(parent, parent_plans, moved, width, edges, None)
        found = []
        for group in groupings:
            by_index = _counted(parent, parent_plans, moved, width, edges, group)
            labelled = {
                label: by_index.get(at, Counted((0,) * cells, 0, 0))
                for at, label in enumerate(group.labels)
            }
            found.append((labelled, by_index.get(None)))
    except Exception:  # noqa: BLE001 - counted in Python
        return None
    return Children(whole.get(0, Counted((0,) * cells, 0, 0)), tuple(found))


def _counted(
    parent: Any,
    plans: Sequence[Tuple[Any, str]],
    moved: str,
    width: int,
    edges: Sequence[int],
    group: Optional[HeldGroup],
) -> Dict[Optional[int], Counted]:
    """The parents of each group of *group* (all of them as group 0 without one), counted."""
    inner = list(edges[1:-1])
    count = f"coalesce({moved}.m{width}, 0)"
    unkeyed = " OR ".join(f"{plan.value} IS NULL" for plan, _ in plans)
    index = "0" if group is None else group.index
    joins = "" if group is None else group.joins
    rows = parent.query(
        f"SELECT g, cell, count(*), sum(n), count(*) FILTER (WHERE unkeyed) FROM ("
        f"SELECT {index} AS g, {_duck_declared._binned(count, inner, 0, len(inner))} AS cell, "
        f"{count} AS n, ({unkeyed}) AS unkeyed "
        f"FROM {_TABLE}{joins} LEFT JOIN {moved} ON {_joined_on(moved, plans)}"
        f") GROUP BY g, cell"
    )
    cells = len(edges) - 1
    found: Dict[Optional[int], List[int]] = {}
    totals: Dict[Optional[int], List[int]] = {}
    for g, cell, parents, children_held, keyless in rows:
        at = None if g is None else int(g)
        found.setdefault(at, [0] * cells)[int(cell)] += int(parents)
        total = totals.setdefault(at, [0, 0])
        total[0] += int(children_held or 0)
        total[1] += int(keyless)
    return {at: Counted(tuple(found[at]), *totals[at]) for at in found}
