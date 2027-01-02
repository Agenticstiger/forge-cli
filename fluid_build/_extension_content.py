# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The content of ``extensions``, kept out of what tells others about a contract.

From FLUID 0.8.0 ``extensions`` stands at the contract, an expose, its binding, a column, a
build, a consumed input, a consumer, an environment and an environment's expose. What it says is
written by and for a tool this data-product-forge may not know, so an export, a catalog entry,
the page of a plan, the record beside a table and what the MCP gateway hands a model leave it
out. What carries the contract as written keeps it: the plan, the bundle and what ``fluid
publish`` sends to the Command Center. A contract before 0.8.0 is never changed.

What an extension of Forge holds stands at its old place too in the form for the engines
(:mod:`fluid_build._forge_extensions`), and everything here leaves it out. What says that data is
protected stays, without its settings: that a column is masked and how, that an output is a data
profile, and who else writes one (:func:`fluid_build._forge_extensions.as_told`).
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, Callable, Dict, List, Mapping, Tuple

from fluid_build._open_names import reads_open_names

LOG = logging.getLogger("fluid.extensions")

#: A change to one value: ``(what it becomes, the names of the extensions it lost)``.
_Change = Callable[[Any, str, List[Tuple[str, str]]], Any]


def without_extensions(contract: Any) -> Tuple[Any, List[Tuple[str, str]]]:
    """``contract`` without the content of its extensions, and ``(place, names)`` of each one
    left out. ``contract`` itself when there is nothing to leave out; it is never changed."""
    if not reads_open_names(contract):
        return contract, []
    # Not on the path of ``fluid --help``.
    from fluid_build._forge_extensions import as_written

    left: List[Tuple[str, str]] = []
    written = as_written(contract)
    kept = _root(written, "the contract", left)
    told = _told(contract)
    return (kept if told is written else _root(told, "the contract", [])), left


def _told(contract: Any) -> Any:
    """``contract``, in either form, with what others may learn of Forge's extensions at the old
    places.

    Raises:
        ExtensionNotRead: an extension cannot be read, so the text would say less about what is
            protected than the contract does.
    """
    from fluid_build._forge_extensions import as_told, for_engines

    return as_told(for_engines(contract))


@lru_cache(maxsize=64)
def _say_once(line: str) -> None:
    LOG.warning("%s", line)


def leave_out_extensions(contract: Any, where: str, *, once: bool = False) -> Any:
    """:func:`without_extensions`, with one line saying what ``where`` left out. ``once`` is
    for a writer that runs for every table: the same line is said a single time."""
    kept, left = without_extensions(contract)
    if left:
        names = sorted({name for _place, found in left for name in found.split(", ")})
        places = [place for place, _found in left]
        more = f" and {len(places) - 4} more" if len(places) > 4 else ""
        line = (
            f"{where} left out the content of the extension(s) {', '.join(names)} "
            f"(at {', '.join(places[:4])}{more})"
        )
        if once:
            _say_once(line)
        else:
            LOG.warning("%s", line)
    return kept


def expose_without_extensions(contract: Any, expose: Any) -> Any:
    """``expose``, one of ``contract``'s, without the content of its extensions, its binding's
    and its columns'. ``expose`` itself when there is nothing to leave out."""
    if not reads_open_names(contract):
        return expose
    return _expose(_told_expose(contract, expose), "the expose", [])


def _told_expose(contract: Any, expose: Any) -> Any:
    """:func:`_told` of ``expose``, one output of ``contract``, which lists what is required."""
    from fluid_build._forge_extensions import as_told, for_findings

    alone = {"fluidVersion": contract.get("fluidVersion"), "exposes": [expose]}
    return as_told(for_findings(alone))["exposes"][0]


def leave_out_of_actions(actions: Any, contract: Any, where: str) -> Any:
    """``actions``, the steps of a plan of ``contract``, without the content of its extensions:
    a step repeats parts of the contract. A list of that name, such as
    ``properties.duckdb.extensions``, is a setting of a tool and stays."""
    if leave_out_extensions(contract, where) is contract:
        return actions

    from fluid_build._forge_extensions import as_told, told_entry

    def without(value: Any) -> Any:
        if isinstance(value, Mapping):
            if "exposeId" in value and isinstance(value.get("extensions"), Mapping):
                value = _told_expose(contract, value)
            value = told_entry(value)  # a mask that a step carries
            return {
                key: without(item)
                for key, item in value.items()
                if key != "extensions" or not isinstance(item, Mapping)
            }
        return [without(item) for item in value] if isinstance(value, list) else value

    return without(as_told(actions))


def _node(node: Any, place: str, left: List[Tuple[str, str]], **below: _Change) -> Any:
    """``node`` without its own ``extensions``, each key of ``below`` changed as it says."""
    if not isinstance(node, Mapping):
        return node
    out: Dict[Any, Any] = {}
    changed = False
    for key, value in node.items():
        if key == "extensions" and value:
            names = value if isinstance(value, Mapping) else ["?"]
            left.append((place, ", ".join(str(name)[:64] for name in names)))
            changed = True
            continue
        change = below.get(key)
        out[key] = value if change is None else change(value, _under(place, key), left)
        changed = changed or out[key] is not value
    return out if changed else node


def _under(place: str, key: str) -> str:
    return key if place == "the contract" else f"{place}.{key}"


def _each(change: _Change) -> _Change:
    def changed(items: Any, place: str, left: List[Tuple[str, str]]) -> Any:
        if not isinstance(items, list):
            return items
        out = [change(item, f"{place}[{index}]", left) for index, item in enumerate(items)]
        return out if any(a is not b for a, b in zip(out, items, strict=True)) else items

    return changed


def _leaf(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    """A binding, a build, a consumed input or a consumer: its own ``extensions`` only, since
    ``properties.duckdb.extensions``, say, is something else."""
    return _node(node, place, left)


def _column(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    """A column, and the columns a nested type has below it."""
    return _node(
        node, place, left, fields=_each(_column), element=_column, key=_column, value=_column
    )


def _shape(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    """``expose.contract``: its columns are the only place in it that takes an extension."""
    if not isinstance(node, Mapping):
        return node
    columns = node.get("schema")
    kept = _each(_column)(columns, f"{place}.schema", left)
    return node if kept is columns else {**node, "schema": kept}


def _expose(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    return _node(node, place, left, binding=_leaf, contract=_shape)


def _environment(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    return _node(node, place, left, exposes=_each(_expose))


def _environments(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    if not isinstance(node, Mapping):
        return node
    out = {name: _environment(value, f"{place}.{name}", left) for name, value in node.items()}
    return out if any(out[name] is not node[name] for name in node) else node


def _root(node: Any, place: str, left: List[Tuple[str, str]]) -> Any:
    return _node(
        node,
        place,
        left,
        exposes=_each(_expose),
        builds=_each(_leaf),
        build=_leaf,
        consumes=_each(_leaf),
        consumers=_each(_leaf),
        environments=_environments,
    )
