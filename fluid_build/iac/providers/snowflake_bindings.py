# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Snowflake binding shapes the module can apply, and the refusal of the rest.

The Snowflake emitter reads a small part of ``exposes[].binding``: the database,
schema and table of ``location``, the format (table, view, Iceberg table), and the
``cluster_by``, ``comment`` and ``data_retention_time_in_days`` properties. Anything else
a binding carries used to validate and then make no difference to the module: a table
with no name wrote only its database and schema, a ``delta_table`` was created as a plain
table, and a typed property such as ``change_tracking`` was dropped. This module says so,
before ``generate iac`` writes anything.

``fluid validate`` reads :func:`binding_shape_findings`; the emitter calls
:func:`refuse_binding_shape`. Both judge the same contract the same way.
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..base import UnsupportedBindingError
from ..provider_match import is_cloud
from .snowflake_region import region_findings

#: ``binding.format`` values the module creates something for, as the emitter compares
#: them: a table or a view written exactly so, an Iceberg format in any case.
_TABLE_FORMATS = ("snowflake_table", "snowflake_view")
_ICEBERG_FORMATS = ("iceberg", "iceberg_table")

#: Connection settings the Snowflake settings resolver reads from a binding's ``location``
#: or ``properties`` (``providers.snowflake.util.config``): the account, the defaults for
#: database and schema, the warehouse and the role ``fluid apply`` signs in with.
_CONNECTION_KEYS = frozenset({"account", "database", "schema", "warehouse", "role"})
#: Sign-in settings that come from the operator's environment only.
_LOGIN_KEYS = {"user": "SNOWFLAKE_USER", "authenticator": "SNOWFLAKE_AUTHENTICATOR"}

#: ``binding.location`` keys every Snowflake binding reads: the object's name, the
#: region (sovereignty), the host (the ODCS server export) and the connection settings.
_LOCATION_KEYS = frozenset({"table", "view", "region", "host"}) | _CONNECTION_KEYS
#: A view's body, under the keys the emitter reads (``snowflake._VIEW_BODY_KEYS``).
_VIEW_BODY_KEYS = ("query", "statement", "sql", "viewDefinition")
#: What a Snowflake Iceberg table adds, and the code that reads each key:
#: ``catalog`` (``binding_catalog_kind``), ``bucket`` and ``path`` (the external volume's
#: storage location, ``iceberg_storage_uri`` and ``_emit_iceberg_prereqs``), ``iam_role_arn``
#: (the role of a volume or of a Glue catalog integration), ``glue_database`` (the linked
#: database in dbt's ``catalogs.yml``, ``_adapter_properties``), and ``uri``, ``partitionBy``
#: and ``project`` (a Kafka Connect Iceberg sink writing the table: the catalog endpoint,
#: its default partitioning and a BigQuery catalog's project, ``resolve_iceberg_catalog``).
_ICEBERG_LOCATION_KEYS = frozenset(
    {"catalog", "bucket", "path", "iam_role_arn", "glue_database", "uri", "partitionBy", "project"}
)
#: The names an older contract shape nests under ``location.properties``.
_NESTED_NAME_KEYS = ("database", "schema", "table")
#: ``binding.properties`` keys the module maps (``data_retention_time_in_days``:
#: ``snowflake_retention.py``).
_TABLE_PROPERTY_KEYS = ("cluster_by", "comment", "data_retention_time_in_days")
#: ``binding.properties`` keys other commands read: the table ``fluid verify`` checks.
_READ_PROPERTY_KEYS = frozenset({"table"}) | _CONNECTION_KEYS
#: ``binding.icebergConfig.properties`` keys a Snowflake path reads: the volume override,
#: in both spellings (``iceberg_external_volume_name``).
_ICEBERG_VOLUME_PROPERTIES = ("external_volume", "externalVolume")


def _refusal(message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError("snowflake-binding-shape", message, tuple(remediation))


def _is_set(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return value not in (None, [], {}, ())


def _them(names: List[str]) -> str:
    return "them" if len(names) > 1 else "it"


def _joined(prefix: str, keys: List[Any]) -> Tuple[List[str], str]:
    names = sorted(str(k) for k in keys)
    return names, ", ".join(f"{prefix}.{k}" for k in names)


def _expose_id(exposure: Mapping[str, Any]) -> Any:
    return exposure.get("exposeId") or exposure.get("id")


def _snowflake_exposes(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Mapping[str, Any]]]:
    """``(label, exposure)`` for each expose bound to Snowflake; the label is
    ``exposes[<id or index>]``."""
    exposes = contract.get("exposes")
    for index, exposure in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding")
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        expose_id = _expose_id(exposure)
        yield f"exposes[{index if expose_id is None else expose_id}]", exposure


def _writers(contract: Mapping[str, Any], exposure: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The builds that write ``exposure`` (``util.contract.builds_writing_expose``)."""
    from fluid_build.util.contract import builds_writing_expose

    expose_id = _expose_id(exposure)
    builds = contract.get("builds")
    if expose_id is None or not isinstance(builds, list):
        return []
    return builds_writing_expose(expose_id, builds)


def _format_findings(label: str, raw: Any) -> List[UnsupportedBindingError]:
    if raw is None or raw == "":
        return []
    # As the emitter reads it: a table or view exactly, an Iceberg format lower-cased.
    if raw in _TABLE_FORMATS or str(raw).lower() in _ICEBERG_FORMATS:
        return []
    folded = str(raw).strip().lower()
    if folded in _TABLE_FORMATS or folded in _ICEBERG_FORMATS:
        # Any other spelling, spaces included, is not read and becomes a plain table.
        return [
            _refusal(
                f"{label}.binding.format is '{raw}'. The module does not read this spelling "
                f"of '{folded}', so it would create a plain Snowflake table.",
                f"Write format: {folded}.",
            )
        ]
    return [
        _refusal(
            f"{label}.binding.format is '{raw}'. On Snowflake the module creates tables "
            f"and views, so '{raw}' would be created as a plain Snowflake table.",
            "Use format: snowflake_table, snowflake_view or iceberg, or bind this expose "
            f"to the platform that creates a {raw}.",
        )
    ]


def _login_findings(
    label: str, where: str, mapping: Mapping[str, Any]
) -> List[UnsupportedBindingError]:
    """The sign-in keys ``mapping`` sets: they come from the environment only."""
    refusals: List[UnsupportedBindingError] = []
    for key, variable in _LOGIN_KEYS.items():
        if _is_set(mapping.get(key)):
            refusals.append(
                _refusal(
                    f"{label} sets binding.{where}.{key}. The Snowflake {key} comes from "
                    f"the environment ({variable}) only.",
                    f"Remove binding.{where}.{key} and set {variable}.",
                )
            )
    return refusals


def _location_findings(
    label: str, binding: Mapping[str, Any], fmt: Any, *, expires: bool = False
) -> List[UnsupportedBindingError]:
    """The refusals of the binding's location. ``expires`` says the expose sets
    ``lifecycle.expire: true``, which reads its age column from ``partitionBy``
    (``snowflake_lifecycle``)."""
    location = binding.get("location")
    if not isinstance(location, Mapping):
        location = {}
    has_names = _is_set(location.get("database")) and _is_set(location.get("schema"))
    has_object = _is_set(location.get("table")) or _is_set(location.get("view"))
    nested = location.get("properties")
    if (
        not (has_names and has_object)
        and isinstance(nested, Mapping)
        and any(_is_set(nested.get(k)) for k in _NESTED_NAME_KEYS)
    ):
        # The older shape: ``location.format`` and ``location.properties.{database,...}``.
        return [
            _refusal(
                f"{label} names its object under binding.location.properties. The module "
                "reads binding.location.database, schema and table, so it would write "
                "nothing for this expose.",
                "Move database, schema and table up into binding.location, and "
                "location.format to binding.format.",
            )
        ]
    refusals: List[UnsupportedBindingError] = []
    # The emitter names the object ``table``, else ``view``.
    missing = [k for k in ("database", "schema") if not _is_set(location.get(k))]
    if not has_object:
        missing.append("table")
    if missing:
        joined = ", ".join(f"binding.location.{k}" for k in missing)
        refusals.append(
            _refusal(
                f"{label} has no {joined}. Without a database, a schema and a table the "
                "module cannot name the object: with a database and a schema only it "
                "writes those and no table, and with either missing it writes nothing.",
                "Set binding.location.database, schema and table.",
            )
        )
    refusals.extend(_login_findings(label, "location", location))
    allowed = set(_LOCATION_KEYS)
    if fmt in _ICEBERG_FORMATS:
        allowed |= _ICEBERG_LOCATION_KEYS
    if fmt == "snowflake_view":
        allowed |= set(_VIEW_BODY_KEYS)
    if expires:
        # The age column of the storage lifecycle policy; refused there on a view or Iceberg.
        allowed.add("partitionBy")
    unread = [
        k for k, v in location.items() if k not in allowed and k not in _LOGIN_KEYS and _is_set(v)
    ]
    if unread:
        names, joined = _joined("binding.location", unread)
        removed_expiry = (
            " If you just removed lifecycle.expire, remove partitionBy as well: a policy "
            "already on the table goes on deleting rows until an apply succeeds."
            if "partitionBy" in unread
            else ""
        )
        refusals.append(
            _refusal(
                f"{label} sets {joined}. Snowflake does not read {_them(names)}, so the "
                f"module would be written without {_them(names)}.",
                "Remove the key. A Snowflake binding reads: "
                + ", ".join(sorted(allowed))
                + "."
                + removed_expiry,
            )
        )
    return refusals


def _property_findings(
    label: str, binding: Mapping[str, Any], fmt: Any
) -> List[UnsupportedBindingError]:
    properties = binding.get("properties")
    if properties is None:
        return []
    if not isinstance(properties, Mapping):
        return [
            _refusal(
                f"{label}.binding.properties must be a mapping, got {properties!r}.",
                "Write binding.properties as keys and values, for example cluster_by.",
            )
        ]
    refusals = _login_findings(label, "properties", properties)
    known = set(_TABLE_PROPERTY_KEYS) | _READ_PROPERTY_KEYS | set(_LOGIN_KEYS)
    unmapped = [k for k in properties if k not in known]
    if unmapped:
        names, joined = _joined("binding.properties", unmapped)
        refusals.append(
            _refusal(
                f"{label} sets {joined}. forge does not map {_them(names)} to the Snowflake "
                f"table, so the table would be created without {_them(names)}.",
                "Remove the key or fix its spelling. forge maps "
                + ", ".join(_TABLE_PROPERTY_KEYS[:-1])
                + " and "
                + _TABLE_PROPERTY_KEYS[-1]
                + ", and reads the connection settings "
                + ", ".join(sorted(_CONNECTION_KEYS))
                + ".",
            )
        )
    if "cluster_by" in properties and _is_set(properties["cluster_by"]):
        if fmt == "snowflake_view":
            refusals.append(
                _refusal(
                    f"{label}.binding.properties.cluster_by is set on a view. A view has "
                    "no clustering key, so it would be ignored.",
                    "Remove cluster_by, or cluster the table the view reads.",
                )
            )
        else:
            from .snowflake import _cluster_by

            try:
                _cluster_by(properties)
            except ValueError as exc:
                refusals.append(
                    _refusal(
                        f"{label}.binding.properties.cluster_by is not valid: {exc}",
                        "Write cluster_by as a list of column names, for example "
                        "[LOAN_ID, BORROWED_ON].",
                    )
                )
    from .snowflake_retention import refusals as retention_refusals

    refusals.extend(_refusal(*found) for found in retention_refusals(label, binding, fmt))
    return refusals


def _iceberg_config_findings(
    label: str, contract: Mapping[str, Any], exposure: Mapping[str, Any]
) -> List[UnsupportedBindingError]:
    """Iceberg settings nothing applies when Snowflake creates the table.

    The module and dbt's ``catalogs.yml`` read the catalog, the storage and the
    ``external_volume`` property only. A Flink build that writes the table creates it
    with its own settings (``streaming.compiler``), so a table one writes is not judged.
    ``exposes[].iceberg`` is not judged either: table maintenance reads it.
    """
    from fluid_build.util.contract import is_externally_run_build

    config = exposure["binding"].get("icebergConfig")
    if not isinstance(config, Mapping):
        return []
    if any(is_externally_run_build(b) for b in _writers(contract, exposure)):
        return []
    unread = [f"icebergConfig.{k}" for k in config if k != "properties" and _is_set(config[k])]
    props = config.get("properties")
    if isinstance(props, Mapping):
        unread += [
            f"icebergConfig.properties.{k}" for k in props if k not in _ICEBERG_VOLUME_PROPERTIES
        ]
    if not unread:
        return []
    names, joined = _joined("binding", unread)
    return [
        _refusal(
            f"{label} sets {joined}. Snowflake creates this Iceberg table, and the module "
            "and dbt read only the catalog, the storage and "
            "binding.icebergConfig.properties.external_volume, so the table would be "
            f"created without {_them(names)}.",
            "Remove the keys, or write the table with a build that applies them.",
        )
    ]


def _object_key(binding: Mapping[str, Any]) -> Optional[Tuple[str, ...]]:
    """The database, schema and table (or view) a binding names, as written, or None."""
    location = binding.get("location")
    if not isinstance(location, Mapping):
        return None
    parts = (
        location.get("database"),
        location.get("schema"),
        location.get("table") or location.get("view"),
    )
    if not all(isinstance(p, str) and p.strip() for p in parts):
        return None
    return tuple(str(p).strip() for p in parts)


def _canonical(value: Any) -> Any:
    """``value`` in one order, whatever the types of its keys: for comparing two exposes."""
    if isinstance(value, Mapping):
        return sorted(([str(k), _canonical(v)] for k, v in value.items()), key=lambda kv: kv[0])
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def _description(exposure: Mapping[str, Any]) -> str:
    """What the module writes for an expose's object, besides its name: the format, the
    columns and the properties, as the emitter reads them."""
    binding = exposure["binding"]
    block = exposure.get("contract")
    columns = block.get("schema") if isinstance(block, Mapping) else None
    return json.dumps(
        _canonical([binding.get("format"), columns or [], binding.get("properties") or {}])
    )


def _shared_name_finding(
    seen: Dict[Tuple[str, ...], Tuple[str, Tuple[str, ...], str]],
    label: str,
    exposure: Mapping[str, Any],
) -> Optional[UnsupportedBindingError]:
    """Two exposes on one object. Alike, they share it, and governance on either is
    ``snowflake_governance``'s to judge. Described differently, the second would replace
    the first. Named apart by case only, the module writes two tables (it quotes names)
    while dbt, which writes names unquoted, builds both into one."""
    target = _object_key(exposure["binding"])
    if target is None:
        return None
    folded = tuple(p.upper() for p in target)
    description = _description(exposure)
    if folded not in seen:
        seen[folded] = (label, target, description)
        return None
    other, written, other_description = seen[folded]
    if written != target:
        return _refusal(
            f"{other} and {label} name {'.'.join(written)} and {'.'.join(target)}, which "
            "differ only by case. The module writes two tables, and dbt, which writes names "
            "unquoted, builds both into one.",
            "Write the name the same way in both exposes, or give each its own table.",
        )
    if other_description != description:
        return _refusal(
            f"{other} and {label} both name {'.'.join(target)} and describe it differently "
            "(format, columns or properties). The module writes one table per name, so the "
            "second would replace the first.",
            "Describe the table the same way in both exposes, or give each its own table.",
        )
    return None


def _view_warning(
    label: str, contract: Mapping[str, Any], exposure: Mapping[str, Any]
) -> Optional[str]:
    location = exposure["binding"].get("location")
    if isinstance(location, Mapping) and any(_is_set(location.get(k)) for k in _VIEW_BODY_KEYS):
        return None
    if _writers(contract, exposure):
        return None
    return (
        f"{label}: nothing creates this view: the module creates its database and schema "
        "only, the binding has no query, and no build in builds[] writes it."
    )


def external_catalog_access_refusal(
    label: str, contract: Mapping[str, Any], exposure: Mapping[str, Any]
) -> Optional[UnsupportedBindingError]:
    """A refusal for an Iceberg expose in a Glue or REST catalog that an ``accessPolicy``
    grant covers: the module creates no table for it, so the grant would be skipped."""
    from fluid_build.providers._iceberg_catalog import binding_catalog_kind, catalog_kind_info

    from ..access import grants_covering, normalize_access_grants
    from .snowflake_platform import is_snowflake_cataloged, is_snowflake_iceberg

    binding = exposure.get("binding")
    if not isinstance(binding, Mapping):
        return None
    if not is_snowflake_iceberg(binding) or is_snowflake_cataloged(binding):
        return None
    if not grants_covering(normalize_access_grants(contract), exposure):
        return None
    info = catalog_kind_info(binding_catalog_kind(binding))
    why = (
        "the build creates it through the catalog-linked database"
        if info.snowflake_catalog_type is not None
        else "Snowflake has no catalog integration for it"
    )
    return UnsupportedBindingError(
        "snowflake-iceberg-external-catalog-access",
        f"{label} is an Iceberg table in a {info.name} catalog: the module creates no table for "
        f"it ({why}), so its accessPolicy grants cannot be applied.",
        ("Grant on the table after the build, or remove the grants.",),
    )


def shared_model_refusal(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> Optional[UnsupportedBindingError]:
    """A refusal for an embedded-logic dbt build that writes several Snowflake tables with its
    one model when one of them is Iceberg, else ``None``.

    The one model names one catalog at most, so dbt would build the Iceberg table as a plain
    table. ``fluid validate``, the module's emit and dbt model generation all call this.
    """
    from .snowflake_platform import build_writes

    if not isinstance(build, Mapping):
        return None
    if build.get("engine") != "dbt" or build.get("pattern") != "embedded-logic":
        return None
    written: List[str] = []
    iceberg: List[str] = []
    for _label, exposure in _snowflake_exposes(contract):
        expose_id = _expose_id(exposure)
        raw = exposure["binding"].get("format")
        fmt = raw.lower() if isinstance(raw, str) and raw.lower() in _ICEBERG_FORMATS else raw
        if expose_id is None or fmt not in ("snowflake_table", *_ICEBERG_FORMATS):
            continue
        if not build_writes(contract, build, expose_id):
            continue
        written.append(str(expose_id))
        if fmt in _ICEBERG_FORMATS:
            iceberg.append(str(expose_id))
    if len(written) < 2 or not iceberg:
        return None
    return UnsupportedBindingError(
        "snowflake-iceberg-shared-model",
        f"builds[{build.get('id')}] is an embedded-logic dbt build that writes {len(written)} "
        f"exposes ({', '.join(written)}) with its one model, so dbt would build the Iceberg "
        f"table of exposes[{iceberg[0]}] as a plain table.",
        ("Give the Iceberg expose a build of its own, or name only it in the build's outputs.",),
    )


def _base_location_finding(
    label: str, contract: Mapping[str, Any], binding: Mapping[str, Any]
) -> Optional[UnsupportedBindingError]:
    """A refusal for an Iceberg table on an external volume whose schema or table name would
    leave its folder: the base location is ``_dbt/<schema>/<table>`` on the volume, which may
    hold other products' tables."""
    from .snowflake_platform import iceberg_storage, is_snowflake_cataloged

    if not is_snowflake_cataloged(binding):
        return None
    try:
        storage = iceberg_storage(contract, binding)
    except ValueError:
        return None  # the storage refusal names it
    location = binding.get("location")
    if storage is None or storage.managed or not isinstance(location, Mapping):
        return None  # a location that is not a mapping draws the location refusal
    names = [str(location.get(key) or "") for key in ("schema", "table")]
    if not any("/" in name or ".." in name for name in names):
        return None
    return _refusal(
        f"{label}.binding.location names the folder of an Iceberg table's files on its volume "
        f"(_dbt/{names[0]}/{names[1]}), so its schema and table hold no '/' and no '..'.",
        "Name the schema and the table without '/' or '..'.",
    )


def _iceberg_findings(
    label: str, contract: Mapping[str, Any], exposure: Mapping[str, Any]
) -> List[UnsupportedBindingError]:
    """The refusals only an Iceberg expose can draw: icebergConfig keys nothing reads, a grant on
    a table the module does not create, and names that would leave the table's folder."""
    found = list(_iceberg_config_findings(label, contract, exposure))
    for refusal in (
        external_catalog_access_refusal(label, contract, exposure),
        _base_location_finding(label, contract, exposure["binding"]),
    ):
        if refusal is not None:
            found.append(refusal)
    return found


def binding_shape_findings(
    contract: Mapping[str, Any], *, rendered: bool = False
) -> Tuple[List[UnsupportedBindingError], List[str]]:
    """``(refusals, warnings)`` for every expose bound to Snowflake. ``rendered=True`` is the
    emitter's reading of the contract, filled in from the environment: a refusal then shows a
    region only when the region tables know it (``snowflake_region.region_findings``)."""
    from . import snowflake_lifecycle

    refusals: List[UnsupportedBindingError] = []
    warnings: List[str] = []
    seen: Dict[Tuple[str, ...], Tuple[str, Tuple[str, ...], str]] = {}
    for label, exposure in _snowflake_exposes(contract):
        binding = exposure["binding"]
        raw = binding.get("format")
        # The emitter lower-cases an Iceberg format and compares a table or view exactly.
        fmt = raw.lower() if isinstance(raw, str) and raw.lower() in _ICEBERG_FORMATS else raw
        refusals.extend(_format_findings(label, raw))
        refusals.extend(
            _location_findings(label, binding, fmt, expires=snowflake_lifecycle.expires(exposure))
        )
        refusals.extend(_property_findings(label, binding, fmt))
        if fmt in _ICEBERG_FORMATS:
            refusals.extend(_iceberg_findings(label, contract, exposure))
        shared = _shared_name_finding(seen, label, exposure)
        if shared is not None:
            refusals.append(shared)
        if fmt == "snowflake_view":
            warning = _view_warning(label, contract, exposure)
            if warning:
                warnings.append(warning)
    # ``lifecycle.expire``: the storage lifecycle policy, and two exposes of one table alike.
    refusals.extend(_refusal(*found) for found in snowflake_lifecycle.refusals(contract))
    refusals.extend(
        refusal
        for refusal in (shared_model_refusal(contract, b) for b in contract.get("builds") or [])
        if refusal is not None
    )
    refusals.extend(region_findings(contract, rendered=rendered))
    return refusals, warnings


def refuse_binding_shape(contract: Mapping[str, Any]) -> None:
    """Raise the first refusal :func:`binding_shape_findings` finds."""
    refusals, _warnings = binding_shape_findings(contract, rendered=True)
    if refusals:
        raise refusals[0]


def unquoted_name_problem(name: str) -> Optional[str]:
    """``None`` when Snowflake reads ``name`` as the same object whether quoted or not:
    upper-case letters, digits, ``_`` and ``$``, starting with a letter or ``_``. Each
    ``{{ env.NAME }}`` placeholder is left out first, since apply fills it in. Else a short
    reason.

    The module quotes every name it writes, and dbt and most clients write names unquoted,
    which Snowflake reads in upper case. A name this accepts is one object both ways."""
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    rest = ENV_TEMPLATE_RE.sub("", name)
    if not rest:
        return None
    if re.search(r"[a-z]", rest):
        return "it has lower-case letters"
    if re.search(r"[^A-Z0-9_$]", rest):
        return "it has characters other than A-Z, 0-9, _ and $"
    if not ENV_TEMPLATE_RE.match(name) and not re.match(r"[A-Z_]", rest):
        return "it does not start with a letter or _"
    return None


#: How to write a name :func:`unquoted_name_problem` accepts. Generating a product's dbt
#: project refuses a governed table's name that breaks it, and the plan notice for that name
#: states the same rule, so both read this.
UNQUOTED_NAME_RULE = "upper-case letters, digits, _ and $, starting with a letter or _"


_PLAIN_COLUMN_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


def snowflake_column_name(name: str) -> str:
    """The name the module writes for a column: a plain identifier in upper case, as a build
    that does not quote its names creates it; any other name (a space, a dot, a symbol or a
    letter outside ASCII, which can only exist quoted) as it is."""
    return name.upper() if _PLAIN_COLUMN_NAME.fullmatch(name) else name
