# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Declared columns a Snowflake table does not have yet, which a new object would read.

The module leaves a table's columns to the build that writes them (``column`` is in the table's
``ignore_changes``) and is applied before that build. So when one change adds a column to a table
that exists and something that reads it, Snowflake refuses the reader: a semantic view, after the
old one and its grants are dropped, a data metric function, or a storage lifecycle policy, after
the one the table had is taken off. :func:`plan_unbuilt_columns` finds that in the saved plan,
for the plan review's stop (``cli/_apply_new_columns.py``), and with it the tables the same plan
puts a mask or a row filter back on, for which the review does not stop.

A column counts when all of this holds:

* the plan creates the reader, alone or as the second half of a replacement (a view whose comment
  alone changes is altered in place, and reads nothing again), or updates the attachment of a
  storage lifecycle policy, which takes the old policy off the table and puts the new one on;
* the reader is one the module writes: the compiled semantic views
  (:func:`~.snowflake_semantics.plan_semantic_views`), quality rules
  (:func:`~.snowflake_quality.plan_quality`) and expiries
  (:func:`~.snowflake_lifecycle.age_columns`), so an expose that gets no view reads nothing here;
* the table's planned ``column`` is known and holds no such name in any case. On a table that
  stays, that is what the table has, not what the contract declares; on one the plan creates or
  replaces, it is every declared column. A name that is there in another case is a different
  fault, which a build of the declared columns does not mend.

The age column of an expiry counts as well when the table has it with another type than the
contract declares: Snowflake refuses the policy (003554), after the old one is taken off, and only
the build changes the type.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterator, List, Mapping, Set, Tuple

from fluid_build._errors import spell
from fluid_build.observability.secret_redactor import collect_secret_values

from ..naming import safe_ident
from . import snowflake_lifecycle, snowflake_quality, snowflake_semantics
from .snowflake_policy_removal import name_parts
from .snowflake_semantics import LogicalTable, SemanticView

#: One column something reads: its table's address in the module, the table's name, the column as
#: the module writes it, and the place in the contract that reads it.
_Read = Tuple[str, Tuple[str, str, str], str, str]

#: ``(address, column) -> whether the table at that address is known not to have the column``.
_Missing = Callable[[str, str], bool]

_MASK_APPLICATION = "snowflake_table_column_masking_policy_application"
_RELATIONS = ("snowflake_table", "snowflake_iceberg_table", "snowflake_view")


def _shown(text: Any) -> str:
    """Contract text on the line that names it: spelled, a line break too."""
    return "\\n".join(spell(str(text), "").split("\n"))


def _changes(plan: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    """Each managed resource's planned change, by its address."""
    return {
        str(entry.get("address")): entry["change"]
        for entry in plan.get("resource_changes") or []
        if isinstance(entry, Mapping)
        and entry.get("mode", "managed") == "managed"
        and isinstance(entry.get("change"), Mapping)
    }


def _columns_after(change: Any) -> Set[str]:
    """The case-folded names of the columns the table has once the plan is applied, or the empty
    set when the plan does not say (no change for it, or a name not known yet)."""
    after = change.get("after") if isinstance(change, Mapping) else None
    columns = after.get("column") if isinstance(after, Mapping) else None
    if not isinstance(columns, list):
        return set()
    names = [c.get("name") if isinstance(c, Mapping) else None for c in columns]
    if not all(isinstance(name, str) for name in names):
        return set()
    return {str(name).casefold() for name in names}


def _lacks(change: Any, column: Any) -> bool:
    """Whether the table is known not to have ``column``, in any case."""
    there = _columns_after(change)
    return bool(there) and str(column).casefold() not in there


def _other_type(change: Any, column: str, declared: str) -> str:
    """The type the table has ``column`` with, without a precision, when that is known not to be
    ``declared``; else ``""``. ``TIMESTAMP`` and ``DATETIME`` stand for one of the three timestamp
    types, so they only say that it is no ``DATE``."""
    after = change.get("after") if isinstance(change, Mapping) else None
    columns = after.get("column") if isinstance(after, Mapping) else None
    for held in columns if isinstance(columns, list) else []:
        if not isinstance(held, Mapping) or held.get("name") != column:
            continue
        kind = held.get("type")
        base = kind.split("(", 1)[0].strip().upper() if isinstance(kind, str) else ""
        alike = ("", declared) if declared == "DATE" else ("", declared, "TIMESTAMP", "DATETIME")
        return "" if base in alike else base
    return ""


def _names(declared: Any, column: str) -> bool:
    return isinstance(declared, str) and declared.strip().casefold() == column.casefold()


def _entries(semantics: Mapping[str, Any], kind: str) -> Iterator[Tuple[int, Mapping[str, Any]]]:
    for position, entry in enumerate(semantics.get(kind) or []):
        if isinstance(entry, Mapping):
            yield position, entry


def _dimension_places(exposure: Mapping[str, Any], where: str, column: str) -> Iterator[str]:
    """The entities and dimensions that read ``column``. The view holds two of them with one name
    and one expression as one dimension, and both have to be named."""
    semantics = exposure.get("semantics")
    for kind in ("entities", "dimensions"):
        for position, entry in _entries(semantics if isinstance(semantics, Mapping) else {}, kind):
            raw = entry.get("expr") or entry.get("name")
            if any(_names(name, column) for name in (raw, *snowflake_semantics._named_in(raw))):
                yield f"{where} semantics.{kind}[{position}]"


def _join_places(
    view: SemanticView, exposure: Mapping[str, Any], table: LogicalTable, column: str
) -> Iterator[str]:
    """The relationships of the view's expose that join on ``column`` of ``table``."""
    semantics = exposure.get("semantics")
    for position, entry in _entries(
        semantics if isinstance(semantics, Mapping) else {}, "relationships"
    ):
        ours = table is view.tables[0]
        named = entry.get("fromColumns") if ours else entry.get("toColumns")
        if not ours and str(entry.get("to") or "") != table.expose_id:
            continue
        if any(_names(name, column) for name in named or []):
            yield f"{view.where} semantics.relationships[{position}]"


def _inputs(entry: Mapping[str, Any]) -> List[Any]:
    """The measures and metrics a metric is computed from, as the view's compiler reads them."""
    kind = str(entry.get("type") or "")
    if kind == "simple":
        return [entry.get("measure")]
    if kind != "ratio":
        return list(snowflake_semantics._named_in(entry.get("expr")))
    found = entry.get("inputMetrics")
    listed = [*(found if isinstance(found, list) else []), None, None]
    return [entry.get("numerator") or listed[0], entry.get("denominator") or listed[1]]


def _metric_places(view: SemanticView, exposure: Mapping[str, Any], names: Set[str]) -> List[str]:
    """The metrics of the view's expose that rest on the measures and metrics ``names``
    (case-folded), directly or through another: they cannot stay when those are taken out."""
    semantics = exposure.get("semantics")
    metrics = list(_entries(semantics if isinstance(semantics, Mapping) else {}, "metrics"))
    held = set(names)
    places: Dict[int, str] = {}
    reached = -1
    while reached != len(places):  # each round reaches the metrics on those of the last one
        reached = len(places)
        for position, entry in metrics:
            if position in places:
                continue
            if any(isinstance(n, str) and n.strip().casefold() in held for n in _inputs(entry)):
                held.add(str(entry.get("name")).strip().casefold())
                places[position] = f"{view.where} semantics.metrics[{position}]"
    return [places[position] for position in sorted(places)]


def _view_reads(
    contract: Mapping[str, Any], view: SemanticView, missing: _Missing
) -> Iterator[_Read]:
    """Every missing column the view reads, once for each place that reads it."""
    exposes = {
        snowflake_semantics._expose_id(exposure, index): (index, exposure)
        for index, exposure in snowflake_semantics._eligible(contract)
    }
    for table in view.tables:
        index, exposure = exposes[table.expose_id]
        where = snowflake_semantics._where(exposure, index)
        address = ".".join(table.resource)
        relation = (table.database, table.schema, table.table)
        for column in snowflake_semantics._exact(exposure).values():
            if not missing(address, column):
                continue
            fields = [
                f
                for f in view.dimensions + view.metrics
                if f.table == table.alias and column in f.reads
            ]
            measured = {f.name.casefold() for f in fields if f.kind == "metric"}
            joined = any(
                (r.table == table.alias and column in r.columns)
                or (r.target == table.alias and column in r.target_columns)
                for r in view.relationships
            )
            places = [f.what for f in fields]
            if fields:
                places.extend(_dimension_places(exposure, where, column))
            if measured:
                places.extend(_metric_places(view, exposure, measured))
            if joined:
                places.extend(_join_places(view, exposes[view.expose_id][1], table, column))
            for place in places:
                yield address, relation, column, place


def _expiry_reads(
    contract: Mapping[str, Any], cid: str, created: Set[str], missing: _Missing
) -> Iterator[_Read]:
    """The missing age columns the plan attaches a storage lifecycle policy on."""
    for attachment, address, expiry, places in snowflake_lifecycle.age_columns(contract, cid):
        if attachment in created and missing(address, expiry.column):
            for place in places:
                relation = (expiry.database, expiry.schema, expiry.table)
                yield address, relation, expiry.column, place


def _mistyped_ages(
    contract: Mapping[str, Any], created: Set[str], changes: Mapping[str, Mapping[str, Any]]
) -> Iterator[str]:
    """One line for each age column the plan attaches a policy on that its table has with another
    type than the contract declares."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    for attachment, address, expiry, places in snowflake_lifecycle.age_columns(contract, cid):
        if attachment not in created:
            continue
        held = _other_type(changes.get(address), expiry.column, expiry.column_type)
        if held:
            relation = ".".join((expiry.database, expiry.schema, expiry.table))
            yield (
                f"table {_shown(relation)} has column {_shown(expiry.column)} as {_shown(held)} "
                f"and not yet as the {expiry.column_type} the contract declares, read by "
                + ", ".join(_shown(place) for place in places)
                + f" (if the build keeps making it a {_shown(held)}, declare that type; an "
                "incremental dbt model is made again in full with --mode replace-and-build)"
            )


def _new_reader(address: str, change: Mapping[str, Any]) -> bool:
    """Whether the plan makes what is at ``address`` read its columns: it creates it, or moves
    the attachment of a storage lifecycle policy."""
    actions = change.get("actions") or []
    moved = address.startswith(f"{snowflake_lifecycle.ATTACHMENT_TYPE}.") and "update" in actions
    return moved or "create" in actions


def _reads(contract: Mapping[str, Any], created: Set[str], missing: _Missing) -> Iterator[_Read]:
    """The missing columns the readers the plan creates (``created``, their addresses) read."""
    for view in snowflake_semantics.plan_semantic_views(contract).views:
        if f"snowflake_semantic_view.{view.key}" in created:
            yield from _view_reads(contract, view, missing)
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    for table in snowflake_quality.plan_quality(contract).tables:
        key = snowflake_quality.table_key(cid, table)
        relation = (table.database, table.schema, table.table)
        for association in table.associations:
            step = f"snowflake_execute.{snowflake_quality.association_key(key, association)}"
            if step not in created:
                continue
            address = f"snowflake_table.{key}"
            for column in association.columns:
                if not missing(address, column):
                    continue
                for expectation in association.expectations:
                    yield address, relation, column, f"quality rule {expectation.rule}"
    yield from _expiry_reads(contract, cid, created, missing)


def _known(policy: Any) -> bool:
    """Whether the plan knows the policy's name. The policies are the module's own resources: one
    that is there already has its name in the plan, and one this plan creates does not yet."""
    return isinstance(policy, str) and bool(policy)


def _lost_filters(plan: Mapping[str, Any]) -> Set[str]:
    """The addresses of the tables and views whose row filter the state held and the refresh
    before the plan did not find (``resource_drift``)."""
    lost: Set[str] = set()
    for entry in plan.get("resource_drift") or []:
        change = entry.get("change") if isinstance(entry, Mapping) else None
        if not isinstance(change, Mapping) or entry.get("type") not in _RELATIONS:
            continue
        before, after = change.get("before"), change.get("after")
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            continue
        if before.get("row_access_policy") and not after.get("row_access_policy"):
            lost.add(str(entry.get("address")))
    return lost


def _emptied(change: Mapping[str, Any]) -> bool:
    """Whether the state holds a mask attachment and its column has no policy: the provider then
    reads an empty policy name, and plans to attach the mask again (measured, 2.25.0)."""
    before = change.get("before")
    return isinstance(before, Mapping) and not before.get("masking_policy")


def _filtered_again(
    plan: Mapping[str, Any], entries: List[Mapping[str, Any]]
) -> Tuple[Dict[Any, Mapping[str, Any]], List[str]]:
    """The tables and views that exist, by their name's parts, and those of them the plan puts a
    row filter back on."""
    lost = _lost_filters(plan)
    relations: Dict[Any, Mapping[str, Any]] = {}
    found: List[str] = []
    for entry in entries:
        change = entry.get("change")
        if not isinstance(change, Mapping) or entry.get("type") not in _RELATIONS:
            continue
        before, after = change.get("before"), change.get("after")
        if not isinstance(before, Mapping) or not isinstance(after, Mapping):
            continue
        name = name_parts(before.get("fully_qualified_name"))
        if name is None:
            name = tuple(str(before.get(key)) for key in ("database", "schema", "name"))
        relations[name] = change
        filters = [f for f in after.get("row_access_policy") or [] if isinstance(f, Mapping)]
        if before.get("row_access_policy"):
            continue
        gone = str(entry.get("address")) in lost
        if any(
            (gone or _known(f.get("policy_name")))
            and not any(_lacks(change, c) for c in f.get("on") or [])
            for f in filters
        ):
            found.append(_shown(".".join(name)))
    return relations, found


def _masked_again(
    entries: List[Mapping[str, Any]], relations: Mapping[Any, Mapping[str, Any]]
) -> List[str]:
    """Those of ``relations`` the plan puts a column mask back on."""
    found: List[str] = []
    for entry in entries:
        change = entry.get("change")
        if not isinstance(change, Mapping) or entry.get("type") != _MASK_APPLICATION:
            continue
        after = change.get("after")
        if "create" not in (change.get("actions") or []) or not isinstance(after, Mapping):
            continue
        name = name_parts(after.get("table"))
        if name not in relations or _lacks(relations[name], after.get("column")):
            continue
        if _emptied(change) or _known(after.get("masking_policy")):
            found.append(_shown(".".join(name or ())))
    return found


def _protected(plan: Mapping[str, Any]) -> List[str]:
    """The tables and views that exist and that the plan puts a column mask or a row filter back
    on, as after something outside ``fluid apply`` made the table again. Either sign is enough:
    the policy is there and its attachment is not, or the state held the attachment and it is
    gone (:func:`_emptied`, :func:`_lost_filters`), whose policy may be gone or new as well. One
    the contract declares now for the first time creates its policy too, was never in the state,
    and does not count; neither does one over a column the table is known not to have, which
    cannot be put on. Nor does a tag, on which someone may have set a masking policy outside
    forge: a plan with a new table or a new labelled column sets tags as well."""
    entries = [e for e in plan.get("resource_changes") or [] if isinstance(e, Mapping)]
    relations, filtered = _filtered_again(plan, entries)
    return list(dict.fromkeys([*filtered, *_masked_again(entries, relations)]))


def plan_unbuilt_columns(
    plan: Mapping[str, Any], contract: Mapping[str, Any]
) -> Tuple[List[str], List[str]]:
    """One line for each declared column a table does not have, or has with another type when an
    expiry reads it, and something the plan creates reads: the table, the column, and every place
    in the contract that reads it, once. With them, when there are any, the tables the plan puts a
    mask or a row filter back on (:func:`_protected`)."""
    changes = _changes(plan)
    created = {address for address, change in changes.items() if _new_reader(address, change)}
    found: Dict[Tuple[Tuple[str, str, str], str], Dict[str, None]] = {}

    def missing(address: str, column: str) -> bool:
        return _lacks(changes.get(address), column)

    for _address, relation, column, place in _reads(contract, created, missing):
        found.setdefault((relation, column), {})[_shown(place)] = None
    mistyped = list(_mistyped_ages(contract, created, changes))
    if not found and not mistyped:
        return [], []
    secrets = collect_secret_values(contract)

    def masked(line: str) -> str:
        return snowflake_semantics._mask(line, secrets)

    lines = [
        f"table {_shown('.'.join(relation))} has no column {_shown(column)} yet, read by "
        + ", ".join(places)
        for (relation, column), places in found.items()
    ] + mistyped
    return [masked(line) for line in lines], [masked(name) for name in _protected(plan)]


__all__ = ["plan_unbuilt_columns"]
