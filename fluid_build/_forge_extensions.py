# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Forge's own extensions of a 0.8.0 contract, and the parts of FLUID 0.7.7 they hold.

FLUID 0.8.0 took the parts that belong to one tool out of the contract. Forge keeps its own in
extensions, and ``schemas/forge-extensions.json`` says which part stands where. The engines read
each part where 0.7.7 has it, so a contract has two forms:

* the **written** form is what the author has. It is checked, planned, published and digested.
* the form **for the engines** has each part at its place of 0.7.7 as well
  (:func:`for_engines`). It never leaves the process: :func:`as_written` makes the written form
  of it again, equal to the one it came from.

A part that cannot be put at its place is refused (:class:`ExtensionNotRead`), never left out: a
rule that nobody runs looks like one that holds. Both forms take time in proportion to the size of
the contract, and one nested too deeply is refused. Standard library only, as
:mod:`fluid_build._schema_versions`, which asks this module what it reads.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Hashable
from dataclasses import dataclass
from functools import lru_cache, wraps
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Tuple,
    Union,
)

from ._schema_versions import at_least

#: The first version whose contracts keep these parts in extensions.
SINCE = "0.8.0-preview"

#: The extension of the rules about valid data.
DATA_RULES = "io.github.agenticstiger.forge.data-rules"

#: Beside the content of an extension in the form for the engines: how to take it out again. The
#: schemas of the extensions refuse a member of this name, so no author can write one.
READ_MARK = "x-forge-read"

_TABLE = Path(__file__).parent / "schemas" / "forge-extensions.json"

Steps = Tuple[Any, ...]

_TWICE = "the contract has one at the old place too, {}."
NO_PLACE = "this extension has no meaning at this place."
_NOT_IN_AN_ENVIRONMENT = (
    "an environment does not change this extension here. Change it in the contract, or in the "
    "overlay file of the environment."
)
_TOO_DEEP = "the contract is nested too deeply to be read"

#: What :func:`_get` finds where nothing stands, a ``null`` being something.
_NOTHING: Any = object()


class ExtensionNotRead(ValueError):
    """An extension of Forge that says something at a place where Forge cannot read it.

    ``path`` is the place as the author wrote it, ``()`` for the whole contract, ``pointer`` the
    same as a JSON Pointer, and ``why`` what is wrong there.
    """

    def __init__(self, path: Steps, why: str) -> None:
        self.path = tuple(path)
        self.pointer = pointer(self.path)
        self.why = why
        super().__init__(f"{self.pointer}: {why}" if self.path else why)


@dataclass(frozen=True)
class Move:
    """One part of a contract of 0.7.7 that goes into an extension."""

    #: Where it stands.
    source: Steps
    #: The object that takes the extension.
    owner: Steps
    #: Where it goes, below the owner: ``("extensions", name, member[, index or entry name])``.
    target: Steps


def pointer(path: Steps) -> str:
    """``path`` as a JSON Pointer."""
    return "".join(f"/{str(step).replace('~', '~0').replace('/', '~1')}" for step in path)


def no_place(path: Steps) -> str:
    """What to say of an extension at ``path``, which is none of its places."""
    return _NOT_IN_AN_ENVIRONMENT if path[:1] == ("environments",) else NO_PLACE


# ── walking a contract ────────────────────────────────────────────────────────

#: A change to one object that can take an extension: ``(its kind, the object, its path)``.
_Change = Callable[[str, Any, Steps], Any]


def _each(contract: Any, change: _Change) -> Any:
    """``contract`` with ``change`` made to each object that can take an extension, without the
    environments: what one of them says stands in the contract once it is chosen. Only what
    changes is copied, so an object that two places share changes in one of them."""

    def listed(items: Any, path: Steps, one: Callable[[Any, Steps], Any]) -> Any:
        if not isinstance(items, list):
            return items
        out = [one(item, (*path, index)) for index, item in enumerate(items)]
        return out if any(a is not b for a, b in zip(out, items, strict=True)) else items

    def below(node: Any, path: Steps, **members: Callable[[Any, Steps], Any]) -> Any:
        if not isinstance(node, Mapping):
            return node
        out = {key: one(node[key], (*path, key)) for key, one in members.items() if key in node}
        return {**node, **out} if any(out[key] is not node[key] for key in out) else node

    columns: Dict[int, Any] = {}  # one that a YAML alias repeats is walked once

    def column(node: Any, path: Steps) -> Any:
        if id(node) not in columns:
            walked = below(
                node,
                path,
                fields=lambda items, at: listed(items, at, column),
                element=column,
                key=column,
                value=column,
            )
            columns[id(node)] = change("column", walked, path)
        return columns[id(node)]

    def leaf(kind: str) -> Callable[[Any, Steps], Any]:
        return lambda node, path: change(kind, node, path)

    def leaves(kind: str) -> Callable[[Any, Steps], Any]:
        return lambda items, path: listed(items, path, leaf(kind))

    def expose(node: Any, path: Steps) -> Any:
        node = below(
            node,
            path,
            binding=leaf("exposes/*/binding"),
            contract=lambda shape, at: below(
                shape, at, schema=lambda items, here: listed(items, here, column)
            ),
        )
        return change("exposes/*", node, path)

    contract = below(
        contract,
        (),
        exposes=lambda items, path: listed(items, path, expose),
        builds=leaves("builds/*"),
        build=leaf("builds/*"),
        consumes=leaves("consumes/*"),
        consumers=leaves("consumers/*"),
    )
    return change("contract", contract, ())


def _get(node: Any, path: Tuple[str, ...], nothing: Any = None) -> Any:
    """What stands at ``path`` below ``node``, or ``nothing``."""
    for step in path:
        if not isinstance(node, Mapping) or step not in node:
            return nothing
        node = node[step]
    return node


def _with(node: Mapping[str, Any], path: Tuple[str, ...], value: Any) -> Dict[str, Any]:
    """``node`` with ``value`` at ``path``; the objects on the way are copied or made."""
    step, rest = path[0], path[1:]
    if not rest:
        return {**node, step: value}
    return {**node, step: _with(node.get(step) or {}, rest, value)}


def _without(node: Mapping[str, Any], path: Tuple[str, ...]) -> Dict[str, Any]:
    """``node`` without the member at ``path``."""
    step, rest = path[0], path[1:]
    if not rest:
        return {key: value for key, value in node.items() if key != step}
    below = node.get(step)
    return {**node, step: _without(below, rest)} if isinstance(below, Mapping) else dict(node)


# ── the three kinds of a part ─────────────────────────────────────────────────


@dataclass(frozen=True)
class _Member:
    """A member of the object that takes the extension, or of an object in it."""

    old: Tuple[str, ...]
    new: str

    @property
    def members(self) -> Tuple[str, ...]:
        """What the extension may hold of it."""
        return (self.new,)

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, made: List[str]) -> Any:
        """``node`` with the part at its old place. ``made`` gets each object that is made."""
        node = _room(node, self.old[:-1], Mapping, (*here, self.new), made)
        if _get(node, self.old, _NOTHING) is not _NOTHING:
            raise ExtensionNotRead((*here, self.new), _TWICE.format(".".join(self.old)))
        return _with(node, self.old, content[self.new])

    def take(self, node: Any, content: Mapping[str, Any]) -> Any:
        """``node`` without the part at its old place."""
        return _without(node, self.old)

    def written(self, node: Any, path: Steps) -> Optional[Steps]:
        """Where ``path`` stands in the extension; ``None`` when it is not in this part."""
        return (self.new, *path[len(self.old) :]) if path[: len(self.old)] == self.old else None

    def moves(self, node: Any) -> Iterator[Tuple[Steps, Steps]]:
        """``(from, to)`` of each thing that :meth:`out` moves: where it stands below ``node``,
        and where it goes in the extension."""
        if _get(node, self.old, _NOTHING) is not _NOTHING:
            yield self.old, (self.new,)

    def out(self, node: Any, name: str, left: List[Tuple[Steps, str]]) -> Any:
        """``node``, an object of 0.7.7, with the part in the extension ``name``."""
        value = _get(node, self.old, _NOTHING)
        if value is _NOTHING:
            return node
        return _with(_without(node, self.old), ("extensions", name, self.new), value)


@dataclass(frozen=True)
class _Entries:
    """The entries of a list that ``where`` describes, in a list of their own."""

    old: Tuple[str, ...]
    new: str
    #: Each member that tells them from the others, with the values that do.
    where: Mapping[str, Tuple[str, ...]]
    positions: str

    @property
    def members(self) -> Tuple[str, ...]:
        return (self.new, self.positions)

    def is_one(self, entry: Any) -> bool:
        return isinstance(entry, Mapping) and all(
            entry.get(key) in values for key, values in self.where.items()
        )

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, made: List[str]) -> Any:
        where = (*here, self.new)
        node = _room(node, self.old[:-1], Mapping, where, made)
        node = _room(node, self.old, list, where, made)
        entries, ours = list(_get(node, self.old)), content.get(self.new)
        if not isinstance(ours, list):
            raise ExtensionNotRead(where, "this is a list.")
        if any(map(self.is_one, entries)):
            raise ExtensionNotRead(where, _TWICE.format(".".join(self.old)))
        for index, entry in enumerate(ours):
            if not self.is_one(entry):
                wanted = " and ".join(f"{k} {' or '.join(v)}" for k, v in self.where.items())
                raise ExtensionNotRead((*where, index), f"only entries of {wanted} stand here.")
        if self.positions in content:
            places = self._places(content[self.positions], len(ours), len(entries), here)
            at = dict(zip(places, ours, strict=True))
            rest = iter(entries)
            entries = [
                at[index] if index in at else next(rest)
                for index in range(len(entries) + len(ours))
            ]
        else:
            entries += ours
        return _with(node, self.old, entries)

    def _places(self, places: Any, ours: int, others: int, here: Steps) -> List[int]:
        """``places``, one in the whole list for each of ``ours``."""
        where = (*here, self.positions)
        if (
            not isinstance(places, list)
            or any(isinstance(p, bool) or not isinstance(p, int) or p < 0 for p in places)
            or not len(places) == len(set(places)) == ours
        ):
            raise ExtensionNotRead(
                where, f"this is one place for each entry of {self.new}, a whole number from 0 on."
            )
        for index, place in enumerate(places):
            if place >= ours + others:
                raise ExtensionNotRead(
                    (*where, index), f"the list has only {ours + others} entries."
                )
        return places

    def take(self, node: Any, content: Mapping[str, Any]) -> Any:
        entries = _get(node, self.old)
        if not isinstance(entries, list):
            return node
        return _with(node, self.old, [entry for entry in entries if not self.is_one(entry)])

    def written(self, node: Any, path: Steps) -> Optional[Steps]:
        end = len(self.old)
        entries, index = _get(node, self.old), path[end] if len(path) > end else None
        if path[:end] != self.old or not isinstance(entries, list) or not isinstance(index, int):
            return None
        before = sum(map(self.is_one, entries[:index]))
        if index < len(entries) and self.is_one(entries[index]):
            return (self.new, before, *path[end + 1 :])
        return (_ABOVE, *self.old, index - before, *path[end + 1 :])

    def moves(self, node: Any) -> Iterator[Tuple[Steps, Steps]]:
        entries = _get(node, self.old)
        ours = [i for i, e in enumerate(entries) if self.is_one(e)] if entries else []
        for number, index in enumerate(ours):
            yield (*self.old, index), (self.new, number)

    def out(self, node: Any, name: str, left: List[Tuple[Steps, str]]) -> Any:
        entries = _get(node, self.old)
        places = [i for i, e in enumerate(entries) if self.is_one(e)] if entries else []
        if not places:
            return node
        rest = [entry for entry in entries if not self.is_one(entry)]
        node = _with(node, self.old, rest)
        for end in range(len(self.old), 1, -1):  # what held nothing else goes
            if not _get(node, self.old[:end]):
                node = _without(node, self.old[:end])
        node = _with(node, ("extensions", name, self.new), [entries[i] for i in places])
        if places[0] >= len(rest):  # they stood at the end
            return node
        return _with(node, ("extensions", name, self.positions), places)


@dataclass(frozen=True)
class _Named:
    """A member of the entries of a list, kept by the name of the entry."""

    holder: Tuple[str, ...]
    member: str
    new: str

    @property
    def members(self) -> Tuple[str, ...]:
        return (self.new,)

    def _entries(self, node: Any) -> List[Any]:
        entries = _get(node, self.holder)
        return list(entries) if isinstance(entries, list) else []

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, made: List[str]) -> Any:
        values, where, place = content[self.new], (*here, self.new), ".".join(self.holder)
        if not isinstance(values, Mapping):
            raise ExtensionNotRead(where, f"this is an object, with the names of {place}.")
        entries = self._entries(node)
        at: Dict[Any, List[int]] = {}
        for index, entry in enumerate(entries):
            called = _get(entry, ("name",))
            if isinstance(called, Hashable):
                at.setdefault(called, []).append(index)
        for name, value in values.items():
            named = at.get(name, [])
            if len(named) != 1:
                found = f"{len(named)} entries have" if named else "no entry has"
                raise ExtensionNotRead((*where, name), f"{found} this name in {place}.")
            if self.member in entries[named[0]]:
                old = f"{place}[].{self.member}"
                raise ExtensionNotRead((*where, name), _TWICE.format(old))
            entries[named[0]] = {**entries[named[0]], self.member: value}
        return _with(node, self.holder, entries) if values else node

    def take(self, node: Any, content: Mapping[str, Any]) -> Any:
        ours = content[self.new]
        entries = [
            (
                _without(entry, (self.member,))
                if isinstance(entry, Mapping)
                and isinstance(entry.get("name"), Hashable)
                and entry.get("name") in ours
                else entry
            )
            for entry in self._entries(node)
        ]
        return _with(node, self.holder, entries) if entries else node

    def written(self, node: Any, path: Steps) -> Optional[Steps]:
        end = len(self.holder)
        if path[:end] != self.holder or path[end + 1 : end + 2] != (self.member,):
            return None
        return (self.new, _get(self._entries(node)[path[end]], ("name",)), *path[end + 2 :])

    def _by_name(self, node: Any) -> Iterator[Tuple[int, Optional[str]]]:
        """Each entry that holds the member: its index, and its name when it alone has it."""
        entries = self._entries(node)
        called = [_get(entry, ("name",)) for entry in entries]
        times = Counter(each for each in called if isinstance(each, str))
        for index, entry in enumerate(entries):
            if _get(entry, (self.member,), _NOTHING) is not _NOTHING:
                alone = isinstance(called[index], str) and times[called[index]] == 1
                yield index, called[index] if alone else None

    def moves(self, node: Any) -> Iterator[Tuple[Steps, Steps]]:
        for index, name in self._by_name(node):
            if name is not None:
                yield (*self.holder, index, self.member), (self.new, name)

    def out(self, node: Any, name: str, left: List[Tuple[Steps, str]]) -> Any:
        entries = self._entries(node)
        for index, called in self._by_name(node):
            if called is None:
                why = "the extension keeps it by the name of its entry, which one alone has to have"
                left.append(((*self.holder, index, self.member), why))
                continue
            node = _with(node, ("extensions", name, self.new, called), entries[index][self.member])
            entries[index] = _without(entries[index], (self.member,))
        return _with(node, self.holder, entries) if entries else node


_Part = Union[_Member, _Entries, _Named]

#: In front of a path that stays at its place, and only has another number in a list.
_ABOVE: Any = object()


def _room(node: Any, place: Tuple[str, ...], kind: type, where: Steps, made: List[str]) -> Any:
    """``node`` with an object, or a list, at ``place``, and with each object on the way."""
    if not place:
        return node
    if kind is Mapping:
        node = _room(node, place[:-1], Mapping, where, made)
    found = _get(node, place, _NOTHING)
    if found is _NOTHING:
        made.append("/".join(place))
        return _with(node, place, [] if kind is list else {})
    if not isinstance(found, kind):
        raise ExtensionNotRead(where, f"{'.'.join(place)} of this output cannot take it.")
    return node


def _part(row: Mapping[str, Any]) -> _Part:
    """One row of the table."""
    old, new = tuple(row["old"].split("/")), row["new"].split("/")[0]
    if "where" in row:
        where = {key: tuple(values) for key, values in row["where"].items()}
        return _Entries(old[:-1], new, where, row["positions"])
    if "*" in old:
        return _Named(old[: old.index("*")], old[-1], new)
    return _Member(old, new)


@lru_cache(maxsize=1)
def _document() -> Dict[str, Any]:
    """The file of the table; read once."""
    return json.loads(_TABLE.read_text(encoding="utf-8"))


def _entries() -> Dict[str, Dict[str, Any]]:
    """The rows of the table, in its order."""
    return _document()["extensions"]


def moved_from() -> str:
    """The version of FLUID whose parts the table places."""
    return str(_document()["from"])


@lru_cache(maxsize=1)
def _table() -> Dict[str, Dict[str, List[_Part]]]:
    """Of each extension: its parts, by the kind of object that takes it."""
    found: Dict[str, Dict[str, List[_Part]]] = {}
    for name, entry in _entries().items():
        found[name] = {}
        for row in entry["moves"]:
            found[name].setdefault(row["at"], []).append(_part(row))
    return found


def names() -> FrozenSet[str]:
    """The extensions that this version of Forge reads."""
    return frozenset(_table())


@dataclass(frozen=True)
class ForgeExtension:
    """One extension that this version of Forge reads."""

    name: str
    #: The first ``fluidVersion`` whose contracts have it.
    since: str
    #: Whether what it holds can limit access or hide values.
    protects: bool
    #: Whether a contract lists it in ``requiredExtensions``: ``no``, ``always`` or
    #: ``when it says so``.
    required: str
    description: str


def forge_extensions() -> Tuple[ForgeExtension, ...]:
    """The extensions that this version of Forge reads, in the order of its table."""
    return tuple(
        ForgeExtension(name, row["since"], row["protects"], row["required"], row["description"])
        for name, row in _entries().items()
    )


# ── the form for the engines, and back ────────────────────────────────────────

_Reader = Callable[[Any], Any]


def _bounded(read: _Reader) -> _Reader:
    """``read`` with a refusal where a contract is nested too deeply for it to walk."""

    @wraps(read)
    def bounded(contract: Any) -> Any:
        try:
            return read(contract)
        except RecursionError:
            raise ExtensionNotRead((), _TOO_DEEP) from None

    return bounded


def _ours(contract: Any) -> Iterator[Tuple[Steps, Any]]:
    """``(its path, its content)`` of each extension of Forge, wherever it stands in
    ``contract``; an object that two places share is visited once."""

    def steps(trail: Any) -> Steps:
        found: List[Any] = []
        while trail:
            trail, step = trail
            found.append(step)
        return tuple(reversed(found))

    ours, seen, pending = names(), set(), [(contract, None)]
    while pending:
        node, trail = pending.pop()
        if not isinstance(node, (Mapping, list)) or id(node) in seen:
            continue
        seen.add(id(node))
        items = list(node.items() if isinstance(node, Mapping) else enumerate(node))
        for key, value in reversed(items):
            if key == "extensions" and isinstance(value, Mapping):
                for name in value:
                    if name in ours:
                        yield steps(((trail, key), name)), value[name]
            pending.append((value, (trail, key)))


def _marked(content: Any) -> bool:
    return isinstance(content, Mapping) and READ_MARK in content


@_bounded
def refuse_mark(contract: Any) -> None:
    """Refuse a contract of 0.8.0 that holds :data:`READ_MARK`, where it has to be a written one:
    read from a file, or taken from a program. Nobody writes the mark, and :func:`for_engines`
    passes over an extension that holds it.

    Raises:
        ExtensionNotRead: at the extension that holds it.
    """
    if isinstance(contract, Mapping) and at_least(contract.get("fluidVersion"), SINCE):
        for path, content in _ours(contract):
            if _marked(content):
                why = (
                    "this holds a member that only Forge itself writes: take out each x-forge- one."
                )
                raise ExtensionNotRead(path, why)


@_bounded
def for_engines(contract: Any) -> Any:
    """``contract`` as the engines read it: each part that an extension of Forge holds stands at
    its place of 0.7.7 too. ``contract`` itself when it has none, is older than 0.8.0 or has
    this form already; it is never changed. What an environment says is read once it is chosen.

    Raises:
        ExtensionNotRead: an extension of Forge stands where it does not belong, holds a member
            that is not its own or a part that the old place has too, equal or not, or names
            something that the contract does not have.
    """
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return contract
    read = _each(contract, _read)
    chosen = {key: value for key, value in read.items() if key != "environments"}
    for path, content in _ours(chosen):  # one that nothing read is never passed over
        if not _marked(content):
            raise ExtensionNotRead(written_path(read, path), NO_PLACE)
    return read


def _read(kind: str, node: Any, path: Steps) -> Any:
    """``node`` with what its extensions of Forge hold at the old places."""
    extensions = _get(node, ("extensions",))
    if not isinstance(extensions, Mapping):
        return node
    for name in sorted(names() & set(extensions)):
        content, here = extensions[name], (*path, "extensions", name)
        parts = _table()[name].get(kind)
        if parts is None:
            raise ExtensionNotRead(here, NO_PLACE)
        if not isinstance(content, Mapping):
            raise ExtensionNotRead(here, "an extension is an object.")
        if READ_MARK in content:
            continue
        known = sorted(member for part in parts for member in part.members)
        for member in content:
            if member not in known:
                why = f"this extension has no such member here. It has {', '.join(known)}."
                raise ExtensionNotRead((*here, member), why)
        made: List[str] = []
        for part in parts:
            if any(member in content for member in part.members):
                node = part.put(node, content, here, made)
        mark = {"at": kind, "made": made}
        node = _with(node, ("extensions", name), {**content, READ_MARK: mark})
    return node


@dataclass(frozen=True)
class _Read:
    """What :func:`_read` left of one extension."""

    content: Mapping[str, Any]
    parts: List[_Part]
    made: List[str]


def _read_by(extensions: Any, name: Any) -> Optional[_Read]:
    """The extension ``name`` as :func:`_read` left it; ``None`` when it did not read it."""
    content = _get(extensions, (name,))
    mark = _get(content, (READ_MARK,))
    if not isinstance(content, Mapping) or not isinstance(mark, Mapping) or name not in _table():
        return None
    return _Read(
        content={key: value for key, value in content.items() if key != READ_MARK},
        parts=_table()[name].get(str(mark.get("at")), []),
        made=list(mark.get("made") or []),
    )


@_bounded
def as_written(value: Any) -> Any:
    """``value``, a contract or any piece of one, as its author wrote it: without what
    :func:`for_engines` put into it. ``value`` itself when that did nothing to it."""
    return _written(value, {})


def _written(value: Any, done: Dict[int, Any]) -> Any:
    """:func:`as_written` of ``value``; ``done`` holds what was made of each object and list, so
    that one a YAML alias repeats is walked once."""
    if not isinstance(value, (Mapping, list)):
        return value
    if id(value) in done:
        return done[id(value)]
    if isinstance(value, list):
        items = [_written(item, done) for item in value]
        changed = any(a is not b for a, b in zip(items, value, strict=True))
        done[id(value)] = items if changed else value
        return done[id(value)]
    out: Any = {key: _written(item, done) for key, item in value.items()}
    changed = any(out[key] is not value[key] for key in value)
    extensions = value.get("extensions")
    for name in extensions if isinstance(extensions, Mapping) else ():
        read = _read_by(extensions, name)
        if read is None:
            continue
        changed = True
        for part in read.parts:
            if part.new in read.content:
                out = part.take(out, read.content)
        for place in reversed(read.made):
            if not _get(out, tuple(place.split("/"))):
                out = _without(out, tuple(place.split("/")))
        out = _with(out, ("extensions", name), read.content)
    done[id(value)] = out if changed else value
    return done[id(value)]


def written_path(contract: Any, path: Steps) -> Steps:
    """Where the author wrote what stands at ``path`` of ``contract``, which has the form for the
    engines. A rule of the core has another number too: in the written form the rules of the
    extension do not stand before it."""
    path = tuple(path)
    node = contract
    for end in range(len(path)):
        extensions = _get(node, ("extensions",))
        for name in extensions if isinstance(extensions, Mapping) else ():
            read = _read_by(extensions, name)
            for part in read.parts if read else ():
                found = part.written(node, path[end:])
                if found is not None and found[0] is _ABOVE:
                    return (*path[:end], *found[1:])
                if found is not None:
                    return (*path[:end], "extensions", name, *found)
        try:
            node = node[path[end]]
        except (KeyError, IndexError, TypeError):
            break
    return path


def at_old_places_only(contract: Any) -> Any:
    """``contract``, in the form for the engines, without the extensions of Forge themselves: each
    part stands at its place of 0.7.7 and nowhere else, as a comparison of two contracts reads
    it. ``contract`` itself when it has none; it is never changed."""

    def drop(kind: str, node: Any, path: Steps) -> Any:
        extensions = _get(node, ("extensions",))
        if not isinstance(extensions, Mapping) or not names() & set(extensions):
            return node
        rest = {name: held for name, held in extensions.items() if name not in names()}
        return {**node, "extensions": rest} if rest else _without(node, ("extensions",))

    return _each(contract, drop)


def places(contract: Any) -> List[Steps]:
    """Where an extension of Forge stands in ``contract``, belonging there or not."""
    return [path for path, _content in _ours(contract)]


def used(contract: Any) -> FrozenSet[str]:
    """The extensions of Forge that stand anywhere in ``contract``."""
    return frozenset(path[-1] for path in places(contract))


def place_in_extension(contract: Any, path: Steps) -> Optional[Tuple[str, Steps]]:
    """``(the extension, the place in it)`` of what stands at ``path`` of ``contract``, a
    place of 0.7.7, when this version of Forge reads it from that extension; else ``None``."""
    path = tuple(path)
    for end in range(len(path) - 1, 1, -1):  # the object that takes the extension
        kind = None
        if path[0] == "exposes" and end == 2:
            kind = "exposes/*"
        elif path[0] == "exposes" and end > 4 and path[2:4] == ("contract", "schema"):
            kind = "column"
        if kind is None:
            continue
        node = contract
        for step in path[:end]:
            node = node[step]
        for name, kinds in _table().items():
            for part in kinds.get(kind, []):
                found = part.written(node, path[end:])
                if found is not None and found[0] is not _ABOVE and None not in found:
                    return name, (*path[:end], "extensions", name, *found)
    return None


# ── from 0.7.7 into the extensions ────────────────────────────────────────────


def moves(contract: Any) -> List[Move]:
    """Each part of ``contract``, one of 0.7.7, that :func:`into_extensions` moves."""
    found: List[Move] = []

    def note(kind: str, node: Any, path: Steps) -> Any:
        for name, kinds in _table().items():
            for part in kinds.get(kind, []):
                for source, target in part.moves(node):
                    found.append(Move((*path, *source), path, ("extensions", name, *target)))
        return node

    _each(contract, note)
    return found


def into_extensions(contract: Any) -> Tuple[Any, List[Tuple[str, str]]]:
    """``contract``, one of 0.7.7, with each part this version of Forge reads in its extension,
    and ``(JSON Pointer, why)`` of each one that has to stay. The ``fluidVersion`` is not
    touched; the contract that comes in is never changed."""
    left: List[Tuple[str, str]] = []

    def out(kind: str, node: Any, path: Steps) -> Any:
        stays: List[Tuple[Steps, str]] = []
        for name, kinds in _table().items():
            for part in kinds.get(kind, []):
                node = part.out(node, name, stays)
        left.extend((pointer((*path, *below)), why) for below, why in stays)
        return node

    return _each(contract, out), left
