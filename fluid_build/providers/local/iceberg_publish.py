# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Publish what the local engine lands into an Iceberg table on a REST catalogue.

The engine writes a Parquet file for the expose (:func:`landing_file`); the writer
:func:`iceberg_writer` returns then replaces the table's rows with that file in one
commit. This module holds everything that is decided without a catalogue: which
exposes can be published (:func:`publish_problem`), the table a run writes
(:class:`PublishTarget`), the identity stamped on it and the rule for the catalogue's
address (:func:`catalog_url_problem`).

Stdlib only at import: provider discovery imports the modules under ``providers``,
so PyIceberg and PyArrow are loaded by ``_iceberg_pyiceberg`` when a publish runs.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
from urllib.parse import urlsplit

#: The action op a local plan carries for one publish.
PUBLISH_OP = "iceberg_publish"

INTERIM_NOTICE = (
    "Iceberg: interim write path through PyIceberg. fluid moves to DuckDB's native Iceberg "
    "writer once a released DuckDB can replace a table in one commit."
)

ICEBERG_EXTRA_INSTALL = 'pip install "data-product-forge[iceberg]"'

#: The identity a run stamps on the table and its snapshot, under the names the Spark
#: runner uses (``spark/runner/forge_spark_runner.py``).
IDENTITY_KEYS = (
    "fluid.product",
    "fluid.build",
    "fluid.product-version",
    "fluid.contract-digest",
    "fluid.run-id",
)

Problem = Tuple[str, str]


class IcebergPublishError(Exception):
    """A publish that cannot run, as why it cannot and what to change."""

    def __init__(self, why: str, fix: str = "") -> None:
        super().__init__(f"{why} {fix}".strip())
        self.why = why
        self.fix = fix


@dataclass(frozen=True)
class IcebergColumn:
    """One declared column: ``type`` is an Iceberg type string such as ``decimal(18,4)``."""

    name: str
    type: str
    required: bool


@dataclass(frozen=True)
class PublishTarget:
    """The table one expose is published to, and the columns the contract declares."""

    expose_id: str
    kind: str
    uri: str
    warehouse: str
    namespace: str
    table: str
    columns: Tuple[IcebergColumn, ...]

    @property
    def fq_table(self) -> str:
        return f"{self.namespace}.{self.table}"

    def to_fields(self) -> Dict[str, Any]:
        """JSON-safe fields, to carry in a plan action."""
        fields = asdict(self)
        fields["columns"] = [asdict(column) for column in self.columns]
        return fields

    @classmethod
    def from_fields(cls, fields: Mapping[str, Any]) -> "PublishTarget":
        """The target :meth:`to_fields` described; other keys of the action are ignored."""
        return cls(
            expose_id=str(fields["expose_id"]),
            kind=str(fields["kind"]),
            uri=str(fields["uri"]),
            warehouse=str(fields["warehouse"]),
            namespace=str(fields["namespace"]),
            table=str(fields["table"]),
            columns=tuple(
                IcebergColumn(str(c["name"]), str(c["type"]), c["required"] is True)
                for c in fields["columns"]
            ),
        )


@dataclass
class PublishResult:
    """What a publish left behind.

    ``snapshot_id`` is the table's current snapshot (``None`` for a table with none).
    ``operation`` is that of the snapshot this run wrote, ``None`` when it wrote none.
    """

    table: str
    snapshot_id: Optional[int]
    rows: int
    operation: Optional[str]


def iceberg_writer() -> Any:
    """The writer a publish runs with: the one place it is chosen.

    This is the seam for DuckDB's native Iceberg writer, which replaces PyIceberg once
    a released DuckDB or duckdb-iceberg build has ``CREATE OR REPLACE TABLE`` for REST
    catalogues.
    """
    from fluid_build.providers.local._iceberg_pyiceberg import PyIcebergWriter

    return PyIcebergWriter()


# ---------------------------------------------------------------------------
# Column types
# ---------------------------------------------------------------------------

# Declared type (lower case, without arguments) to Iceberg type. It follows the Glue
# emitter's map (``iac/providers/aws.py`` ``_HIVE_TYPES``), except where Iceberg has a
# type Hive has not: ``time`` and the zone-aware timestamps. What is not listed here,
# and is not a decimal, has no safe Iceberg type and is refused.
_ICEBERG_TYPES: Dict[str, str] = {
    name.strip(): target
    for target, names in {
        "string": "string, str, text, varchar, varchar2, nvarchar, char, nchar, character, "
        "clob, uuid, uniqueidentifier, guid, enum, json, jsonb, variant, super",
        "int": "tinyint, smallint, int2, int16, year, int, integer, int4, int32, mediumint, "
        "serial",
        "long": "bigint, int8, int64, long, longint, bigserial",
        "float": "float, float4, float32, real",
        "double": "double, double precision, float8, float64",
        "boolean": "boolean, bool, bit",
        "date": "date",
        "time": "time",
        "timestamp": "timestamp, datetime, datetime2, smalldatetime, timestamp_ntz, "
        "timestampntz, timestamp without time zone",
        "timestamptz": "timestamptz, timestamp_tz, timestamp_ltz, timestamp with time zone",
        "binary": "binary, bytes, varbinary, blob, bytea, raw",
        "decimal(19,4)": "money",
    }.items()
    for name in names.split(",")
}
_DECIMAL_NAMES = frozenset({"decimal", "dec", "numeric", "number"})
# What the Glue emitter writes for a decimal declared without precision and scale.
_BARE_DECIMAL = "decimal(38,9)"


def _iceberg_type(raw: Any) -> Optional[str]:
    """The Iceberg type for a declared column type, or ``None`` when there is no safe one."""
    from fluid_build.util.type_table import split_parameterized

    if not isinstance(raw, str):
        return None
    base, args = split_parameterized(raw)
    base = " ".join(base.lower().split())
    # An enum's arguments are its levels, which may hold any character.
    if args is not None and base != "enum" and not args.isascii():
        return None
    if base in _DECIMAL_NAMES:
        if args is None:
            return None if "(" in raw else _BARE_DECIMAL
        match = re.fullmatch(r"([0-9]{1,2})(?:,([0-9]{1,2}))?", args)
        if match is None:
            return None
        precision, scale = int(match.group(1)), int(match.group(2) or 0)
        if not (1 <= precision <= 38 and scale <= precision):
            return None
        return f"decimal({precision},{scale})"
    if base == "bit" and args not in (None, "1"):
        return None  # a bit string, not a flag
    # ``float(53)`` is double precision, as in PostgreSQL and SQL Server.
    if base == "float" and args is not None and args.isdigit() and int(args) > 24:
        return "double"
    return _ICEBERG_TYPES.get(base)


def _columns(expose: Mapping[str, Any]) -> Tuple[Tuple[IcebergColumn, ...], Optional[Problem]]:
    """The declared columns of ``expose``, or why they cannot be written."""
    section = expose.get("contract")
    schema = section.get("schema") if isinstance(section, Mapping) else None
    if not isinstance(schema, list) or not schema:
        return (), (
            "The expose declares no contract.schema columns, and the table's schema comes "
            "from them alone.",
            "Declare each column's name and type under contract.schema.",
        )
    columns: List[IcebergColumn] = []
    seen: Set[str] = set()
    for position, column in enumerate(schema):
        name = column.get("name") if isinstance(column, Mapping) else None
        if not isinstance(name, str) or not name.strip():
            return (), (
                f"contract.schema[{position}] has no name.",
                f"Give contract.schema[{position}] a name.",
            )
        if name.casefold() in seen:
            return (), (
                f"Column {name!r} is declared more than once (names differing only in case "
                "count as one).",
                f"Keep one contract.schema column named {name!r}.",
            )
        seen.add(name.casefold())
        iceberg = _iceberg_type(column.get("type"))
        if iceberg is None:
            return (), (
                f"Column {name!r} has type {str(column.get('type'))[:60]!r}, which has no safe "
                "Iceberg type here.",
                f"Declare column {name!r} as a type such as string, integer, bigint, "
                "decimal(12,2), double, boolean, date, timestamp or timestamptz.",
            )
        columns.append(IcebergColumn(name, iceberg, column.get("required") is True))
    return tuple(columns), None


# ---------------------------------------------------------------------------
# What can be published
# ---------------------------------------------------------------------------

_IDENTIFIER = re.compile(r"[A-Za-z0-9_]+")


def _binding_parts(expose: Mapping[str, Any]) -> Tuple[Mapping[str, Any], Mapping[str, Any]]:
    binding = expose.get("binding")
    binding = binding if isinstance(binding, Mapping) else {}
    location = binding.get("location")
    return binding, location if isinstance(location, Mapping) else {}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _table_names(expose: Mapping[str, Any]) -> Tuple[str, str]:
    """``(namespace, table)``, read as the shared Iceberg resolver reads them."""
    from fluid_build.providers._iceberg_catalog import iceberg_namespace

    binding, location = _binding_parts(expose)
    located = {**binding, "location": location}
    return iceberg_namespace(located), _text(location.get("table") or binding.get("table"))


def publish_problem(
    expose: Mapping[str, Any], *, environ: Optional[Mapping[str, str]] = None
) -> Optional[Problem]:
    """``(why, fix)`` when the local writer cannot publish ``expose``, else ``None``.

    Opens no connection and imports neither PyIceberg nor PyArrow.
    """
    missing = [m for m in ("pyiceberg", "pyarrow") if importlib.util.find_spec(m) is None]
    if missing:
        return (
            f"Publishing an Iceberg table needs {' and '.join(missing)}, which is not installed.",
            f"Install the Iceberg extra: {ICEBERG_EXTRA_INSTALL}",
        )
    return _binding_problem(expose, environ) or _columns(expose)[1]


def _binding_problem(
    expose: Mapping[str, Any], environ: Optional[Mapping[str, str]]
) -> Optional[Problem]:
    from fluid_build.providers._iceberg_catalog import (
        FAMILY_REST,
        catalog_kind_info,
        iceberg_catalog_kind,
    )

    binding, location = _binding_parts(expose)
    kind = iceberg_catalog_kind({**binding, "location": location})
    if catalog_kind_info(kind).family != FAMILY_REST:
        fix = (
            "Use `catalog: rest` with Nessie's Iceberg REST URL."
            if kind == "nessie"
            else "Use an Iceberg REST catalogue: catalog rest, lakekeeper, polaris or unity."
        )
        return (
            f"The local writer publishes through an Iceberg REST catalogue, and catalog "
            f"{kind!r} is not one.",
            fix,
        )

    namespace, table = _table_names(expose)
    values = (
        ("location.uri", _text(location.get("uri")), "the catalogue's base URL"),
        ("location.warehouse", _text(location.get("warehouse")), "the catalogue's warehouse"),
        ("location.database", namespace, "the table's namespace"),
        ("location.table", table, "the table's name"),
    )
    for field, value, what in values:
        if not value:
            return f"The binding has no {field}.", f"Set binding.{field} to {what}."
    for field, parts in (("location.database", namespace.split(".")), ("location.table", [table])):
        if not all(_IDENTIFIER.fullmatch(part) for part in parts):
            return (
                f"binding.{field} is not a name the writer accepts.",
                f"Use only letters, digits and _ in binding.{field}"
                + (" (a dot separates namespace levels)." if field.endswith("database") else "."),
            )

    iceberg_config = binding.get("icebergConfig")
    declared_spec = (
        iceberg_config.get("partitionSpec") if isinstance(iceberg_config, Mapping) else None
    )
    for field, declared in (
        ("location.partitionBy", location.get("partitionBy")),
        ("icebergConfig.partitionSpec", declared_spec),
    ):
        if declared:
            return (
                f"binding.{field} asks for a partitioned table, and the local writer writes "
                "unpartitioned tables only.",
                f"Remove binding.{field}, or build the table with an engine that partitions it.",
            )
    return catalog_url_problem(str(location.get("uri")), environ=environ)


def publish_target(expose: Mapping[str, Any]) -> PublishTarget:
    """The table ``expose`` is published to. Call when :func:`publish_problem` is ``None``."""
    from fluid_build.providers._iceberg_catalog import iceberg_catalog_kind

    binding, location = _binding_parts(expose)
    namespace, table = _table_names(expose)
    columns, problem = _columns(expose)
    if problem is not None:
        raise IcebergPublishError(*problem)
    return PublishTarget(
        expose_id=str(expose.get("exposeId")),
        kind=iceberg_catalog_kind({**binding, "location": location}),
        uri=_text(location.get("uri")),
        warehouse=_text(location.get("warehouse")),
        namespace=namespace,
        table=table,
        columns=columns,
    )


def landing_file(expose: Mapping[str, Any]) -> str:
    """The Parquet file the engine writes for ``expose``, and the writer publishes."""
    from fluid_build.util.binding_paths import local_provider_landing

    _binding, location = _binding_parts(expose)
    path = _text(location.get("path"))
    if not path:
        return f"runtime/out/{expose.get('exposeId')}.parquet"
    return local_provider_landing(path, "parquet")[0]


# ---------------------------------------------------------------------------
# Run identity
# ---------------------------------------------------------------------------


def _stamp(value: Any) -> str:
    """``value`` as a stamp may hold it (the Spark runner's rule), or ``""``."""
    if not isinstance(value, str):
        return ""
    safe = re.sub(r"[^A-Za-z0-9._:+@/=~-]", "_", value.strip())
    return re.sub(r"^[^A-Za-z0-9]+", "", safe)[:256]


def run_identity(contract: Mapping[str, Any], build: Mapping[str, Any]) -> Dict[str, str]:
    """What identifies this run on the table and on its snapshot (:data:`IDENTITY_KEYS`)."""
    from fluid_build.forge.core.plan_digest import compute_contract_digest
    from fluid_build.observability.run_id import get_or_create_run_id

    exposes = {
        e.get("exposeId"): e for e in contract.get("exposes") or [] if isinstance(e, Mapping)
    }
    version = ""
    for output in build.get("outputs") or []:
        version = _stamp((exposes.get(output) or {}).get("version"))
        if version:
            break
    try:
        digest = compute_contract_digest(contract)
    except (TypeError, ValueError, RecursionError):
        digest = ""  # a contract no JSON can hold is left without a digest
    values = (
        _stamp(contract.get("id")),
        _stamp(build.get("id")),
        version,
        _stamp(digest),
        _stamp(get_or_create_run_id()),
    )
    return {key: value for key, value in zip(IDENTITY_KEYS, values, strict=True) if value}


# ---------------------------------------------------------------------------
# Where the catalogue may be
# ---------------------------------------------------------------------------

# A host, in brackets for IPv6, and a port. Anything else in the authority is refused,
# so every client that reads the URL reads the same host.
_AUTHORITY = re.compile(r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)(?::[0-9]{1,5})?")

_URI_FIX = (
    "Set binding.location.uri to the catalogue's base URL, written out as "
    "http://host:port/path or https://host:port/path."
)


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def catalog_url_problem(
    url: Any, *, environ: Optional[Mapping[str, str]] = None
) -> Optional[Problem]:
    """``(why, fix)`` when the writer may not connect to ``url``, else ``None``.

    The deployment host policy (a link-local or metadata address never, a public one
    only when the operator lists it), and a host name other than ``localhost`` only
    when listed, as the managed Flink lane asks of a catalogue.
    """
    from fluid_build._net import is_loopback_host
    from fluid_build.build_runners._deployment_host_policy import (
        ALLOWLIST_ENV,
        allowlist,
        host_verdict,
        is_listed,
    )
    from fluid_build.providers._iceberg_catalog_auth import FORBIDDEN_TEXT_PATTERN

    if not isinstance(url, str) or not url.strip():
        return "There is no catalogue URL.", _URI_FIX
    if re.search(FORBIDDEN_TEXT_PATTERN, url):
        return (
            "The catalogue URL holds `${`, a leading `env:` or a control character, and the "
            "writer connects to the URL as written.",
            _URI_FIX,
        )
    if "\\" in url:
        return "The catalogue URL holds a backslash.", _URI_FIX
    text = url.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return "The catalogue URL cannot be read.", _URI_FIX
    if parts.scheme.lower() not in ("http", "https"):
        return "The catalogue URL is not an http or https URL.", _URI_FIX
    if "@" in parts.netloc:
        # Never echoed: what stands before the "@" may be a password.
        return (
            "The catalogue URL carries a user name or password, and the local writer sends "
            "no credentials.",
            "Remove everything up to the @ from binding.location.uri.",
        )
    if "?" in text or "#" in text:
        return "The catalogue URL has a query or a fragment.", _URI_FIX
    if not _AUTHORITY.fullmatch(parts.netloc):
        return (
            "The catalogue URL has no host the writer can read (letters, digits, '.', '-' and "
            "'_', or an IP address, with an optional port).",
            _URI_FIX,
        )
    try:
        host = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError for a port out of range
        if parts.netloc.startswith("["):
            ipaddress.IPv6Address(host)
        elif ".." in host or host.startswith("."):
            raise ValueError("empty label")
        verdict = host_verdict(text, environ=environ)
    except (ValueError, UnicodeError):
        return "The catalogue URL's host or port cannot be read.", _URI_FIX

    listed = ",".join([*allowlist(environ), host])
    list_it = (
        "If this catalogue is yours, name its host in the operator environment (a shell or CI "
        f'variable, not a project .env): export {ALLOWLIST_ENV}="{listed}", or list a parent '
        "domain. Leave the port off."
    )
    if verdict is not None:
        if verdict.code in ("public", "mixed"):
            return f"Host {host!r} is public, and the operator has not listed it.", list_it
        return (
            f"Host {host!r} is a link-local, unspecified or cloud metadata address, where no "
            "catalogue is.",
            _URI_FIX,
        )
    if _is_ip_address(host) or is_loopback_host(host.rstrip(".")) or is_listed(host, environ):
        return None
    return f"Host {host!r} is a name the operator has not listed.", list_it
