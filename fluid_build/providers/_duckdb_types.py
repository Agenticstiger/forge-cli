# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The types that DuckDB names, such as ``STRUCT(id BIGINT, tags VARCHAR[])``, as trees, and the
names of columns in its SQL."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple, Union

#: A type as a tree: a plain one is its text, a list ``("[]", type)``, an object ``("STRUCT",
#: {field: type})`` and a map ``("MAP", key, value)``.
Tree = Union[str, Tuple[Any, ...]]
NO_VALUE = '"NULL"'
_PART = re.compile(r'"(?:[^"]|"")*"|\[\d*\]|[(),]|[^\s(),"\[\]]+')


def quoted(name: str) -> str:
    """``name``, a column of a source, in the SQL of DuckDB, whatever is in it: the header of a
    spreadsheet can hold a line end. (``quote_identifier_for`` refuses such a name.)"""
    return '"' + name.replace('"', '""') + '"'


def tree_of(said: str) -> Tree:
    """The type ``said`` as a tree. The names of fields stay as DuckDB quotes them."""
    parts = _PART.findall(said)
    at = 0

    def plain(word: str) -> str:
        nonlocal at
        while at < len(parts) and parts[at] not in (",", ")") and parts[at][0] != "[":
            end = parts.index(")", at) + 1 if parts[at] == "(" else at + 1  # DECIMAL(12,2)
            word += "".join(parts[at:end]) if parts[at] == "(" else f" {parts[at]}"
            at = end
        return word

    def one() -> Tree:
        nonlocal at
        word = parts[at]
        at += 1
        tree: Tree
        if word in ("STRUCT", "MAP") and parts[at : at + 1] == ["("]:
            fields: Dict[str, Tree] = {}
            while parts[at] != ")":
                at += 1
                if word == "STRUCT":
                    name = parts[at]
                    at += 1
                    fields[name] = one()
                else:
                    fields[str(len(fields))] = one()
            at += 1
            tree = ("STRUCT", fields) if word == "STRUCT" else ("MAP", *fields.values())
        else:
            tree = plain(word)
        while at < len(parts) and parts[at][0] == "[":
            tree = ("[]", tree)
            at += 1
        return tree

    return one()


def text_of(tree: Tree, no_value: str = NO_VALUE) -> str:
    """The type ``tree`` as text, with ``no_value`` for a field without any value."""
    if isinstance(tree, str):
        return no_value if tree == NO_VALUE else tree
    kind, *parts = tree
    if kind == "[]":
        return f"{text_of(parts[0], no_value)}[]"
    if kind == "MAP":
        return f"MAP({', '.join(text_of(part, no_value) for part in parts)})"
    fields = (f"{name} {text_of(part, no_value)}" for name, part in parts[0].items())
    return f"STRUCT({', '.join(fields)})"


def parts_of(tree: Tree) -> List[Tuple[str, Tree]]:
    """``(name, type)`` of what is directly in ``tree``."""
    if isinstance(tree, str):
        return []
    if tree[0] == "STRUCT":
        return list(tree[1].items())
    return [(str(number), part) for number, part in enumerate(tree[1:])]
