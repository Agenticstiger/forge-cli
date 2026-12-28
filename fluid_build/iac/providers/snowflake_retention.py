# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Time Travel retention of a Snowflake table: ``binding.properties.data_retention_time_in_days``.

Snowflake keeps the rows a statement changed or deleted for a number of days, so they can be
read with ``AT`` or ``BEFORE``, cloned, or the table undropped. That is Time Travel, set per
table by ``DATA_RETENTION_TIME_IN_DAYS``: 0 to 90 days on Enterprise Edition and higher, 0 or 1
on Standard Edition, and at most 1 on a transient table. It deletes nothing; the age of live
rows is ``lifecycle.retention``, a different field.

The module writes the declared value on the ``snowflake_table`` (or the Iceberg table in
Snowflake's catalog) it creates, as provider 2.25 takes it, and writes nothing when the contract
declares nothing, so the table keeps what its schema gives it. ``fluid validate`` and the emitter
refuse a value that is no whole number of days from 0 to 90, and the property on an expose the
module creates no table for: a view, whose provider resource has no such attribute, and an
Iceberg table in a Glue or REST catalog, which the build creates. ``fluid verify`` compares the
``retention_time`` of ``SHOW TABLES`` (``cli/_verify_snowflake_platform.py``).

A build that recreates the table with CREATE OR REPLACE resets its retention to the schema's
(measured: 7 days before a dbt build, 1 after, whether the table is transient or not), and dbt
builds a ``table`` model transient unless it sets ``transient: false``. So a model forge
generates for an expose that keeps more than a day is pinned permanent
(:func:`keeps_more_than_a_day`), and the module applied again after the build puts the value
back.

The pattern is the one ``cluster_by`` follows in ``snowflake.py``: one reading of the property
for the validator and the emitter, and nothing reaches the HCL that is not a checked integer.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

#: The ``binding.properties`` key, and the provider attribute of the same name.
PROPERTY = "data_retention_time_in_days"
#: The longest Time Travel retention Snowflake allows (Enterprise Edition and higher).
MAX_DAYS = 90
#: The longest a transient table, or any table on Standard Edition, keeps.
SHORT_DAYS = 1

#: ``binding.format`` values of an Iceberg table, as the emitter compares them (lower case).
_ICEBERG_FORMATS = ("iceberg", "iceberg_table")


def _shown(value: Any) -> str:
    """What a refusal says ``value`` is. A number or a boolean is shown; text never, since a
    contract filled in from the environment could carry a secret here."""
    if isinstance(value, bool):
        return f"the boolean {str(value).lower()}"
    if isinstance(value, float):
        return f"the decimal number {value!r}"
    if isinstance(value, int):
        return f"{value}, outside that range"
    if isinstance(value, str):
        return "text (a number in quotes, or a placeholder, is text here)"
    return f"a {type(value).__name__}"


def value_problem(value: Any) -> Optional[str]:
    """``None`` when ``value`` is a whole number of days from 0 to 90, else what it is instead.
    A boolean is refused although Python counts it as an integer."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_DAYS:
        return None
    return _shown(value)


def _value_message(label: str, value: Any) -> Tuple[str, str]:
    return (
        f"{label}.binding.properties.{PROPERTY} must be a whole number of days from 0 to "
        f"{MAX_DAYS}, and it is {_shown(value)}.",
        f"Write {PROPERTY} as a number without quotes, for example 7. Snowflake allows 0 to "
        f"{MAX_DAYS} days on Enterprise Edition and higher, and 0 or 1 on Standard Edition.",
    )


def _is_iceberg(fmt: Any) -> bool:
    return isinstance(fmt, str) and fmt.lower() in _ICEBERG_FORMATS


def refusals(label: str, binding: Mapping[str, Any], fmt: Any) -> List[Tuple[str, str]]:
    """``(message, remediation)`` for each reason the declared retention of the expose labelled
    ``label`` cannot be applied: none when it declares none (or ``null``)."""
    properties = binding.get("properties")
    if not isinstance(properties, Mapping) or properties.get(PROPERTY) is None:
        return []
    value = properties[PROPERTY]
    found: List[Tuple[str, str]] = []
    if value_problem(value) is not None:
        found.append(_value_message(label, value))
    if fmt == "snowflake_view":
        found.append(
            (
                f"{label}.binding.properties.{PROPERTY} is set on a view. A view has no Time "
                "Travel retention of its own, so it would be ignored.",
                f"Remove {PROPERTY}, or set it on the table the view reads.",
            )
        )
    elif _is_iceberg(fmt):
        from .snowflake_platform import is_snowflake_cataloged

        if not is_snowflake_cataloged(binding):
            found.append(
                (
                    f"{label}.binding.properties.{PROPERTY} is set on an Iceberg table in a "
                    "catalog other than Snowflake's. The module creates no table for it (the "
                    "build creates it through the catalog-linked database), so it would be "
                    "ignored.",
                    f"Remove {PROPERTY}, or keep the table in Snowflake's catalog.",
                )
            )
    return found


def declared_days(properties: Mapping[str, Any], label: str) -> Optional[int]:
    """The retention the module writes on the table of the expose labelled ``label``, or
    ``None`` when it declares none. A value :func:`value_problem` refuses raises ``ValueError``
    with the refusal's message: ``fluid validate`` and the emitter refuse it first, so this is
    the last guard before the HCL."""
    value = properties.get(PROPERTY) if isinstance(properties, Mapping) else None
    if value is None:
        return None
    if value_problem(value) is not None:
        raise ValueError(_value_message(label, value)[0])
    return int(value)


def keeps_more_than_a_day(expose: Mapping[str, Any]) -> bool:
    """Whether ``expose`` declares a retention a transient table cannot keep (more than one
    day), so that a dbt model forge generates for it must build a permanent table."""
    binding = expose.get("binding") if isinstance(expose, Mapping) else None
    properties = binding.get("properties") if isinstance(binding, Mapping) else None
    if not isinstance(properties, Mapping):
        return False
    value = properties.get(PROPERTY)
    return value_problem(value) is None and value is not None and int(value) > SHORT_DAYS


# ---------------------------------------------------------------------------- a transient table
#
# A transient table keeps 1 day at most, and Snowflake refuses a longer retention on one (measured:
# 001008 "invalid value [7] for parameter 'DATA_RETENTION_TIME_IN_DAYS'"). A dbt build makes a
# ``table`` model transient unless the model sets ``transient: false``, and ``fluid apply`` applies
# the module before its build: a module that set 7 days on a table an earlier build left transient
# failed there, before the build that would make it permanent, on every apply. So the module reads
# the kind of each table that keeps more than a day (one ``SHOW TABLES``), and while the table is
# transient it writes 1 day, the most a transient table keeps, so no apply asks for more. Once a
# build has made the table permanent, the module applied after the build sets the declared days.

#: The data source that reads a table's kind.
KIND_DATA = "snowflake_tables"


def kind_read_name(key: str) -> str:
    """The name of the kind read of the table resource ``key``."""
    return f"{key}_retention_kind"


def _matches(database: str, schema: str, table: str) -> str:
    """The condition, on one row ``t`` of the kind read, that it is this table: its name, its
    schema and its database exactly as the module writes them (``SHOW ... LIKE`` reads ``_`` and
    ``%`` as wildcards and ignores case)."""
    from .snowflake_columns import _hcl_string

    return " && ".join(
        f"t.show_output[0].{field} == {_hcl_string(str(value))}"
        for field, value in (("name", table), ("schema_name", schema), ("database_name", database))
    )


def written_value(key: str, database: str, schema: str, table: str, days: int) -> Any:
    """What the module writes for ``days`` on the table resource ``key``: the days themselves
    up to 1, which a transient table keeps too, else an expression that writes 1, the most a
    transient table keeps, while the table is transient (:func:`kind_reads`)."""
    if days <= SHORT_DAYS:
        return days
    from ..naming import tofu_ref

    tables = f"data.{KIND_DATA}.{kind_read_name(key)}.tables"
    this = _matches(database, schema, table)
    transient = f'[for t in {tables} : t if {this} && t.show_output[0].kind == "TRANSIENT"]'
    return tofu_ref(f"length({transient}) > 0 ? {SHORT_DAYS} : {days}")


def _plain_snowflake_table(exposure: Any) -> bool:
    """Whether ``exposure`` is bound to a Snowflake table the module writes as a plain
    ``snowflake_table``: not a view, not an Iceberg table, not another platform."""
    from ..provider_match import is_cloud

    binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
    if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
        return False
    return binding.get("format") in (None, "", "snowflake_table")


def _table_of(exposure: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """``(database, schema, table)`` of a plain table expose, as the emitter names it (the
    table is ``location.table``, else ``location.view``), each read as text; ``None`` when a
    part is missing."""
    binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
    location = binding.get("location") if isinstance(binding, Mapping) else None
    if not isinstance(location, Mapping):
        return None
    database, schema = location.get("database"), location.get("schema")
    table = location.get("table") or location.get("view")
    if not (database and schema and table):
        return None
    return str(database), str(schema), str(table)


def _kept_tables(
    contract: Mapping[str, Any],
) -> List[Tuple[str, str, str, str, int, str, Mapping[str, Any]]]:
    """``(key, database, schema, table, days, label, exposure)`` of each plain table the module
    writes that declares more than a day, in contract order, once each (``label``:
    ``exposes[<id>]``). The names are taken as the emitter takes them: the table is
    ``location.table``, else ``location.view``, and every part is read as text, so the key is
    the table resource's own."""
    from ..naming import safe_ident

    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    found: Dict[str, Tuple[str, str, str, str, int, str, Mapping[str, Any]]] = {}
    exposes = contract.get("exposes")
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        if not _plain_snowflake_table(exposure) or not keeps_more_than_a_day(exposure):
            continue
        named = _table_of(exposure)
        if named is None:
            continue
        database, schema, table = named
        key = safe_ident(f"{cid}_{database}_{schema}_{table}")
        days = int(exposure["binding"]["properties"][PROPERTY])
        label = f"exposes[{exposure.get('exposeId') or exposure.get('id') or '?'}]"
        found.setdefault(key, (key, database, schema, table, days, label, exposure))
    return list(found.values())


def kind_reads(contract: Mapping[str, Any]) -> Mapping[str, Any]:
    """The ``data`` sub-tree of the kind reads (``{"snowflake_tables": {name: body}}``): one per
    plain table the module writes that declares more than a day. ``{}`` when there is none.

    The read is scoped to the table's own schema, so the plan, the state and the saved plan
    hold the rows of that schema's table of the name and nothing of another product's tables
    (an account-wide read stored every same-named table's comment, owner and size). The schema
    is named as the module names it: a resource it owns, which the read waits for (a first apply
    reads once the schema exists and finds no table), or the literal of a container it
    references, which must exist (as for the column guard, the provider's own error otherwise).
    The read names no table of the module."""
    from ..naming import safe_ident, tofu_ref
    from ..packaging import resolve_packaging
    from .snowflake import _literal_ident, _placement
    from .snowflake_columns import _like_pattern, _quoted
    from .snowflake_public import PUBLIC

    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    packaging = resolve_packaging(contract)
    reads: Dict[str, Dict[str, Any]] = {}
    for key, database, schema, table, _days, _label, exposure in _kept_tables(contract):
        placement = _placement(packaging, exposure)
        depends: List[str] = []
        if not placement.database_referenced:
            depends.append(f"snowflake_database.{safe_ident(f'{cid}_{database}')}")
        if not placement.schema_referenced and schema != PUBLIC:
            sc_res = safe_ident(f"{cid}_{database}_{schema}")
            depends.append(f"snowflake_schema.{sc_res}")
            in_schema: Any = tofu_ref(f"snowflake_schema.{sc_res}.fully_qualified_name")
        else:
            db_literal = _literal_ident(database) if placement.database_referenced else database
            in_schema = f"{_quoted(db_literal)}.{_quoted(_literal_ident(schema))}"
        body: Dict[str, Any] = {
            # The LIKE can match more than the table: the module's expression compares the name.
            "like": _like_pattern(table),
            "in": [{"schema": in_schema}],
            "with_describe": False,
            "with_parameters": False,
        }
        if depends:
            body["depends_on"] = depends
        reads.setdefault(kind_read_name(key), body)
    return {KIND_DATA: reads} if reads else {}


#: What to do for a table that must be permanent: the pin on its dbt model. A project ``fluid
#: generate transformation`` wrote before this change lacks it, and generating it again with
#: ``--overwrite`` replaces the user's edits, so the model is pinned by hand. The generator pins
#: only a model it points at the declared table (a name dbt can address unquoted, as
#: ``schema_yml._build_snowflake_table`` decides).
_PERMANENT_FIX = (
    "add +transient: false to the dbt model that builds it (a project fluid generate "
    "transformation writes from now on has it on a model it points at the declared table)"
)


def _kind_read_values(prior: Any, name: str) -> Mapping[str, Any]:
    """The ``values`` of the kind read ``name`` in the plan's refreshed state; ``{}`` when the
    state is missing, holds no such read, or is not shaped as this module emitted it."""
    for resource in prior if isinstance(prior, (list, tuple)) else []:
        if (
            isinstance(resource, Mapping)
            and resource.get("mode") == "data"
            and resource.get("type") == KIND_DATA
            and resource.get("name") == name
        ):
            values = resource.get("values")
            return values if isinstance(values, Mapping) else {}
    return {}


def _found_rows(prior: Any, name: str) -> List[Mapping[str, Any]]:
    """The ``show_output`` rows the kind read ``name`` found, from the plan's refreshed state;
    ``[]`` for a state that is missing or not shaped as this module emitted it."""
    tables = _kind_read_values(prior, name).get("tables")
    rows: List[Mapping[str, Any]] = []
    for entry in tables if isinstance(tables, list) else []:
        shown = entry.get("show_output") if isinstance(entry, Mapping) else None
        rows.extend(r for r in (shown if isinstance(shown, list) else []) if isinstance(r, Mapping))
    return rows


def transient_notices(
    contract: Mapping[str, Any], read_prior: Callable[[], List[Mapping[str, Any]]]
) -> List[str]:
    """One line per table that keeps more than a day and that the plan found transient: the
    module writes 1 day on it, the most a transient table keeps (:func:`written_value`), and the
    line says so with the way on. ``read_prior`` reads the plan's refreshed state (``tofu show -json``), and is called
    only when the contract declares such a table; only the kind reads this module emitted are
    read. What the plan read from Snowflake is spelled before it is shown."""
    from fluid_build._errors import spell

    kept = _kept_tables(contract)
    if not kept:
        return []
    try:
        prior = read_prior()
    except Exception:  # noqa: BLE001 - an unread state gives no note, never an error
        prior = None
    lines: List[str] = []
    for key, database, schema, table, days, label, _exposure in kept:
        name = f"{spell(database)}.{spell(schema)}.{spell(table)}"
        for row in _found_rows(prior, kind_read_name(key)):
            same = (row.get("name"), row.get("schema_name"), row.get("database_name"))
            if same != (table, schema, database) or str(row.get("kind")).upper() != "TRANSIENT":
                continue
            lines.append(
                f"{label}: {name} is a transient table, which keeps {SHORT_DAYS} day of Time "
                f"Travel at most, so the module keeps it at {SHORT_DAYS} day and the declared "
                f"{days} days are set once a build makes it a permanent table. To make it one, "
                f"{_PERMANENT_FIX}; or declare {PROPERTY} of 1 or less."
            )
    return lines


def _rebuilt_by(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> List[str]:
    """The ids of the dbt project builds that write ``exposure``: a model that rebuilds its
    table with CREATE OR REPLACE. Not inline SQL, which forge runs as its own build into the
    table, and not a build another platform runs."""
    from fluid_build.util.contract import (
        builds_writing_expose,
        get_build_engine,
        is_databricks_job_build,
        is_externally_run_build,
    )

    expose_id = exposure.get("exposeId") or exposure.get("id")
    builds = contract.get("builds")
    if expose_id is None or not isinstance(builds, list):
        return []
    found: List[str] = []
    for build in builds_writing_expose(expose_id, builds):
        engine = str(get_build_engine(build) or "").strip().lower()
        if not (engine == "dbt" or engine.startswith("dbt-")):
            continue
        properties = build.get("properties")
        if isinstance(properties, Mapping) and properties.get("sql"):
            continue
        if is_databricks_job_build(build) or is_externally_run_build(build):
            continue
        found.append(str(build.get("id") or "?"))
    return found


def retention_notices(contract: Mapping[str, Any]) -> List[str]:
    """What a table that keeps more than a day and that a dbt project rebuilds costs and
    reaches, one line per expose (measured on a table model rebuilt twice: SHOW TABLES HISTORY
    lists each replaced version with the declared retention, AT and BEFORE to before the last
    rebuild fail with 000707, and a rename then UNDROP TABLE brings the version before back).
    """
    lines: List[str] = []
    said: Set[Optional[Tuple[str, str, str]]] = set()
    exposes = contract.get("exposes")
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        if not _plain_snowflake_table(exposure) or not keeps_more_than_a_day(exposure):
            continue
        builds = _rebuilt_by(contract, exposure)
        if not builds:
            continue
        table = _table_of(exposure)
        if table is not None and table in said:
            continue  # two exposes of one table (alike, or validate refuses them): one notice
        said.add(table)
        days = int(exposure["binding"]["properties"][PROPERTY])
        label = f"exposes[{exposure.get('exposeId') or exposure.get('id')}]"
        lines.append(
            f"{label} keeps {days} days of Time Travel, and the dbt build "
            f"{', '.join(builds)} rebuilds its table with CREATE OR REPLACE: its model must "
            f"build a permanent table, so {_PERMANENT_FIX}. Each rebuild keeps the replaced "
            f"table for {days} "
            "days of Time Travel plus 7 days of Fail-safe, which Snowflake bills as storage, "
            "and AT or BEFORE reach back only to the last rebuild: an earlier version comes "
            "back by renaming the table, then UNDROP TABLE. An incremental model keeps Time "
            "Travel across its runs."
        )
    return lines


#: The error Snowflake gives a retention the table or the account cannot keep (measured on a
#: transient table: ``001008 (22023): ... invalid value [7] for parameter
#: 'DATA_RETENTION_TIME_IN_DAYS'``).
_REFUSED_VALUE = re.compile(
    r"invalid value \[(\d+)\] for parameter\s+'?DATA_RETENTION_TIME_IN_DAYS'?", re.IGNORECASE
)
#: The resource types whose retention the module writes.
_TABLE_TYPES = frozenset({"snowflake_table", "snowflake_iceberg_table"})


def _is_table_resource(address: str) -> bool:
    """Whether ``address`` names a table resource the module writes the retention on, in the
    root module or a child one (``module.<name>.snowflake_table.<key>``), never a data
    source (``data.snowflake_table...``)."""
    parts = (address or "").split(".")
    return any(
        part in _TABLE_TYPES and (index == 0 or parts[index - 1] != "data")
        for index, part in enumerate(parts[:-1])
    )


def failure_hint(diagnostic: Mapping[str, str]) -> Optional[str]:
    """The apply-failure chain entry (``snowflake_apply_hints``) for a Time Travel retention
    Snowflake refused: the way on for one diagnostic of a failed ``tofu apply``, naming the
    table by its address, else ``None``. The diagnostic must name a table the module writes the
    retention on, and its message (summary and detail) be Snowflake's refusal of a retention of
    more than a day, which does not name the table: a transient table keeps at most a day, and
    a longer one needs Enterprise Edition. An Iceberg table is never transient, so its hint
    names only the edition."""
    from fluid_build._errors import spell

    from .snowflake_apply_hints import address_of, managed_type, text_of

    address = address_of(diagnostic)
    found = _REFUSED_VALUE.search(text_of(diagnostic))
    if found is None or int(found.group(1)) <= SHORT_DAYS or not _is_table_resource(address):
        return None
    said = (
        f"Snowflake refused a Time Travel retention of {found.group(1)} days on "
        f"{spell(address, indent='    ')} (binding.properties.{PROPERTY}). More than "
        f"{SHORT_DAYS} day needs Enterprise Edition or higher"
    )
    if managed_type(address) == "snowflake_iceberg_table":
        return f"{said}. Declare {PROPERTY} of 0 or 1 on another edition."
    return (
        f"{said}, and a transient table keeps at most {SHORT_DAYS} day: dbt builds a table "
        f"model as a transient table unless the model sets transient: false. Declare {PROPERTY} "
        f"of 0 or 1, or, on Enterprise Edition, make the table permanent: {_PERMANENT_FIX}."
    )


#: Snowflake's error for an object of the same name the role cannot see (measured on a table:
#: 003041 (42710) "Table 'BOOK_LOANS' already exists, but current role has no privileges on it.").
#: The code and the sentence both, so that no other error that holds one of them is taken for it;
#: each is searched on its own, so the time is linear in the message whatever it holds.
_UNSEEN_CODE = re.compile(r"\b003041\b")
_UNSEEN_SENTENCE = re.compile(
    r"already\s+exists,?\s+but\s+current\s+role\s+has\s+no\s+privileges\s+on\s+it", re.IGNORECASE
)
#: The kind and the name Snowflake's message gives the object.
_UNSEEN_NAME = re.compile(r"\b([A-Za-z]+)\s+'([^']+)'\s+already\s+exists", re.IGNORECASE)


def ownership_hint(diagnostic: Mapping[str, str]) -> Optional[str]:
    """The apply-failure chain entry (``snowflake_apply_hints``) for an object Snowflake would
    not create because one of that name exists and the role ``fluid apply`` runs as cannot see
    it (003041): the way on for one diagnostic of a resource the module manages, naming the
    object (the name Snowflake gives, else the address), else ``None``. It never names the
    owner: Snowflake does not say which role it is."""
    from fluid_build._errors import spell

    from .snowflake_apply_hints import address_of, managed_type, text_of

    address, text = address_of(diagnostic), text_of(diagnostic)
    if not managed_type(address).startswith("snowflake_") or not (
        _UNSEEN_CODE.search(text) and _UNSEEN_SENTENCE.search(text)
    ):
        return None
    named = _UNSEEN_NAME.search(text)
    kind = named.group(1).lower() if named else "object"
    if kind not in ("table", "view", "schema", "object"):
        kind = "object"
    what = f"The {kind} {spell(named.group(2) if named else address, indent='    ')}"
    find = (
        " To find that role, run SHOW TABLES as a role that can see the table and read its owner "
        "column."
        if kind == "table"
        else ""
    )
    return (
        f"{what} already exists, and the role fluid apply runs as cannot see it: a build, or "
        "someone, made it as another role. First make sure it is this product's: if it is "
        f"another product's, give the contract's {kind} another name. If it is this product's, "
        f"grant that role to the role fluid apply runs as, then run fluid apply again.{find} "
        f"Until then the whole module stops on it, not only this {kind}."
    )


def declares_retention(contract: Mapping[str, Any]) -> bool:
    """Whether an expose of ``contract`` bound to Snowflake declares a valid Time Travel
    retention, which a build that recreates its table resets to the schema's."""
    from ..provider_match import is_cloud

    exposes = contract.get("exposes") if isinstance(contract, Mapping) else None
    for exposure in exposes if isinstance(exposes, (list, tuple)) else []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        properties = binding.get("properties")
        if isinstance(properties, Mapping) and value_problem(properties.get(PROPERTY)) is None:
            return True
    return False


__all__ = [
    "KIND_DATA",
    "MAX_DAYS",
    "PROPERTY",
    "SHORT_DAYS",
    "declared_days",
    "declares_retention",
    "failure_hint",
    "keeps_more_than_a_day",
    "kind_read_name",
    "kind_reads",
    "ownership_hint",
    "refusals",
    "retention_notices",
    "transient_notices",
    "written_value",
    "value_problem",
]
