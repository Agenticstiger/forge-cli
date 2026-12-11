# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Entities for the exact match: the privacy unit's rows with the rows related to them.

The contract's ``privacy.unit`` names an expose, and optionally a key column. One entity is one
row of that expose or, with a key, every row of it that shares a key value. An expose whose
relationship chain (``exposes[].relationships[]``, declared on the child, child to ``to``) ends at
the unit expose is related: each of its rows belongs to the entities that the relationship
columns reach. An entity's fingerprint is its unit rows' audited cells plus, for each related
expose in the order of its exposeId, the sorted multiset of its rows' audited cells.

Pure Python over the keys the checks already prepared: no DuckDB, no value, no count leaves this
module except as the figure the caller states.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Hashable, List, Mapping, Optional, Sequence, Set, Tuple

__all__ = [
    "Link",
    "Plan",
    "Table",
    "cells_of",
    "exact_match_counts",
    "fingerprints",
    "join_key",
    "plan_links",
]

Cells = Tuple[Optional[str], ...]
Fingerprint = Tuple[Tuple[Cells, ...], ...]


@dataclass(frozen=True)
class Link:
    """One foreign key: ``child`` columns ``from_columns`` point at ``parent`` ``to_columns``."""

    child: str
    parent: str
    from_columns: Tuple[str, ...]
    to_columns: Tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    """The unit, its optional key column and each related expose's first hop to the unit."""

    unit: str
    key: Optional[str]
    links: Mapping[str, Link]

    @property
    def order(self) -> List[str]:
        """The unit first, then the related exposes sorted by exposeId."""
        return [self.unit, *sorted(self.links)]

    def join_columns(self, expose_id: str) -> List[str]:
        """The columns of *expose_id* read to join (and left out of the fingerprint)."""
        found: List[str] = []
        if expose_id == self.unit and self.key:
            found.append(self.key)
        link = self.links.get(expose_id)
        if link is not None:
            found.extend(link.from_columns)
        for each in self.links.values():
            if each.parent == expose_id:
                found.extend(each.to_columns)
        return list(dict.fromkeys(found))


@dataclass
class Table:
    """A table as the join reads it: each row's audited cells and its join columns' keys."""

    rows: List[Cells]
    join: Mapping[str, List[Optional[str]]]


def _first_link(name: str, expose: Mapping[str, Any], before: Set[str]) -> Optional[Link]:
    """The first well formed relationship of *expose* that points into *before*, as a link."""
    for item in expose.get("relationships") or []:
        if not isinstance(item, Mapping) or item.get("to") not in before:
            continue
        source, target = item.get("fromColumns"), item.get("toColumns")
        if (
            not isinstance(source, list)
            or not isinstance(target, list)
            or not source
            or len(source) != len(target)
            or not all(isinstance(each, str) for each in [*source, *target])
        ):
            continue
        return Link(name, str(item["to"]), tuple(source), tuple(target))
    return None


def plan_links(contract: Mapping[str, Any], unit: str) -> Dict[str, Link]:
    """The exposes whose relationship chain ends at *unit*, each with its first hop.

    Breadth first from the unit, so an expose reaching it in two ways takes the shorter, and
    in the contract's order for a tie. A relationship that is not well formed is not a link.
    """
    from fluid_build.policy._common import iter_exposes

    exposes = [item for item in iter_exposes(dict(contract)) if isinstance(item, Mapping)]
    reached = {unit}
    links: Dict[str, Link] = {}
    changed = True
    while changed:
        changed = False
        before = set(reached)  # a level at a time, so the first chain found is the shortest
        for expose in exposes:
            name = expose.get("exposeId")
            if not isinstance(name, str) or name in reached:
                continue
            link = _first_link(name, expose, before)
            if link is not None:
                links[name] = link
                reached.add(name)
                changed = True
    return links


#: Text that is a plain decimal number: no sign but a minus, no leading zero, no spaces. Only
#: such text is read as a number, so identifiers such as ``007`` and ``7`` stay two keys.
_PLAIN_NUMBER = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")


def join_key(value: Any) -> Optional[str]:
    """A join value as text that two spellings of one value share: a number by its digits
    (``1``, ``1.0`` and ``'1'`` are one key), anything else by its NFC text. Text is read as a
    number only when it is a plain one, so ``'007'`` and ``'7'`` are two keys. A missing value
    joins nothing."""
    if value is None:
        return None
    from fluid_build.profiler.audit import checks

    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, str) or _PLAIN_NUMBER.fullmatch(value):
        try:
            return checks._number(value)[0]
        except (ValueError, OverflowError):
            pass
    return unicodedata.normalize("NFC", str(value))


def _order(cells: Cells) -> Tuple[Tuple[int, str], ...]:
    return tuple((0, "") if each is None else (1, each) for each in cells)


def _unit_ids(plan: Plan, unit: Table) -> List[Hashable]:
    """The entity of each row of the unit table: its key when it has one, else the row."""
    ids: List[Hashable] = []
    for index in range(len(unit.rows)):
        value = unit.join[plan.key][index] if plan.key else None
        ids.append(("key", value) if value is not None else ("row", index))
    return ids


def _owned_by_link(
    link: Link, parent: Table, child: Table, parent_owners: List[FrozenSet[Hashable]]
) -> List[FrozenSet[Hashable]]:
    """The entities that own each row of *child*, through the rows of *parent* it joins to."""
    lookup: Dict[Tuple[str, ...], set] = {}
    for index in range(len(parent.rows)):
        cells = tuple(parent.join[each][index] for each in link.to_columns)
        if None not in cells:
            lookup.setdefault(cells, set()).update(parent_owners[index])  # type: ignore[arg-type]
    found: List[FrozenSet[Hashable]] = []
    for index in range(len(child.rows)):
        cells = tuple(child.join[each][index] for each in link.from_columns)
        found.append(frozenset() if None in cells else frozenset(lookup.get(cells, ())))  # type: ignore[arg-type]
    return found


def fingerprints(plan: Plan, tables: Mapping[str, Table]) -> List[Fingerprint]:
    """One fingerprint per entity of one role's tables, in the order the entities first appear."""
    unit = tables[plan.unit]
    ids = _unit_ids(plan, unit)
    owners: Dict[str, List[FrozenSet[Hashable]]] = {plan.unit: [frozenset([each]) for each in ids]}

    def owned(expose_id: str) -> List[FrozenSet[Hashable]]:
        if expose_id not in owners:
            link = plan.links[expose_id]
            owners[expose_id] = _owned_by_link(
                link, tables[link.parent], tables[expose_id], owned(link.parent)
            )
        return owners[expose_id]

    held: Dict[Hashable, Dict[str, List[Cells]]] = {}
    for each in dict.fromkeys(ids):
        held[each] = {}
    for expose_id in plan.order:
        rows = tables[expose_id].rows
        for index, owner in enumerate(owned(expose_id)):
            for entity in owner:
                held[entity].setdefault(expose_id, []).append(rows[index])
    return [
        tuple(tuple(sorted(by.get(expose_id, ()), key=_order)) for expose_id in plan.order)
        for by in held.values()
    ]


def exact_match_counts(
    plan: Plan, training: Mapping[str, Table], synthetic: Mapping[str, Table]
) -> Tuple[int, int]:
    """The synthetic entities equal to a training entity, and all synthetic entities."""
    known = set(fingerprints(plan, training))
    each = fingerprints(plan, synthetic)
    return sum(1 for item in each if item in known), len(each)


def cells_of(
    keys: Sequence[Sequence[Optional[str]]], picks: Sequence[int], rows: int
) -> List[Cells]:
    """Row tuples of the picked columns of a prepared table."""
    if not picks:
        return [()] * rows
    return list(zip(*(keys[index] for index in picks), strict=True))
