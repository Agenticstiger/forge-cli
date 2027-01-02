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
import re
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
    Set,
    Tuple,
    Union,
)

from ._schema_versions import at_least

#: The first version whose contracts keep these parts in extensions.
SINCE = "0.8.0-preview"

#: The extension of the rules about valid data.
DATA_RULES = "io.github.agenticstiger.forge.data-rules"
#: The extension of packages, streams, mappings, change handling and managed Flink.
STREAMS = "io.github.agenticstiger.forge.streams"
#: The extension of the settings of a Spark build.
SPARK = "io.github.agenticstiger.forge.spark"
#: The extension of Kafka topics, schema registries and Protobuf field numbers.
KAFKA = "io.github.agenticstiger.forge.kafka"
#: The extension of alerts, Airflow settings and the upkeep of Iceberg tables.
OPERATIONS = "io.github.agenticstiger.forge.operations"
#: The extension of the compute class of a Snowflake build.
SNOWFLAKE = "io.github.agenticstiger.forge.snowflake"
#: The extension of the owner's rules for releases, of who a consumer is, and of distorting masks.
PRIVACY = "io.github.agenticstiger.forge.privacy"
#: The extension of stand-ins for values that are not known yet.
PLACEHOLDERS = "io.github.agenticstiger.forge.placeholders"
#: The extension of an output that is a data profile.
PROFILES = "io.github.agenticstiger.forge.profiles"
#: The extension of an output that something outside the product writes.
PRODUCERS = "io.github.agenticstiger.forge.producers"

#: What to say of a task runner that the contract itself has: no version reads one there.
TASK_RUNNER_OF_A_BUILD = (
    "a task runner is not read at the contract: it is a field of a build, "
    f"builds[].extensions.{OPERATIONS}.airflow.taskRunner"
)
#: Why a member of an extension is not read at an object that has no such part: by the
#: extension, its member and the one below it.
_ELSEWHERE = {(OPERATIONS, "airflow", "taskRunner"): TASK_RUNNER_OF_A_BUILD}

#: How the name of each extension of Forge begins.
_FAMILY = "io.github.agenticstiger.forge"

#: Beside the content of an extension in the form for the engines: how to take it out again. One
#: that somebody wrote is a member like any other that the extension does not have.
READ_MARK = "x-forge-read"

#: What a mark of :func:`for_engines` holds, and no other: this object itself, whatever its value.
#: A copy of a contract holds the same object, and what is read from a file holds another. It is a
#: number because nothing that fills in or masks a text makes another one of it.
_BY_FORGE: Any = 10**9 + 7

_TABLE = Path(__file__).parent / "schemas" / "forge-extensions.json"

Steps = Tuple[Any, ...]

_TWICE = "the contract has one at the old place too, {}."
NO_PLACE = "this extension has no meaning at this place."
_NEEDS = (
    "this needs {}, which names the orchestrator that reads it: FLUID 0.7.7 asked for it "
    "here too. Write it in the contract."
)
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
        super().__init__(f"{shown_pointer(self.path)}: {why}" if self.path else why)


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


def shown_pointer(path: Steps) -> str:
    """:func:`pointer` for a line that a person reads: a name of more than 80 characters is cut."""
    return pointer(tuple(_cut(str(step)) for step in path))


def _cut(name: str) -> str:
    return f"{name[:60]}... ({len(name)} characters)" if len(name) > 80 else name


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


# ── the kinds of a part ─────────────────────────────────────────────────


@dataclass(frozen=True)
class _Member:
    """A member of the object that takes the extension, or of an object in it."""

    old: Tuple[str, ...]
    #: Where it goes below the extension: its member, and one below it when the extension keeps
    #: several parts in one.
    new: Tuple[str, ...]
    #: What the object has to say for the old place to be this part; elsewhere the member
    #: there is something else.
    of: Mapping[str, Tuple[str, ...]]
    #: What FLUID 0.7.7 asked the object to say beside the part, so that it means something:
    #: the place of the engine of an ``orchestration``.
    needs: Tuple[str, ...] = ()
    #: Whether an export, a catalog entry and a page say it, as they do of 0.7.7.
    told: bool = False

    @property
    def members(self) -> Tuple[str, ...]:
        """What the extension may hold of it."""
        return self.new[:1]

    def present(self, content: Mapping[str, Any]) -> bool:
        """Whether ``content``, of the extension, holds the part."""
        return _get(content, self.new, _NOTHING) is not _NOTHING

    def is_one(self, node: Any) -> bool:
        """Whether ``node`` is an object whose old place means this part. The values are read in
        any case, as ``_tool_parts`` reads the platform of a Kafka topic."""
        return all(
            str(_get(node, (key,)) or "").strip().lower() in values
            for key, values in self.of.items()
        )

    def _here(self, node: Any) -> bool:
        return _get(node, self.old, _NOTHING) is not _NOTHING and self.is_one(node)

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, read: "_Read") -> Any:
        """``node`` with the part at its old place. ``read`` is told what was done."""
        if self.needs and _get(node, self.needs, _NOTHING) is _NOTHING:
            raise ExtensionNotRead((*here, *self.new), _NEEDS.format(".".join(self.needs)))
        node = _room(node, self.old[:-1], Mapping, (*here, *self.new), read.made)
        if _get(node, self.old, _NOTHING) is not _NOTHING:
            raise ExtensionNotRead((*here, *self.new), _TWICE.format(".".join(self.old)))
        return _with(node, self.old, _get(content, self.new))

    def take(self, node: Any, read: "_Read") -> Any:
        """``node`` without the part at its old place."""
        return _without(node, self.old)

    def tell(self, node: Any, read: "_Read") -> Any:
        """``node`` with what others may learn of the part at its old place, and no more."""
        return node if self.told else self.take(node, read)

    def written(self, path: Steps, read: "_Read") -> Optional[Steps]:
        """Where ``path`` stands in the extension; ``None`` when it is not in this part."""
        if not self.present(read.content) or path[: len(self.old)] != self.old:
            return None
        return (*self.new, *path[len(self.old) :])

    def moves(self, node: Any) -> Iterator[Tuple[Steps, Steps]]:
        """``(from, to)`` of each thing that :meth:`out` moves: where it stands below ``node``,
        and where it goes in the extension."""
        if self._here(node):
            yield self.old, self.new

    def out(self, node: Any, name: str, left: List[Tuple[Steps, str]]) -> Any:
        """``node``, an object of 0.7.7, with the part in the extension ``name``."""
        if not self._here(node):
            return node
        value = _get(node, self.old)
        node = _without(node, self.old)
        # What the move alone emptied goes. An output's ``contract`` stays: 0.8.0 refuses one
        # that promises nothing, which is for a person to settle.
        for end in range(len(self.old) - 1, 0, -1):
            if self.old[:end] == ("contract",) or _get(node, self.old[:end]) != {}:
                break
            node = _without(node, self.old[:end])
        return _with(node, ("extensions", name, *self.new), value)


@dataclass(frozen=True)
class _Entries:
    """The entries of a list that ``where`` describes, in a list of their own."""

    old: Tuple[str, ...]
    new: str
    #: Each member that tells them from the others, with the values that do.
    where: Mapping[str, Tuple[str, ...]]
    positions: str
    #: The members of an entry that an export, a catalog entry and a page say.
    told: Tuple[str, ...] = ()

    @property
    def members(self) -> Tuple[str, ...]:
        return (self.new, self.positions)

    def present(self, content: Mapping[str, Any]) -> bool:
        return any(member in content for member in self.members)

    def is_one(self, entry: Any) -> bool:
        return isinstance(entry, Mapping) and all(
            entry.get(key) in values for key, values in self.where.items()
        )

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, read: "_Read") -> Any:
        where = (*here, self.new)
        node = _room(node, self.old[:-1], Mapping, where, read.made)
        node = _room(node, self.old, list, where, read.made)
        entries, ours = list(_get(node, self.old)), content.get(self.new)
        if not isinstance(ours, list):
            raise ExtensionNotRead(where, "this is a list.")
        if any(map(self.is_one, entries)):
            raise ExtensionNotRead(where, _TWICE.format(".".join(self.old)))
        for index, entry in enumerate(ours):
            if not self.is_one(entry):
                wanted = " and ".join(f"{k} {' or '.join(v)}" for k, v in self.where.items())
                raise ExtensionNotRead((*where, index), f"only entries of {wanted} stand here.")
        places = list(range(len(entries), len(entries) + len(ours)))
        if self.positions in content:
            places = self._places(content[self.positions], len(ours), len(entries), here)
        at = dict(zip(places, ours, strict=True))
        rest = iter(entries)
        both = [at[i] if i in at else next(rest) for i in range(len(entries) + len(ours))]
        read.put[self.new] = places
        return _with(node, self.old, both)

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

    def take(self, node: Any, read: "_Read") -> Any:
        entries = _get(node, self.old)
        if not isinstance(entries, list):
            return node
        return _with(node, self.old, [entry for entry in entries if not self.is_one(entry)])

    def tell(self, node: Any, read: "_Read") -> Any:
        entries = _get(node, self.old)
        if not self.told or not isinstance(entries, list):
            return self.take(node, read)
        said = [
            {key: entry[key] for key in self.told if key in entry} if self.is_one(entry) else entry
            for entry in entries
        ]
        return _with(node, self.old, said)

    def written(self, path: Steps, read: "_Read") -> Optional[Steps]:
        end, places = len(self.old), read.put.get(self.new, [])
        if path == self.old and "/".join(self.old) in read.made:
            return (self.new,)  # the whole list stands in the extension
        if path[:end] != self.old or len(path) == end or not isinstance(path[end], int):
            return None
        index, below = path[end], path[end + 1 :]
        if index in places:
            return (self.new, places.index(index), *below)
        return (_ABOVE, *self.old, index - sum(place < index for place in places), *below)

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
        for end in range(len(self.old), 0, -1):  # what held nothing else goes
            if self.old[:end] == ("contract",) or _get(node, self.old[:end]):
                break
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

    def present(self, content: Mapping[str, Any]) -> bool:
        return self.new in content

    def _entries(self, node: Any) -> List[Any]:
        entries = _get(node, self.holder)
        return list(entries) if isinstance(entries, list) else []

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, read: "_Read") -> Any:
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
        read.put[self.new] = [at[name][0] for name in values]
        return _with(node, self.holder, entries) if values else node

    def take(self, node: Any, read: "_Read") -> Any:
        # By the place, not by the name: a template in the name may be filled in by now.
        places = set(read.put.get(self.new, []))
        entries = [
            _without(entry, (self.member,)) if index in places else entry
            for index, entry in enumerate(self._entries(node))
        ]
        return _with(node, self.holder, entries) if entries else node

    def tell(self, node: Any, read: "_Read") -> Any:
        return self.take(node, read)

    def written(self, path: Steps, read: "_Read") -> Optional[Steps]:
        end, places = len(self.holder), read.put.get(self.new, [])
        if path[:end] != self.holder or path[end + 1 : end + 2] != (self.member,):
            return None
        if path[end] not in places:
            return None
        name = list(read.content[self.new])[places.index(path[end])]
        return (self.new, name, *path[end + 2 :])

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
        entries, place = self._entries(node), ("extensions", name, self.new)
        kept: Dict[str, Any] = {}
        for index, called in self._by_name(node):
            if called is None:
                why = "the extension keeps it by the name of its entry, which one alone has to have"
                left.append(((*self.holder, index, self.member), why))
                continue
            kept[called] = entries[index][self.member]
            entries[index] = _without(entries[index], (self.member,))
        if kept:
            node = _with(node, place, {**(_get(node, place) or {}), **kept})
        return _with(node, self.holder, entries) if entries else node


@dataclass(frozen=True)
class _Value:
    """A value that the core does not have. The core says ``core`` at that place, which stands for
    what the extension says."""

    old: Tuple[str, ...]
    new: str
    values: Tuple[str, ...]
    core: str

    @property
    def members(self) -> Tuple[str, ...]:
        return (self.new,)

    def present(self, content: Mapping[str, Any]) -> bool:
        return self.new in content

    def put(self, node: Any, content: Mapping[str, Any], here: Steps, read: "_Read") -> Any:
        where, place = (*here, self.new), ".".join(self.old)
        if content[self.new] not in self.values:
            raise ExtensionNotRead(where, f"this is {' or '.join(self.values)}.")
        if _get(node, self.old) != self.core:
            raise ExtensionNotRead(
                where,
                f"beside this extension the contract says {place}: {self.core}, so that a tool "
                "without the extension takes it for nothing else.",
            )
        return _with(node, self.old, content[self.new])

    def take(self, node: Any, read: "_Read") -> Any:
        return _with(node, self.old, self.core)

    def tell(self, node: Any, read: "_Read") -> Any:
        return node  # the core's word alone would say that the output is something else

    def written(self, path: Steps, read: "_Read") -> Optional[Steps]:
        return (self.new,) if self.new in read.content and path == self.old else None

    def moves(self, node: Any) -> Iterator[Tuple[Steps, Steps]]:
        if _get(node, self.old) in self.values:
            yield self.old, (self.new,)

    def out(self, node: Any, name: str, left: List[Tuple[Steps, str]]) -> Any:
        value = _get(node, self.old)
        if value not in self.values:
            return node
        return _with(_with(node, self.old, self.core), ("extensions", name, self.new), value)


_Part = Union[_Member, _Entries, _Named, _Value]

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
        holder = {"exposes": "output", "extensions": "contract"}.get(str(where[0]), "build")
        raise ExtensionNotRead(where, f"{'.'.join(place)} of this {holder} cannot take it.")
    return node


def _part(row: Mapping[str, Any]) -> _Part:
    """One row of the table."""
    old, new = tuple(row["old"].split("/")), tuple(row["new"].split("/"))
    told = row.get("told", ())
    if "core" in row:
        return _Value(old, new[0], tuple(row["values"]), row["core"])
    if "where" in row:
        where = {key: tuple(values) for key, values in row["where"].items()}
        return _Entries(old[:-1], new[0], where, row["positions"], tuple(told))
    if "*" in old:
        return _Named(old[: old.index("*")], old[-1], new[0])
    of = {key: tuple(values) for key, values in row.get("of", {}).items()}
    needs = tuple(row["needs"].split("/")) if "needs" in row else ()
    return _Member(old, new, of, needs, bool(told))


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


def protecting() -> FrozenSet[str]:
    """The extensions whose parts can limit access or hide values."""
    return frozenset(name for name, row in _entries().items() if row["protects"])


def forge_extensions() -> Tuple[ForgeExtension, ...]:
    """The extensions that this version of Forge reads, in the order of its table."""
    return tuple(
        ForgeExtension(name, row["since"], row["protects"], _required(row), row["description"])
        for name, row in _entries().items()
    )


def _required(entry: Mapping[str, Any]) -> str:
    """The ``required`` of one extension: a row that asks for an entry makes it say so."""
    if entry["required"] == "no" and any(row.get("requires") for row in entry["moves"]):
        return "when it says so"
    return str(entry["required"])


# ── what a contract lists in requiredExtensions ───────────────────────────────


def _asks(name: str, kind: str, content: Mapping[str, Any]) -> Optional[str]:
    """The member of ``content``, the extension ``name`` of an object of ``kind``, for which a
    contract lists the extension in ``requiredExtensions``; ``""`` when the whole extension
    asks for it, ``None`` when nothing does."""
    entry = _entries()[name]
    if entry["required"] == "always":
        return ""
    for row in entry["moves"]:
        wanted, member = row.get("requires"), str(row["new"]).split("/")[0]
        if row["at"] == kind and wanted and member in content:
            if wanted is True or content[member] in wanted:
                return member
    return None


def required_by(contract: Any) -> List[Tuple[str, Steps]]:
    """``(the name, the place that asks for it)`` of each extension of Forge that ``contract``, a
    0.8.0 one in either form, has to list in ``requiredExtensions``, once each."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    found: Dict[str, Steps] = {}

    def note(kind: str, node: Any, path: Steps) -> Any:
        extensions = _get(node, ("extensions",))
        if not isinstance(extensions, Mapping):
            return node
        for name in sorted(names() & set(extensions)):
            content = extensions[name]
            if name in found or kind not in _table()[name] or not isinstance(content, Mapping):
                continue
            member = _asks(name, kind, content)
            if member is not None:
                found[name] = (*path, "extensions", name, *([member] if member else []))
        return node

    _each(contract, note)
    return list(found.items())


def unlisted(contract: Any) -> List[Tuple[str, Steps]]:
    """Those of :func:`required_by` that ``requiredExtensions`` does not list."""
    listed = contract.get("requiredExtensions") if isinstance(contract, Mapping) else None
    listed = listed if isinstance(listed, list) else []
    return [(name, path) for name, path in required_by(contract) if name not in listed]


#: How many names of extensions that nothing here reads a refusal shows.
_MOST_NAMES = 5


def unused(contract: Any) -> List[Tuple[str, Steps, str]]:
    """``(the name, its path, what to say)`` of each extension of Forge that
    ``requiredExtensions`` of ``contract``, a 0.8.0 one in either form, lists and that no object
    has. Somebody wanted what it does, and nothing does it. An environment counts as an object,
    but not for an extension that protects, which has no place in one."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    required = contract.get("requiredExtensions")
    several = isinstance(required, list)
    listed = required if several else [required]
    wanted = [
        (each, ("requiredExtensions", *([index] if several else [])))
        for index, each in enumerate(listed)
        if isinstance(each, str) and each in names()
    ]
    if not wanted:
        return []
    chosen = {key: value for key, value in contract.items() if key != "environments"}
    here, anywhere = used(chosen), used(contract)
    missing = [
        (name, path)
        for name, path in wanted
        if name not in here and (name in protecting() or name not in anywhere)
    ]
    if not missing:
        return []
    others = sorted({str(path[-1]) for path, _held in _extensions(contract)} - names())
    hint = ""
    if others:
        shown = ", ".join(_cut(each) for each in others[:_MOST_NAMES])
        more = f" and {len(others) - _MOST_NAMES} more" if len(others) > _MOST_NAMES else ""
        hint = (
            f" The contract has extensions that Forge does not read: {shown}{more}. One of them "
            "is probably the one that was meant."
        )
    return [
        (
            name,
            path,
            f"the contract requires {name}, and no object of it has this extension, so nothing "
            f"of what it asks for would be done. Write the extension where it belongs, or take "
            f"the name out of requiredExtensions.{hint}",
        )
        for name, path in missing
    ]


def without_unused(contract: Any) -> Any:
    """``contract``, a part of one that was judged as a whole, whose ``requiredExtensions`` lists
    what the part still has: without the build or the output that is left out, a name may stand
    there for nothing. ``contract`` itself when there is none."""
    names_left_out = {name for name, _path, _said in unused(contract)}
    if not names_left_out:
        return contract
    required = contract["requiredExtensions"]
    kept = [name for name in required if name not in names_left_out]
    rest = {key: value for key, value in contract.items() if key != "requiredExtensions"}
    return {**rest, "requiredExtensions": kept} if kept and isinstance(required, list) else rest


def why_required(name: str) -> str:
    """What to say at the place for which ``requiredExtensions`` has to list ``name``."""
    if name in protecting():
        return (
            f"add {name} to requiredExtensions: a tool that does not know this extension would "
            "build, serve or share the data without what it protects."
        )
    return (
        f"add {name} to requiredExtensions: a tool that does not know this extension would "
        "build something else without this part."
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


def _extensions(contract: Any) -> Iterator[Tuple[Steps, Any]]:
    """``(its path, its content)`` of each extension, whoever owns it, wherever it stands in
    ``contract``; an object that two places share is visited once."""

    def steps(trail: Any) -> Steps:
        found: List[Any] = []
        while trail:
            trail, step = trail
            found.append(step)
        return tuple(reversed(found))

    seen, pending = set(), [(contract, None)]
    while pending:
        node, trail = pending.pop()
        if not isinstance(node, (Mapping, list)) or id(node) in seen:
            continue
        seen.add(id(node))
        items = list(node.items() if isinstance(node, Mapping) else enumerate(node))
        for key, value in reversed(items):
            if key == "extensions" and isinstance(value, Mapping):
                for name in value:
                    yield steps(((trail, key), name)), value[name]
            pending.append((value, (trail, key)))


def _ours(contract: Any) -> Iterator[Tuple[Steps, Any]]:
    """Those of :func:`_extensions` that this version of Forge reads."""
    ours = names()
    return ((path, content) for path, content in _extensions(contract) if path[-1] in ours)


def _marked(content: Any) -> bool:
    """Whether :func:`for_engines` has read this extension, or judged this contract."""
    return _get(content, (READ_MARK, "by")) is _BY_FORGE


@_bounded
def refuse_read(contract: Any) -> None:
    """Refuse the form for the engines where a written contract is asked for.

    Raises:
        ExtensionNotRead: at an extension that is read already, or for the whole contract.
    """
    if _marked(contract):
        raise ExtensionNotRead((), "this has the form for the engines already.")
    for path, content in _ours(contract):
        if _marked(content):
            raise ExtensionNotRead(path, "this has the form for the engines already.")


def refuse_unread(node: Any, *more: str) -> None:
    """Refuse ``node``, a contract, an output or a consumer that an engine is about to act on, when
    an extension in it that protects, or one of ``more``, was not read: its part is not at the
    place where the engine looks, so the engine would take the data for unprotected.

    Raises:
        ExtensionNotRead: with the place below ``node``.
    """
    extensions = _get(node, ("extensions",))
    if not isinstance(extensions, Mapping):
        return
    for name, content in extensions.items():
        if (name in protecting() or name in more) and not _marked(content):
            raise ExtensionNotRead(
                ("extensions", name),
                "this has the written form, in which no engine reads what the extension "
                "says. fluid_build.api.expand_extensions gives the form for the engines.",
            )


#: How like the name of an extension another name is when it is taken for a slip of the pen.
_NEAR, _NEAR_WHOLE = 0.6, 0.8


def _nearest(said: str, known: Mapping[str, str], least: float) -> Optional[str]:
    """The extension whose text in ``known`` (``{text: name}``) is most like ``said``."""
    from difflib import get_close_matches

    near = get_close_matches(said[:200], known, 1, least)
    return known[near[0]] if near else None


@lru_cache(maxsize=1)
def _words_of_protection() -> Dict[str, str]:
    """``{word: the extension}`` of what the extensions that protect hold, in lower case: each
    member, and the objects that none but them stand at. What another extension holds too, and a
    member that the core has as well, says nothing."""
    words: Dict[str, str] = {}
    others = {
        text
        for name, kinds in _table().items()
        if name not in protecting()
        for kind, parts in kinds.items()
        for text in (kind.split("/")[0], *(member for part in parts for member in part.members))
    }
    for name in sorted(protecting()):
        words[name[len(_FAMILY) + 1 :]] = name
        for kind, parts in _table()[name].items():
            kept = [m for p in parts if not isinstance(p, _Value) for m in p.members]
            for word in (kind.split("/")[0], *kept):
                if word not in others and word != "contract":
                    words[word.casefold()] = name
    return words


def _own_topic(said: str) -> Optional[str]:
    """What ``said``, a name in lower case, names as an extension of Forge: the part after
    Forge's own name, also where that is cut short or slipped, such as ``forge.privacy``.
    ``None`` for a name that somebody else may own."""
    if said.startswith(_FAMILY):
        return said[len(_FAMILY) :].strip(" .-_/")
    *owner, topic = said.split(".")
    own = {piece: piece for piece in _FAMILY.split(".")}
    if all(_nearest(piece.strip(), own, _NEAR_WHOLE) for piece in owner):
        return topic.strip(" -_/")
    return None


def _of_a_sibling(said: str) -> bool:
    """Whether ``said``, a name that is none of Forge's (:func:`_own_topic`), is of another
    product of the same owner, such as ``io.github.agenticstiger.flux.masking``. One that has
    Forge's name in its owner too is a slip, such as ``com.github.agenticstiger.forge.privacy``."""
    *owner, _topic = said.split(".")
    _io, _github, ours, product = _FAMILY.split(".")
    return ours in owner and product not in owner


def _protecting_meant(name: str, content: Any) -> Optional[str]:
    """The extension that protects for which ``name``, one that Forge does not read, was meant,
    going by the name and, where it is one of Forge's, by what ``content`` holds."""
    said, every, guards = name.casefold(), sorted(names()), protecting()
    topic = _own_topic(said)
    if topic is None:
        if _of_a_sibling(said):
            return None
        meant = _nearest(said, {each: each for each in every}, _NEAR_WHOLE)
        return meant if meant in guards else None
    words = _words_of_protection()
    for word, each in words.items():
        if word in topic:
            return each
    meant = _nearest(topic, {each[len(_FAMILY) + 1 :]: each for each in every}, _NEAR)
    if meant in guards:
        return meant
    meant = _nearest(topic, words, _NEAR_WHOLE)
    if meant is None and isinstance(content, Mapping):
        meant = next(
            (words[str(m).casefold()] for m in content if str(m).casefold() in words), None
        )
    return meant


def misnamed(contract: Any) -> List[Tuple[Steps, str]]:
    """``(its path, what to say)`` of each extension in a contract of 0.8.0 whose name is nearly
    that of one of Forge that protects, or is Forge's own, cut short or not, and names what one
    of them holds. FLUID lets a tool pass over a name that it does not know;
    here that would pass over what the author wanted hidden, so Forge refuses the name."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    found: List[Tuple[Steps, str]] = []
    for path, content in _extensions(contract):
        meant = None if path[-1] in names() else _protecting_meant(str(path[-1]), content)
        if meant is not None:
            said = (
                "this version of Forge reads no extension of this name, and it reads like one of "
                f"Forge that protects data. Write {meant}."
            )
            found.append((path, said))
    return found


def _topics_of_no_topic(contract: Any) -> List[Tuple[Steps, str]]:
    """``(its path, what to say)`` of each topic in the Kafka extension of a binding that is no
    Kafka topic, where nothing reads it."""
    found: List[Tuple[Steps, str]] = []
    (part,) = (
        p
        for p in _table()[KAFKA]["exposes/*/binding"]
        if isinstance(p, _Member) and p.new == ("topic",)
    )

    def note(kind: str, node: Any, path: Steps) -> Any:
        content = _get(node, ("extensions", KAFKA))
        if kind == "exposes/*/binding" and isinstance(content, Mapping) and "topic" in content:
            if not part.is_one(node):
                found.append(
                    (
                        (*path, "extensions", KAFKA, "topic"),
                        "this binding is no Kafka topic (platform kafka, format kafka_topic), "
                        "so nothing reads the topic.",
                    )
                )
        return node

    _each(contract, note)
    return found


def unread(contract: Any) -> List[Tuple[Steps, str]]:
    """``(its path, what to say)`` of what a contract of 0.8.0 says in an extension of Forge and
    nothing reads: an extension of a name that this version does not know (a slip of the pen, or
    one of a later version; FLUID lets a tool pass over one that the contract does not require),
    and a topic of a binding that is no Kafka topic; and an extension of somebody else that is
    named for what one of Forge protects (:func:`_named_for_protection`). What is refused is not
    here (:func:`misnamed`).
    """
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    found = _topics_of_no_topic(contract)
    topics = {name[len(_FAMILY) :]: name for name in sorted(names())}
    refused = {path for path, _said in misnamed(contract)}
    for path, _content in _extensions(contract):
        name = str(path[-1]).casefold()
        if path[-1] in names() or not name.startswith(_FAMILY) or path in refused:
            continue
        near = _nearest(name[len(_FAMILY) :], topics, _NEAR)
        meant = f"Did you mean {near}?" if near else f"It reads {', '.join(topics.values())}."
        said = (
            f"this version of Forge reads no extension of this name, so it has no effect. {meant}"
        )
        found.append((path, said))
    return [*found, *_named_for_protection(contract, refused)]


def _named_for_protection(contract: Any, refused: Set[Steps]) -> List[Tuple[Steps, str]]:
    """``(its path, what to say)`` of each extension that is named for the topic of one of Forge
    that protects, such as ``org.example.privacy``, at an object that could have that one and has
    it not. It may be another tool's, which Forge passes over, or the author took it for Forge's.
    Of another product of Forge's owner each word for what they hold counts, such as ``masking``."""
    found: List[Tuple[Steps, str]] = []
    topics = {name[len(_FAMILY) + 1 :]: name for name in sorted(protecting())}
    topics = {**topics, **{topic.rstrip("s"): name for topic, name in topics.items()}}
    for path, _content in _extensions(contract):
        if path[-1] in names() or path in refused:
            continue
        name = str(path[-1]).casefold()
        words = _words_of_protection() if _of_a_sibling(name) else topics
        owner = contract
        for step in path[:-2]:
            owner = owner[step]
        said = {words[word] for word in re.split(r"[^a-z0-9]+", name) if word in words}
        for ours in sorted(said - set(owner["extensions"])):
            if _kind(path[:-2]) in _table()[ours]:
                why = (
                    "Forge does not read this extension, so for Forge it hides and limits nothing "
                    f"here. If it was meant as the one of Forge, write {ours}."
                )
                found.append((path, why))
    return found


def _no_objects(contract: Any) -> List[Steps]:
    """The path of each ``extensions`` of ``contract``, one of 0.8.0, that is no object: what its
    author wanted there is not known, and it would be passed over."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    found: List[Steps] = []

    def note(kind: str, node: Any, path: Steps) -> Any:
        if isinstance(node, Mapping) and not isinstance(node.get("extensions", {}), Mapping):
            found.append((*path, "extensions"))
        return node

    _each(contract, note)
    return found


@_bounded
def for_engines(contract: Any) -> Any:
    """``contract`` as the engines read it: each part that an extension of Forge holds stands at
    its place of 0.7.7 too. ``contract`` itself when it has none, is older than 0.8.0 or has
    this form already; it is never changed. What an environment says is read once it is chosen.

    Raises:
        ExtensionNotRead: an extension of Forge stands where it does not belong, holds a member
            that is not its own or a part that the old place has too, equal or not, names
            something that the contract does not have, or has to stand in
            ``requiredExtensions`` and does not; ``requiredExtensions`` lists one that no object
            has (:func:`unused`); or an extension is nearly named as one of Forge that protects
            (:func:`misnamed`), or an ``extensions`` is no object.
    """
    read = _without_the_list_judged(contract)
    for _name, path, said in () if _marked(contract) else unused(read):
        raise ExtensionNotRead(path, said)
    return _judged(read)


@_bounded
def for_telling(contract: Any) -> Any:
    """:func:`as_told` of ``contract``, in either form or told before: telling twice gives what
    telling once gives. What is told keeps its ``requiredExtensions`` and holds none of them, so
    :func:`for_engines` refuses it for somebody who would act on it, and here the list is not
    judged: that is done where the contract is loaded.

    Raises:
        ExtensionNotRead: as :func:`for_engines`, but for the list: the text would say less about
            what is protected than the contract does.
    """
    return as_told(_without_the_list_judged(contract))


def _without_the_list_judged(contract: Any) -> Any:
    """:func:`for_engines`, but for a name of the list that no object has."""
    if _marked(contract):
        # Read and judged before. An engine may hold a part of such a contract, without the
        # build or the output that has an extension of the list.
        return _put_back(contract)
    for path in _no_objects(contract):
        raise ExtensionNotRead(path, "this is an object, with each extension under its name.")
    for path, said in misnamed(contract):
        raise ExtensionNotRead(path, said)
    read = _put_back(contract)
    for name, path in unlisted(read):
        raise ExtensionNotRead(path, why_required(name))
    return read


@_bounded
def for_findings(contract: Any) -> Any:
    """:func:`for_engines` for a check that only reports, and that says itself what
    ``requiredExtensions`` lacks (:func:`unlisted`) or lists for nothing (:func:`unused`), and
    what has a wrong name (:func:`misnamed`): the parts are read all the same, so that
    the check does not report them as missing too. Never for a command that acts."""
    return _as_judged(_put_back(contract))


def without_what_cannot_be_read(contract: Any) -> Any:
    """``contract`` for a check that only reports, where :func:`for_findings` refuses it and the
    check has said so: without the extensions of Forge, for the rules about the rest."""
    return _as_judged(at_old_places_only(contract))


def _as_judged(read: Any) -> Any:
    """``read`` with the mark of a contract that was judged: :func:`for_engines` takes it as it
    is, so a rule that asks for the form for the engines does not meet what was said already."""
    if not isinstance(read, Mapping) or READ_MARK in read:
        return read
    if not at_least(read.get("fluidVersion"), SINCE):
        return read
    return {**read, READ_MARK: {"by": _BY_FORGE}}


def _judged(read: Any) -> Any:
    """``read``, in the form for the engines, with a mark of its own when ``requiredExtensions``
    lists an extension of Forge: the list was judged, for the whole contract."""
    if not isinstance(read, Mapping):
        return read
    required = read.get("requiredExtensions")
    listed = required if isinstance(required, list) else []
    if any(isinstance(each, str) and each in names() for each in listed):
        return _as_judged(read)
    return read


def _put_back(contract: Any) -> Any:
    """``contract`` with each part at its old place too."""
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
        if _marked(content):
            continue
        if not content and name in protecting():
            raise ExtensionNotRead(here, "this extension is empty, so it protects nothing.")
        _refuse_unknown_members(content, parts, here)
        _together(name, kind, content, here)
        done = _Read(content, parts, made=[], put={})
        for part in parts:
            if part.present(content):
                node = part.put(node, content, here, done)
        mark = {"at": kind, "made": done.made, "put": done.put, "by": _BY_FORGE}
        node = _with(node, ("extensions", name), {**content, READ_MARK: mark})
    return node


def _refuse_unknown_members(content: Mapping[str, Any], parts: List[_Part], here: Steps) -> None:
    """Refuse a member of ``content`` that no part of ``parts`` keeps there, at either level."""
    known = sorted({member for part in parts for member in part.members})
    below: Dict[str, List[str]] = {}
    for part in parts:
        if isinstance(part, _Member) and len(part.new) > 1:
            below.setdefault(part.new[0], []).append(part.new[1])
    for member, held in content.items():
        if member not in known:
            why = f"this extension has no such member here. It has {', '.join(known)}."
            raise ExtensionNotRead((*here, member), why)
        if member not in below:
            continue
        inside = sorted(below[member])
        if not isinstance(held, Mapping):
            why = f"this is an object, with {' or '.join(inside)}."
            raise ExtensionNotRead((*here, member), why)
        for name in held:
            if name not in inside:
                why = f"this extension has no such member here. It has {', '.join(inside)}."
                why = _ELSEWHERE.get((here[-1], member, name), why)
                raise ExtensionNotRead((*here, member, name), why)


def _together(name: str, kind: str, content: Mapping[str, Any], here: Steps) -> None:
    """Refuse a member of the extension ``name`` without another one that it says nothing without."""
    for row in _entries()[name]["moves"]:
        if row["at"] == kind and row["new"] in content:
            for other in row.get("with", ()):
                if other not in content:
                    raise ExtensionNotRead((*here, row["new"]), f"{other} has to stand beside it.")


@dataclass(frozen=True)
class _Read:
    """What :func:`_read` did with one extension."""

    content: Mapping[str, Any]
    parts: List[_Part]
    #: Each object and list that was made for a part.
    made: List[str]
    #: Of each part that goes into the entries of a list: their places in it, in the order of
    #: the extension.
    put: Dict[str, List[int]]


def _read_by(extensions: Any, name: Any) -> Optional[_Read]:
    """The extension ``name`` as :func:`_read` left it; ``None`` when it did not read it."""
    content = _get(extensions, (name,))
    if not _marked(content):
        return None
    mark = content[READ_MARK]
    return _Read(
        content={key: value for key, value in content.items() if key != READ_MARK},
        parts=_table()[name][mark["at"]],
        made=mark["made"],
        put=mark["put"],
    )


@_bounded
def as_written(value: Any) -> Any:
    """``value``, a contract or any piece of one, as its author wrote it: without what
    :func:`for_engines` put into it. ``value`` itself when that did nothing to it."""
    return _written(value, {})


@_bounded
def as_told(value: Any) -> Any:
    """``value``, a contract in the form for the engines or any piece of one, without the
    extensions of Forge, for a text about it that somebody else reads: an export, a catalog
    entry, a page. What such a text says of a contract of 0.7.7 stands at its old place: that a
    column is masked and how, that an output is a data profile, who else writes one. No setting
    of it does. It is no contract to act on."""
    return _written(value, {}, told=True)


def told_entry(value: Any) -> Any:
    """``value`` with the members that others may learn, when it is an entry of a list that an
    extension of Forge holds and that stands by itself, as in a step of a plan; else ``value``."""
    for kinds in _table().values():
        for part in (each for parts in kinds.values() for each in parts):
            if isinstance(part, _Entries) and part.told and part.is_one(value):
                return {key: value[key] for key in part.told if key in value}
    return value


def _written(value: Any, done: Dict[int, Any], told: bool = False) -> Any:
    """:func:`as_written` of ``value``, or :func:`as_told`; ``done`` holds what was made of each
    object and list, so that one a YAML alias repeats is walked once."""
    if not isinstance(value, (Mapping, list)):
        return value
    if id(value) in done:
        return done[id(value)]
    if isinstance(value, list):
        items = [_written(item, done, told) for item in value]
        changed = any(a is not b for a, b in zip(items, value, strict=True))
        done[id(value)] = items if changed else value
        return done[id(value)]
    out: Any = {key: _written(item, done, told) for key, item in value.items()}
    changed = any(out[key] is not value[key] for key in value)
    if _marked(value):  # the mark of the contract itself, or an extension that stands alone
        out.pop(READ_MARK)
        changed = True
    extensions = value.get("extensions")
    held = extensions if isinstance(extensions, Mapping) else {}
    reads = [(name, read) for name in held if (read := _read_by(held, name)) is not None]
    for _name, read in reads:
        changed = True
        for part in read.parts:
            if part.present(read.content):
                out = (part.tell if told else part.take)(out, read)
    # Only now: one extension may have made the object that another one put a part into.
    made = {place for _name, read in reads for place in read.made}
    for place in sorted(made, key=lambda each: each.count("/"), reverse=True):
        steps = tuple(place.split("/"))
        if _get(out, steps, _NOTHING) in ({}, []):
            out = _without(out, steps)
    for name, read in reads:
        held_at = ("extensions", name)
        out = _without(out, held_at) if told else _with(out, held_at, read.content)
    if told and reads and not out["extensions"]:
        out = _without(out, ("extensions",))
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
            if read is None:
                continue
            for part in read.parts:
                found = part.written(path[end:], read)
                if found is not None and found[0] is _ABOVE:
                    return (*path[:end], *found[1:])
                if found is not None:
                    return (*path[:end], "extensions", name, *found)
        try:
            node = node[path[end]]
        except (KeyError, IndexError, TypeError):
            break
    return path


def held_below(node: Any) -> List[Tuple[Steps, Steps]]:
    """``(where the engines read it, where its author wrote it)``, both below ``node``, of each
    member that an extension of Forge put into ``node``, an object of the form for the engines."""
    extensions = _get(node, ("extensions",))
    found: List[Tuple[Steps, Steps]] = []
    for name in extensions if isinstance(extensions, Mapping) else ():
        read = _read_by(extensions, name)
        if read is None:
            continue
        for part in read.parts:
            if isinstance(part, _Member) and part.present(read.content):
                found.append((part.old, ("extensions", name, *part.new)))
    return found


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

    return _each(_without(contract, (READ_MARK,)) if _marked(contract) else contract, drop)


def places(contract: Any) -> List[Steps]:
    """Where an extension of Forge stands in ``contract``, belonging there or not."""
    return [path for path, _content in _ours(contract)]


def used(contract: Any) -> FrozenSet[str]:
    """The extensions of Forge that stand anywhere in ``contract``."""
    return frozenset(path[-1] for path in places(contract))


def _kind(path: Steps) -> Optional[str]:
    """Which kind of object takes an extension at ``path``; ``None`` for no such object."""
    if not path:
        return "contract"
    if path[:1] == ("consumers",) and len(path) == 2:
        return "consumers/*"
    if path[:1] == ("build",) and len(path) == 1:  # a legacy ``build:``
        return "builds/*"
    if path[:1] == ("builds",) and len(path) == 2:
        return "builds/*"
    if path[:1] != ("exposes",):
        return None
    if len(path) == 2:
        return "exposes/*"
    if path[2:] == ("binding",):
        return "exposes/*/binding"
    return "column" if len(path) > 4 and path[2:4] == ("contract", "schema") else None


def place_in_extension(contract: Any, path: Steps) -> Optional[Tuple[str, Steps]]:
    """``(the extension, the place in it)`` of what stands at ``path`` of ``contract``, a
    place of 0.7.7, when this version of Forge reads it from that extension; else ``None``."""
    path = tuple(path)
    for end in range(len(path) - 1, -1, -1):  # the object that takes the extension
        kind = _kind(path[:end])
        if kind is None:
            continue
        node = contract
        for step in path[:end]:
            node = node[step]
        for name, kinds in _table().items():
            for part in kinds.get(kind, []):
                for source, target in part.moves(node):
                    if path[end : end + len(source)] == source:
                        below = path[end + len(source) :]
                        return name, (*path[:end], "extensions", name, *target, *below)
    return None


def core_value(contract: Any, path: Steps) -> Optional[str]:
    """What the core says at ``path``, a place of 0.7.7 in ``contract``, instead of a value that stands in an
    extension of Forge; ``None`` for a part that leaves nothing behind."""
    node, kind = contract, _kind(tuple(path)[:-1])
    for step in path[:-1]:
        node = node[step]
    for kinds in _table().values():
        for part in kinds.get(kind or "", []):
            if isinstance(part, _Value) and part.old == tuple(path[-1:]) and any(part.moves(node)):
                return part.core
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
