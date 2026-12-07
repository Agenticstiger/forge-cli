# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Families: the columns a contract's rules relate, which share one parameter.

A distortion keeps the contract's rules only if the columns those rules relate move together:
``total = ROUND(amount * months, 2)`` holds after scaling when ``amount`` and ``total`` take one
factor, and ``paid_on >= account.joined_on`` holds after shifting when both dates take one offset.
So the columns of a contract are grouped with union-find:

- columns that occur in one invariant: a ``check``, a ``derive`` with its ``expr`` (a path through
  a link reaches the linked expose's column), a summary's child column with its target, and the
  columns of ``when`` and of a summary's ``filter``;
- the key columns a relationship pairs, the columns it shares, its ``asOf`` column with the
  target's validity window, and a window's start with its end.

Only columns of one type class join: numbers (``scale``), dates and timestamps (``shift``) and
strings, enums included (``permute``). A contract may name a family (``params.family``): columns
that carry one name share a parameter even where no rule relates them, and a family whose
columns carry two names is refused, since its rules need one parameter.

A family's label is its name, or else its smallest distorted member as ``expose.column``
(name the family to keep its parameters across edits of the contract). Parameters are
derived from :attr:`Family.key`, which keeps a named family apart from a derived one whose label
is spelled the same.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.fluid_sql._types import DATE, NUMBER, STRING, TIMESTAMP, TIMESTAMPTZ

from ._keys import DistortionError

SCALE, SHIFT, PERMUTE = "scale", "shift", "permute"
KINDS: Tuple[str, ...] = (SCALE, SHIFT, PERMUTE)
NUMBERS, TEMPORAL, CATEGORIES = "number", "temporal", "category"
#: The type class each kind distorts.
CLASS_OF_KIND: Mapping[str, str] = {SCALE: NUMBERS, SHIFT: TEMPORAL, PERMUTE: CATEGORIES}


class FamilyConflict(DistortionError):
    """A request the families cannot serve: two names in one family, or a column whose type
    the kind cannot distort."""

    code = "distortion_family_conflict"


@dataclass(frozen=True, order=True)
class Member:
    expose: str
    column: str

    @property
    def label(self) -> str:
        return f"{self.expose}.{self.column}"


@dataclass(frozen=True)
class Request:
    """A column a masking rule distorts, and the family it names, if any."""

    expose: str
    column: str
    kind: str
    named: Optional[str] = None
    #: True for a column a rule did not name, which moves because the expose's dates do.
    implied: bool = False


@dataclass(frozen=True)
class Family:
    kind: str
    label: str
    key: str
    members: FrozenSet[Member]
    named: Optional[str] = None


def type_class(declared: Any) -> Optional[str]:
    """The class of a declared column type: number, temporal or category; ``None`` otherwise."""
    column_type = fs.column_type(declared)
    if column_type is None:
        return None
    kind = column_type.type.kind
    if kind == NUMBER:
        return NUMBERS
    if kind in (DATE, TIMESTAMP, TIMESTAMPTZ):
        return TEMPORAL
    if kind == STRING:
        return CATEGORIES
    return None


class _Graph:
    def __init__(self, classes: Mapping[Member, str]) -> None:
        self.classes = classes
        self.parent: Dict[Member, Member] = {}
        self.edges: Dict[Member, List[Tuple[Member, str]]] = {}

    def find(self, m: Member) -> Member:
        root = self.parent.setdefault(m, m)
        while root != self.parent[root]:
            root = self.parent[root]
        while m != root:
            self.parent[m], m = root, self.parent[m]
        return root

    def tie(self, members: Iterable[Member], why: str) -> None:
        """Join the members of one class each; a member of no known class is left out."""
        by_class: Dict[str, List[Member]] = {}
        for m in members:
            cls = self.classes.get(m)
            if cls is not None and m not in by_class.setdefault(cls, []):
                by_class[cls].append(m)
        for group in by_class.values():
            first = group[0]
            for other in group[1:]:
                self.edges.setdefault(first, []).append((other, why))
                self.edges.setdefault(other, []).append((first, why))
                a, b = self.find(first), self.find(other)
                if a != b:
                    self.parent[max(a, b)] = min(a, b)

    def path(self, start: Member, goal: Member) -> List[str]:
        """The reasons on one path that ties ``start`` to ``goal`` (breadth first)."""
        seen = {start: ("", start)}
        queue = deque([start])
        while queue:
            current = queue.popleft()
            if current == goal:
                break
            for nxt, why in self.edges.get(current, []):
                if nxt not in seen:
                    seen[nxt] = (why, current)
                    queue.append(nxt)
        reasons: List[str] = []
        node = goal
        while node in seen and node != start:
            why, node = seen[node]
            if why not in reasons:
                reasons.append(why)
        return list(reversed(reasons))


def _as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _references(text: Any) -> List[Tuple[Optional[str], str]]:
    if not isinstance(text, str):
        return []
    try:
        tree = fs.parse(text)
    except fs.FluidSqlError:
        return []
    return [(node.relationship, node.name) for node in n.walk(tree) if isinstance(node, n.Column)]


class _Contract:
    """The parts of a contract the families read, by exposeId (names in NFC)."""

    def __init__(self, contract: Mapping[str, Any]) -> None:
        from fluid_build.data_rules._model import build

        self.exposes = {e.expose_id: e for e in build(contract) if e.expose_id}
        self.classes: Dict[Member, str] = {}
        for expose_id, expose in self.exposes.items():
            for name, (_pos, column) in expose.columns.items():
                cls = type_class(column.get("type"))
                if cls is not None:
                    self.classes[Member(expose_id, name)] = cls

    def resolve(self, expose_id: str, relationship: Optional[str], name: str) -> Optional[Member]:
        expose = self.exposes.get(expose_id)
        if expose is None:
            return None
        if relationship is None:
            return Member(expose_id, fs_nfc(name))
        rel = expose.relationships.get(fs_nfc(relationship))
        return Member(rel.to, fs_nfc(name)) if rel is not None and rel.to else None


def fs_nfc(text: str) -> str:
    from fluid_build.forge_datamodel.semantics_builder import nfc

    return str(nfc(text))


def _tie_invariants(graph: _Graph, doc: _Contract) -> None:
    for expose_id, expose in doc.exposes.items():
        for raw in _as_list(_as_dict(expose.raw.get("contract")).get("invariants")):
            inv = _as_dict(raw)
            why = f"invariant {inv.get('id') or '?'} of {expose.label}"
            members: List[Optional[Member]] = []
            for field in ("check", "expr", "when"):
                members += [
                    doc.resolve(expose_id, rel, col) for rel, col in _references(inv.get(field))
                ]
            if isinstance(inv.get("derive"), str):
                members.append(Member(expose_id, fs_nfc(inv["derive"])))
            aggregate = _as_dict(inv.get("aggregate"))
            child = aggregate.get("from")
            if isinstance(child, str) and child in doc.exposes:
                if isinstance(aggregate.get("column"), str):
                    members.append(Member(child, fs_nfc(aggregate["column"])))
                members += [
                    doc.resolve(child, rel, col)
                    for rel, col in _references(aggregate.get("filter"))
                ]
            graph.tie([m for m in members if m is not None], why)


def _relationship_ties(doc: _Contract) -> List[Tuple[List[Member], str]]:
    """``(members, reason)`` of every tie a relationship carries: the key columns it pairs,
    the columns it shares, its ``asOf`` column with the target's window, and a window's ends."""
    ties: List[Tuple[List[Member], str]] = []
    for expose_id, expose in doc.exposes.items():
        window = expose.window
        if window is not None:
            ties.append(
                (
                    [
                        Member(expose_id, fs_nfc(window.start_column)),
                        Member(expose_id, fs_nfc(window.end_column)),
                    ],
                    f"the validity window of {expose.label}",
                )
            )
        for name, rel in expose.relationships.items():
            target = doc.exposes.get(rel.to)
            if target is None:
                continue
            why = f"relationship {name} of {expose.label}"
            for left, right in zip(rel.from_columns, rel.to_columns, strict=False):
                ties.append(([Member(expose_id, left), Member(rel.to, right)], why))
            for shared in rel.shared_columns:
                if isinstance(shared, str):
                    ties.append(([Member(expose_id, shared), Member(rel.to, shared)], why))
            if rel.as_of and target.window is not None:
                ties.append(
                    (
                        [
                            Member(expose_id, rel.as_of),
                            Member(rel.to, fs_nfc(target.window.start_column)),
                            Member(rel.to, fs_nfc(target.window.end_column)),
                        ],
                        why,
                    )
                )
    return ties


def _attribute_ties(doc: _Contract) -> List[Tuple[List[Member], str]]:
    """``(members, reason)`` of each ``sharedAttribute``: the columns that name it."""
    attributes: Dict[str, List[Member]] = {}
    for expose_id, expose in doc.exposes.items():
        for name, (_pos, column) in expose.columns.items():
            attribute = column.get("sharedAttribute")
            if isinstance(attribute, str):
                attributes.setdefault(attribute, []).append(Member(expose_id, name))
    return [(members, f"shared attribute {name}") for name, members in sorted(attributes.items())]


def _tie_relationships(graph: _Graph, doc: _Contract) -> None:
    for members, why in _relationship_ties(doc) + _attribute_ties(doc):
        graph.tie(members, why)


def copy_ties(contract: Mapping[str, Any]) -> List[Tuple[List[Member], str]]:
    """The groups of columns that hold one fact in more than one place, whatever their
    classes: every relationship tie, and the columns that name one ``sharedAttribute``. A
    declared column with no type class stays in its group, as a class of its own."""
    doc = _Contract(contract)
    out: List[Tuple[List[Member], str]] = []
    for members, why in _relationship_ties(doc) + _attribute_ties(doc):
        known: List[Member] = []
        for m in members:
            expose = doc.exposes.get(m.expose)
            declared = expose is not None and m.column in expose.columns
            if (m in doc.classes or declared) and m not in known:
                known.append(m)
        if len(known) > 1:
            out.append((known, why))
    return out


def _tie_shifted_dates(graph: _Graph, requests: Sequence[Request]) -> None:
    """The dates of one expose move together: when any is shifted, every one is (the caller
    requests them all), and they share one parameter."""
    by_expose: Dict[str, List[Member]] = {}
    for req in requests:
        if req.kind == SHIFT:
            by_expose.setdefault(req.expose, []).append(Member(req.expose, fs_nfc(req.column)))
    for expose_id, members in by_expose.items():
        graph.tie(members, f"the dates of {expose_id}")


def _graph_of(contract: Mapping[str, Any], requests: Sequence[Request]) -> Tuple[_Contract, _Graph]:
    doc = _Contract(contract)
    graph = _Graph(doc.classes)
    for member in doc.classes:
        graph.find(member)
    _tie_invariants(graph, doc)
    _tie_relationships(graph, doc)
    _tie_shifted_dates(graph, requests)
    return doc, graph


def temporal_columns(contract: Mapping[str, Any], expose_id: str) -> List[str]:
    """The date and timestamp columns an expose declares, in NFC."""
    doc = _Contract(contract)
    return sorted(
        m.column for m, cls in doc.classes.items() if m.expose == expose_id and cls == TEMPORAL
    )


def related_requests(
    contract: Mapping[str, Any], requests: Sequence[Request], expose_id: str
) -> List[Request]:
    """The requests whose column is in the expose or in a family with one of its columns."""
    doc, graph = _graph_of(contract, requests)
    roots = {graph.find(m) for m in doc.classes if m.expose == expose_id}
    return [
        r
        for r in requests
        if r.expose == expose_id
        or (
            Member(r.expose, fs_nfc(r.column)) in doc.classes
            and graph.find(Member(r.expose, fs_nfc(r.column))) in roots
        )
    ]


def product_id(contract: Mapping[str, Any]) -> str:
    """The contract's product ``id`` in NFC: what keeps two products on one secret apart.

    Never the root ``version`` (a new release would re-key every parameter) and never a run id.
    """
    raw = contract.get("id")
    return fs_nfc(raw) if isinstance(raw, str) else ""


def resolve(
    contract: Mapping[str, Any], requests: Sequence[Request]
) -> Dict[Tuple[str, str], Family]:
    """The :class:`Family` of each requested ``(exposeId, column)``.

    Raises :class:`FamilyConflict` for a column the expose does not declare, a kind its type
    cannot take, or a family whose columns carry two names.
    """
    doc, graph = _graph_of(contract, requests)

    names: Dict[Tuple[str, Member], Tuple[str, Member]] = {}
    for req in requests:
        member = Member(req.expose, fs_nfc(req.column))
        wanted = CLASS_OF_KIND.get(req.kind)
        if wanted is None:
            raise FamilyConflict(f"{member.label}: {req.kind!r} is not a distortion kind")
        have = doc.classes.get(member)
        if have is None:
            raise FamilyConflict(
                f"{member.label}: {req.kind} needs a column the expose declares with a "
                f"{wanted} type, and it declares none by that name"
            )
        if have != wanted:
            raise FamilyConflict(
                f"{member.label} is a {have} column; {req.kind} distorts a {wanted} column"
            )
        if req.named is None:
            continue
        slot = (req.kind, graph.find(member))
        seen = names.get(slot)
        if seen is not None and seen[0] != req.named:
            reasons = graph.path(seen[1], member) or ["a rule that relates them"]
            raise FamilyConflict(
                f"{seen[1].label} names family {seen[0]!r} and {member.label} names "
                f"{req.named!r}, but {'; '.join(reasons)} tie them, so they take one parameter: "
                "name one family for both"
            )
        names[slot] = (req.named, member)

    components: Dict[Member, List[Member]] = {}
    for member in doc.classes:
        components.setdefault(graph.find(member), []).append(member)

    distorted: Dict[Tuple[str, Member], List[Member]] = {}
    for req in requests:
        member = Member(req.expose, fs_nfc(req.column))
        slot = (req.kind, graph.find(member))
        distorted.setdefault(slot, [])
        if not req.implied:
            distorted[slot].append(member)

    product = product_id(contract)
    # Length-prefixed, so no product id can read as part of what follows it.
    scope = f"{len(product)}:{product}"
    out: Dict[Tuple[str, str], Family] = {}
    for req in requests:
        member = Member(req.expose, fs_nfc(req.column))
        root = graph.find(member)
        named = names.get((req.kind, root), (None, None))[0]
        members = frozenset(components[root])
        if named is not None:
            label, key = named, f"{req.kind}:{scope}:named:{named}"
        else:
            # The smallest column a rule names, so a column added to the family
            # without one, or a rule elsewhere, never re-keys the release.
            label = min(
                m.label
                for m in distorted[(req.kind, root)] or [Member(req.expose, fs_nfc(req.column))]
            )
            key = f"{req.kind}:{scope}:derived:{label}"
        out[(req.expose, req.column)] = Family(
            kind=req.kind, label=label, key=key, members=members, named=named
        )
    return out


__all__ = [
    "CATEGORIES",
    "CLASS_OF_KIND",
    "KINDS",
    "NUMBERS",
    "PERMUTE",
    "SCALE",
    "SHIFT",
    "TEMPORAL",
    "Family",
    "FamilyConflict",
    "Member",
    "Request",
    "copy_ties",
    "product_id",
    "related_requests",
    "resolve",
    "temporal_columns",
    "type_class",
]
