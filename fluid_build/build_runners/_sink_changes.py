# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a change-data-capture build's Iceberg sink does with each change: ``sink.changes``.

``append`` writes every change event as a row. ``apply`` applies inserts, updates and
deletes to the table by its key, so the table holds the source's current rows. Only the embedded Debezium Server Iceberg sink forge-cli derives can apply them
(memiiso/debezium-server-iceberg: ``upsert`` with ``upsert-keep-deletes=false``). Apache
Iceberg's Kafka Connect sink appends every record (its documentation through 1.12.0: "The
sink does not apply CDC operations"), so ``apply`` is refused there, as everywhere else
nothing would read it.

From 0.7.7 on, a derived embedded Debezium Iceberg sink that writes a table with a key
column (:func:`table_keys`) must say which it wants: appending changes to a keyed table would
duplicate every changed row without a word, so neither is guessed. A contract older than
0.7.7 cannot declare ``changes`` and keeps what it had, with no new refusal: the runner turns
upsert on, keeping deleted rows as soft deletes, when ``metadata.primaryKey`` is set (a field
no bundled schema declares, so only a contract that skips validation reaches it).

A 0.8.0 contract says ``changes`` in the streams extension of Forge, which the form for the
engines puts at ``properties.sink.changes`` (:mod:`fluid_build._forge_extensions`); an error
names that place.

:func:`change_errors` is the one check: ``fluid validate`` reports it through
:func:`~fluid_build.build_runners.kafka_connect.iceberg_sink_validation.validate_iceberg_sink`,
the runners' preflight reads it there too, and ``fluid plan`` refuses with it before any
provider reads the contract.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Tuple

from .._forge_extensions import SINCE as EXTENSIONS_SINCE
from .._forge_extensions import STREAMS
from .._schema_versions import at_least, names_a_patch, older_than

APPEND = "append"
APPLY = "apply"
CHANGES = (APPEND, APPLY)

#: The sink properties ``changes`` decides. An override map that names one contradicts it:
#: under ``apply``, a table created without identifier fields
#: (``create-identifier-fields=false``, ``nested-as-variant``), an existing one whose fields
#: are not added (``allow-field-addition=false``) or another op field makes the sink fall back
#: to its append writer without an error (memiiso/debezium-server-iceberg
#: IcebergTableWriterFactory), so each is refused beside it.
_DECIDED_KEYS = {
    APPEND: ("upsert", "upsert-keep-deletes"),
    APPLY: (
        "upsert",
        "upsert-keep-deletes",
        "create-identifier-fields",
        "nested-as-variant",
        "allow-field-addition",
        "upsert-op-field",
    ),
}

#: The first schema that has ``sink.changes``.
_CHANGES_SINCE = "0.7.7"


def declared_changes(build: Mapping[str, Any]) -> Optional[str]:
    """``build``'s ``properties.sink.changes`` as written, or ``None``."""
    from fluid_build.policy._common import mapping_at

    value = mapping_at(build, "properties", "sink").get("changes")
    return value if isinstance(value, str) else None


def is_primary_key_column(column: Mapping[str, Any]) -> bool:
    """Does ``column`` mark the table's primary key? ``semanticType: primary_key`` or
    ``identifier``, or ``labels.constraint: primary_key``: the primary-key shapes of
    :func:`fluid_build.util.contract.column_is_key`, without the ``unique`` ones, since a
    unique column is not the key the sink applies changes by."""
    semantic = str(column.get("semanticType") or "").strip().lower()
    if semantic in ("primary_key", "identifier"):
        return True
    labels = column.get("labels")
    return (
        isinstance(labels, Mapping)
        and str(labels.get("constraint") or "").strip().lower() == "primary_key"
    )


def table_keys(
    contract: Mapping[str, Any], build: Mapping[str, Any], plan: Any
) -> List[Tuple[str, Tuple[str, ...]]]:
    """``(exposeId, primary key columns)`` of each table ``build``'s sink writes
    (:func:`is_primary_key_column`).

    The sink itself keys an upsert on the CDC message key, the source table's primary key;
    the contract's key is what says the table has one, so ``apply`` is not written for a
    table the sink would append to.
    """
    from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
        derives_table_identity,
        iceberg_sink_target,
    )
    from fluid_build.providers._iceberg_catalog import iceberg_sink_exposes

    if derives_table_identity(plan):
        targets, _error = iceberg_sink_target(contract, build, plan)
    else:
        # An override names the tables (``table-namespace``): the sink then writes every
        # table of that namespace it is sent, so each Iceberg expose the build's outputs
        # name counts, or every Iceberg expose when it names none.
        outputs = build.get("outputs")
        named = set(outputs) if isinstance(outputs, list) else set()
        exposes = iceberg_sink_exposes(contract)
        targets = tuple(
            e for e in exposes if not named or (e.get("exposeId") or e.get("id")) in named
        )
    return [
        (str(expose.get("exposeId") or expose.get("id") or "?"), _key_columns(expose))
        for expose in targets or ()
        if isinstance(expose, Mapping)
    ]


def _key_columns(expose: Mapping[str, Any]) -> Tuple[str, ...]:
    body = expose.get("contract")
    schema = body.get("schema") if isinstance(body, Mapping) else None
    return tuple(
        str(column["name"])
        for column in (schema if isinstance(schema, list) else ())
        if isinstance(column, Mapping) and column.get("name") and is_primary_key_column(column)
    )


def implicit_upsert(contract: Mapping[str, Any]) -> bool:
    """Does a primary key alone turn upsert on, as before ``sink.changes``? Only on a contract
    older than 0.7.7, which cannot declare ``changes``."""
    return _before_changes(str(contract.get("fluidVersion") or ""))


def upsert_properties(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> Optional[Mapping[str, str]]:
    """The upsert properties the runner hands the Debezium Server sink deriver: those
    ``build``'s ``sink.changes`` sets, or ``None`` on a contract older than 0.7.7, whose
    deriver keeps its implicit upsert from ``metadata.primaryKey``."""
    changes = declared_changes(build)
    if changes is None and implicit_upsert(contract):
        return None
    return sink_properties(changes)


def sink_properties(changes: Optional[str]) -> Mapping[str, str]:
    """The Debezium Server Iceberg sink properties ``changes`` sets (bare keys).

    ``apply`` upserts by the CDC message key, which is the source table's primary key,
    and removes deleted rows. ``append`` writes every event. Nothing for ``None``.
    """
    if changes == APPLY:
        return {
            "upsert": "true",
            "upsert-keep-deletes": "false",
            "create-identifier-fields": "true",
        }
    if changes == APPEND:
        return {"upsert": "false"}
    return {}


def change_errors(contract: Mapping[str, Any]) -> List[str]:
    """Every build's ``sink.changes`` error, for ``fluid validate`` and ``fluid plan``."""
    errors: List[str] = []
    builds = contract.get("builds")
    for build in builds if isinstance(builds, list) else ():
        if isinstance(build, Mapping):
            errors.extend(build_change_errors(contract, build))
    return errors


def build_change_errors(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[str]:
    """``build``'s ``sink.changes`` errors: an ``apply`` nothing would read, a primary key
    with no declared choice, or an override that contradicts the choice."""
    bid = build.get("id", "?")
    errors = _change_errors_of(contract, build)
    if not at_least(contract.get("fluidVersion"), EXTENSIONS_SINCE):
        return errors
    return [_of_08(error, declared_changes(build)) for error in errors]


def _of_08(error: str, changes: Optional[str]) -> str:
    """``error`` with the place a 0.8.0 contract writes ``changes`` at."""
    said = error.replace("sink.changes", f"extensions.{STREAMS}.changes")
    said = said.replace("On 0.7.7 a key", "From 0.7.7 on a key")
    if changes is None:
        said += f" (apply also needs {STREAMS} in requiredExtensions)"
    return said


def _change_errors_of(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[str]:
    """:func:`build_change_errors`, with each place as 0.7.7 has it."""
    bid = build.get("id", "?")
    changes = declared_changes(build)
    plan = _sink_plan(build)
    engine = str(build.get("engine") or "").strip().lower()
    if plan is None or engine != "debezium":
        return _unread_apply(bid, engine) if changes == APPLY else []
    if not plan.derives:
        return [_not_derived(bid)] if changes is not None else []
    if changes is None and implicit_upsert(contract):
        return []
    keys = table_keys(contract, build, plan)
    if changes is None:
        return _undeclared_errors(bid, keys)
    return _apply_key_errors(bid, changes, keys) or _override_errors(bid, changes, plan)


def _sink_plan(build: Mapping[str, Any]) -> Any:
    """``build``'s Iceberg sink plan, or ``None``: also for a ``debezium.server`` (or
    ``.sink``, ``.config``) that is not a mapping, which the sink check ``fluid validate``
    runs reports, and from which no runner derives a config."""
    from fluid_build.build_runners.kafka_connect.iceberg_sink_validation import (
        iceberg_sink_plan,
    )

    try:
        return iceberg_sink_plan(build)
    except (AttributeError, TypeError):
        return None


def _unread_apply(bid: Any, engine: str) -> List[str]:
    if engine in ("kafka-connect", "kafka_connect"):
        return [
            f"build {bid!r}: sink.changes: apply is not supported on Kafka Connect: "
            "Apache Iceberg's Kafka Connect sink appends every record. Use the "
            "embedded Debezium Server sink (engine: debezium, "
            "debezium.deployment.mode: embedded), or sink.changes: append"
        ]
    return [
        f"build {bid!r}: sink.changes: apply is read only by the embedded Debezium "
        "Server Iceberg sink forge-cli derives; this build would append every "
        "change. Use engine: debezium with debezium.deployment.mode: embedded, or "
        "sink.changes: append"
    ]


def _not_derived(bid: Any) -> str:
    return (
        f"build {bid!r}: sink.changes is read only when forge-cli derives the "
        "Debezium Server Iceberg sink config, and this build's "
        "debezium.server.sink.config is written as it is. Set "
        "debezium.server.sink.iceberg_sink_enabled: true, or remove sink.changes "
        "and set upsert and upsert-keep-deletes in that config"
    )


def _undeclared_errors(bid: Any, keys: List[Tuple[str, Tuple[str, ...]]]) -> List[str]:
    keyed = tuple(dict.fromkeys(name for _expose, names in keys for name in names))
    return [_undeclared(bid, keyed)] if keyed else []


def _apply_key_errors(bid: Any, changes: str, keys: List[Tuple[str, Tuple[str, ...]]]) -> List[str]:
    unkeyed = [expose for expose, names in keys if not names]
    if changes != APPLY or not unkeyed:
        return []
    return [
        f"build {bid!r}: sink.changes: apply applies each change by the table's key, and "
        f"{', '.join(unkeyed)} declares no primary key column. The sink appends to a "
        "table whose source has no primary key. Mark the source table's primary key "
        f"columns in the expose's contract.schema ({_KEY_SHAPES}), or set "
        "sink.changes: append"
    ]


def _override_errors(bid: Any, changes: str, plan: Any) -> List[str]:
    decided = _DECIDED_KEYS.get(changes, ())
    clashes = sorted({k for _label, overrides in plan.overrides for k in overrides if k in decided})
    if not clashes:
        return []
    return [
        f"build {bid!r}: debezium.server.sink.config sets {', '.join(clashes)}, which "
        f"sink.changes: {changes} decides. Remove {'it' if len(clashes) == 1 else 'them'} "
        "from the config"
    ]


#: The column shapes :func:`is_primary_key_column` reads as the primary key.
_KEY_SHAPES = "semanticType: primary_key or identifier, or labels.constraint: primary_key"


def _undeclared(bid: Any, key: Tuple[str, ...]) -> str:
    choices = (
        "sink.changes: apply (inserts, updates and deletes applied by the key; deleted "
        "rows are removed) or sink.changes: append (every change event a row)"
    )
    gone = (
        "On 0.7.7 a key no longer turns on, by itself, the upsert that kept deleted rows as "
        "soft deletes"
    )
    return (
        f"build {bid!r}: the embedded Debezium Server Iceberg sink writes a table with a key "
        f"({', '.join(key)}) and must say what it does with each change: declare {choices}. "
        f"{gone}"
    )


def _before_changes(version: str) -> bool:
    """Is ``version`` a schema older than the first that has ``sink.changes``? An unreadable
    version is not: it gets the 0.7.7 rules."""
    return names_a_patch(version) and older_than(version, _CHANGES_SINCE)
