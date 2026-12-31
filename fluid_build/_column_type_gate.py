# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column type of a 0.8.0 contract that does not read as one data type.

The 0.8.0 schema takes any text there, and says that a tool which writes it into a statement
reads it as a type first. ``fluid validate`` and every command that acts refuse such a text
here, before anything is written; ``--spec-only`` accepts it, as the specification does. An
older contract is not read: its schema limits the text.
"""

from __future__ import annotations

from typing import Any, Iterator, List, Mapping, Optional, Set, Tuple

from ._schema_versions import at_least
from ._tool_parts import SINCE, pointer
from .util.one_type import is_one_type, shortened

EVENT = "contract_column_type_not_read"


def columns_of(
    contract: Mapping[str, Any],
) -> Iterator[Tuple[int, str, Mapping[str, Any], Tuple[Any, ...]]]:
    """``(expose index, column name, column, path)`` of each column of each expose, nested
    ones too."""
    exposes = contract.get("exposes")
    pending: List[Tuple[Any, int, Tuple[Any, ...], str]] = []
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(expose, Mapping):
            continue
        declared = expose.get("contract")
        inside = declared.get("schema") if isinstance(declared, Mapping) else None
        for columns, path in (
            (inside, ("exposes", index, "contract", "schema")),
            (expose.get("schema"), ("exposes", index, "schema")),
        ):
            if isinstance(columns, list):
                pending.extend((column, index, (*path, i), "") for i, column in enumerate(columns))
    seen: Set[int] = set()  # a YAML alias can point back at its own column
    while pending:
        node, index, path, owner = pending.pop(0)
        if not isinstance(node, Mapping) or id(node) in seen:
            continue
        seen.add(id(node))
        name = str(node.get("name") or owner)
        yield index, name, node, path
        fields = node.get("fields")
        if isinstance(fields, list):
            pending.extend(
                (item, index, (*path, "fields", i), name) for i, item in enumerate(fields)
            )
        pending.extend(
            (node[key], index, (*path, key), name)
            for key in ("element", "key", "value")
            if key in node
        )


def unread_types(contract: Any) -> List[Tuple[Tuple[Any, ...], str]]:
    """The path of each type of a column of a 0.8.0 contract, nested ones too, that does not
    read as one data type, with what a person reads about it."""
    if not isinstance(contract, Mapping) or not at_least(contract.get("fluidVersion"), SINCE):
        return []
    found: List[Tuple[Tuple[Any, ...], str]] = []
    for _index, name, node, path in columns_of(contract):
        kind = node.get("type")
        # A type that is no text is the schema's to report.
        if isinstance(kind, str) and not is_one_type(kind):
            said = (
                f"{pointer((*path, 'type'))}: the type of column {shortened(name)} does not "
                f"read as one data type: {shortened(kind)}. Write one type, for example "
                "string, decimal(18,4) or array<struct<a:int>>."
            )
            found.append(((*path, "type"), said))
    return found


def why_not_act(contract: Any) -> Optional[Tuple[str, str]]:
    """``(the error's event, the reason)`` for :func:`_schema_versions.why_not_act`, or ``None``."""
    found = unread_types(contract)
    if not found:
        return None
    said = [message for _path, message in found[:5]]
    if len(found) > len(said):
        said.append(f"{len(found) - len(said)} more types do not read either.")
    return EVENT, " ".join(said)


def report(result: Any, contract: Any) -> None:
    """An error of ``fluid validate`` for each such type, on ``result``."""
    for path, message in unread_types(contract):
        result.add_error(message, event=EVENT, pointer=pointer(path))
