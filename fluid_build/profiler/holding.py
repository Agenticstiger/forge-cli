# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The holding step: a magnitude check reads what each contributor holds, not each record.

A table that declares ``policy.privacy.contributorKey`` (a list of its column names) says whose
records they are: a club that pays dues many times is one contributor however many payments it
made. A sum or a mean is dominated by a contributor, not by a record, so the checks that guard
against dominance (n, k, the p-ratio) and the minimum cell must read one figure per contributor:
the total of that contributor's records in the cell. This is the holding step of the SDC
handbook (tau-ARGUS), with the thresholds of ACRO's output-checking defaults.

The helpers here are pure and stdlib only. Totals come out in the order of the contributors'
keys, so the result does not depend on the order the records arrive in or on how they are
sharded; per-cell totals merge into one total per contributor with :func:`merge_totals`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import (
    Any,
    Dict,
    Hashable,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

#: An exact number: a contribution is a whole number or a fraction.
Exact = Union[int, Fraction]

#: One contributor: the tuple of its key column values, or ``None`` for the one contributor that
#: every record with a null key part belongs to (they cannot be told apart).
Key = Optional[Tuple[Any, ...]]

#: The suffix a disclosure rule's name takes when a statistic is checked by contributor.
SUFFIX = "-by-contributor"

#: Why a statistic is withheld when a contributor's total is below zero.
NEGATIVE = "a contributor's total is negative"

#: The hidden row key under which a table's contributor is carried beside its columns.
ROW_KEY = "\x00contributor"


class HoldingRefused(Exception):
    """A contributor key the profile cannot read; the message names the table and the column."""


def rule_name(name: str) -> str:
    """The name of *name*'s rule as a statistic checked by contributor records it."""
    return name + SUFFIX


def is_missing(part: Any) -> bool:
    """Whether a key part is null, or a NaN (which equals nothing, itself included)."""
    if part is None:
        return True
    if isinstance(part, float):
        return part != part
    if isinstance(part, Decimal):
        return part.is_nan()
    return False


def is_scalar(part: Any) -> bool:
    """Whether a key part is one value a contributor can be told apart by: not a list or a map."""
    return not isinstance(part, (list, tuple, dict, set, frozenset))


def owner_of(parts: Sequence[Any]) -> Key:
    """The contributor of a record whose key columns hold *parts*.

    A null or NaN part makes the record one of the contributor ``None``: they cannot be told apart.
    """
    if any(is_missing(part) for part in parts):
        return None
    return tuple(parts)


def owners_of(columns: Sequence[Sequence[Any]]) -> List[Key]:
    """Each record's contributor, from the key columns' values (one list per key column)."""
    return [owner_of(parts) for parts in zip(*columns, strict=True)]


def _order(key: Key) -> Tuple[Any, ...]:
    if key is None:
        return (1,)
    return (0, tuple((type(part).__name__, str(part)) for part in key))


def _sorted(totals: Mapping[Key, Exact]) -> Dict[Key, Exact]:
    return {key: totals[key] for key in sorted(totals, key=_order)}


def held_totals(owners: Sequence[Key], values: Sequence[Exact]) -> Dict[Key, Exact]:
    """The total of each contributor's *values*, in no promised order.

    The checks read the totals as a set (their verdicts do not depend on the order), so they
    skip the sort :func:`totals_by_contributor` does for a caller that lists them.
    """
    if len(owners) != len(values):
        raise ValueError("each value has one contributor")
    totals: Dict[Key, Exact] = {}
    for owner, value in zip(owners, values, strict=True):
        totals[owner] = totals.get(owner, 0) + value
    return totals


def totals_by_contributor(owners: Sequence[Key], values: Sequence[Exact]) -> Dict[Key, Exact]:
    """The total of each contributor's *values*, in the order of the keys.

    *owners* and *values* pair up record by record. Exact: nothing is rounded.
    """
    return _sorted(held_totals(owners, values))


def contributor_totals(owners: Sequence[Key], values: Sequence[Exact]) -> List[Exact]:
    """One total per contributor (:func:`totals_by_contributor`), in the order of the keys."""
    return list(totals_by_contributor(owners, values).values())


def totals_by_cell(
    owners: Sequence[Key], values: Sequence[Exact], cells: Sequence[Hashable]
) -> Dict[Hashable, Dict[Key, Exact]]:
    """The totals of each contributor in each cell; a record whose cell is ``None`` is in none."""
    if not len(owners) == len(values) == len(cells):
        raise ValueError("each value has one contributor and one cell")
    found: Dict[Hashable, List[int]] = {}
    for position, cell in enumerate(cells):
        if cell is not None:
            found.setdefault(cell, []).append(position)
    return {
        cell: totals_by_contributor(
            [owners[at] for at in positions], [values[at] for at in positions]
        )
        for cell, positions in found.items()
    }


def merge_totals(cells: Iterable[Mapping[Key, Exact]]) -> Dict[Key, Exact]:
    """One total per contributor across *cells*, each cell's totals as :func:`totals_by_cell`."""
    merged: Dict[Key, Exact] = {}
    for totals in cells:
        for key, total in totals.items():
            merged[key] = merged.get(key, 0) + total
    return _sorted(merged)


def has_negative_total(owners: Sequence[Key], values: Sequence[Exact]) -> bool:
    """Whether any contributor's total of *values* is below zero."""
    return any(total < 0 for total in totals_by_contributor(owners, values).values())


@dataclass
class Owners:
    """One table's records' contributors, and what the checks of them found worth naming.

    ``keys`` holds one contributor per record, in the table's row order. ``negatives`` collects
    the statistics a negative total withheld, as ``(what, reason)``; the profile lists them under
    Not measured, never a value.
    """

    table: str
    keys: Tuple[Key, ...]
    negatives: Set[str] = field(default_factory=set)
    #: When the table opts in to cell perturbation: each record's group of the grouping the
    #: contract names (the values of its columns, or ``None`` when one is null), never published.
    groups: Optional[Tuple[Key, ...]] = None
    #: Statistics released as the checks leave them, with why a cell perturbation did not apply.
    declined: Dict[str, str] = field(default_factory=dict)

    def note(self, what: str) -> None:
        self.negatives.add(f"{self.table}.{what}")

    def decline(self, what: str, reason: str) -> None:
        """Record that *what* is released as the checks leave it, for *reason* (no value)."""
        self.declined[f"{self.table}.{what}"] = reason

    def notes(self) -> List[Tuple[str, str]]:
        found = [(what, NEGATIVE) for what in sorted(self.negatives)]
        return found + sorted(self.declined.items())


def declared_keys(
    exposes: Iterable[Mapping[str, Any]], only: Optional[Iterable[str]] = None
) -> Dict[str, Tuple[str, ...]]:
    """The contributor key each of *exposes* declares (the ones in *only*), by exposeId.

    A key is a list of the table's declared column names, each once; anything else, or a name the
    table does not declare, is refused naming the table and the column, before any record is read.
    """
    wanted = None if only is None else set(only)
    found: Dict[str, Tuple[str, ...]] = {}
    for expose in exposes:
        expose_id = expose.get("exposeId")
        if not isinstance(expose_id, str) or (wanted is not None and expose_id not in wanted):
            continue
        policy = expose.get("policy")
        privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
        raw = privacy.get("contributorKey") if isinstance(privacy, Mapping) else None
        if raw is None:
            continue
        where = f"exposes[{expose_id}].policy.privacy.contributorKey"
        if (
            not isinstance(raw, list)
            or not raw
            or not all(isinstance(name, str) for name in raw)
            or len(set(raw)) != len(raw)
        ):
            raise HoldingRefused(f"{where} must list column names, each once")
        body = expose.get("contract")
        schema = body.get("schema") if isinstance(body, Mapping) else None
        declared = {
            entry["name"]
            for entry in (schema if isinstance(schema, list) else ())
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
        }
        missing = [name for name in raw if name not in declared]
        if missing:
            raise HoldingRefused(
                f"{where} names {', '.join(missing)}, which the expose does not declare"
            )
        found[expose_id] = tuple(raw)
    return found
