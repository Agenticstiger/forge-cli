# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a Snowflake Iceberg expose is built on: read by the module, dbt and verify.

A Snowflake expose bound as ``format: iceberg`` in Snowflake's own catalog (the
``built_in`` row of the shared kind table) is a ``snowflake_iceberg_table``. Its files
sit on an external volume: one the module creates from the binding's storage, one the
operator names in ``binding.icebergConfig.properties.external_volume``, or Snowflake's
own storage when that name is ``SNOWFLAKE_MANAGED``. The OpenTofu module, the dbt
``catalogs.yml`` and ``fluid verify`` all take the volume from :func:`iceberg_storage`,
so the three cannot name different ones.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ...providers._iceberg_catalog import (
    binding_catalog_kind,
    catalog_kind_info,
    iceberg_external_volume_is_override,
    iceberg_external_volume_name,
    iceberg_storage_provider,
)
from .. import column_types
from ..base import UnsupportedBindingError
from ..naming import safe_ident
from ..provider_match import is_cloud

#: The volume Snowflake reports for a table on its own storage (``SHOW ICEBERG TABLES``).
SNOWFLAKE_MANAGED = "SNOWFLAKE_MANAGED"

#: The catalog Snowflake reports for a table it catalogs itself.
SNOWFLAKE_CATALOG = "SNOWFLAKE"

#: The formats the emitter reads as Iceberg, compared lower-cased as it compares them.
ICEBERG_FORMATS = frozenset({"iceberg", "iceberg_table"})


@dataclass(frozen=True)
class IcebergStorage:
    """The external volume a Snowflake-cataloged Iceberg table keeps its files on."""

    #: The volume's name as the contract gives or derives it.
    volume: str
    #: True when the module creates the volume (``snowflake_external_volume``).
    created_by_module: bool

    @property
    def managed(self) -> bool:
        """Snowflake's own storage: no volume to create, and no base location to set."""
        return self.volume.upper() == SNOWFLAKE_MANAGED


def is_snowflake_iceberg(binding: Mapping[str, Any]) -> bool:
    """A Snowflake binding whose format the emitter reads as Iceberg."""
    if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
        return False
    return str(binding.get("format") or "").lower() in ICEBERG_FORMATS


def _location(binding: Mapping[str, Any]) -> Mapping[str, Any]:
    """The binding's location, read as none when it is not a mapping: ``fluid validate``
    refuses such a location, and the rules here must not raise before it does."""
    location = binding.get("location")
    return location if isinstance(location, Mapping) else {}


def is_snowflake_cataloged(binding: Mapping[str, Any]) -> bool:
    """An Iceberg binding in Snowflake's own catalog, which the module creates as a
    ``snowflake_iceberg_table``. Glue and Iceberg REST catalogs keep the table's
    metadata outside Snowflake."""
    if not is_snowflake_iceberg(binding):
        return False
    kind = binding_catalog_kind({**binding, "location": _location(binding)})
    return catalog_kind_info(kind).snowflake_catalog_type == "built_in"


def iceberg_storage(
    contract: Mapping[str, Any], binding: Mapping[str, Any]
) -> Optional[IcebergStorage]:
    """The volume of a Snowflake-cataloged Iceberg table, or ``None`` when the binding
    names none the module can use: no storage and no volume of its own, or an S3 bucket
    without the role Snowflake assumes (``fluid validate`` reports both).

    The rule is the one ``snowflake._emit_iceberg_prereqs`` creates volumes by: a volume
    the binding names is used as it is; otherwise a ``warehouse`` with an ``s3://`` or
    ``gs://`` scheme, or a ``bucket``, gives a volume the module creates under the
    derived name dbt's ``catalogs.yml`` references.
    """
    if iceberg_external_volume_is_override(binding):
        return IcebergStorage(iceberg_external_volume_name(contract, binding), False)
    location = _location(binding)
    provider = iceberg_storage_provider(location)
    if not provider or (provider == "S3" and not location.get("iam_role_arn")):
        return None
    return IcebergStorage(iceberg_external_volume_name(contract, binding), True)


def build_writes(contract: Mapping[str, Any], build: Mapping[str, Any], expose_id: Any) -> bool:
    """Whether the dbt build ``build`` writes the expose ``expose_id``: the rule its project gets
    its models by (``util.contract.build_models_expose``), so that no model is written for a
    declared table without the names of that table. Where ``outputs`` name no expose and a build
    of another engine declares none, that one writes it (``builds_writing_expose``)."""
    from ...util.contract import build_models_expose, builds_writing_expose, get_build_engine
    from ...util.dbt_engine import is_dbt_engine

    if not build_models_expose(contract, build, expose_id):
        return False
    writing = builds_writing_expose(expose_id, contract.get("builds"))
    others = [b for b in writing if not is_dbt_engine(get_build_engine(b) or "dbt")]
    build_id = build.get("id")
    return not others or any(
        b is build or (build_id is not None and b.get("id") == build_id) for b in writing
    )


def dbt_base_location(schema: Any, table: Any) -> str:
    """The base location dbt-snowflake gives an Iceberg table it builds on an external
    volume: ``_dbt/<schema>/<identifier>`` (``parse_model.base_location``)."""
    return f"_dbt/{schema}/{table}"


def quoted_table_name(database: Any, schema: Any, table: Any) -> str:
    """``"DB"."SCHEMA"."TABLE"``, each part double-quoted with an embedded ``"`` doubled: the
    name as the module creates the table, so a lower-case name is a case-sensitive one."""
    return ".".join('"' + str(part).replace('"', '""') + '"' for part in (database, schema, table))


#: The one length Snowflake takes for a string or binary column of an Iceberg table. The
#: provider writes a bare ``VARCHAR`` or ``BINARY`` at a plain table's length (16 MB, 8 MB),
#: which Snowflake refuses for an Iceberg table, so the module names this one.
_ICEBERG_LENGTHS = {"VARCHAR": "134217728", "BINARY": "67108864"}

#: The one scale Snowflake takes for a time or timestamp column of an Iceberg table, which
#: holds them to the microsecond. The provider writes a bare one at scale 9.
_ICEBERG_SCALED = frozenset({"TIME", "TIMESTAMP_NTZ", "TIMESTAMP_LTZ"})
_ICEBERG_SCALE = "6"

_AS_TEXT = (
    "Declare it 'string' to keep the JSON text, or bind the expose as a plain table "
    "(format: snowflake_table)."
)
_SEMI_STRUCTURED = ("a semi-structured type, which an Iceberg table cannot hold", _AS_TEXT)
_NESTED = (
    "a nested type the module writes without its field or element types, which an Iceberg "
    "table cannot hold",
    _AS_TEXT,
)
_SPATIAL = (
    "a spatial type, which an Iceberg table cannot hold",
    "Declare it 'string' for WKT or GeoJSON, or 'binary' for WKB.",
)

#: The Snowflake types an Iceberg table has no column for: why, and what to declare instead.
_NOT_IN_ICEBERG = {
    "TIMESTAMP_TZ": (
        "a timestamp that keeps its time zone offset, which an Iceberg table cannot hold",
        "Declare it 'timestamp_ltz', which keeps the instant and drops the offset, or bind the "
        "expose as a plain table (format: snowflake_table).",
    ),
    "VARIANT": _SEMI_STRUCTURED,
    "OBJECT": _NESTED,
    "ARRAY": _NESTED,
    "GEOGRAPHY": _SPATIAL,
    "GEOMETRY": _SPATIAL,
}


def iceberg_outcome(plain: column_types.TypeOutcome) -> column_types.TypeOutcome:
    """What a column becomes in a Snowflake Iceberg table, from ``plain``: what the same column
    becomes in a plain table (``snowflake._sf_outcome``).

    Snowflake takes a string or binary column of an Iceberg table only at its longest length,
    and a time or timestamp only at scale 6, so the module names both. A declared length, or
    a scale above 6, is not kept: the column is written that way, with a warning. A scale of 6
    or less is written as 6 too, which holds every value of the declared scale, so it draws
    no warning. A ``VARBINARY`` is written as the ``BINARY`` it names. A type an Iceberg table
    has no column for is refused. Measured on Snowflake: ``VARCHAR(64)``, ``BINARY(16)``,
    ``VARBINARY`` at any length, ``TIME(3)``, ``TIMESTAMP_NTZ(3)``, ``TIMESTAMP_NTZ(9)``,
    ``TIMESTAMP_TZ``, ``VARIANT``, ``OBJECT``, ``ARRAY`` and ``GEOGRAPHY`` are each refused for
    an Iceberg table.
    """
    from ...util import type_table

    if plain.status == column_types.REFUSED or plain.target is None:
        return plain
    base, args = type_table.split_parameterized(plain.target)
    base = base.upper()
    if base == "VARBINARY":
        # Snowflake's other name for BINARY, which an Iceberg table refuses by that name.
        base = "BINARY"
    if base in _NOT_IN_ICEBERG:
        return column_types.refused(*_NOT_IN_ICEBERG[base])
    if base in _ICEBERG_LENGTHS:
        kept = _ICEBERG_LENGTHS[base]
        lost = args is not None and not (args.isdigit() and int(args) == int(kept))
        why = "a length an Iceberg table does not keep"
        fix = f"Declare it '{'string' if base == 'VARCHAR' else 'binary'}' with no length."
    elif base in _ICEBERG_SCALED:
        kept = _ICEBERG_SCALE
        lost = args is not None and not (args.isdigit() and int(args) <= int(kept))
        why = "a scale above 6, which an Iceberg table does not keep (it holds microseconds)"
        fix = "Declare it with no scale, or a scale of 6 or less."
    else:
        return plain
    target = f"{base}({kept})"
    if not lost:
        return plain._replace(target=target)
    if plain.status == column_types.LOSSY:
        why, fix = f"{plain.why}, and {why}", f"{plain.fix} {fix}"
    return column_types.lossy(target, why, fix)


def _iceberg_keys(contract: Mapping[str, Any], cataloged: bool) -> Dict[str, Tuple[str, str]]:
    """Resource key to ``(quoted table name, catalog kind name)`` for each Iceberg expose bound
    in Snowflake's own catalog (``cataloged``) or in a Glue or REST one (not ``cataloged``)."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    keys: Dict[str, Tuple[str, str]] = {}
    for exposure in contract.get("exposes") or []:
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding") or {}
        if not is_snowflake_iceberg(binding) or is_snowflake_cataloged(binding) != cataloged:
            continue
        loc = _location(binding)
        database, schema, table = loc.get("database"), loc.get("schema"), loc.get("table")
        if database and schema and table:
            keys[safe_ident(f"{cid}_{database}_{schema}_{table}")] = (
                quoted_table_name(database, schema, table),
                catalog_kind_info(binding_catalog_kind(binding)).name,
            )
    return keys


def _removed_plain_tables(
    keys: Mapping[str, Tuple[str, str]], removals: Iterable[Tuple[str, str]]
) -> List[Tuple[str, str]]:
    """The ``keys`` entries whose ``snowflake_table.<key>`` the plan removes, once each."""
    found: List[Tuple[str, str]] = []
    for address, resource_type in removals:
        entry = keys.get(str(address).rsplit(".", 1)[-1])
        if resource_type == "snowflake_table" and entry and entry not in found:
            found.append(entry)
    return found


def _replaced_tables(
    contract: Mapping[str, Any],
    removals: Iterable[Tuple[str, str]],
    befores: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    """The quoted name of each plain table a plan removes (``snowflake_table.<key>``) whose key
    the module now writes as a ``snowflake_iceberg_table``.

    ``befores`` maps a removed address to its state (``planned_deletes``' ``before``). Given, the
    name comes from state, and a plain table named otherwise than the Iceberg table (two names
    that fold to one key) is left out: only the very name the Iceberg table takes clashes."""
    keys = _iceberg_keys(contract, True)
    found: List[str] = []
    for address, resource_type in removals:
        entry = keys.get(str(address).rsplit(".", 1)[-1])
        if resource_type != "snowflake_table" or not entry or entry[0] in found:
            continue
        before = (befores or {}).get(str(address))
        if isinstance(before, Mapping) and before:
            held = quoted_table_name(
                before.get("database"), before.get("schema"), before.get("name")
            )
            if held != entry[0]:
                continue
        found.append(entry[0])
    return found


def replacement_notices(
    contract: Mapping[str, Any], removals: Iterable[Tuple[str, str]]
) -> List[str]:
    """One line per plain table the plan drops because the contract now declares it Iceberg.

    ``removals`` is the plan's ``(address, resource type)`` pairs, the ones the data-loss gate
    counts. In Snowflake's own catalog the module emits ``snowflake_iceberg_table.<key>`` where
    state holds ``snowflake_table.<key>``; in a Glue or REST catalog it emits no table at all.
    """
    removals = list(removals)
    notices = [
        f"{name} is a plain table and the contract now declares it Iceberg. One apply "
        "cannot replace it with an Iceberg table of the same name: copy its rows if you "
        f"need them, drop it (DROP TABLE {name}), then apply again. The build fills the "
        "new table."
        for name in _replaced_tables(contract, removals)
    ]
    # A Glue or REST table has no module resource to replace the plain one: the build
    # writes it through the catalog-linked database, so only the drop is left to say.
    notices.extend(
        f"{name} is a plain table an earlier release made for an Iceberg expose in a {kind} "
        "catalog. The module no longer creates it: the build writes that table through the "
        "catalog-linked database. Copy its rows if you need them, check that it is that plain "
        "table, then re-run with --allow-data-loss to drop it."
        for name, kind in _removed_plain_tables(_iceberg_keys(contract, False), removals)
    )
    return notices


def replacement_refusal(
    contract: Mapping[str, Any],
    removals: Iterable[Tuple[str, str]],
    befores: Optional[Mapping[str, Any]] = None,
) -> Optional[UnsupportedBindingError]:
    """The refusal for a plan that replaces a plain table by an Iceberg table of the same
    name, or ``None``. ``--allow-data-loss`` lets such a plan past the data-loss gate.

    OpenTofu creates the new table and drops the old one in the same apply with no order
    between them. Snowflake refuses the create while the plain table exists (001998), and
    the provider drops the plain table with ``DROP TABLE IF EXISTS``, which drops an Iceberg
    table of that name too if it runs second. The plain table is dropped by hand first; the
    next apply then only creates.
    """
    names = _replaced_tables(contract, list(removals), befores)
    if not names:
        return None
    drops = "; ".join(f"DROP TABLE {name}" for name in names)
    if len(names) == 1:
        remediation = (
            f"Copy its rows if you need them, drop it ({drops}), then run fluid apply again: "
            "it creates the Iceberg table, and the build fills it."
        )
    else:
        remediation = (
            f"Copy their rows if you need them, drop each ({drops}), then run fluid apply "
            "again: it creates the Iceberg tables, and the build fills them."
        )
    return UnsupportedBindingError(
        "snowflake-iceberg-replacement",
        f"{', '.join(names)}: a plain table the contract now declares Iceberg. One apply "
        "cannot replace a table by an Iceberg table of the same name: OpenTofu would create "
        "the new table while the old one still exists, and drop the old one by a name the "
        "new one shares.",
        (remediation,),
    )


def declared_snowflake_table(exposure: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """``(database, schema, table)`` of the table the module declares for a Snowflake
    ``exposure``, or ``None`` when the expose is not a Snowflake table binding."""
    from .snowflake import _sf_table_binding

    binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
    if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
        return None
    if not _sf_table_binding(binding):
        return None
    location = binding.get("location") or {}
    table = location.get("table") or location.get("view")
    return str(location["database"]), str(location["schema"]), str(table)


def governs_snowflake_table(
    contract: Mapping[str, Any], exposure: Mapping[str, Any], index: int = 0
) -> bool:
    """Whether ``exposure`` is a Snowflake table this module puts grants, masking policies
    or row access policies on. ``index`` is the expose's place in ``exposes[]``, which the
    policy readers name in their errors. A policy they refuse counts: the apply refuses it
    too, and a caller that has to decide keeps the table governed."""
    from ..access import grants_covering, normalize_access_grants
    from ..column_access import restrictions_for
    from ..row_access import row_filters_for

    if declared_snowflake_table(exposure) is None:
        return False
    try:
        return bool(
            grants_covering(normalize_access_grants(contract), exposure)
            or restrictions_for(exposure, index)
            or row_filters_for(exposure, index, dialect="snowflake")
        )
    except Exception:  # noqa: BLE001 - malformed, so refused at apply; keep it governed
        return True
