# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The column restrictions of a table that several exposes of one contract name.

A restriction stands on one expose and means a column of its table. Where forge itself picks a
column, it leaves out what another expose of the table restricts (:func:`restricted_on_table`). The
output ports serve each expose by its own rules, and :func:`shared_table_warnings` names the
exposes that differ. Whether two exposes name one table is the
answer of :func:`fluid_build._dataset_names.table_identities`, which folds a name as its engine
does and knows a table that two bindings label as two platforms (``postgres`` and ``pgvector``).
A view has a name of its own, so it is another table."""

from __future__ import annotations

import posixpath
import re
from typing import (
    Any,
    Callable,
    Dict,
    Hashable,
    Iterable,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

from fluid_build._dataset_names import location_parts, table_identities

from ._common import list_at
from .column_selection import ColumnSelectionError, restricted_columns, top_level_columns

__all__ = ["names_one_table", "restricted_on_table", "shared_table_warnings"]


#: A local database, which holds many tables: its path names none of them.
_DATABASE_FILE = (".duckdb", ".ddb", ".db", ".sqlite", ".sqlite3")


#: The name of one column, and not a path to a nested field or into a table.
_PLAIN = re.compile(r"[\w$ -]+")


def _location(expose: Any) -> Tuple[Mapping[str, Any], str]:
    """The expose's binding location, its table under ``table``, and its platform."""
    binding = expose.get("binding") if isinstance(expose, Mapping) else None
    location = binding.get("location") if isinstance(binding, Mapping) else None
    if not isinstance(binding, Mapping) or not isinstance(location, Mapping):
        return {}, ""
    if not location_parts(location)[2] and location.get("name"):  # as the MCP drivers read it
        location = {**location, "table": location["name"]}
    return location, str(binding.get("platform") or "").lower()


def _tables(expose: Any) -> Set[Hashable]:
    location, platform = _location(expose)
    found: Set[Hashable] = set()
    if location_parts(location)[2]:
        found.update(table_identities(location, platform))
    path = location.get("path")
    if platform == "local" and isinstance(path, str) and path:
        if not path.lower().endswith(_DATABASE_FILE):
            found.add(("file", posixpath.normpath(path)))
    return found


def names_one_table(first: Any, second: Any) -> bool:
    """Whether two exposes name one table: by its names, unless both say a host or an account
    and these differ."""
    if not _tables(first) & _tables(second):
        return False
    a, b = _location(first)[0], _location(second)[0]
    return all(
        not (a.get(key) and b.get(key)) or str(a[key]).lower() == str(b[key]).lower()
        for key in ("host", "account")
    )


def _unclear(expose: Any, other: Any, name: str) -> bool:
    """Whether ``name``, of a rule of ``other``, may mean a column of ``expose`` that neither
    schema tells: ``other`` declares none, and ``expose`` has no column of that name."""
    return not list_at(other, "contract", "schema") and top_level_columns(expose, name) is None


def _id_of(expose: Mapping[str, Any]) -> str:
    return str(expose.get("exposeId") or expose.get("id") or "?")


def restricted_on_table(expose: Any, exposes: Iterable[Any]) -> Dict[str, str]:
    """:func:`~fluid_build.policy.column_selection.restricted_columns` of ``expose``, and of every
    other of ``exposes`` that names its table, each column with the rule that says so. Raises
    :class:`~fluid_build.policy.column_selection.ColumnSelectionError` when the columns of a rule
    cannot be told, that of another expose included."""
    found = restricted_columns(expose)
    for other in exposes:
        if other is expose or not names_one_table(expose, other):
            continue
        where = f"exposes[{_id_of(other)}]"
        try:
            theirs = restricted_columns(other)
        except ColumnSelectionError as exc:
            raise ColumnSelectionError(
                f"{where}, which names the same table: {exc.reason}", exc.fix
            ) from None
        for name, at in theirs.items():
            if _unclear(expose, other, name):
                raise ColumnSelectionError(
                    f"{where}.{at}, on the same table, names {name!r}, which is no column of "
                    "this expose, and that expose declares no schema that says what it means",
                    f"Declare the columns of {where} in its contract.schema.",
                )
            # The other expose may declare no schema, or another part of the columns.
            for column in (name, *(top_level_columns(expose, name) or ())):
                found.setdefault(column, f"{where}.{at}, on the same table,")
    return found


def shared_table_warnings(
    contract: Any,
    *,
    second_is: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    embedded: Optional[Callable[[Mapping[str, Any]], Optional[Set[str]]]] = None,
) -> List[str]:
    """One message for each two exposes of ``contract`` on one table of which the first restricts
    a column that the second can hand on: both, the table, the columns and the way out. A rule of
    the first that cannot be read is said too. ``second_is`` picks the second exposes, and
    ``embedded`` gives the columns that a vector port hands on, ``None`` for another expose."""
    exposes = contract.get("exposes") if isinstance(contract, Mapping) else None
    named = [each for each in exposes or () if _tables(each)] if isinstance(exposes, list) else []
    out: List[str] = []
    for second in named:
        if second_is is not None and not second_is(second):
            continue
        only = embedded(second) if embedded is not None else None
        if only is not None and not only:
            continue  # it embeds nothing
        for first in named:
            if first is second or not names_one_table(first, second):
                continue
            location = _location(first)[0]
            parts = [str(part) for part in location_parts(location) if part]
            table = ".".join(parts) or str(location.get("path"))
            start = (
                f"exposes[{_id_of(first)}] and exposes[{_id_of(second)}] name one table, {table}"
            )
            try:
                theirs = restricted_columns(first)
            except ColumnSelectionError as exc:
                out.append(
                    f"{start}, and a rule of exposes[{_id_of(first)}] cannot be read "
                    f"({exc.reason}), so it is not known which columns it restricts. {exc.fix}"
                )
                continue
            unclear = [n for n in theirs if not _PLAIN.fullmatch(n) and _unclear(second, first, n)]
            if unclear:
                out.append(
                    f"{start}. A rule of exposes[{_id_of(first)}] names {unclear[0]!r}, and that "
                    f"expose declares no schema that says which column of exposes[{_id_of(second)}] "
                    f"it means. Declare the columns of exposes[{_id_of(first)}] in its "
                    "contract.schema."
                )
            columns = [c for c in _handed_on(second, theirs) if only is None or c in only]
            if columns:
                shown = ", ".join(repr(column) for column in columns)
                out.append(
                    f"{start}. exposes[{_id_of(first)}] restricts {shown}, and "
                    f"exposes[{_id_of(second)}] does not, so an output port on it can hand it "
                    f"on. Restrict it in exposes[{_id_of(second)}] too, or bind that expose to a view without it."
                )
    return out


def _handed_on(expose: Mapping[str, Any], restricted: Mapping[str, str]) -> List[str]:
    """The columns of ``expose`` among ``restricted`` that it does not restrict itself: those its
    schema declares, or all of them when it declares none."""
    try:
        own = {name.casefold() for name in restricted_columns(expose)}
    except ColumnSelectionError:
        return []  # the port refuses the expose for that rule
    found: Dict[str, None] = {}
    declared = list_at(expose, "contract", "schema")
    for name in restricted:
        for column in top_level_columns(expose, name) or (() if declared else (name,)):
            if column.casefold() not in own:
                found.setdefault(column)
    return list(found)
