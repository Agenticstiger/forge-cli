# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The types that DuckDB names, such as ``STRUCT(id BIGINT, tags VARCHAR[])``, as trees, and the
names of columns in its SQL."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple, Union

from ._sql_safety import quote_ansi_string_literal

#: A type as a tree: a plain one is its text, a list ``("[]", type)``, an object ``("STRUCT",
#: {field: type})`` and a map ``("MAP", key, value)``.
Tree = Union[str, Tuple[Any, ...]]
NO_VALUE = '"NULL"'
_PART = re.compile(r'"(?:[^"]|"")*"|\[\d*\]|[(),]|[^\s(),"\[\]]+')


#: What follows a type, where DuckDB 1.5 writes ``STRUCT(BIGINT)`` for an object with the key
#: ``""``. A field that is called like a type is in quotes.
_NO_NAME = re.compile(r"[,()\[]|WITH\Z")


def quoted(name: str) -> str:
    """``name``, a column of a source, in the SQL of DuckDB, whatever is in it: the header of a
    spreadsheet can hold a line end. (``quote_identifier_for`` refuses such a name.)"""
    return '"' + name.replace('"', '""') + '"'


def tree_of(said: str) -> Tree:
    """The type ``said`` as a tree. The names of fields stay as DuckDB quotes them. An object with
    the key ``""`` is a plain type here, :func:`without_a_name`."""
    found = list(_PART.finditer(said))
    parts = [part[0] for part in found]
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
        word, start = parts[at], found[at].start()
        at += 1
        tree: Tree
        if word in ("STRUCT", "MAP") and parts[at : at + 1] == ["("]:
            fields: Dict[str, Tree] = {}
            nameless = False
            while parts[at] != ")":
                at += 1
                if word == "STRUCT" and not _NO_NAME.match(parts[at + 1]):
                    name = parts[at]
                    at += 1
                    fields[name] = one()
                else:
                    nameless |= word == "STRUCT"
                    fields[str(len(fields))] = one()
            at += 1
            tree = ("STRUCT", fields) if word == "STRUCT" else ("MAP", *fields.values())
            if nameless:
                tree = said[start : found[at - 1].end()]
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


def without_a_name(tree: Tree) -> bool:
    """Whether an object in ``tree`` has the key ``""`` and is a ``STRUCT`` for DuckDB, before 2.0:
    no SQL names such a type, and so there is no cast to it."""
    if isinstance(tree, str):
        return tree.startswith("STRUCT(")
    return any(without_a_name(part) for _, part in parts_of(tree))


def parts_of(tree: Tree) -> List[Tuple[str, Tree]]:
    """``(name, type)`` of what is directly in ``tree``."""
    if isinstance(tree, str):
        return []
    if tree[0] == "STRUCT":
        return list(tree[1].items())
    return [(str(number), part) for number, part in enumerate(tree[1:])]


def field_name(name: str) -> str:
    """The name of a field, as DuckDB gives it in a type: in quotes where it needs them."""
    return name if name.startswith('"') else f'"{name}"'


def bare(name: str) -> str:
    """The key that the field ``name`` of a type is, without the quotes of DuckDB."""
    return name[1:-1].replace('""', '"') if name.startswith('"') else name


def field_of(value: str, name: str) -> str:
    return f"({value}).{field_name(name)}"


def converted(value: str, said: Tree, kept: Tree, depth: int = 0) -> str:
    """``value``, of the type ``said``, as one of ``kept``, which has the same lists and objects, or
    fewer fields. Only a part that is another one is cast, and a part of ``JSON`` is made of its
    value: a cast would read a text as JSON, and the way over JSON cuts the digits of a decimal
    beside it."""
    if said == kept:
        return value
    if kept == NO_VALUE:
        return "NULL"
    if kept == "JSON":
        return f"to_json({value})"
    each, there = f"x{depth}", dict(parts_of(said))
    if kept[0] == "MAP" and said[0] == "MAP":
        key = converted(f"{each}.key", said[1], kept[1], depth + 1)
        held = converted(f"{each}.value", said[2], kept[2], depth + 1)
        entries = f"[struct_pack(k := {key}, v := {held}) FOR {each} IN map_entries({value})]"
        return f"CASE WHEN {value} IS NOT NULL THEN map_from_entries({entries}) END"
    if kept[0] == "MAP" and said[0] == "STRUCT":
        keys = ", ".join(quote_ansi_string_literal(bare(name)) for name in there)
        values = ", ".join(
            converted(field_of(value, name), part, kept[2], depth) for name, part in there.items()
        )
        return f"CASE WHEN {value} IS NOT NULL THEN map([{keys}], [{values}]) END"
    if isinstance(said, str) or isinstance(kept, str) or said[0] != kept[0]:
        return f"CAST({value} AS {text_of(kept)})"
    if kept[0] == "[]":
        return f"[{converted(each, there['0'], kept[1], depth + 1)} FOR {each} IN {value}]"
    fields = ", ".join(
        f"{field_name(name)} := {converted(field_of(value, name), there[name], part, depth)}"
        for name, part in parts_of(kept)
    )
    return f"CASE WHEN {value} IS NOT NULL THEN struct_pack({fields}) END"
