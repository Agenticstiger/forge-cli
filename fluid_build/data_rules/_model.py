# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract's exposes as FLUID SQL/1 sees them: one :class:`Expose` per expose.

Each holds the expose's raw blocks (for paths and pointers) and its
:class:`~fluid_build.fluid_sql.Model`: the top-level columns of
``contract.schema`` with their FLUID SQL/1 types, enums and placeholders, and
the relationships of ``semantics.relationships`` resolved to their targets.
A model whose semantics declare a well-formed validity window also carries its
natural key and the columns stable per entity (the ``to`` of a dependency whose
``from`` is that key), and each link its ``toColumns`` and ``asOf``, so a path
through a link that reaches an entity reads as RFC-versioned-relationships §2 says.
Reads a contract of any shape without raising: an entry the schema refuses is
left out, so the lint still reports on the rest.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from fluid_build import fluid_sql as fs
from fluid_build._forge_extensions import DATA_RULES, used
from fluid_build._schema_versions import at_least
from fluid_build.forge_datamodel.semantics_builder import VersionWindow, version_window
from fluid_build.forge_datamodel.semantics_builder import nfc as nfc  # explicit re-export
from fluid_build.util.column_type import read_enum_list


def as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def has_invariants(fluid_version: Any, contract: Any = None) -> bool:
    """Whether a hint may name ``contract.invariants[]``: FLUID 0.8.0, previews included, has
    none of its own, so there only ``contract`` that keeps rules about data in Forge's
    extension does."""
    return not at_least(fluid_version, "0.8.0-0") or DATA_RULES in used(contract)


def as_dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


@dataclass
class Relationship:
    index: int
    name: str
    to: str
    from_columns: Tuple[str, ...]
    to_columns: Tuple[str, ...]
    shared_columns: Tuple[Any, ...]
    raw: Mapping[str, Any]
    #: The column whose date picks the target's version (``asOf``), or ``None``.
    as_of: Optional[str] = None


@dataclass
class Expose:
    index: int
    expose_id: str
    raw: Mapping[str, Any]
    model: fs.Model
    columns: Dict[str, Tuple[int, Mapping[str, Any]]] = field(default_factory=dict)
    relationships: Dict[str, Relationship] = field(default_factory=dict)
    #: The well-formed validity window of the expose's semantics, with its conventions.
    window: Optional[VersionWindow] = None

    @property
    def label(self) -> str:
        return f"exposes[{self.expose_id}]" if self.expose_id else f"exposes[{self.index}]"

    @property
    def contract(self) -> Mapping[str, Any]:
        return as_dict(self.raw.get("contract"))

    def column_label(self, name: str) -> str:
        return f"{self.label}.contract.schema[{name}]"

    def column_path(self, name: str) -> Tuple[Any, ...]:
        index = self.columns[name][0] if name in self.columns else 0
        return ("exposes", self.index, "contract", "schema", index)

    def relationship_label(self, name: str) -> str:
        return f"{self.label}.semantics.relationships[{name}]"


def enum_values(column: Mapping[str, Any]) -> Tuple[str, ...]:
    """The values a column's ``validationRules`` enum lists (RFC 2.3), read twice: split at
    commas (as the dbt bridge splits them) and at ``|`` too (as ``fluid test`` does), so a
    literal is refused only when neither reading lists it. A value written as a quoted string
    is read as SQL reads one, so ``'a, b'`` is one value and ``'O''Brien'`` is ``O'Brien``;
    a list with no quoted value reads as it always has."""
    values: Dict[str, None] = {}
    for rule in as_list(column.get("validationRules")):
        if not isinstance(rule, Mapping) or str(rule.get("type") or "").strip().lower() != "enum":
            continue
        constraint = rule.get("constraint")
        if not isinstance(constraint, str):
            continue
        for part in read_enum_list(constraint) + read_enum_list(constraint, "|,"):
            values.setdefault(nfc(part), None)
    return tuple(values)


def placeholder_lists(column: Mapping[str, Any]) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    block = as_dict(column.get("placeholders"))
    values = tuple(nfc(v) for v in as_list(block.get("values")) if isinstance(v, str) and v)
    prefixes = tuple(nfc(p) for p in as_list(block.get("prefixes")) if isinstance(p, str) and p)
    return values, prefixes


def declares_validity_window(expose: Mapping[str, Any]) -> bool:
    """Whether the expose's semantics declare a validity window (a slowly changing
    dimension): a dimension with ``typeParams.validityParams`` ``isStart`` or ``isEnd``."""
    semantics = as_dict(expose.get("semantics"))
    for dimension in as_list(semantics.get("dimensions")):
        params = as_dict(as_dict(as_dict(dimension).get("typeParams")).get("validityParams"))
        if params.get("isStart") is True or params.get("isEnd") is True:
            return True
    return False


def stable_columns(expose: Mapping[str, Any], key: Tuple[str, ...]) -> FrozenSet[str]:
    """The columns a dependency of ``expose`` makes stable per entity: its ``to`` where its
    ``from`` is exactly ``key``, the natural key (RFC-versioned-relationships §2.1)."""
    stable: Set[str] = set()
    for inv in as_list(as_dict(expose.get("contract")).get("invariants")):
        dep = as_dict(as_dict(inv).get("dependency"))
        sides = [
            [nfc(c) for c in as_list(dep.get(side)) if isinstance(c, str)]
            for side in ("from", "to")
        ]
        if sides[0] and sorted(sides[0]) == sorted(key):
            stable.update(sides[1])
    return frozenset(stable - set(key))


def _window(expose: Expose) -> None:
    """Attach the expose's well-formed window, its natural key and its stable columns."""
    window = version_window(as_dict(expose.raw.get("semantics")))
    if window is None:
        return
    expose.window = window
    key = nfc(window.key)
    if key in expose.columns:
        expose.model.natural_key = (key,)
        expose.model.stable_columns = stable_columns(expose.raw, (key,))


def _relationship(position: int, name: str, rel: Mapping[str, Any]) -> Relationship:
    """The :class:`Relationship` of one raw entry of ``semantics.relationships``, named
    ``name``: its columns and its ``asOf`` in NFC, a column list without its non-strings."""

    def names(key: str) -> Tuple[str, ...]:
        return tuple(nfc(c) for c in as_list(rel.get(key)) if isinstance(c, str))

    return Relationship(
        index=position,
        name=name,
        to=rel.get("to") if isinstance(rel.get("to"), str) else "",
        from_columns=names("fromColumns"),
        to_columns=names("toColumns"),
        shared_columns=tuple(nfc(c) for c in as_list(rel.get("sharedColumns"))),
        raw=rel,
        as_of=nfc(rel["asOf"]) if isinstance(rel.get("asOf"), str) else None,
    )


def build(contract: Mapping[str, Any]) -> List[Expose]:
    """Every expose of ``contract`` with an ``exposeId``, its model's links resolved."""
    exposes: List[Expose] = []
    for index, raw in enumerate(as_list(contract.get("exposes"))):
        if not isinstance(raw, Mapping):
            continue
        expose_id = raw.get("exposeId") if isinstance(raw.get("exposeId"), str) else ""
        model = fs.Model(name=f"exposes[{expose_id or index}]")
        model.validity_window = declares_validity_window(raw)
        expose = Expose(index, expose_id, raw, model)
        for position, column in enumerate(as_list(as_dict(raw.get("contract")).get("schema"))):
            if not isinstance(column, Mapping) or not isinstance(column.get("name"), str):
                continue
            name = nfc(column["name"])
            if name in expose.columns:
                continue
            declared = column.get("type") if isinstance(column.get("type"), str) else ""
            values, prefixes = placeholder_lists(column)
            expose.columns[name] = (position, column)
            model.columns[name] = fs.Column(
                name=name,
                declared=declared,
                type=fs.column_type(declared) if not column.get("fields") else None,
                enum=enum_values(column),
                placeholder_values=values,
                placeholder_prefixes=prefixes,
                required=column.get("required") is True,
            )
        semantics = as_dict(raw.get("semantics"))
        for position, rel in enumerate(as_list(semantics.get("relationships"))):
            if not isinstance(rel, Mapping) or not isinstance(rel.get("name"), str):
                continue
            name = nfc(rel["name"])
            if name in expose.relationships:
                continue
            expose.relationships[name] = _relationship(position, name, rel)
        _window(expose)
        exposes.append(expose)
    by_id = {e.expose_id: e for e in exposes if e.expose_id}
    for expose in exposes:
        for rel in expose.relationships.values():
            target = by_id.get(rel.to)
            expose.model.links[rel.name] = fs.Link(
                rel.name,
                target.model if target else None,
                target_name=rel.to,
                to_columns=rel.to_columns,
                as_of=rel.as_of,
            )
    return exposes


def by_id(exposes: List[Expose]) -> Dict[str, Expose]:
    return {e.expose_id: e for e in exposes if e.expose_id}


def target_of(expose: Expose, relationship: str, exposes: Dict[str, Expose]) -> Optional[Expose]:
    rel = expose.relationships.get(relationship)
    return exposes.get(rel.to) if rel else None
