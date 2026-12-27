# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The triggers that replace a BigQuery table, as a saved plan shows them.

Two ``terraform_data`` stand in a table's ``replace_triggered_by``: one of its own with its
partitioning (``gcp._partition_table``), and one that the contract's tables share, which says
that decimals are written with a precision (``gcp._decimal_parameters_marker``). OpenTofu
replaces the table when one is updated, and also when one is created: after the state was lost,
the table is found and imported, and both are new. Then the table is replaced, with its rows,
though it is as the contract declares it. :func:`known_layouts` finds it, and the plan is made
again without the references that fired (``cli/_apply_table_layout.py``).

A table is kept only when it is this product's and nothing in it would change: its partitioning
and columns are the declared ones, and no row expires that did not before. Whatever differs
(:func:`_differences`) keeps it replaced, and is what the data-loss gate names. A plan lists the
attributes that force a replacement of their own in ``replace_paths``, also where a trigger fired
as well, but it cannot for the columns while a policy tag in them is new. So the columns are
compared here, with those the module writes where the plan does not show them.
"""

from __future__ import annotations

import shlex
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build.util.excerpt import excerpt

from ...attribution.keys import KEY_PRODUCT_HASH, KEY_PRODUCT_ID, LEGACY_SPELLINGS
from ..table_layout import KnownLayout, ReplacedLayout
from .gcp_addresses import TABLE, partition_trigger
from .gcp_columns import WITHOUT_ROWS, columns_of, declared_table

#: ``action_reason`` of a replacement a trigger asks for
#: (opentofu.org/docs/internals/json-format).
_BY_TRIGGER = "replace_by_triggers"
_TRIGGER = "terraform_data"
#: The value of the marker the contract's tables share (``gcp._decimal_parameters_marker``).
DECIMAL_PARAMETERS_MARKER_INPUT = {"decimals": "parameterised"}
_PLACE = ("project", "dataset_id", "table_id")
_OWNER = "managed_by"
_PRODUCT = (KEY_PRODUCT_ID, KEY_PRODUCT_HASH)
#: What an earlier emitter wrote in place of the two, while the registry keeps that spelling.
_OLD_PRODUCT = tuple(
    old.key for old in LEGACY_SPELLINGS if (old.cloud, old.path) == ("gcp", "OpenTofu emitter")
)
#: How forge partitions (``gcp_governance.PARTITION_TYPE``).
_DAY = "DAY"
_MS_A_DAY = 86_400_000

#: ``(column, type)``: the partition column, ``""`` for ingestion time, and ``DAY``.
Partitioning = Tuple[Tuple[str, str], ...]
Changes = Mapping[str, Mapping[str, Any]]
#: The module's ``google_bigquery_table`` by name.
Tables = Mapping[str, Mapping[str, Any]]
#: ``(what differs, how to keep the table)``, the second ``""`` when no contract does it.
Differences = List[Tuple[str, str]]


def known_layouts(plan: Mapping[str, Any], tables: Tables) -> Dict[str, KnownLayout]:
    """``{address: known}`` of each live table that the plan replaces only because a trigger is
    not in the state: the plan creates the trigger, the table is at the declared place, its labels
    say that it is this product's, and nothing differs. A table of which one of these is not shown
    is left out, and stays replaced."""
    changes = _by_address(plan)
    found: Dict[str, KnownLayout] = {}
    for address, detail in _replaced(changes).items():
        before, after = detail["before"], _declared(address, detail["after"], tables)
        fired = _fired(address, after, changes)
        if (
            fired
            and _same_place(before, after)
            and _same_product(before, after)
            and not _differences(before, after, detail.get("replace_paths"))
        ):
            own, shared = fired
            records = (("partitioning", own), ("decimal precision", shared))
            found[address] = KnownLayout(
                address,
                _named(before),
                own,
                _partitioning(before) or (),
                shared=(shared,) if shared else (),
                what=" and ".join(name for name, trigger in records if trigger),
                sizes=_sizes(before),
            )
    return found


def unkept_layouts(plan: Mapping[str, Any], known: Mapping[str, KnownLayout]) -> List[str]:
    """One line for each ``known`` table that ``plan`` does not keep: it must hold or import the
    table, at one place, with nothing different, and only create its triggers. Columns the plan
    does not show were compared when the table was found (:func:`known_layouts`)."""
    changes = _by_address(plan)
    lines: List[str] = []
    for address, entry in sorted(known.items()):
        detail = (changes.get(address) or {}).get("change") or {}
        actions = [str(action) for action in detail.get("actions") or []]
        before, after = detail.get("before"), detail.get("after")
        if actions not in (["no-op"], ["update"]):
            lines.append(f"{entry.table}: the plan would {'/'.join(actions) or 'leave it out'}")
        elif not _same_place(before, after):
            lines.append(f"{entry.table}: the plan would move it")
        elif _partitioning(before) != entry.keys or _sizes(before) != entry.sizes:
            lines.append(f"{entry.table}: it is not as it was when the first plan was made")
        elif differs := _differences(before, after, None):
            lines.append(f"{entry.table}: {differs[0][0]}")
        elif not all(_created(changes.get(trigger)) for trigger in entry.triggers):
            lines.append(f"{entry.table}: the plan does not record its {entry.what}")
    return lines


def replaced_layouts(plan: Mapping[str, Any], tables: Tables) -> List[ReplacedLayout]:
    """Each live table the plan replaces because a trigger fires, for the data-loss gate."""
    changes = _by_address(plan)
    described = [
        _described(
            address, {**detail, "after": _declared(address, detail["after"], tables)}, changes
        )
        for address, detail in _replaced(changes).items()
    ]
    if all(one.record for one in described):
        return described
    # The shared marker would be recorded for a table whose decimals are not as declared.
    shared = _marker(changes)
    return [
        (replace(one, record="", keep=_AFTER_THE_OTHERS) if shared in one.record.split() else one)
        for one in described
    ]


# ── what the plan shows ──────────────────────────────────────────────────


def _by_address(plan: Mapping[str, Any]) -> Changes:
    return {
        str(change.get("address") or ""): change
        for change in plan.get("resource_changes") or []
        if isinstance(change, Mapping)
        and change.get("mode", "managed") == "managed"
        and isinstance(change.get("change"), Mapping)
    }


def _replaced(changes: Changes) -> Changes:
    """``{address: change}`` of the live tables that a trigger replaces."""
    return {
        address: change["change"]
        for address, change in changes.items()
        if change.get("type") == TABLE
        and change.get("action_reason") == _BY_TRIGGER
        and isinstance(change["change"].get("before"), Mapping)
        and isinstance(change["change"].get("after"), Mapping)
    }


def _declared(address: str, after: Mapping[str, Any], tables: Tables) -> Mapping[str, Any]:
    """``after`` with the columns the module writes, where the plan does not show them. A module
    without the table says nothing of them, which no live table equals."""
    if after.get("schema") is None and address.partition(".")[2] not in tables:
        return {**after, "schema": "not shown"}
    return declared_table(address, after, tables)


def _created(change: Optional[Mapping[str, Any]]) -> bool:
    """Does the plan create this resource, of which the state holds nothing?"""
    detail = change["change"] if change else {}
    return list(detail.get("actions") or []) == ["create"] and detail.get("before") is None


def _marker(changes: Changes) -> str:
    """The address of the marker the contract's tables share, ``""`` when it is not shown."""
    for address, change in changes.items():
        after = change["change"].get("after")
        value = after.get("input") if isinstance(after, Mapping) else None
        if change.get("type") == _TRIGGER and value == DECIMAL_PARAMETERS_MARKER_INPUT:
            return address
    return ""


def _fired(address: str, after: Mapping[str, Any], changes: Changes) -> Optional[Tuple[str, str]]:
    """``(own trigger, shared marker)`` of those the table names and the plan creates, each
    ``""`` when it is in the state unchanged. ``None`` when one changes or is not shown, and when
    none is created."""
    fired: List[str] = []
    own = f"{_TRIGGER}.{partition_trigger(address.partition('.')[2])}"
    for trigger, named in ((own, _partitioning(after)), (_marker(changes), _sizes(after))):
        change = changes.get(trigger)
        if not named or (change and change["change"].get("actions") == ["no-op"]):
            fired.append("")
        elif _created(change):
            fired.append(trigger)
        else:
            return None
    return (fired[0], fired[1]) if any(fired) else None


def _time_partitioning(table: Any) -> Optional[Mapping[str, Any]]:
    """The one block of a table's ``time_partitioning``, ``{}`` when it has none, ``None`` when it
    cannot be read. Partitioned by a range of numbers, which forge never writes, is not read."""
    if not isinstance(table, Mapping) or table.get("range_partitioning"):
        return None
    listed = table.get("time_partitioning") or []
    if not listed:
        return {}
    first = listed[0] if isinstance(listed, list) and len(listed) == 1 else None
    return first if isinstance(first, Mapping) else None


def _partitioning(table: Any) -> Optional[Partitioning]:
    """How a table's values say it is partitioned by time, ``()`` when it is not, ``None`` when
    that cannot be read."""
    block = _time_partitioning(table)
    if not block:
        return None if block is None else ()
    kind, field = block.get("type"), block.get("field") or ""
    if not isinstance(kind, str) or not kind or not isinstance(field, str):
        return None
    return ((field, kind),)


def _expiry(table: Any) -> int:
    """After how many milliseconds a partition expires, 0 for never."""
    try:
        return int((_time_partitioning(table) or {}).get("expiration_ms") or 0)
    except (TypeError, ValueError):
        return 0


def _sizes(table: Any) -> Tuple[Tuple[str, str], ...]:
    """``(column, type)`` of the decimals that carry a precision, in order."""
    columns = columns_of(table) or {}
    return tuple((path, _type(f)) for path, f in columns.items() if f.get("precision"))


def _same_place(live: Any, declared: Any) -> bool:
    """Do both show one project, dataset and name? A binding may leave the project to the
    provider, and the plan then does not show it: the import found the table in that one."""
    if not isinstance(live, Mapping) or not isinstance(declared, Mapping):
        return False
    shown = {key: (live.get(key), declared.get(key)) for key in _PLACE}
    if shown["project"][0] and shown["project"][1] is None:
        del shown["project"]
    return all(isinstance(a, str) and a and a == b for a, b in shown.values())


def _labels(table: Mapping[str, Any]) -> Mapping[str, Any]:
    """The labels a table has: after an import only ``effective_labels`` shows them."""
    labels = table.get("effective_labels")
    return labels if isinstance(labels, Mapping) else {}


def _same_product(live: Mapping[str, Any], declared: Mapping[str, Any]) -> bool:
    """Do the live labels name the product that the declared ones do? Not the environment: the
    project, the dataset and the name are the table's place. The old label counts only where the
    product's id is missing."""
    has, wants = _labels(live), _labels(declared)
    if has.get(_OWNER) != "fluid" or wants.get(_OWNER) != "fluid":
        return False
    keys = _PRODUCT if has.get(_PRODUCT[0]) else _OLD_PRODUCT
    return bool(keys) and all(has.get(key) and has.get(key) == wants.get(key) for key in keys)


# ── what differs ─────────────────────────────────────────────────────────


def _differences(before: Any, after: Any, replace_paths: Any) -> Differences:
    """Everything in which the live table is not the declared one, but for its labels,
    descriptions, clustering and an expiry that keeps rows longer. A few of these an apply could
    change in place: they are listed as well, since a table is kept only as it is."""
    found: Differences = []
    if any((before or {}).get(kind) for kind in WITHOUT_ROWS):
        found.append(("it is a view or an external table, with no rows of its own", ""))
    has, wants = _partitioning(before), _partitioning(after)
    if has is None or wants is None or has != wants:
        said = f"it is {_shown(has)}, and the contract declares it {_shown(wants)}"
        found.append((said, _way_to_keep(has, _expiry(before))))
    elif (new := _expiry(after)) and (not (old := _expiry(before)) or new < old):
        lasts = f"after {_days(old)}" if old else "never"
        said = (
            f"its partitions expire {lasts}, and the contract lets them expire after {_days(new)}, "
            "which deletes the older ones at once"
        )
        # By ingestion time a contract partitions only where partitions expire.
        without = "take the retention out of the contract" if has[0][0] else ""
        found.append((said, "declare the retention that the table has" if old else without))
    columns = _column_differences(before, after)
    found += columns
    named = {str(path[0]) for path in replace_paths or [] if path}
    if columns:
        named.discard("schema")
    if has != wants:
        named.discard("time_partitioning")
    if "encryption_configuration" in named:
        named.discard("encryption_configuration")
        said = "the provider cannot give a table that exists the encryption the contract declares"
        found.append((said, "declare the encryption that the table has"))
    if named:
        names = ", ".join(excerpt(name) for name in sorted(named))
        found.append((f"the provider cannot change its {names} to what the contract declares", ""))
    return found


def _column_differences(before: Any, after: Any) -> Differences:
    """The columns, nested ones too, that only one side has or that differ in type, size or mode.
    A contract that names no columns differs in none."""
    if not isinstance(after, Mapping) or not after.get("schema"):
        return []
    has, wants = columns_of(before), columns_of(after)
    if has is None or wants is None:
        return [("its columns, or the declared ones, cannot be read", "")]
    found: Differences = []
    spelled = {path.casefold(): path for path in has}
    settled: List[str] = []  # named already, with all below it
    for path in [*wants, *(path for path in has if path not in wants)]:
        live, want, name = has.get(path), wants.get(path), excerpt(path)
        if path in settled or any(path.startswith(f"{above}.") for above in settled):
            continue
        if live is None and (other := spelled.get(path.casefold())):
            said = f"its column is written {excerpt(other)}, and the contract writes {name}"
            found.append((said, f"declare {excerpt(other)}"))
            settled += [path, other]
        elif want is None:
            found.append((f"the contract does not name its column {name}", f"declare {name}"))
            settled.append(path)
        elif live is None:
            # BigQuery adds no required column to a table that exists.
            free = " without required: true" if _mode(want) == "REQUIRED" else ""
            way = f"take {name} out of the contract for this apply, and add it afterwards{free}"
            found.append((f"it has no column {name}", way))
            settled.append(path)
        elif _kind(live) != _kind(want) or _size(live) != _size(want):
            said = f"column {name} is {_type(live)}, and the contract declares {_type(want)}"
            found.append((said, f"declare {name} as the table has it"))
            settled.append(path)
        elif _mode(live) != _mode(want):
            said = f"column {name} is {_mode(live)}, and the contract declares it {_mode(want)}"
            found.append((said, _mode_way(name, live, want)))
    return found


#: The names BigQuery gives back for the ones a schema may be written with.
_SPELLINGS = {
    "INT64": "INTEGER",
    "FLOAT64": "FLOAT",
    "BOOL": "BOOLEAN",
    "STRUCT": "RECORD",
}


def _kind(field: Mapping[str, Any]) -> str:
    name = str(field.get("type")).upper()
    return _SPELLINGS.get(name, name)


def _size(field: Mapping[str, Any]) -> Tuple[str, str]:
    return str(field.get("precision") or ""), str(field.get("scale") or "0")


def _mode(field: Mapping[str, Any]) -> str:
    return str(field.get("mode") or "NULLABLE").upper()


def _mode_way(name: str, live: Mapping[str, Any], want: Mapping[str, Any]) -> str:
    ways = {
        ("NULLABLE", "REQUIRED"): "without required: true",
        ("REQUIRED", "NULLABLE"): "with required: true",
    }
    return f"declare {name} {ways.get((_mode(live), _mode(want)), 'as the table has it')}"


def _type(field: Mapping[str, Any]) -> str:
    size = [str(field[key]) for key in ("precision", "scale") if field.get(key)]
    return excerpt(f"{field.get('type')}({', '.join(size)})" if size else str(field.get("type")))


# ── what the gate says ───────────────────────────────────────────────────


#: The way for a table that only its record is missing of, while another one differs.
_AFTER_THE_OTHERS = (
    "settle the other tables this error names first and run this command again: it then says how "
    "to record this one"
)
#: What :func:`_owner` says of a table that is another product's.
_ANOTHER = "another product's"


def _described(address: str, detail: Mapping[str, Any], changes: Changes) -> ReplacedLayout:
    before, after = detail["before"], detail["after"]
    owner = _owner(before, after)
    differs = _differences(before, after, detail.get("replace_paths"))
    if not _same_place(before, after):
        way = "give the contract its place back"
        differs.append((f"the contract names {_named(after)} in its place", way))
    record, keep = "", ""
    if owner == _ANOTHER:
        # Whatever else differs, no change of the columns makes it this product's.
        keep = "name another table in the contract"
        differs.insert(0, ("its labels name another product", ""))
    elif differs:
        # One difference without a way, and none of the others keeps the table.
        keep = ", and ".join(way for _said, way in differs) if all(w for _s, w in differs) else ""
    elif fired := _fired(address, after, changes):
        said = "it is as the contract declares it, but the OpenTofu state holds no record of that"
        differs = [(f"{said}{owner}", "")]
        record = " ".join(filter(None, fired))
    else:
        differs = [("the plan does not show whether it is as the contract declares it", "")]
    ours_to_delete = owner != _ANOTHER
    rows = "" if any(before.get(kind) for kind in WITHOUT_ROWS) else " with its rows"
    protected = bool(before.get("deletion_protection"))
    return ReplacedLayout(
        address=address,
        table=_named(before),
        why=f"the plan deletes BigQuery table {_named(before)}{rows} and makes it again: "
        + ", and ".join(said for said, _way in differs),
        keep=keep,
        record=record,
        by_flag=ours_to_delete and not protected,
        delete=_delete_by_hand(before) if ours_to_delete and protected else "",
    )


def _owner(live: Mapping[str, Any], declared: Mapping[str, Any]) -> str:
    """What the live labels say of whose table it is: ``""`` for this product's,
    :data:`_ANOTHER`, or how the sentence "holds no record of that" goes on."""
    if _same_product(live, declared):
        return ""
    has, wants = _labels(live), _labels(declared)
    keys = _PRODUCT if has.get(_PRODUCT[0]) else _OLD_PRODUCT
    if not any(has.get(key) for key in keys):
        return ", and its labels name no product"
    if any(has.get(key) != wants.get(key) for key in keys):
        return _ANOTHER
    return ", and its labels do not say that forge manages it"


def _delete_by_hand(table: Mapping[str, Any]) -> str:
    """The module writes ``deletion_protection: false``, but it counts only once the state has
    it: an imported table has the provider's default, and the provider then refuses to destroy
    it, whatever the plan says."""
    project, dataset, name = (str(table.get(key) or "") for key in _PLACE)
    return "bq rm -t " + excerpt(shlex.quote(f"{project}:{dataset}.{name}"))


def _days(milliseconds: int) -> str:
    days = milliseconds / _MS_A_DAY
    return f"{days:g} day{'' if days == 1 else 's'}"


def _shown(partitioning: Optional[Partitioning]) -> str:
    if partitioning is None:
        return "partitioned in a way forge does not write"
    if not partitioning:
        return "not partitioned"
    ((field, kind),) = partitioning
    return f"partitioned by {excerpt(kind)} " + (
        f"on {excerpt(field)}" if field else "of ingestion"
    )


def _way_to_keep(has: Optional[Partitioning], expiry: int) -> str:
    if has is None or any(kind != _DAY for _field, kind in has):
        return ""
    if not has:
        return "take partitionBy and the retention out of the contract"
    ((field, _kind),) = has
    if not field:
        # A contract partitions by ingestion time only where partitions expire.
        way = f"take partitionBy out of its binding, and declare a retention of {_days(expiry)}"
        return way if expiry else ""
    return f"set partitionBy of its binding to [{excerpt(field)}]"


def _named(table: Mapping[str, Any]) -> str:
    return excerpt(".".join(str(table.get(key) or "") for key in _PLACE))
