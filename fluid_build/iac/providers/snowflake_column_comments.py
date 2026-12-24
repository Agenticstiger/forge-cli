# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The descriptions of columns of Snowflake tables that already exist.

The module writes a column's ``comment`` when it creates the table and ignores ``column`` after
that (the build owns the columns), so a changed description never reaches the table. This finds
the columns whose live comment differs from what the module would write, and builds a module of
its own that alters them, one statement per table. That module is applied once and its state is
thrown away: a resource that depended on the live comments would never settle.

A column is left alone when the contract gives it no description (a comment there may be somebody
else's), when the table does not have it, or when its table is not in this product's state. Live
comments are compared and never carried further: nothing here puts one in a statement.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .snowflake_quality import literal

#: Each table resource with the statement that alters it.
_ALTER = {
    "snowflake_table": "ALTER TABLE",
    "snowflake_iceberg_table": "ALTER ICEBERG TABLE",
}


@dataclass(frozen=True)
class TableUpdate:
    """One table and the columns whose comment is to be written."""

    address: str
    #: ``(database, schema, table)`` as the state has them.
    table: Tuple[str, str, str]
    #: ``(column as the table has it, description)``.
    columns: Tuple[Tuple[str, str], ...]


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _read(text: str) -> str:
    """A module string as OpenTofu reads it: the template escapes of ``render_tofu_json``."""
    return text.replace("$${", "${").replace("%%{", "%{")


def _written(text: str) -> str:
    return text.replace("${", "$${").replace("%{", "%%{")


def _live_name(name: str, live: Mapping[str, str]) -> Optional[str]:
    """``name`` as the table has it: exactly, else the one column that differs only in case."""
    if name in live:
        return name
    same = [other for other in live if other.casefold() == name.casefold()]
    return same[0] if len(same) == 1 else None


def _tables_in(state: Iterable[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    """The values of each table the ``state`` holds, by its address."""
    return {
        f"{entry.get('type')}.{entry.get('name')}": entry.get("values") or {}
        for entry in state or []
        if isinstance(entry, Mapping) and entry.get("type") in _ALTER
    }


def _differing(body: Mapping[str, Any], values: Mapping[str, Any]) -> Tuple[Tuple[str, str], ...]:
    """The columns of one module table whose description is not the live comment."""
    live = {
        str(column["name"]): str(column.get("comment") or "")
        for column in values.get("column") or []
        if isinstance(column, Mapping) and column.get("name")
    }
    found = []
    for column in body.get("column") or []:
        wanted = _read(str(column.get("comment") or ""))
        name = _live_name(_read(str(column.get("name") or "")), live)
        if wanted and name is not None and live[name] != wanted:
            found.append((name, wanted))
    return tuple(found)


def updates(module: Mapping[str, Any], state: Iterable[Mapping[str, Any]]) -> List[TableUpdate]:
    """What differs between the columns of ``module``'s tables and the ``state``'s."""
    held = _tables_in(state)
    found: List[TableUpdate] = []
    for kind in _ALTER:
        for label, body in ((module.get("resource") or {}).get(kind) or {}).items():
            address = f"{kind}.{label}"
            values = held.get(address) or {}
            database, schema, name = (values.get(key) for key in ("database", "schema", "name"))
            if not all(isinstance(part, str) and part for part in (database, schema, name)):
                continue
            columns = _differing(body, values)
            if columns:
                found.append(TableUpdate(address, (str(database), str(schema), str(name)), columns))
    return found


def statement(update: TableUpdate) -> str:
    """The one statement that writes ``update``'s comments."""
    alter = _ALTER[update.address.split(".", 1)[0]]
    relation = ".".join(_quoted(part) for part in update.table)
    columns = ", ".join(
        f"COLUMN {_quoted(name)} COMMENT {literal(text)}" for name, text in update.columns
    )
    return f"{alter} {relation} ALTER ({columns})"


def document(module: Mapping[str, Any], found: Sequence[TableUpdate]) -> Dict[str, Any]:
    """A module that runs the statements with ``module``'s own provider, and holds nothing else."""
    out: Dict[str, Any] = {
        key: module[key] for key in ("terraform", "provider", "variable") if key in module
    }
    # No backend and no state encryption: the state holds the new texts only, and is removed
    # with the folder.
    if "terraform" in out:
        out["terraform"] = {
            key: value
            for key, value in out["terraform"].items()
            if key in ("required_providers", "required_version")
        }
    out["resource"] = {
        "snowflake_execute": {
            f"comments_{number}": {
                "execute": _written(statement(update)),
                "revert": "SELECT 'the column comments stay'",
            }
            for number, update in enumerate(found)
        }
    }
    return out
