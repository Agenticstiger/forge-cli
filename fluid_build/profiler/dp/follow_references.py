# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The public tables a private release that follows its child rows writes whole (PROFILE-SPEC 5b).

A history tracks a foreign key by the keys of the table it references, where that table is public.
The exact profile does this for a table whose contract marks ``policy.classification: Public``
(:mod:`fluid_build.profiler.references`), and a private release does it by the same code: the
tables are formed by :func:`~fluid_build.profiler.references.form_references`, a key is followed
by :meth:`~fluid_build.profiler.references.References.follow`, and the tables and keys a history
follows are decided by that code with the same reasons on either path. The exact path also counts a
foreign key into a public table per key, with a note for its relationship; a private release does
not.

A table is a candidate when the contract marks it public, the privacy unit does not reach it (its
rows are fixed, the same in every neighbouring data set, so writing them costs no loss), it
declares no relationship, and no summary over another table's rows, that leads, through any chain
of them, into a table the unit reaches (its rows would then depend on the unit's), and a
relationship the request counts (``marginalHistogram/1``) and the exact profile counts, from a
table whose history the request asks, references it by one column. A relationship the request does
not count is not followed, as the exact profile follows only the relationships it counts. A table
the unit reaches is never written whole: one unit changes its rows. Its rows are read only for a
candidate, and only when the caller can read it.

A key that cannot be followed is named with the reason and left out, as the exact profile leaves
it out: one that keys more than one relationship, one into a candidate whose rows are not read, one
into a public table the unit reaches, and one into a public table that leads into the unit. A key
of a relationship the request does not count is no foreign key here: a history tracks it by its
own levels, if it has any, as a release that reads no public table tracks it.

The candidates are decided by the contract and the request alone, so a caller can pair their
sources and check its paths before any record is read; the rows are then handed to the plan.

The rows of a published table are public data, written once, in the profile's ``references``
section. They appear nowhere else: not in a report, a log, a refusal or the release record, whose
statement of them is the table names and a digest of the section. PROFILE-SPEC grades a profile
of an earlier format that holds a ``references`` section below P3, whatever its noise, and the
release says so (:data:`BELOW_P3`). In format 1-6-0 an entry the unit does not reach, and that
relates into no table it reaches, is fixed public data and keeps nothing from P3
(:func:`~fluid_build.profiler.dp.follow_release.references_below_p3`).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.policy._common import iter_exposes
from fluid_build.profiler import references, runner, sources
from fluid_build.profiler._stats import Request, StatisticsBackend

__all__ = [
    "BELOW_P3",
    "FollowReferences",
    "ReferenceReader",
    "form",
    "report_lines",
    "rows_digest",
]

#: What a release that writes a ``references`` section says of its grade.
BELOW_P3 = "below P3: the profile holds a references section, which flux-engine never grades P3"

#: Reads the named columns of a public table's records, or ``None`` when it cannot (no source).
ReferenceReader = Callable[[str, Sequence[str]], Optional[sources.SourceColumns]]

_REACHED = (
    "the unit reaches {parent}, a table its contract marks public: its rows are not fixed, so it "
    "is not published whole and its keys are not levels"
)
_LEADS_IN = (
    "the table it references, {parent}, declares a relationship or a summary that leads into "
    "{into}, a table the unit reaches: its rows depend on the unit's, so it is not published whole "
    "and its keys are not levels"
)
_NOT_READ = (
    "the table it references, {parent}, is public, and its rows are not read: give it a "
    "--source to publish it whole"
)


@dataclass(frozen=True)
class FollowReferences:
    """The public tables a release may write whole, and how a key into a table is followed."""

    #: The tables as the exact path forms them, by ``exposeId``, and their keys and reasons.
    forms: references.References = references.NONE
    #: The tables a tracked key may follow, by the contract and the request alone, in the
    #: contract's order: no record is read to decide them.
    candidates: Tuple[str, ...] = ()
    #: ``(child, column)`` to the reason a key into a public table may not be followed, decided by
    #: the contract alone: the unit reaches the table, or the table leads into a table it reaches.
    barred: Mapping[Tuple[str, str], str] = field(default_factory=dict)
    #: ``(child, column)`` to every table a relationship the request counts keys by the column.
    parents: Mapping[Tuple[str, str], Tuple[str, ...]] = field(default_factory=dict)
    #: The candidates the reader had no records for, in the contract's order.
    unread: Tuple[str, ...] = ()

    def follow(self, child: str, column: str) -> Optional[references.Followed]:
        """The foreign key *column* of *child* as a history follows it, or ``None`` when it is no
        key of a public table. A key that is not followed holds the reason, which names no value."""
        held = self.parents.get((child, column), ())
        public = [name for name in held if name in self.candidates]
        barred = self.barred.get((child, column))
        if barred is not None:
            return references.Followed(why=barred)
        unread = [name for name in public if name in self.unread]
        if unread:
            return references.Followed(why=_NOT_READ.format(parent=unread[0]))
        if len(held) > 1 and public:
            return references.Followed(why=references._TWO_TABLES)
        return self.forms.follow(child, column)

    def table_of(self, child: str, column: str) -> Optional[str]:
        """The table the foreign key *column* of *child* is followed into, else ``None``."""
        held = self.forms.links.get((child, column), ())
        return held[0][0] if len(held) == 1 else None

    def published(self, used: Set[str]) -> Dict[str, Mapping[str, Any]]:
        """The tables written whole: those formed that a followed key of the release is keyed to,
        in the contract's order, as the exact profile's ``references`` writes them."""
        return {name: table for name, table in self.forms.tables.items() if name in used}


def form(
    contract: Mapping[str, Any],
    request: Request,
    backend: StatisticsBackend,
    *,
    order: Sequence[str],
    declared: Sequence[runner.Relationship],
    reader: Optional[ReferenceReader],
) -> FollowReferences:
    """The public tables a key of a history may be followed into, and the keys it may not.

    *order* are the tables the unit reaches, the unit's expose first, and *declared* every
    relationship the contract declares. Nothing is asked of *reader* when it is ``None``; a key
    into a public table the unit reaches, or into one that leads into it, is named either way.
    """
    from fluid_build.profiler import request as asked_for

    exposes = {
        str(item.get("exposeId")): item
        for item in iter_exposes(dict(contract))
        if item.get("exposeId")
    }
    public = {name for name, item in exposes.items() if references._marked_public(item)}
    reaching = set(order)
    leads_in = _leading_into(reaching, declared, exposes)
    # every relationship the request counts out of a table the unit reaches, of any shape: the
    # exact path's checks of a table read them all (a key of more than one column, an entity's)
    counting = [
        each
        for each in declared
        if each.child in reaching
        and asked_for.relationship_asks(request, each)[0]
        and _counts_as_exact(contract, exposes, each)
    ]
    counted = [each for each in counting if len(each.child_columns) == 1 and not each.entity]
    parents, barred = _keys_of(counted, public, reaching, leads_in)
    asking = _histories_asked(request, order)
    needed: Set[str] = set()
    for each in counted:
        key = (each.child, each.child_columns[0])
        columns = asking.get(each.child, ())
        if (
            each.child in asking
            and each.parent in public
            and each.parent not in reaching
            and each.parent not in leads_in
            and key not in barred
            and (columns is None or key[1] in columns)
        ):
            needed.add(each.parent)
    ordered = tuple(name for name in exposes if name in needed)
    if reader is None or not ordered:
        return FollowReferences(candidates=ordered, barred=barred, parents=parents)
    plans, reads, unread = _read_candidates(contract, ordered, reader)
    read = {plan.expose_id for plan in plans}
    from fluid_build.profiler import policy

    forms = references.form_references(
        references.Stage(
            exposes,
            plans,
            reads,
            [each for each in counting if each.parent in read],
            backend,
            {},
            policy.withheld_columns(policy.policy_of(contract), contract),
        )
    )
    return FollowReferences(
        forms=forms,
        candidates=ordered,
        barred=barred,
        parents=parents,
        unread=unread,
    )


def _keys_of(
    counted: Sequence[runner.Relationship],
    public: Set[str],
    reaching: Set[str],
    leads_in: Mapping[str, str],
) -> Tuple[Dict[Tuple[str, str], Tuple[str, ...]], Dict[Tuple[str, str], str]]:
    """Each counted foreign key's tables, and why a key into a public table may not be followed:
    the unit reaches the table, or the table leads into one it reaches."""
    parents: Dict[Tuple[str, str], List[str]] = {}
    barred: Dict[Tuple[str, str], str] = {}
    for each in counted:
        key = (each.child, each.child_columns[0])
        parents.setdefault(key, []).append(each.parent)
        if each.parent not in public or key in barred:
            continue
        if each.parent in reaching:
            barred[key] = _REACHED.format(parent=each.parent)
        elif each.parent in leads_in:
            barred[key] = _LEADS_IN.format(parent=each.parent, into=leads_in[each.parent])
    return {key: tuple(found) for key, found in parents.items()}, barred


def _histories_asked(
    request: Request, order: Sequence[str]
) -> Dict[str, Optional[Tuple[str, ...]]]:
    """The tables past the unit's whose history the request asks, with the columns it names
    (``None``: every column)."""
    asking: Dict[str, Optional[Tuple[str, ...]]] = {}
    for table in order[1:]:
        asked = request.table(table)
        held = None if asked is None else getattr(asked, "history", None)
        if held is not None:
            asking[table] = None if held.columns is None else tuple(held.columns)
    return asking


def _read_candidates(
    contract: Mapping[str, Any], ordered: Sequence[str], reader: ReferenceReader
) -> Tuple[List[runner.ExposePlan], List[sources.SourceColumns], Tuple[str, ...]]:
    """The plan and the rows of each candidate the reader gives, and the candidates it does not."""
    plans: List[runner.ExposePlan] = []
    reads: List[sources.SourceColumns] = []
    unread: List[str] = []
    for name in ordered:
        plan = runner.plan_expose(contract, name)
        names = [column.name for column in plan.columns]
        found = reader(name, names) if names else None
        if found is None:
            unread.append(name)
            continue
        plans.append(plan)
        reads.append(runner._dates_read(plan, found))
    return plans, reads, tuple(unread)


def _counts_as_exact(
    contract: Mapping[str, Any],
    exposes: Mapping[str, Mapping[str, Any]],
    relationship: runner.Relationship,
) -> bool:
    """Whether the exact profile counts *relationship* (``runner._declared_relationships``): a
    target with a validity window is reached at its natural entity, and the two keys are read in
    one domain. One it does not count is no foreign key of a history here either."""
    from fluid_build.data_rules._model import declares_validity_window

    target = exposes.get(relationship.parent)
    if target is None:
        return False
    if declares_validity_window(target) and not relationship.entity:
        return False
    return (
        runner._keys_unread(
            runner.plan_expose(contract, relationship.child),
            runner.plan_expose(contract, relationship.parent),
            relationship.child_columns,
            relationship.parent_columns,
        )
        is None
    )


def _leading_into(
    reaching: Set[str],
    declared: Sequence[runner.Relationship],
    exposes: Mapping[str, Mapping[str, Any]],
) -> Dict[str, str]:
    """Each table the unit does not reach whose rows may depend on one it reaches, with the first
    such table on the way: through any chain of the relationships it declares, and of the
    summaries it declares over another table's rows (``contract.invariants[].aggregate.from``)."""
    edges = [(each.child, each.parent) for each in declared]
    for name, expose in exposes.items():
        body = expose.get("contract")
        invariants = body.get("invariants") if isinstance(body, Mapping) else None
        for entry in invariants if isinstance(invariants, list) else ():
            summary = entry.get("aggregate") if isinstance(entry, Mapping) else None
            source = summary.get("from") if isinstance(summary, Mapping) else None
            if isinstance(source, str):
                edges.append((name, source))
    found: Dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for table, into in edges:
            if table in reaching or table in found:
                continue
            if into in reaching:
                found[table] = into
                changed = True
            elif into in found:
                found[table] = found[into]
                changed = True
    return found


def rows_digest(tables: Mapping[str, Mapping[str, Any]]) -> str:
    """A digest of the ``references`` section as the profile writes it. It names no row."""
    data = json.dumps(
        {name: dict(table) for name, table in tables.items()},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def report_lines(tables: Mapping[str, Mapping[str, Any]], *, below: bool = True) -> List[str]:
    """What a report says of a release that writes tables whole: their names and the grade.

    *below* is false for a profile of format 1-6-0 whose every such table is fixed public data
    (the unit does not reach it, and it relates into no table the unit reaches): the grade does not
    count it, so it keeps nothing from P3.
    """
    if not tables:
        return []
    if not below:
        return [
            f"The tables published whole: {', '.join(tables)}. The profile writes each one's rows in "
            "its references section: they are public, the same in every neighbouring data set, and "
            "cost no privacy loss. The grade reads each as fixed public data, so they keep the "
            "release from nothing."
        ]
    return [
        f"The tables published whole: {', '.join(tables)}. The profile writes each one's rows in "
        "its references section: they are public, the same in every neighbouring data set, and "
        "cost no privacy loss. A profile that holds a references section is graded "
        f"below P3 by flux-engine, never P3, whatever the noise; leave the key "
        "out of the request's history to keep a release that can be graded P3."
    ]
