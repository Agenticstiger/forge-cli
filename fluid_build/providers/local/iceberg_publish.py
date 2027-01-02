# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Publish what the local engine lands into an Iceberg table on a REST catalogue.

The engine writes a Parquet file for the expose (:func:`landing_file`); the writer
:func:`iceberg_writer` returns then replaces the table's rows with that file in one
commit. This module holds everything that is decided without a catalogue: which
exposes can be published (:func:`publish_problem`), the table a run writes
(:class:`PublishTarget`), the identity stamped on it and the rule for the catalogue's
address (:func:`catalog_url_problem`).

Stdlib and the console helper only at import: provider discovery imports the modules under ``providers``,
so PyIceberg and PyArrow are loaded by ``_iceberg_pyiceberg`` when a publish runs.
"""

from __future__ import annotations

import datetime
import functools
import hashlib
import importlib.util
import ipaddress
import logging
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from fluid_build._console import cprint
from fluid_build._errors import spell

LOG = logging.getLogger("fluid.providers.local.iceberg")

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
        # Two sentences: the first ends where it ends, whatever punctuation it carries.
        stop = (
            "" if not why.rstrip() or why.rstrip().endswith((".", "!", "?", ":", ";", ",")) else "."
        )
        super().__init__(f"{why.rstrip()}{stop} {fix}".strip())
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


@functools.lru_cache(maxsize=1)
def announce_interim_path() -> None:
    """Print :data:`INTERIM_NOTICE`, once per process (``cache_clear`` resets it)."""
    cprint(INTERIM_NOTICE, markup=False)


def write_run_record(
    root: Path,
    product_id: Any,
    build_id: Any,
    target: PublishTarget,
    *,
    started_at: str,
    source: str,
    result: Optional[PublishResult] = None,
    error: Optional[str] = None,
    landed_by: Optional[Mapping[str, str]] = None,
) -> None:
    """Record a publish under ``<root>/.fluid/runs/<product>/<build>/runs/``.

    The layout the acquisition and BigQuery-landing runs use. A failed publish is
    recorded without ``iceberg_publish``: what it left in the table is not known.
    Skipped for ids the state store refuses, and never changes the publish's result.

    ``landed_by`` names the build whose runner landed the file, for a publish that
    follows a runner (:func:`publish_record_build_id` is then the ``build_id``).
    """
    from fluid_build.build_runners._acquisition_common import generate_run_id, utc_now_iso
    from fluid_build.build_runners._ids import IdentifierViolation, validate_identifier
    from fluid_build.build_runners._state import FileStateStore

    try:
        product = validate_identifier(str(product_id or ""), kind="contract.id")
        build = validate_identifier(str(build_id or "build"), kind="build.id")
    except IdentifierViolation as exc:
        LOG.warning("iceberg_publish_run_record_skipped reason=%s", type(exc).__name__)
        return
    facets: Dict[str, Any] = {
        "engine": "duckdb",
        "pattern": "embedded-logic",
        # which table the run was for, so a later check finds its newest publish
        "iceberg_publish_expose": {
            "expose_id": target.expose_id,
            "table": target.fq_table,
            "warehouse": target.warehouse,
            "catalog_uri": target.uri,
        },
    }
    if landed_by:
        facets["landed_by"] = dict(landed_by)
    if result is not None:
        facets["iceberg_publish"] = {
            "source_sha256": _sha256(source),
            "table": result.table,
            "warehouse": target.warehouse,
            "catalog_uri": target.uri,
            "snapshot_id": result.snapshot_id,
            "rows": result.rows,
            "operation": result.operation,
            "expose_id": target.expose_id,
        }
    record: Dict[str, Any] = {
        "run_id": generate_run_id(),
        "state": "succeeded" if result is not None else "failed",
        "started_at": started_at,
        "finished_at": utc_now_iso(),
        "records_total": result.rows if result is not None else 0,
        "streams": [],
        "facets": facets,
    }
    if error is not None:
        record["error"] = error
    try:
        FileStateStore(Path(root) / ".fluid").write_run_record(product, build, record)
    except Exception as exc:  # noqa: BLE001 - reported; the publish's outcome stands
        LOG.warning("iceberg_publish_run_record_failed error=%s", type(exc).__name__)


#: What follows the build id in the folder that keeps the record of a publish after a runner.
PUBLISH_RECORD_SUFFIX = ".publish"


def publish_record_build_id(build_id: Any) -> str:
    """The build key the record of a publish that follows a runner is kept under.

    The runner's own run record stays alone in its build's folder: ``fluid verify`` reads
    the newest record of a build (the dbt test gates, the acquisition probes), and a
    publish record there would stand in for it. ``fluid verify`` finds a publish by the
    table the record names, whichever folder holds it (:func:`publish_state`).
    """
    return f"{str(build_id or 'build')[:100]}{PUBLISH_RECORD_SUFFIX}"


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


def publish_state(expose: Mapping[str, Any], root: Path, source: str) -> Optional[Tuple[str, str]]:
    """``None`` when the newest publish recorded under ``root`` for the table of
    ``expose`` succeeded and sent exactly the file ``source``, else ``(state, message)``
    with ``state`` ``no_record``, ``untrusted`` (a record names the table and this machine did not
    sign it for its build), ``failed`` or ``changed``: the landed file alone says
    nothing about the table.
    """
    names = _rendered(expose, unset="defer")
    table = f"{names['namespace']}.{names['table']}"
    mark = {
        "expose_id": str(expose.get("exposeId")),
        "table": table,
        "warehouse": names["warehouse"],
        "catalog_uri": names["uri"],
    }
    newest, unused = _newest_publish(root, mark)
    if unused is not None:  # newer than any publish this machine signed, or the only one
        from fluid_build.build_runners._state import shown_record_name

        return (
            "untrusted",
            f"a publish record of {table}{shown_record_name(unused)} was found that this machine "
            "did not sign for its build, so it is not used; the table is not checkable from it",
        )
    if newest is None:
        return "no_record", f"no publish of {table} is recorded beside this contract"
    if newest.get("state") != "succeeded":
        return "failed", f"the last publish of {table} failed, so the file is not the table"
    sent = ((newest.get("facets") or {}).get("iceberg_publish") or {}).get("source_sha256")
    if sent != _sha256(source):
        return "changed", f"the file was written again after the last publish of {table}"
    return None


def _newest_publish(
    root: Path, mark: Mapping[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The newest usable publish record of the table in ``mark`` under ``root``, and the file
    name of a record of that table found newer than it (or with none) and not used.

    Newest first, run ids sort by time whatever build wrote them. Only a record this machine
    signed for the product and build whose folder holds it counts; one that names the table
    and does not is remembered by its file name, to say why no publish is used.
    """
    from fluid_build.build_runners._state import read_usable_record

    unused: Optional[str] = None
    found = sorted(Path(root).glob(".fluid/runs/*/*/runs/*.json"), key=lambda p: p.name)
    for path in reversed(found):
        record, _checked = read_usable_record(path, path.parts[-4], path.parts[-3])
        if record is None:
            if unused is None and _names_table(path, mark):
                unused = path.name
            continue
        if (record.get("facets") or {}).get("iceberg_publish_expose") == mark:
            return record, unused
    return None, unused


def _names_table(path: Path, mark: Mapping[str, Any]) -> bool:
    """Whether the record at ``path`` (whatever its signature) is a publish of the table in ``mark``."""
    from fluid_build.build_runners._state import read_record_file

    record = read_record_file(path)
    return record is not None and (record.get("facets") or {}).get("iceberg_publish_expose") == mark


def _sha256(path: str) -> Optional[str]:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def published_table_label(expose: Mapping[str, Any]) -> str:
    """``namespace.table`` as this publish names the expose's table, else ``no table``.

    Rendered where the apply's variables need not be set (``fluid verify`` names a table it
    finds on disk), so an unset ``{{ env.NAME }}`` stays as written.
    """
    names = _rendered(expose, unset="defer")
    if not names["namespace"] or not names["table"]:
        return "no table"
    return f"{names['namespace']}.{names['table']}"


def _rendered(expose: Mapping[str, Any], *, unset: str) -> Dict[str, str]:
    """The binding's catalogue URL, warehouse, namespace and table, ``{{ env.NAME }}`` rendered.

    ``unset`` is :func:`~fluid_build.util.binding_paths.resolve_env_placeholders`'s:
    ``"defer"`` leaves a variable that has no value as written. A credential-shaped one always
    stays as written: these names are printed.
    """
    from fluid_build.util.env_templates import render_contract

    namespace, table = _table_names(expose)
    _binding, location = _binding_parts(expose)
    written = {
        "uri": _text(location.get("uri")),
        "warehouse": _text(location.get("warehouse")),
        "namespace": namespace,
        "table": table,
    }
    return {k: v.strip() for k, v in render_contract(written, unset=unset, strip=False).items()}


_FIELDS = {
    "uri": ("location.uri", "the catalogue's base URL"),
    "warehouse": ("location.warehouse", "the catalogue's warehouse"),
    "namespace": ("location.database", "the table's namespace"),
    "table": ("location.table", "the table's name"),
}


def _templated(value: str) -> bool:
    from fluid_build.util.binding_paths import ENV_PLACEHOLDER_RE

    return ENV_PLACEHOLDER_RE.search(value) is not None


def _credential_problem(expose: Mapping[str, Any]) -> Optional[Problem]:
    """A credential-shaped variable in a setting that is sent to the catalogue and printed."""
    from fluid_build.observability.secret_redactor import is_credential_variable_name
    from fluid_build.util.binding_paths import ENV_PLACEHOLDER_RE

    namespace, table = _table_names(expose)
    _binding, location = _binding_parts(expose)
    written = (location.get("uri"), location.get("warehouse"), namespace, table)
    for key, value in zip(_FIELDS, written, strict=True):
        names = sorted(
            name
            for name in ENV_PLACEHOLDER_RE.findall(_text(value))
            if is_credential_variable_name(name)
        )
        if names:
            field = _FIELDS[key][0]
            return (
                f"binding.{field} names {', '.join(names)}, which looks like a credential. The "
                "value would be sent to the catalogue and printed, and the local writer sends "
                "no credentials.",
                f"Name binding.{field} with a variable outside the password, secret, token and "
                "key family.",
            )
    return None


def _names_problem(settings: Mapping[str, str]) -> Optional[Problem]:
    """A setting that is empty, or a namespace or table that is not a plain name.

    A value that still holds ``{{ env.NAME }}`` is judged once it has a value.
    """
    for key, (field, what) in _FIELDS.items():
        if not settings[key]:
            return f"The binding has no {field}.", f"Set binding.{field} to {what}."
    for key in ("namespace", "table"):
        value = settings[key]
        if _templated(value):
            continue
        parts = value.split(".") if key == "namespace" else [value]
        if not all(_IDENTIFIER.fullmatch(part) for part in parts):
            field = _FIELDS[key][0]
            return (
                f"binding.{field} is not a name the writer accepts.",
                f"Use only letters, digits and _ in binding.{field}"
                + (" (a dot separates namespace levels)." if key == "namespace" else "."),
            )
    return None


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
    return _binding_problem(expose, environ) or _data_problem(expose) or _columns(expose)[1]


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

    problem = _credential_problem(expose)
    if problem is not None:
        return problem
    settings = _rendered(expose, unset="defer")
    problem = _names_problem(settings)
    if problem is not None:
        return problem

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
    if _templated(settings["uri"]):
        return None  # judged with its value, and again before a connection is opened
    return catalog_url_problem(settings["uri"], environ=environ)


def _data_problem(expose: Mapping[str, Any]) -> Optional[Problem]:
    """What the publish refuses about the rows: a file read from elsewhere, a masking policy."""
    from fluid_build.util.binding_paths import is_remote_uri, resolve_env_placeholders

    _binding, location = _binding_parts(expose)
    path = resolve_env_placeholders(_text(location.get("path")), unset="defer")
    if is_remote_uri(path):
        return (
            "binding.location.path is a URI, and the local writer publishes a file this "
            "machine writes.",
            "Set binding.location.path to a local file, or remove it.",
        )
    from fluid_build._forge_extensions import refuse_unread

    refuse_unread(expose)
    policy = expose.get("policy")
    privacy = policy.get("privacy") if isinstance(policy, Mapping) else None
    masking = privacy.get("masking") if isinstance(privacy, Mapping) else None
    if masking:
        columns = sorted(
            {str(r.get("column")) for r in masking if isinstance(r, Mapping) and r.get("column")}
        )
        named = ", ".join(columns) or "its columns"
        return (
            "An expose with a masking policy is refused by the Iceberg publish. "
            f"This expose declares policy.privacy.masking on {named}.",
            "Keep policy.privacy.masking on the expose: a build that masks at landing reads it, "
            "and without it the rows are published as they are. The Iceberg publish of a masked "
            "expose is supported only for a SQL build that writes the masking into its SQL, so "
            "declare the columns as they then land. A build that is not a SQL build cannot "
            "publish this expose.",
        )
    return None


_PARQUET_SUFFIXES = (".parquet", ".pq")


def landing_path_problem(expose: Mapping[str, Any]) -> Optional[Problem]:
    """``(why, fix)`` when a build runner cannot land the file ``expose`` is published from.

    A runner (a DuckDB acquisition build, a dbt build, a script) writes the file at
    ``binding.location.path`` exactly as written. The local provider's own landing
    names a default file and adds the ``.parquet`` suffix, which a runner never does,
    so the path must be set and name a Parquet file. A path still holding
    ``{{ env.NAME }}`` is judged once the variable has a value.
    """
    from fluid_build.util.binding_paths import resolve_env_placeholders

    _binding, location = _binding_parts(expose)
    path = str(resolve_env_placeholders(_text(location.get("path")), unset="defer"))
    fix = "Set binding.location.path to the Parquet file the build writes, ending in .parquet."
    if not path:
        return (
            "The binding names no binding.location.path, and a build runner lands the file "
            "where the contract says.",
            fix,
        )
    if _templated(path) or path.lower().endswith(_PARQUET_SUFFIXES):
        return None
    return (
        "binding.location.path does not end in .parquet or .pq, and a build runner writes "
        "the file at the path as given.",
        fix,
    )


def publish_target(expose: Mapping[str, Any]) -> PublishTarget:
    """The table ``expose`` is published to. Call when :func:`publish_problem` is ``None``.

    Raises:
        IcebergPublishError: a ``{{ env.NAME }}`` has no value, or a value is not a name
            the writer accepts.
    """
    from fluid_build.providers._iceberg_catalog import iceberg_catalog_kind
    from fluid_build.util.env_templates import EnvTemplateError

    binding, location = _binding_parts(expose)
    problem = _credential_problem(expose)
    if problem is not None:
        raise IcebergPublishError(*problem)
    try:
        settings = _rendered(expose, unset="error")
    except EnvTemplateError as exc:
        raise IcebergPublishError(f"{spell(exc.what).rstrip('.')}.", spell(exc.fix)) from None
    columns, column_problem = _columns(expose)
    problem = _names_problem(settings) or column_problem
    if problem is not None:
        raise IcebergPublishError(*problem)
    return PublishTarget(
        expose_id=str(expose.get("exposeId")),
        kind=iceberg_catalog_kind({**binding, "location": location}),
        uri=settings["uri"],
        warehouse=settings["warehouse"],
        namespace=settings["namespace"],
        table=settings["table"],
        columns=columns,
    )


# ---------------------------------------------------------------------------
# Variables that would leave this machine
# ---------------------------------------------------------------------------

# A URL whose host is one ``{{ env.NAME }}``, or that is one whole variable.
_HOST_VARIABLE = re.compile(
    r"(?:https?://)?\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}(?::[0-9]{1,5})?(?:/[^{}]*)?"
)


def publish_variables(expose: Mapping[str, Any], contract: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``{{ env.NAME }}`` variables that would reach a publish of ``expose``.

    Those of the expose and of every build of ``contract``, both as written: one
    build can stage a value in a file that the publishing build reads. Names only,
    never values. ``operator_host`` is true when the catalogue's host is
    written as one variable that holds the operator's own value (not one a project
    dotenv file supplied), so the operator chose where the publish goes.
    """
    from fluid_build.credentials.dotenv_store import project_value_in_effect

    names: Set[str] = set()
    _collect_variables(expose, names)
    _collect_variables(contract.get("builds") or [], names)
    _binding, location = _binding_parts(expose)
    host = _HOST_VARIABLE.fullmatch(_text(location.get("uri")))
    operator_host = bool(host) and not project_value_in_effect(host.group(1), os.environ)
    return {"env": sorted(names), "operator_host": operator_host}


def _collect_variables(value: Any, names: Set[str]) -> None:
    from fluid_build.util.binding_paths import ENV_PLACEHOLDER_RE

    if isinstance(value, str):
        names.update(ENV_PLACEHOLDER_RE.findall(value))
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _collect_variables(key, names)
            _collect_variables(item, names)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_variables(item, names)


def pairing_problem(
    target: PublishTarget,
    variables: Mapping[str, Any],
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[Problem]:
    """``(why, fix)`` when a variable would leave this machine for a host the operator
    did not pair it with, else ``None``.

    The rule for any ``{{ env.NAME }}`` sent where a contract points
    (``util.env_templates.check_env_pairing``): a loopback catalogue is this machine;
    a host the operator chose through a variable is theirs; any other host takes a
    variable only with a ``NAME@host`` entry in the operator's allowlist.
    """
    from fluid_build.secrets.policy import ALLOWLIST_ENV, variable_allowed

    names = [str(name) for name in variables.get("env") or []]
    if not names or variables.get("operator_host") is True:
        return None
    host = urlsplit(target.uri).hostname or ""
    missing = [name for name in names if not variable_allowed(name, host, environ=environ)]
    if not missing:
        return None
    env = os.environ if environ is None else environ
    held = [entry.strip() for entry in (env.get(ALLOWLIST_ENV) or "").split(",")]
    entries = ",".join([*filter(None, held), *(f"{name}@{host}" for name in missing)])
    return (
        f"{', '.join(missing)} would go with the publish to {host!r}, which is not this "
        "machine, and the operator has not paired it with that host.",
        "If that is meant, name it in the operator environment (a shell or CI variable, not "
        f'a project .env): export {ALLOWLIST_ENV}="{entries}". Otherwise write the value into '
        "the contract, or use a catalogue on this machine.",
    )


def local_refusal(expose: Mapping[str, Any]) -> Optional[Problem]:
    """``(why, fix)`` when a local Iceberg ``expose`` is refused on its own, else ``None``.

    For an expose :func:`~fluid_build.util.binding_paths.asks_local_provider_for_iceberg`
    is true of. Every place that refuses one (validate, plan, apply, both writers) goes
    through :func:`local_refusals`, so the contract author reads the same sentences
    wherever it stops.
    """
    problem = publish_problem(expose)
    return None if problem is None else _refusal_text(expose, problem)


def local_refusals(exposes: Sequence[Mapping[str, Any]]) -> List[Tuple[int, Problem]]:
    """``(index, (why, fix))`` for each of ``exposes`` that is refused, in order.

    ``exposes`` are local Iceberg exposes written together. Refused are those
    :func:`local_refusal` refuses, and those that name one table between them: each
    publish replaces the table's rows, so only the last would be left.
    """
    refused: Dict[int, Problem] = {}
    tables: Dict[Tuple[str, ...], List[int]] = {}
    for index, expose in enumerate(exposes):
        problem = local_refusal(expose)
        if problem is not None:
            refused[index] = problem
            continue
        names = _rendered(expose, unset="defer")
        key = tuple(names[k].rstrip("/").casefold() for k in _FIELDS)
        tables.setdefault(key, []).append(index)
    for indexes in tables.values():
        if len(indexes) < 2:
            continue
        shared = ", ".join(repr(str(exposes[i].get("exposeId"))) for i in indexes)
        problem = (
            f"Exposes {shared} name the same table, and each publish replaces its rows, so "
            "only the last one's would be left.",
            "Give each expose its own binding.location.table.",
        )
        refused.update({i: _refusal_text(exposes[i], problem) for i in indexes})
    return sorted(refused.items())


def _refusal_text(expose: Mapping[str, Any], problem: Problem) -> Problem:
    """``problem`` behind the words every refusal of a local Iceberg binding starts with."""
    from fluid_build.util.binding_paths import local_iceberg_why_and_fix

    binding, _location = _binding_parts(expose)
    why, fix = local_iceberg_why_and_fix(binding)
    return (
        f"{why} Here the local Iceberg publish lacks what it needs: {problem[0]}",
        f"{problem[1]} Or {fix[:1].lower()}{fix[1:]}",
    )


def with_default_landings(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """``contract`` with each local Iceberg expose that names no path given the default
    landing, so that it is anchored beside the contract like a declared one."""
    from fluid_build.util.binding_paths import asks_local_provider_for_iceberg

    result = dict(contract)
    exposes = []
    for expose in result.get("exposes") or []:
        if isinstance(expose, Mapping) and asks_local_provider_for_iceberg(expose.get("binding")):
            binding, location = _binding_parts(expose)
            if not _text(location.get("path")) and not isinstance(expose.get("location"), Mapping):
                filled = {**location, "path": landing_file(expose)}
                expose = {**expose, "binding": {**binding, "location": filled}}
        exposes.append(expose)
    if exposes:
        result["exposes"] = exposes
    return result


def landing_file(expose: Mapping[str, Any]) -> str:
    """The Parquet file the engine writes for ``expose``, and the writer publishes."""
    from fluid_build.util.binding_paths import local_provider_landing
    from fluid_build.util.env_templates import render_contract

    _binding, location = _binding_parts(expose)
    path = _text(location.get("path"))
    if not path:
        return f"runtime/out/{expose.get('exposeId')}.parquet"
    # Rendered first: a suffix rule applied to ``{{ env.NAME }}`` would cut it apart.
    # A path that keeps a placeholder is refused where it is anchored (``resolve_binding_path``).
    path = str(render_contract(path, unset="defer", strip=False))
    return path if _templated(path) else local_provider_landing(path, "parquet")[0]


# ---------------------------------------------------------------------------
# Run identity
# ---------------------------------------------------------------------------


def _stamp(value: Any) -> str:
    """``value`` as a stamp may hold it (the Spark runner's rule), or ``""``."""
    if not isinstance(value, str):
        return ""
    safe = re.sub(r"[^A-Za-z0-9._:+@/=~-]", "_", value.strip())
    return re.sub(r"^[^A-Za-z0-9]+", "", safe)[:256]


def _as_json(value: Any) -> Any:
    """``value`` with each date and time, as a value or as a key, as its ISO 8601 text: what
    an unquoted YAML date loads as (the Spark runner's digest reads it the same way)."""
    moment = (datetime.date, datetime.time)
    if isinstance(value, Mapping):
        return {
            (k.isoformat() if isinstance(k, moment) else k): _as_json(v) for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_as_json(v) for v in value]
    return value.isoformat() if isinstance(value, moment) else value


def run_id_identity() -> Dict[str, str]:
    """The ``fluid.run-id`` stamp of the running pipeline, added when a publish runs."""
    from fluid_build.observability.run_id import get_or_create_run_id

    run_id = _stamp(get_or_create_run_id())
    return {"fluid.run-id": run_id} if run_id else {}


def run_identity(
    contract: Mapping[str, Any], build: Mapping[str, Any], *, with_run_id: bool = True
) -> Dict[str, str]:
    """What identifies this run on the table and on its snapshot (:data:`IDENTITY_KEYS`).

    ``with_run_id=False`` for a plan, which must read the same on every run.
    """
    from fluid_build.forge.core.plan_digest import compute_contract_digest
    from fluid_build.util.contract import BuildOutputsError, build_output_exposes

    # The exposes the build writes: the ones its outputs name, or the contract's only one.
    try:
        outputs = build_output_exposes(contract, build)
    except BuildOutputsError:
        outputs = []
    version = next((v for v in (_stamp(e.get("version")) for e in outputs) if v), "")
    try:
        digest = compute_contract_digest(_as_json(contract))
    except (TypeError, ValueError, RecursionError):
        digest = ""  # a contract no JSON can hold is left without a digest
    values = (_stamp(contract.get("id")), _stamp(build.get("id")), version, _stamp(digest))
    identity = {key: value for key, value in zip(IDENTITY_KEYS, values, strict=False) if value}
    if with_run_id:
        identity.update(run_id_identity())
    return identity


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

    A host name other than ``localhost`` only when listed, as the managed Flink lane
    asks of a catalogue, and then the deployment host policy (a link-local or metadata
    address never, a public one only when the operator lists it).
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
    except (ValueError, UnicodeError):
        return "The catalogue URL's host or port cannot be read.", _URI_FIX

    listed = ",".join([*allowlist(environ), host])
    list_it = (
        "If this catalogue is yours, name its host in the operator environment (a shell or CI "
        f'variable, not a project .env): export {ALLOWLIST_ENV}="{listed}", or list a parent '
        "domain. Leave the port off."
    )
    # A name nobody listed is refused here, before anything looks it up.
    if not (_is_ip_address(host) or is_loopback_host(host.rstrip(".")) or is_listed(host, environ)):
        return f"Host {host!r} is a name the operator has not listed.", list_it
    try:
        verdict = host_verdict(text, environ=environ)
    except (ValueError, UnicodeError):
        return "The catalogue URL's host or port cannot be read.", _URI_FIX
    if verdict is not None:
        if verdict.code in ("public", "mixed"):
            return f"Host {host!r} is public, and the operator has not listed it.", list_it
        if verdict.code == "bad-name":
            return "The catalogue URL's host or port cannot be read.", _URI_FIX
        return (
            f"Host {host!r} is a link-local, unspecified or cloud metadata address, where no "
            "catalogue is.",
            _URI_FIX,
        )
    return None
