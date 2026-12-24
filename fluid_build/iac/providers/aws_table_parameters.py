# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The parameters of a partitioned Glue table: which ones the module leaves alone, and what
a change of its Athena partition projection means for the rows already there.

Glue keeps everything in one ``Parameters`` map: what forge writes on create, what crawlers,
engines and people add later, and the projection. An unpartitioned table ignores the whole
map (``aws._emit_glue``). A partitioned one cannot, since a new value of a projected key has
to reach the live table, and OpenTofu has no way to ignore every key but some. So:

* the module ignores, by key, each parameter forge writes and each one AWS sets, but never
  the projection's (:func:`ignored_parameters`);
* a live parameter neither names would be removed by the plan, so the engine asks which
  those are (:func:`unwritten_parameters`) and plans again leaving them alone
  (``cli/_apply_kept_parameters.py``);
* where the contract declares no projection, a live one is among those parameters, unless
  forge can have written it (:func:`_someone_elses_projection`);
* a projection change that is not proven to be a widening can hide rows, and is a line for
  the data-loss gate (:func:`projection_changes`).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from fluid_build.util.excerpt import excerpt

from ..table_hold import TableHold
from .aws_layout import (
    glue_table_updates,
    partition_trigger,
    plan_partition_keys,
    projection_can_be_written,
)

#: The table parameters that hold the Athena partition projection.
PROJECTION_PREFIX = "projection."
_ENABLED = "projection.enabled"

#: The parameters AWS sets on the table of an S3 path. The crawler's: "Parameters set on
#: Data Catalog tables by crawler"
#: (https://docs.aws.amazon.com/glue/latest/dg/table-properties-crawler.html). The last one
#: turns partition filtering on: "Creating partition indexes"
#: (https://docs.aws.amazon.com/glue/latest/dg/partition-indexes.html).
AWS_SET_PARAMETERS = (
    "CrawlerSchemaDeserializerVersion",
    "CrawlerSchemaSerializerVersion",
    "UPDATED_BY_CRAWLER",
    "averageRecordSize",
    "classification",
    "compressionType",
    "connectionName",
    "objectCount",
    "recordCount",
    "sizeKey",
    "skip.header.line.count",
    "typeOfData",
    "partition_filtering.enabled",
)

#: What a quoted string of the OpenTofu language holds as written: no quote or backslash,
#: and no ``$`` or ``%``, which open a template before ``{``.
_PLAIN_KEY_CHARACTER_RE = re.compile(r"[A-Za-z0-9_.:/-]", re.ASCII)

#: Values a gate line names before it counts the rest.
_VALUES_SHOWN = 10


def quoted(text: str) -> str:
    r"""``text`` as the inside of a quoted string of an OpenTofu expression.

    Every character outside a plain set is written as its ``\u`` escape, which OpenTofu
    decodes once it has read the string, so none can end the string or open a template."""
    return "".join(
        (
            char
            if _PLAIN_KEY_CHARACTER_RE.fullmatch(char)
            else (f"\\u{ord(char):04x}" if ord(char) <= 0xFFFF else f"\\U{ord(char):08x}")
        )
        for char in text
    )


def parameter_reference(key: str) -> str:
    """``parameters["<key>"]`` for ``ignore_changes``, whatever ``key`` holds: contract text
    (a column name in ``forge.pii.<column>``) or a key read from the live table."""
    return f'parameters["{quoted(key)}"]'


def ignored_parameters(written: Iterable[str]) -> List[str]:
    """The ``ignore_changes`` of a partitioned table's parameters: each one the module
    writes (``written``) and each one AWS sets, by key, but never the projection's."""
    keys = {key for key in written if not key.startswith(PROJECTION_PREFIX)}
    return [parameter_reference(key) for key in sorted(keys.union(AWS_SET_PARAMETERS))]


def unwritten_parameters(plan: Mapping[str, Any]) -> Dict[str, TableHold]:
    """``{address: hold}`` for each Glue table whose in-place update would remove live
    parameters the module does not write: someone or something else set them. The
    projection's are among them only where :func:`_someone_elses_projection` says so. The
    hold's ``attributes`` are their ``ignore_changes`` entries, and its ``drift`` their
    names."""
    found: Dict[str, TableHold] = {}
    for address, table, was, now in glue_table_updates(plan):
        if not (isinstance(was, Mapping) and isinstance(now, Mapping)):
            continue
        before, after = was.get("parameters") or {}, now.get("parameters") or {}
        theirs = _someone_elses_projection(plan, address, was, after)
        names = sorted(
            key
            for key in before
            if key not in after and (theirs or not key.startswith(PROJECTION_PREFIX))
        )
        if names:
            found[address] = TableHold(
                table=table,
                attributes=tuple(parameter_reference(name) for name in names),
                drift=tuple(names),
                why="the contract does not write these parameters",
            )
    return found


def _someone_elses_projection(
    plan: Mapping[str, Any], address: str, table: Mapping[str, Any], after: Mapping[str, Any]
) -> bool:
    """Is the live projection one to keep, of a ``table`` whose contract declares none
    (``after`` holds none)? A contract that declares one decides it.

    Forge counts as the writer when the table's layout trigger records a projection of keys
    with the same names as the table's, and the live one is one forge could write for them.
    Through 0.53.0 a change of the projection updated the record and made the table again.
    Since then the trigger ignores it, so the record stays as it was, also when a change of
    the keys makes the table again.

    Two cases are therefore judged wrongly. One that forge wrote is kept when the trigger
    records none for these keys: Athena goes on reading the partitions it projects, but not
    those of new values, registered or not. One set by hand waits for the gate, and the flag
    removes it, when the trigger records one and forge could have written it."""
    if any(key.startswith(PROJECTION_PREFIX) for key in after):
        return False
    parameters = table.get("parameters") or {}
    live = {k: str(v) for k, v in parameters.items() if k.startswith(PROJECTION_PREFIX)}
    keys = dict(plan_partition_keys(table) or [])
    columns, recorded = _by_column(live), _by_column(_recorded_projection(plan, address))
    written = (
        bool(keys)
        and set(recorded) == set(columns) == set(keys)
        and live.get(_ENABLED) == "true"
        and all(projection_can_be_written(keys[name], found) for name, found in columns.items())
    )
    return bool(live) and not written


def _recorded_projection(plan: Mapping[str, Any], address: str) -> Mapping[str, Any]:
    """The projection the layout trigger of the Glue table at ``address`` holds in the
    state, ``{}`` when it holds none."""
    trigger = f"terraform_data.{partition_trigger(address.partition('.')[2])}"
    for change in plan.get("resource_changes") or []:
        if isinstance(change, Mapping) and change.get("address") == trigger:
            before = (change.get("change") or {}).get("before") or {}
            held = before.get("input")
            recorded = held.get("projection") if isinstance(held, Mapping) else None
            return recorded if isinstance(recorded, Mapping) else {}
    return {}


# ── dropped partition keys ───────────────────────────────────────────────


def dropped_projections(
    plan: Mapping[str, Any], declared: Mapping[str, Mapping[str, Any]]
) -> Dict[str, TableHold]:
    """``{address: hold}`` for each Glue table whose partition keys the plan drops in place and
    that still has a live projection. The unpartitioned module ignores the whole ``parameters``
    map, which would keep it.

    Where the layout trigger in the plan's state shows that forge wrote the projection
    (:func:`_someone_elses_projection`), the hold's ``attributes`` are the ``ignore_changes``
    entries of every live and every ``declared`` parameter but the projection's, so a plan made
    with them removes only those, and ``drift`` names them. Where no trigger shows it,
    ``attributes`` is empty and it stays: without partition keys Athena ignores it."""
    found: Dict[str, TableHold] = {}
    for address, table, before, after in glue_table_updates(plan):
        if not isinstance(before, Mapping) or not _keys_dropped(before, after):
            continue
        parameters = before.get("parameters") or {}
        names = sorted(key for key in parameters if key.startswith(PROJECTION_PREFIX))
        if not names:
            continue
        attributes: Tuple[str, ...] = ()
        if not _someone_elses_projection(plan, address, before, {}):
            written = (declared.get(address) or {}).get("parameters") or {}
            # The module's text escapes the two template openers of OpenTofu.
            kept = {key.replace("$" * 2 + "{", "${").replace("%%{", "%{") for key in written}
            kept.update(parameters)
            attributes = tuple(parameter_reference(key) for key in sorted(kept.difference(names)))
        found[address] = TableHold(table=table, attributes=attributes, drift=tuple(names))
    return found


def _keys_dropped(before: Mapping[str, Any], after: Any) -> bool:
    """Does the table have partition keys, and the planned one none?"""
    return bool(plan_partition_keys(before)) and not plan_partition_keys(after)


# ── the data-loss gate ───────────────────────────────────────────────────


def projection_changes(plan: Mapping[str, Any]) -> List[str]:
    """One line per change of a live table's Athena projection that can hide rows.

    The files stay where they are, and Athena reads those the projection reaches. So a
    change passes only when every partition projected before is projected after: more
    ``enum`` values, or an ``integer`` range that holds the old one. Any other difference
    is a line, an order of the ``enum`` values aside. Turning projection on is one too:
    Athena then ignores the partitions registered in Glue. A table that loses every partition
    key has no projection to speak of: the key change is the gate's line."""
    lines: List[str] = []
    for _address, table, was, now in glue_table_updates(plan):
        if not (isinstance(was, Mapping) and isinstance(now, Mapping)) or _keys_dropped(was, now):
            continue
        before, after = was.get("parameters") or {}, now.get("parameters") or {}
        lines.extend(f"Glue table {excerpt(table)}: {what}" for what in _narrowed(before, after))
    return lines


def _narrowed(before: Mapping[str, Any], after: Mapping[str, Any]) -> List[str]:
    was, now = _enabled(before), _enabled(after)
    if not was and not now:
        return []
    if was and not now:
        return [
            "Athena partition projection is turned off; Athena then reads only the partitions "
            "registered in Glue, so rows whose partitions are not registered are not read. To "
            "keep it, declare the values of every key in the contract, with required: true"
        ]
    if now and not was:
        return [
            "Athena partition projection is turned on; Athena then ignores the partitions "
            "registered in Glue, and does not read rows whose key values the contract does "
            "not declare"
        ]
    old, new = _by_column(before), _by_column(after)
    found = (_column_change(name, old.get(name, {}), new.get(name, {})) for name in {**old, **new})
    return sorted(line for line in found if line)


def _enabled(parameters: Mapping[str, Any]) -> bool:
    return str(parameters.get(_ENABLED) or "").strip().lower() == "true"


def _by_column(parameters: Mapping[str, Any]) -> Dict[str, Dict[str, str]]:
    """``{column: {setting: value}}`` of the ``projection.<column>.<setting>`` parameters."""
    columns: Dict[str, Dict[str, str]] = {}
    for key, value in parameters.items():
        if key.startswith(PROJECTION_PREFIX) and key != _ENABLED:
            column, _, setting = key[len(PROJECTION_PREFIX) :].partition(".")
            columns.setdefault(column, {})[setting] = str(value)
    return columns


def _column_change(name: str, old: Mapping[str, str], new: Mapping[str, str]) -> Optional[str]:
    """What the change of one key's projection can hide, ``None`` when it hides nothing."""
    differing = {key for key in {**old, **new} if old.get(key) != new.get(key)}
    if not differing:
        return None
    column, kind = excerpt(name), old.get("type")
    if differing == {"values"} and kind == "enum" and old.get("values") and new.get("values"):
        kept = set(new["values"].split(","))
        gone = [value for value in dict.fromkeys(old["values"].split(",")) if value not in kept]
        if not gone:
            return None
        return (
            f"the projection of {column} drops {_shown(gone)}; the files of these partitions "
            "stay in S3, but Athena no longer reads them until the value is declared again"
        )
    if differing == {"range"} and kind == "integer":
        was, now = _bounds(old.get("range")), _bounds(new.get("range"))
        if was and now and now[0] <= was[0] and was[1] <= now[1]:
            return None
        return (
            f"the range of {column} goes from {excerpt(old.get('range') or 'none')} to "
            f"{excerpt(new.get('range') or 'none')}; the files of the partitions outside the "
            "new range stay in S3, but Athena no longer reads them"
        )
    return (
        f"the projection of {column} changes its {excerpt(', '.join(sorted(differing)))}; the "
        "files stay in S3, but Athena no longer reads those the new projection does not reach"
    )


def _bounds(text: Optional[str]) -> Optional[Tuple[int, int]]:
    """``(low, high)`` of an ``integer`` range, ``None`` when it is not two whole numbers.
    Neither is one with a leading zero: Athena takes ``0001,9999``, and does not say whether
    the paths it reads then have the zeros."""
    number = r"\s*(-?(?:0|[1-9]\d{0,29}))\s*"
    found = re.fullmatch(f"{number},{number}", text or "", re.ASCII)
    return (int(found[1]), int(found[2])) if found else None


def _shown(values: List[str]) -> str:
    more = len(values) - _VALUES_SHOWN
    shown = ", ".join(excerpt(value) or "an empty value" for value in values[:_VALUES_SHOWN])
    return f"{shown} and {more} more" if more > 0 else shown
