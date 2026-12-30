# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which experimental parts of its schema version a contract uses.

The parts are data, ``experimental_parts.json`` beside this module: each names members of the
bundled schema, and values of its enums, by JSON Pointer. A contract uses a part when it has one
of those members or values. The contract is walked beside the schema of the version it names:
through ``$ref``, ``allOf``, ``anyOf``, ``oneOf`` and the branch of an ``if`` that applies to the
object, so that a member counts only where the schema declares it.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Set, Tuple

from fluid_build._validation_issues import dotted
from fluid_build.util.ref_confinement import format_pointer

_DATA = Path(__file__).parent / "experimental_parts.json"
_SCHEMAS = Path(__file__).parent / "schemas"

#: A path in a contract: keys and list positions.
_Place = Tuple[Any, ...]


class Use(NamedTuple):
    """One experimental part a contract uses, and where."""

    name: str
    #: The first place, as a message writes a path, and as an RFC 6901 pointer.
    place: str
    pointer: str
    #: How many more places use the part.
    further_places: int


class Note(NamedTuple):
    """What ``fluid validate`` says of a contract that uses experimental parts: one line."""

    message: str
    #: In the order of the data file.
    parts: Tuple[Use, ...]


@lru_cache(maxsize=None)
def listed() -> Dict[str, Any]:
    """The data file, by schema version."""
    data: Dict[str, Any] = json.loads(_DATA.read_text(encoding="utf-8"))
    data.pop("$comment", None)
    return data


@lru_cache(maxsize=None)
def _validator(version: str) -> Any:
    from fluid_build.schema_manager import schema_validator

    path = _SCHEMAS / f"fluid-schema-{version}.json"
    return schema_validator(json.loads(path.read_text(encoding="utf-8")))


class _Walk:
    """One contract walked beside the schema of ``version``."""

    def __init__(self, version: str) -> None:
        self.validator = _validator(version)
        self.schema: Mapping[str, Any] = self.validator.schema
        self.members: Dict[str, List[str]] = {}
        self.values: Dict[str, List[Tuple[str, str]]] = {}
        for part in listed()[version]["parts"]:
            for pointer in part.get("members", ()):
                self.members.setdefault(pointer, []).append(part["name"])
            for pointer, values in part.get("values", {}).items():
                for value in values:
                    self.values.setdefault(pointer, []).append((value, part["name"]))
        #: The places of each part, in the order the contract writes them.
        self.found: Dict[str, Dict[_Place, None]] = {}
        self._open: Set[int] = set()

    def _at(self, ref: str) -> Any:
        node: Any = self.schema
        for token in ref[2:].split("/"):
            node = node[token.replace("~1", "/").replace("~0", "~")]
        return node

    def _expand(self, node: Any, pointer: str, value: Any, into: Dict[str, Any]) -> None:
        """``node`` and every subschema that applies to ``value`` in the same place."""
        if not isinstance(node, Mapping) or pointer in into:
            return
        into[pointer] = node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            self._expand(self._at(ref), ref[1:], value, into)
        for word in ("allOf", "anyOf", "oneOf"):
            for number, sub in enumerate(node.get(word, ())):
                self._expand(sub, f"{pointer}/{word}/{number}", value, into)
        if "if" in node:
            branch = "then" if self.validator.evolve(schema=node["if"]).is_valid(value) else "else"
            self._expand(node.get(branch), f"{pointer}/{branch}", value, into)

    def walk(self, value: Any, schemas: List[Tuple[Any, str]], place: _Place) -> None:
        """``value`` at ``place``, which ``schemas`` (each with its pointer) describe."""
        here: Dict[str, Any] = {}
        for node, pointer in schemas:
            self._expand(node, pointer, value, here)
        for pointer in here:
            for wanted, name in self.values.get(pointer, ()):
                if value == wanted:
                    self._uses(name, place)
        if not isinstance(value, (dict, list)) or id(value) in self._open:
            return
        self._open.add(id(value))  # a YAML alias can put an object inside itself
        if isinstance(value, dict):
            self._members(value, here, place)
        else:
            self._items(value, here, place)
        self._open.discard(id(value))

    def _uses(self, name: str, place: _Place) -> None:
        self.found.setdefault(name, {})[place] = None

    def _members(self, value: Dict[Any, Any], here: Dict[str, Any], place: _Place) -> None:
        for key, item in value.items():
            below: List[Tuple[Any, str]] = []
            for pointer, node in here.items():
                declared = node.get("properties", {})
                if key in declared:
                    child = f"{pointer}/properties{format_pointer((key,))}"
                    for name in self.members.get(child, ()):
                        self._uses(name, (*place, key))
                    below.append((declared[key], child))
                elif isinstance(node.get("additionalProperties"), Mapping):
                    below.append((node["additionalProperties"], f"{pointer}/additionalProperties"))
            self.walk(item, below, (*place, key))

    def _items(self, value: List[Any], here: Dict[str, Any], place: _Place) -> None:
        items = [
            (node["items"], f"{pointer}/items")
            for pointer, node in here.items()
            if isinstance(node.get("items"), Mapping)
        ]
        for number, item in enumerate(value):
            self.walk(item, items, (*place, number))


def experimental_note(contract: Any) -> Optional[Note]:
    """The note for the experimental parts ``contract`` uses, ``None`` when it uses none, or
    names a version the data file does not list."""
    version: Optional[Any] = contract.get("fluidVersion") if isinstance(contract, Mapping) else None
    if not isinstance(version, str) or version not in listed():
        return None
    walk = _Walk(version)
    walk.walk(contract, [(walk.schema, "")], ())
    uses = []
    for part in listed()[version]["parts"]:
        places = list(walk.found.get(part["name"], ()))
        if places:
            first = places[0]
            uses.append(Use(part["name"], dotted(first), format_pointer(first), len(places) - 1))
    if not uses:
        return None
    one = len(uses) == 1
    them = "it" if one else "them"
    message = (
        f"this contract uses {'an experimental part' if one else 'experimental parts'} of FLUID "
        f"{version}: {', '.join(use.name for use in uses)}. {'It works' if one else 'They work'} "
        f"in {version}. The promise that later versions accept {them} does not cover {them}: "
        f"{'it' if one else 'they'} can change or move in FLUID {listed()[version]['canChangeIn']}."
    )
    return Note(message, tuple(uses))
