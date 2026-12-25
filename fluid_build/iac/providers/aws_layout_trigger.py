# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The layout trigger of a partitioned Glue table, as a saved plan shows it.

``aws._partition_table`` puts a table's partition keys into a ``terraform_data`` and names it
in the table's ``replace_triggered_by``. OpenTofu replaces the table when that trigger is
updated, and also when it is created: after the state was lost, the table is found and
imported, and the trigger is new.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.util.excerpt import excerpt

from ..table_layout import ReplacedLayout
from .aws_layout import partition_trigger

_TABLE = "aws_glue_catalog_table"
#: ``action_reason`` of a replacement a trigger asks for
#: (opentofu.org/docs/internals/json-format).
_BY_TRIGGER = "replace_by_triggers"

Keys = Tuple[Tuple[str, str], ...]


def replaced_layouts(plan: Mapping[str, Any]) -> List[ReplacedLayout]:
    """Each live Glue table the plan replaces because its layout trigger fires."""
    return [_described(address, before, after) for address, before, after in _replaced(plan)]


def _replaced(plan: Mapping[str, Any]) -> List[Tuple[str, Mapping[str, Any], Mapping[str, Any]]]:
    """``(address, live table, declared table)`` of each Glue table that the plan replaces for
    its trigger. One whose keys the plan does not show in full is left out."""
    found = []
    for address, change in changes_by_address(plan).items():
        if change.get("type") != _TABLE or change.get("action_reason") != _BY_TRIGGER:
            continue
        before, after = change["change"].get("before"), change["change"].get("after")
        if partition_keys(before) is not None and partition_keys(after) is not None:
            found.append((address, before, after))
    return found


def changes_by_address(plan: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    """``{address: resource change}`` of the managed resources in a saved plan."""
    return {
        str(change.get("address") or ""): change
        for change in plan.get("resource_changes") or []
        if isinstance(change, Mapping)
        and change.get("mode", "managed") == "managed"
        and isinstance(change.get("change"), Mapping)
    }


def trigger_address(table_address: str) -> str:
    """The address of the trigger of the Glue table at ``table_address``."""
    return f"terraform_data.{partition_trigger(table_address.partition('.')[2])}"


def partition_keys(table: Any) -> Optional[Keys]:
    """The partition keys of a table's values, in order, or ``None`` when they cannot be read
    in full. A provider that leaves them out shows none."""
    if not isinstance(table, Mapping):
        return None
    keys: List[Tuple[str, str]] = []
    listed = table.get("partition_keys")
    if listed is not None and not isinstance(listed, list):
        return None
    for key in listed or []:
        name = key.get("name") if isinstance(key, Mapping) else None
        kind = key.get("type") if isinstance(key, Mapping) else None
        if not (isinstance(name, str) and name and isinstance(kind, str) and kind):
            return None
        keys.append((name, kind))
    return tuple(keys)


def _location(table: Mapping[str, Any]) -> str:
    """The S3 location of a table's values, ``""`` when it is not shown."""
    descriptor = table.get("storage_descriptor")
    first = descriptor[0] if isinstance(descriptor, list) and descriptor else None
    location = first.get("location") if isinstance(first, Mapping) else None
    return location if isinstance(location, str) else ""


def _same_place(live: Any, declared: Any) -> bool:
    """Do both show one database, one table name and one location, the same?"""
    if not isinstance(live, Mapping) or not isinstance(declared, Mapping):
        return False
    shown = [(live.get(key), declared.get(key)) for key in ("database_name", "name")]
    shown.append((_location(live), _location(declared)))
    return all(isinstance(a, str) and a and a == b for a, b in shown)


def _described(address: str, before: Mapping[str, Any], after: Mapping[str, Any]) -> ReplacedLayout:
    table = _named(before)
    live, declared = partition_keys(before) or (), partition_keys(after) or ()
    why: List[str] = []
    keep: List[str] = []
    if live != declared:
        why.append(
            f"its partition keys are {_shown(live)}, and the contract declares {_shown(declared)}"
        )
        keep.append(_way_to_keep(live, declared))
    if table != _named(after):
        why.append(f"the contract names {_named(after)} in its place")
        keep.append("give the contract its name back")
    here, there = _location(before), _location(after)
    if here and there and here != there:
        why.append(f"its files are at {excerpt(here)}, and the contract names {excerpt(there)}")
        keep.append(f"set the bucket and path of its binding to {excerpt(here)}")
    record = not why and _same_place(before, after)
    if record:
        why.append(
            "it is as the contract declares it, but the OpenTofu state holds no record of its "
            "partition keys, or one of other keys"
        )
    elif not why:
        why.append("the plan does not show whether it is where the contract names it")
    return ReplacedLayout(
        address=address,
        table=table,
        why=f"Glue table {table} is deleted and made again: {', and '.join(why)}. Its files in "
        "S3 stay. Its versions, its registered partitions, the parameters set by hand and its "
        "Lake Formation permissions go with it",
        keep=", and ".join(keep),
        record=trigger_address(address) if record else "",
    )


def _named(table: Mapping[str, Any]) -> str:
    return excerpt(f"{table.get('database_name') or ''}.{table.get('name') or ''}")


def _way_to_keep(live: Keys, declared: Keys) -> str:
    if not live:
        return "take partitionBy out of its binding: the table has no partition keys"
    names = [name for name, _kind in live]
    if names != [name for name, _kind in declared]:
        return f"set partitionBy of its binding to the keys it has, in their order: {_listed(live)}"
    return f"declare these columns with the types the table has: {_shown(live)}"


def _shown(keys: Sequence[Tuple[str, str]]) -> str:
    return "(" + ", ".join(f"{excerpt(n)} {excerpt(k)}" for n, k in keys) + ")" if keys else "none"


def _listed(keys: Sequence[Tuple[str, str]]) -> str:
    return "[" + ", ".join(excerpt(name) for name, _kind in keys) + "]"
