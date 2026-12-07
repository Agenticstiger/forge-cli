# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The cover a private release states in its ``privacy`` block (profile format 1-6-0).

``covers`` is ``full`` when the release's noise bounds everything it published from the records,
and ``partial`` when it published more than that; ``leavesOut`` then names each part, one short
text per part. The release builds its document first and states the cover from the finished
document, by one scan that reads the same parts the engine's grade counts as released without
noise:

* a table's ``rowCount`` and ``periods``, a column's ``metrics``;
* a statistic of a column, a member of a ``history``, a clique, a column pair, a date pair, a
  calendar entry, a relationship or a query without a ``noise`` block;
* ``invariants``;
* each ``references`` entry that is not fixed public data: a table the unit does not reach, and
  that is the child of no ``relationships`` entry whose parent is reached or relates into a
  reached table (:func:`fixed_references`).

* a statistic that states data though it carries noise: a ``groupBy`` on a column that is not a
  category column, a ``groupByLink`` to a column that is not a category column of a table the
  document describes, and a ``sampleSize`` band whose ``min`` equals its ``max``;

A tracked column's ``structural`` pairs are no part of that list: they state a rule the contract
declares and nothing of the records.

The scan never guesses. A key, a member or a shape it does not know, a name it cannot write as a
text, or more parts than a cover may name gives ``None``, and the caller keeps what it wrote
before it stated a cover. A part is named by the names the document already holds, never by a
value or a count.
"""

from __future__ import annotations

import unicodedata
from typing import AbstractSet, Any, Collection, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build.profiler import document

__all__ = ["fixed_references", "leaves_out", "state"]

_TOP_LEVEL = frozenset(
    {
        "_producer",
        "_schemaURL",
        "encoding",
        "disclosureRules",
        "privacy",
        "tables",
        "relationships",
        "queries",
        "invariants",
        "references",
    }
)
_PRIVACY = frozenset({"measure", "privacyLoss", "privacyUnit", "publicStructure"})
_TABLE = frozenset(
    {
        "rowCount",
        "columns",
        "columnPairs",
        "periods",
        "cliques",
        "cliqueSelection",
        "datePairs",
        "calendar",
        "history",
    }
)
_COLUMN = frozenset({"domain", "metrics", "statistics"})
_RELATIONSHIP = frozenset({"parent", "child", "structural", "statistics", "dates", "exposure"})
_HISTORY_MEMBERS = ("versionsPerEntity", "firstStart", "versionLength", "chain", "lastVersion")
_HISTORY = frozenset({"entity", "start", "end", "columns", "reasons", *_HISTORY_MEMBERS})
_TRACKED = frozenset({"initial", "transitions", "structural"})
_CALENDAR = ("month", "dayOfWeek", "hourOfWeek")


class _Unclassified(Exception):
    """A document the scan cannot read part by part."""


def _name(value: Any) -> str:
    """A name the document holds, as text; ``_Unclassified`` when it cannot be written in one."""
    if (
        not isinstance(value, str)
        or not value
        or any(unicodedata.category(char) == "Cc" for char in value)
    ):
        raise _Unclassified
    return value


def _mapping(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _Unclassified
    return value


def _noisy(statistic: Any) -> bool:
    return isinstance(statistic, Mapping) and "noise" in statistic


def _known(found: Mapping[str, Any], allowed: AbstractSet[str]) -> None:
    if any(key not in allowed for key in found):
        raise _Unclassified


def _list(value: Any) -> Sequence[Any]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise _Unclassified
    return value


def _data_stated(
    statistic: Any, columns: Mapping[str, Any], tables: Mapping[str, Any]
) -> List[str]:
    """The ways one statistic states data though it may carry noise, as short neutral texts."""
    if not isinstance(statistic, Mapping):
        return []
    found: List[str] = []
    if "groupByLink" in statistic:
        link = statistic["groupByLink"]
        parent = link.get("parent") if isinstance(link, Mapping) else None
        owner = parent.get("table") if isinstance(parent, Mapping) else None
        table = tables.get(owner) if isinstance(owner, str) else None
        described = table.get("columns") if isinstance(table, Mapping) else None
        name = link.get("column") if isinstance(link, Mapping) else None
        target = (
            described.get(name)
            if isinstance(described, Mapping) and isinstance(name, str)
            else None
        )
        if not (isinstance(target, Mapping) and target.get("domain") == "category"):
            found.append("a statistic grouped through a link to a column that is not a category")
    if "groupBy" in statistic:
        by = statistic["groupBy"]
        target = columns.get(by) if isinstance(by, str) else None
        if not (isinstance(target, Mapping) and target.get("domain") == "category"):
            found.append("a statistic grouped by a column that is not a category")
    band = statistic.get("sampleSize")
    if isinstance(band, Mapping) and "min" in band and band.get("min") == band.get("max"):
        found.append("a statistic with a sample size band of one exact value")
    return found


def _data_parts(
    place: str,
    statistics: Sequence[Any],
    columns: Mapping[str, Any],
    tables: Mapping[str, Any],
    parts: List[str],
) -> None:
    for statistic in statistics:
        parts.extend(f"{text} in {place}" for text in _data_stated(statistic, columns, tables))


def fixed_references(
    names: Collection[str], reach: Collection[str], edges: Sequence[Tuple[str, str]]
) -> Tuple[str, ...]:
    """The references entries in *names* that are fixed public data, sorted.

    An entry is fixed when its table is not in *reach* and does not relate into it: it is the child
    of no ``(parent, child)`` of *edges* whose parent is reached, or relates into a reached table,
    transitively (PrivateSQL's secondary private relations). This is the grade's own reading of
    a 1-6-0 profile's ``relationships`` and ``follows``.
    """
    tainted = set(reach)
    grew = True
    while grew:
        grew = False
        for parent, child in edges:
            if parent in tainted and child not in tainted:
                tainted.add(child)
                grew = True
    return tuple(sorted(name for name in names if name not in tainted))


def _edges(found: Mapping[str, Any]) -> List[Tuple[str, str]]:
    edges: List[Tuple[str, str]] = []
    for relationship in _list(found.get("relationships")):
        ends = [
            _mapping(_mapping(relationship).get(end)).get("table") for end in ("parent", "child")
        ]
        edges.append((_name(ends[0]), _name(ends[1])))
    return edges


def _scan_table(
    name: str, table: Mapping[str, Any], parts: List[str], tables: Mapping[str, Any]
) -> None:
    _known(table, _TABLE)
    own = _mapping(table.get("columns", {}))
    place = f"table {name}"
    if "rowCount" in table:
        parts.append(f"the row count of table {name}")
    if table.get("periods"):
        parts.append(f"the periods of table {name}")
    for column_name, column in _mapping(table.get("columns", {})).items():
        _known(_mapping(column), _COLUMN)
        label = f"column {_name(column_name)} of table {name}"
        if column.get("metrics"):
            parts.append(f"the metrics of {label}")
        if any(not _noisy(each) for each in _list(column.get("statistics"))):
            parts.append(f"a statistic of {label} without noise")
        _data_parts(place, _list(column.get("statistics")), own, tables, parts)
    for key in ("columnPairs", "datePairs"):
        for pair in _list(table.get(key)):
            _data_parts(place, _list(_mapping(pair).get("statistics")), own, tables, parts)
    for pair in _list(table.get("columnPairs")):
        statistics = _list(_mapping(pair).get("statistics"))
        if not statistics or any(not _noisy(each) for each in statistics):
            names = [_name(each) for each in _list(pair.get("columns"))]
            parts.append(
                f"a statistic of the column pair {' and '.join(names)} of table {name} "
                "without noise"
            )
    for pair in _list(table.get("datePairs")):
        _mapping(pair)
        held = [*_list(pair.get("statistics")), pair.get("order")]
        if any(not _noisy(each) for each in held):
            parts.append(f"the date pairs of table {name} without noise")
            break
    for entry in _list(table.get("calendar")):
        if any(key in _mapping(entry) and not _noisy(entry[key]) for key in _CALENDAR):
            parts.append(f"the calendar of table {name} without noise")
            break
    if any(not _noisy(each) for each in _list(table.get("cliques"))):
        parts.append(f"a clique of table {name} without noise")
    if "history" in table:
        _scan_history(name, _mapping(table["history"]), parts, own, tables)


def _scan_history(
    name: str,
    held: Mapping[str, Any],
    parts: List[str],
    columns: Mapping[str, Any],
    tables: Mapping[str, Any],
) -> None:
    _known(held, _HISTORY)
    members: List[Any] = [held[key] for key in (*_HISTORY_MEMBERS, "reasons") if key in held]
    for column in _mapping(held.get("columns", {})).values():
        _known(_mapping(column), _TRACKED)
        members += [column[key] for key in ("initial", "transitions") if key in column]
    if any(not _noisy(each) for each in members):
        parts.append(f"a member of the history of table {name} without noise")
    _data_parts(f"the history of table {name}", members, columns, tables, parts)


def _scan_relationship(relationship: Mapping[str, Any], parts: List[str]) -> None:
    _known(relationship, _RELATIONSHIP)
    where = (
        f"the relationship from {_name(_mapping(relationship['parent']).get('table'))} to "
        f"{_name(_mapping(relationship['child']).get('table'))}"
    )
    for key in ("dates", "exposure"):
        if relationship.get(key):
            parts.append(f"the {key} of {where}")
    if any(not _noisy(each) for each in _list(relationship.get("statistics"))):
        parts.append(f"a statistic of {where} without noise")


def leaves_out(found: Mapping[str, Any], reach: Collection[str]) -> Optional[Tuple[str, ...]]:
    """The parts of the document *found* that its noise does not bound, sorted, or ``None``.

    *reach* are the tables the privacy unit reaches: the unit's expose and the tables its
    ``follows`` lead to. ``()`` says the cover is ``full``; ``None`` says the scan met something
    it cannot classify, and no cover may be stated. Each text is 1 to 256 characters, and there are
    at most 64 of them.
    """
    try:
        _known(found, _TOP_LEVEL)
        _known(_mapping(found.get("privacy", {})), _PRIVACY)
        parts: List[str] = []
        tables = _mapping(found.get("tables", {}))
        for name, table in tables.items():
            _scan_table(_name(name), _mapping(table), parts, tables)
        for relationship in _list(found.get("relationships")):
            _scan_relationship(_mapping(relationship), parts)
        for query in _list(found.get("queries")):
            statistics = _list(_mapping(query).get("statistics"))
            if not statistics or any(not _noisy(each) for each in statistics):
                parts.append(f"a statistic of the query {_name(query.get('name'))} without noise")
            unit = _mapping(query).get("unit")
            owner = unit.get("table") if isinstance(unit, Mapping) else None
            held = tables.get(owner) if isinstance(owner, str) else None
            columns = held.get("columns") if isinstance(held, Mapping) else None
            _data_parts(
                f"the query {_name(query.get('name'))}",
                statistics,
                columns if isinstance(columns, Mapping) else {},
                tables,
                parts,
            )
        if found.get("invariants"):
            parts.append("the invariants")
        references = found.get("references")
        if references is not None:
            fixed = fixed_references(
                [_name(each) for each in _mapping(references)], reach, _edges(found)
            )
            parts.extend(
                f"the rows of reference table {each}" for each in references if each not in fixed
            )
    except _Unclassified:
        return None
    named = tuple(sorted(set(parts)))
    if len(named) > document.MOST_LEAVES_OUT or any(
        len(each) > document.MOST_LEAVES_OUT_CHARACTERS for each in named
    ):
        return None
    return named


def state(found: Dict[str, Any], named: Sequence[str]) -> None:
    """Write the cover into *found*'s ``privacy`` block: ``full``, or ``partial`` naming *named*."""
    privacy = found["privacy"]
    if named:
        privacy["covers"] = "partial"
        privacy["leavesOut"] = list(named)
    else:
        privacy["covers"] = "full"
        privacy.pop("leavesOut", None)
