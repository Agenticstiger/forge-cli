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
rule that nobody runs looks like one that holds. Standard library only, as
:mod:`fluid_build._schema_versions`, which asks this module what it reads.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Tuple, Union

from ._schema_versions import at_least

#: The first version whose contracts keep these parts in extensions.
SINCE = "0.8.0-preview"

#: Beside the content of an extension in the form for the engines: how to take it out again. The
#: schemas of the extensions refuse a member of this name, so no author can write one.
READ_MARK = "x-forge-read"

_TABLE = Path(__file__).parent / "schemas" / "forge-extensions.json"

Steps = Tuple[Any, ...]

_TWICE = "the contract has one at the old place too, {}."

#: What :func:`_get` finds where nothing stands, a ``null`` being something.
_NOTHING: Any = object()


class ExtensionNotRead(ValueError):
    """An extension of Forge that says something at a place where Forge cannot read it."""

    def __init__(self, path: Steps, why: str) -> None:
        super().__init__(f"{pointer(path)}: {why}")
        self.path = path
        self.why = why


def pointer(path: Steps) -> str:
    """``path`` as a JSON Pointer."""
    return "".join(f"/{str(step).replace('~', '~0').replace('/', '~1')}" for step in path)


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

    def column(node: Any, path: Steps) -> Any:
        node = below(
            node,
            path,
            fields=lambda items, at: listed(items, at, column),
            element=column,
            key=column,
            value=column,
        )
        return change("column", node, path)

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
        for name, value in values.items():
            named = [i for i, entry in enumerate(entries) if _get(entry, ("name",)) == name]
            if len(named) != 1:
                found = f"{len(named)} entries have" if named else "no entry has"
                raise ExtensionNotRead((*where, name), f"{found} this name in {place}.")
            if self.member in entries[named[0]]:
                old = f"{place}[].{self.member}"
                raise ExtensionNotRead((*where, name), _TWICE.format(old))
            entries[named[0]] = {**entries[named[0]], self.member: value}
        return _with(node, self.holder, entries) if values else node

    def take(self, node: Any, content: Mapping[str, Any]) -> Any:
        entries = [
            (
                _without(entry, (self.member,))
                if isinstance(entry, Mapping) and entry.get("name") in content[self.new]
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

    def out(self, node: Any, name: str, left: List[Tuple[Steps, str]]) -> Any:
        entries = self._entries(node)
        called = [_get(entry, ("name",)) for entry in entries]
        for index, entry in enumerate(entries):
            value = _get(entry, (self.member,), _NOTHING)
            if value is _NOTHING:
                continue
            if not isinstance(called[index], str) or called.count(called[index]) > 1:
                why = "the extension keeps it by the name of its entry, which one alone has to have"
                left.append(((*self.holder, index, self.member), why))
                continue
            entries[index] = _without(entry, (self.member,))
            node = _with(node, ("extensions", name, self.new, called[index]), value)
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
def _table() -> Dict[str, Dict[str, List[_Part]]]:
    """Of each extension: its parts, by the kind of object that takes it."""
    found: Dict[str, Dict[str, List[_Part]]] = {}
    for name, entry in json.loads(_TABLE.read_text(encoding="utf-8"))["extensions"].items():
        found[name] = {}
        for row in entry["moves"]:
            found[name].setdefault(row["at"], []).append(_part(row))
    return found


def names() -> FrozenSet[str]:
    """The extensions that this version of Forge reads."""
    return frozenset(_table())


# ── the form for the engines, and back ────────────────────────────────────────


def for_engines(contract: Any) -> Any:
    """``contract`` as the engines read it: each part that an extension of Forge holds stands at
    its place of 0.7.7 too. ``contract`` itself when it has none, is older than 0.8.0 or has
    this form already; it is never changed.

    Raises:
        ExtensionNotRead: an extension of Forge stands where it does not belong, holds a member
            that is not its own, or names something that the contract does not have.
    """
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return contract
    return _each(contract, _read)


def _read(kind: str, node: Any, path: Steps) -> Any:
    """``node`` with what its extensions of Forge hold at the old places."""
    extensions = _get(node, ("extensions",))
    if not isinstance(extensions, Mapping):
        return node
    for name in sorted(names() & set(extensions)):
        content, here = extensions[name], (*path, "extensions", name)
        parts = _table()[name].get(kind)
        if parts is None:
            raise ExtensionNotRead(here, "this extension has no meaning at this place.")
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


def as_written(value: Any) -> Any:
    """``value``, a contract or any piece of one, as its author wrote it: without what
    :func:`for_engines` put into it. ``value`` itself when that did nothing to it."""
    if isinstance(value, list):
        items = [as_written(item) for item in value]
        return items if any(a is not b for a, b in zip(items, value, strict=True)) else value
    if not isinstance(value, Mapping):
        return value
    out: Any = {key: as_written(item) for key, item in value.items()}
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
    return out if changed else value


def written_path(contract: Any, path: Steps) -> Steps:
    """Where the author wrote what stands at ``path`` of ``contract``, which has the form for the
    engines. A rule of the core has another number too: in the written form the rules of the
    extension do not stand before it."""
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


# ── from 0.7.7 into the extensions ────────────────────────────────────────────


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
