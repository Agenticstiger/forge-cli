# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The PyIceberg writer behind :func:`iceberg_publish.iceberg_writer`.

The contract names the catalogue, so forge takes only storage settings from the
catalogue server. The client is built here, directly, from the URI and the warehouse
(never ``load_catalog``, which also merges the environment and ``~/.pyiceberg.yaml``):

* from the server's configuration, only :data:`SERVER_CONFIG_KEYS`; the URI stays ours;
* no credential, netrc, proxy or redirect, and every request has a timeout;
* storage through an S3-only FileIO built from those keys and the vended S3 keys, and
  the machine's own AWS keys only for AWS itself or a loopback endpoint.

PyIceberg, PyArrow and requests are imported inside functions: provider discovery and
``fluid --help`` must not load them.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import ipaddress
import os
import re
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

from fluid_build.providers.local.iceberg_publish import (
    ICEBERG_EXTRA_INSTALL,
    IDENTITY_KEYS,
    IcebergColumn,
    IcebergPublishError,
    PublishResult,
    PublishTarget,
    catalog_url_problem,
)

#: ``(connect, read)`` seconds, for every request to the catalogue.
REQUEST_TIMEOUT = (10.0, 60.0)

#: What is kept of the catalogue server's configuration.
SERVER_CONFIG_KEYS = (
    "prefix",
    "s3.endpoint",
    "s3.region",
    "client.region",
    "s3.path-style-access",
    "s3.force-virtual-addressing",
)
_STORAGE_KEYS = tuple(key for key in SERVER_CONFIG_KEYS if key != "prefix")
#: What a table's own settings may add: the keys the catalogue vends for it.
_VENDED_KEYS = ("s3.access-key-id", "s3.secret-access-key", "s3.session-token")

_LOCATION_PROVIDER = "write.py-location-provider.impl"
_NEEDS_CREDENTIALS = "this catalogue needs credentials, and the local writer sends none yet"
_NEEDS_CREDENTIALS_FIX = (
    "The local writer sends no catalogue credentials. Point binding.location.uri at a "
    "catalogue that accepts requests without credentials from this machine, or land the "
    "table with a Spark build whose properties.parameters.spark.runtime is local."
)
_ANOTHER_WRITER = "another writer changed the table; run apply again"

_S3_SCHEMES = ("s3", "s3a", "s3n")
_S3_LOCATION = re.compile(r"(?:s3|s3a|s3n)://[^/\s]")
_REGION = re.compile(r"[A-Za-z0-9-]{1,64}")
_ENDPOINT = re.compile(
    r"(?:[Hh][Tt][Tt][Pp][Ss]?://)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)"
    r"(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?"
)
# A host whose last label is a number is an address, in whatever notation.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")


# ---------------------------------------------------------------------------
# Storage rules
# ---------------------------------------------------------------------------


def _is_s3(location: Any) -> bool:
    return isinstance(location, str) and _S3_LOCATION.match(location) is not None


def _require_s3(location: Any) -> None:
    if not _is_s3(location):
        raise IcebergPublishError(
            "The catalogue gave a storage location that is not s3, s3a or s3n, and the local "
            "writer reads and writes S3 storage only.",
            "Use a warehouse on S3 or an S3-compatible store.",
        )


def _settings(source: Mapping[str, Any], keys: Sequence[str]) -> Dict[str, str]:
    """``keys`` of ``source`` that hold a usable value, each as text."""
    kept: Dict[str, str] = {}
    for key in keys:
        value = source.get(key)
        if isinstance(value, bool):
            kept[key] = "true" if value else "false"
        elif isinstance(value, (str, int)) and str(value):
            kept[key] = str(value)
    return kept


def _asks_remote_signing(source: Mapping[str, Any]) -> bool:
    enabled = str(source.get("s3.remote-signing-enabled") or "").strip().lower()
    return enabled == "true" or bool(source.get("s3.signer"))


def _endpoint_host(endpoint: str) -> str:
    """The host of a storage endpoint the server named, refusing what may not be used."""
    from fluid_build._net import _hostname_is_link_local

    unreadable = IcebergPublishError(
        "The catalogue gave a storage endpoint that is not a plain http or https address.",
        "Set the warehouse's storage endpoint to http(s)://host:port.",
    )
    match = _ENDPOINT.fullmatch(endpoint)
    if match is None:
        raise unreadable
    bracketed = match.group(1)
    host = bracketed.strip("[]")
    try:
        if bracketed.startswith("[") or _NUMERIC_LABEL.fullmatch(host.rstrip(".").split(".")[-1]):
            ipaddress.ip_address(host)
        link_local = _hostname_is_link_local(host)
    except (ValueError, UnicodeError):
        raise unreadable from None
    if link_local:
        raise IcebergPublishError(
            f"The catalogue gave storage endpoint host {host!r}, a link-local, unspecified or "
            "cloud metadata address.",
            "Set the warehouse's storage endpoint to the object store itself.",
        )
    return host


def _storage_settings(
    config: Mapping[str, Any], table: Mapping[str, Any], *, remote_signing: bool
) -> Dict[str, str]:
    """The FileIO properties: kept configuration, the table's storage keys, and no more."""
    from fluid_build._net import is_loopback_host
    from fluid_build.observability.secret_redactor import register_secret

    settings = _settings(config, _STORAGE_KEYS)
    settings.update(_settings(table, _STORAGE_KEYS + _VENDED_KEYS))
    for key in ("s3.region", "client.region"):
        if key in settings and not _REGION.fullmatch(settings[key]):
            raise IcebergPublishError(
                f"The catalogue's {key} is not a region name.",
                "Set the warehouse's storage region to a name such as eu-central-1.",
            )
    endpoint = settings.get("s3.endpoint")
    host = _endpoint_host(endpoint) if endpoint else None

    if settings.get("s3.access-key-id") and settings.get("s3.secret-access-key"):
        for key in _VENDED_KEYS:
            if key in settings:
                register_secret(settings[key], credential_key=True)
    else:
        for key in _VENDED_KEYS:
            settings.pop(key, None)
        if remote_signing or _asks_remote_signing(table):
            raise IcebergPublishError(
                "The catalogue asks for remote request signing, which the local writer does "
                "not do, and it sent no storage keys.",
                "Have the warehouse send vended credentials (enable STS on its storage).",
            )
        if host is not None:
            if not is_loopback_host(host.rstrip(".")):
                raise IcebergPublishError(
                    f"The catalogue names storage endpoint host {host!r} and sent no storage "
                    "keys. This machine's AWS keys go to AWS or to a loopback endpoint only.",
                    "Have the warehouse send vended credentials (enable STS on its storage).",
                )
            # Path style, so the host the keys reach is the loopback host itself.
            settings["s3.force-virtual-addressing"] = "false"

    # Without a region PyArrow asks AWS for the bucket's, whatever the endpoint.
    if endpoint and not (settings.get("s3.region") or settings.get("client.region")):
        settings["s3.region"] = "us-east-1"
    return settings


@functools.lru_cache(maxsize=1)
def _s3_file_io_class() -> type:
    from pyiceberg.io.pyarrow import PyArrowFileIO

    class S3OnlyFileIO(PyArrowFileIO):
        """PyArrow's FileIO for S3 locations: every read, write and delete is checked."""

        def _initialize_fs(self, scheme: str, netloc: Optional[str] = None) -> Any:
            if scheme not in _S3_SCHEMES:
                _require_s3(None)
            return super()._initialize_fs(scheme, netloc)

        def new_input(self, location: str) -> Any:
            _require_s3(location)
            return super().new_input(location)

        def new_output(self, location: str) -> Any:
            _require_s3(location)
            return super().new_output(location)

        def delete(self, location: Any) -> None:
            _require_s3(getattr(location, "location", location))
            super().delete(location)

    return S3OnlyFileIO


# ---------------------------------------------------------------------------
# The catalogue client
# ---------------------------------------------------------------------------


def _refuse_location_provider(properties: Mapping[str, Any]) -> None:
    if _LOCATION_PROVIDER in properties:
        raise IcebergPublishError(
            f"The table sets {_LOCATION_PROVIDER}, which the local writer does not honour.",
            f"Remove the {_LOCATION_PROVIDER} property from the table.",
        )


def _check_server_table(metadata: Any) -> None:
    """Refuse a table, as the server describes it, before anything is written for it."""
    _refuse_location_provider(metadata.properties)
    for key in ("write.data.path", "write.metadata.path"):
        if key in metadata.properties and not _is_s3(metadata.properties[key]):
            raise IcebergPublishError(
                f"The table property {key} is not an s3, s3a or s3n location.",
                f"Point {key} at S3 storage, or remove it.",
            )
    if not _is_s3(metadata.location):
        raise IcebergPublishError(
            "The table location is not s3, s3a or s3n, and the local writer writes S3 "
            "storage only.",
            "Use a warehouse on S3 or an S3-compatible store.",
        )


@functools.lru_cache(maxsize=1)
def _guarded_catalog_class() -> type:
    """``RestCatalog``, taking only storage settings from the server."""
    from pyiceberg.catalog.rest import DEFAULT_NAMESPACE_SEPARATOR, RestCatalog
    from pyiceberg.catalog.rest.auth import AuthManagerAdapter, NoopAuthManager
    from requests.adapters import HTTPAdapter

    class TimeoutAdapter(HTTPAdapter):
        def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("timeout") is None:
                kwargs["timeout"] = REQUEST_TIMEOUT
            return super().send(request, *args, **kwargs)

    class GuardedRestCatalog(RestCatalog):
        _remote_signing = False

        def _create_session(self) -> Any:
            session = super()._create_session()
            # No Authorization header, and nothing from netrc, proxy or CA variables.
            self._auth_manager = NoopAuthManager()
            session.auth = AuthManagerAdapter(self._auth_manager)
            session.trust_env = False
            session.max_redirects = 0
            adapter = TimeoutAdapter()
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            return session

        def _fetch_config(self) -> None:
            own = dict(self.properties)
            super()._fetch_config()
            self._remote_signing = _asks_remote_signing(self.properties)
            self.properties = {**own, **_settings(self.properties, SERVER_CONFIG_KEYS)}
            self.uri = own["uri"]
            self._namespace_separator = unquote(DEFAULT_NAMESPACE_SEPARATOR)

        def _load_file_io(self, properties: Any = None, location: Optional[str] = None) -> Any:
            if location is not None:
                _require_s3(location)
            settings = _storage_settings(
                self.properties, properties or {}, remote_signing=self._remote_signing
            )
            return _s3_file_io_class()(settings)

        def _response_to_table(self, identifier_tuple: Any, table_response: Any) -> Any:
            _check_server_table(table_response.metadata)
            # PyIceberg would send a table's token back as an Authorization header.
            table_response.config.pop("token", None)
            return super()._response_to_table(identifier_tuple, table_response)

        def _response_to_staged_table(self, identifier_tuple: Any, table_response: Any) -> Any:
            _check_server_table(table_response.metadata)
            # A staged table may have no metadata file yet, which is what PyIceberg matches
            # vended storage credentials against; its location names the same storage.
            if not table_response.metadata_location and table_response.storage_credentials:
                table_response.config.update(
                    self._resolve_storage_credentials(
                        table_response.storage_credentials, table_response.metadata.location
                    )
                )
            table_response.config.pop("token", None)
            return super()._response_to_staged_table(identifier_tuple, table_response)

    return GuardedRestCatalog


def _http_status(exc: BaseException) -> Optional[int]:
    return getattr(getattr(exc.__cause__, "response", None), "status_code", None)


def guarded_rest_catalog(target: PublishTarget) -> Any:
    """The catalogue client for ``target``: the default ``catalog_factory``."""
    problem = catalog_url_problem(target.uri)
    if problem is not None:
        raise IcebergPublishError(*problem)
    try:
        return _guarded_catalog_class()("fluid_local", uri=target.uri, warehouse=target.warehouse)
    except Exception as exc:
        if _http_status(exc) != 404:
            raise
        fix = "Check binding.location.warehouse and binding.location.uri."
        if target.kind == "lakekeeper":
            fix += " A Lakekeeper URI ends in /catalog."
        raise IcebergPublishError(
            f"The catalogue at {target.uri} has no warehouse {target.warehouse[:100]!r}, or no "
            "Iceberg REST API there.",
            fix,
        ) from None


#: What PyArrow's S3 errors say when the store does not accept the keys, or has none.
_ACCESS_DENIED = (
    "ACCESS_DENIED",
    "AccessDenied",
    "INVALID_ACCESS_KEY_ID",
    "InvalidAccessKeyId",
    "SIGNATURE_DOES_NOT_MATCH",
    "SignatureDoesNotMatch",
)


def _storage_refused_access(exc: Exception) -> bool:
    text = str(exc)
    return isinstance(exc, OSError) and any(marker in text for marker in _ACCESS_DENIED)


def _refusal(target: PublishTarget, exc: Exception) -> IcebergPublishError:
    """``exc`` as a refusal. What the server sent is never repeated."""
    import requests
    from pydantic import ValidationError
    from pyiceberg import exceptions as iceberg

    from fluid_build.observability.secret_redactor import redact_secret_text

    uri = target.uri
    name = type(exc).__name__
    if isinstance(exc, requests.exceptions.RequestException):
        detail = (
            "it answered with a redirect, which is not followed"
            if isinstance(exc, requests.exceptions.TooManyRedirects)
            else name
        )
        return IcebergPublishError(
            f"the catalogue at {uri} cannot be reached: {detail}",
            "Check binding.location.uri and that the catalogue is running, then check the table "
            "and run apply again.",
        )
    if _storage_refused_access(exc):
        return IcebergPublishError(
            f"the object store refused access to the files of {target.fq_table}",
            "If the catalogue sends no storage keys, set AWS_ACCESS_KEY_ID and "
            "AWS_SECRET_ACCESS_KEY for the store, or have the warehouse send vended "
            "credentials.",
        )
    if isinstance(
        exc,
        (
            iceberg.UnauthorizedError,
            iceberg.ForbiddenError,
            iceberg.AuthorizationExpiredError,
            iceberg.OAuthError,
        ),
    ):
        return IcebergPublishError(_NEEDS_CREDENTIALS, _NEEDS_CREDENTIALS_FIX)
    if isinstance(exc, (iceberg.CommitFailedException, iceberg.TableAlreadyExistsError)):
        return IcebergPublishError(_ANOTHER_WRITER)
    if isinstance(exc, iceberg.CommitStateUnknownException):
        return IcebergPublishError(
            f"the catalogue at {uri} did not say whether the commit landed.",
            "Read the table before running apply again.",
        )
    status = _http_status(exc)
    if (
        status is not None
        or isinstance(exc, ValidationError)
        or type(exc).__module__ in ("pyiceberg.exceptions", "json.decoder")
    ):
        answered = f", HTTP {status}" if status is not None else ""
        return IcebergPublishError(
            f"the catalogue at {uri} did not accept what the writer sent, or gave an answer "
            f"it cannot use ({name}{answered})",
            "Check the catalogue's logs.",
        )
    text = redact_secret_text(str(exc))
    # A store's error names the object first and what went wrong last: keep the latter.
    said = text.find("AWS Error")
    short = text[said : said + 200] if said > 100 else text[:200]
    return IcebergPublishError(f"publishing {target.fq_table} failed: {name}: {short}")


@contextlib.contextmanager
def _refusals(target: PublishTarget) -> Iterator[None]:
    try:
        yield
    except IcebergPublishError:
        raise
    except Exception as exc:
        raise _refusal(target, exc) from None


# ---------------------------------------------------------------------------
# Table and data
# ---------------------------------------------------------------------------


def _data_file_writer() -> Callable[..., Any]:
    """PyIceberg's helper that writes a table's data files, checked before anything runs.

    It is private. It is used because the public ``Table.overwrite`` records two
    snapshots (a delete, then an append) for one replacement; DuckDB's native Iceberg
    writer removes the need for it.
    """
    helper = None
    parameters: Set[str] = set()
    # Whatever is missing or unreadable leaves the check below to refuse.
    with contextlib.suppress(ImportError, AttributeError, TypeError, ValueError):
        from pyiceberg.io import pyarrow as pyiceberg_pyarrow

        helper = pyiceberg_pyarrow._dataframe_to_data_files
        parameters = set(inspect.signature(helper).parameters)
    if helper is None or not {"table_metadata", "df", "io", "write_uuid"} <= parameters:
        raise IcebergPublishError(
            "The installed PyIceberg is missing, or its data file writer is not the one this "
            "release of fluid works with.",
            f'Install the version fluid supports: {ICEBERG_EXTRA_INSTALL} "pyiceberg<0.13"',
        )
    return helper


def _iceberg_schema(columns: Sequence[IcebergColumn]) -> Any:
    from pyiceberg import types
    from pyiceberg.schema import Schema

    simple = {
        "string": types.StringType,
        "int": types.IntegerType,
        "long": types.LongType,
        "float": types.FloatType,
        "double": types.DoubleType,
        "boolean": types.BooleanType,
        "date": types.DateType,
        "time": types.TimeType,
        "timestamp": types.TimestampType,
        "timestamptz": types.TimestamptzType,
        "binary": types.BinaryType,
    }
    fields: List[Any] = []
    for field_id, column in enumerate(columns, start=1):
        decimal = re.fullmatch(r"decimal\((\d+),(\d+)\)", column.type)
        if decimal:
            field_type: Any = types.DecimalType(int(decimal.group(1)), int(decimal.group(2)))
        elif column.type in simple:
            field_type = simple[column.type]()
        else:
            raise IcebergPublishError(
                f"Column {column.name!r} has type {column.type!r}, which the writer cannot write."
            )
        fields.append(
            types.NestedField(field_id, column.name, field_type, required=column.required)
        )
    return Schema(*fields)


def _match_columns(
    columns: Sequence[IcebergColumn], names: Sequence[str], source: str
) -> List[int]:
    """The position in ``names`` of each declared column: exact name, else any one case."""
    declared = {column.name for column in columns}
    positions: List[int] = []
    missing: List[str] = []
    for column in columns:
        found = [i for i, name in enumerate(names) if name == column.name]
        if not found:
            found = [
                i
                for i, name in enumerate(names)
                if name not in declared and name.casefold() == column.name.casefold()
            ]
        if len(found) == 1:
            positions.append(found[0])
        else:
            missing.append(column.name)
    extra = [name for i, name in enumerate(names) if i not in positions]
    if missing or extra:
        raise IcebergPublishError(
            f"The data in {source} does not match contract.schema: missing {missing}, not "
            f"declared {extra}.",
            "Make the build's columns and contract.schema agree, name for name.",
        )
    return positions


#: The Arrow families a declared type takes. Another would change what a value means
#: (an epoch integer read as microseconds, interval bytes read as text), which PyArrow's
#: safe cast allows.
_TAKES: Mapping[str, Tuple[str, ...]] = {
    "string": ("text", "integer", "floating", "decimal", "boolean", "date", "time", "timestamp"),
    "int": ("integer", "floating", "decimal", "boolean", "text"),
    "long": ("integer", "floating", "decimal", "boolean", "text"),
    "float": ("floating", "integer", "decimal", "text"),
    "double": ("floating", "integer", "decimal", "text"),
    "decimal": ("integer", "floating", "decimal", "text"),
    "boolean": ("boolean", "text"),
    "date": ("date", "text"),
    "time": ("time", "text"),
    "timestamp": ("timestamp", "date", "text"),
    "timestamptz": ("timestamp", "date", "text"),
    "binary": ("binary", "text"),
}


def _family(arrow_type: Any) -> str:
    from pyarrow import types

    if types.is_dictionary(arrow_type):
        arrow_type = arrow_type.value_type
    for family, checks in (
        ("null", ("is_null",)),
        ("text", ("is_string", "is_large_string", "is_string_view")),
        ("integer", ("is_integer",)),
        ("floating", ("is_floating",)),
        ("decimal", ("is_decimal",)),
        ("boolean", ("is_boolean",)),
        ("date", ("is_date",)),
        ("time", ("is_time",)),
        ("timestamp", ("is_timestamp",)),
        ("binary", ("is_binary", "is_large_binary", "is_fixed_size_binary", "is_binary_view")),
    ):
        if any(getattr(types, check)(arrow_type) for check in checks if hasattr(types, check)):
            return family
    return "other"


def _uuid_text(values: Any) -> Any:
    """A DuckDB UUID column (the ``arrow.uuid`` extension) as its text."""
    import uuid

    import pyarrow as pa

    held = (value for chunk in values.chunks for value in chunk.storage.to_pylist())
    return pa.chunked_array(
        [pa.array([None if v is None else str(uuid.UUID(bytes=v)) for v in held], pa.string())]
    )


def _column_values(values: Any, column: IcebergColumn, field: Any) -> Any:
    """``values`` as ``field``'s type, refusing a conversion that would change a value."""
    import pyarrow as pa
    import pyarrow.compute as pc

    refused = IcebergPublishError(
        f"Column {column.name!r} cannot be converted from {values.type} to {column.type} "
        "without losing data.",
        f"Cast {column.name!r} in the build's SQL, or declare the type it holds.",
    )
    if getattr(values.type, "extension_name", "") == "arrow.uuid":
        values = _uuid_text(values)
    family = _family(values.type)
    declared = "decimal" if column.type.startswith("decimal") else column.type
    if family != "null" and family not in _TAKES.get(declared, ()):
        raise refused
    # The one cast that may drop precision: Iceberg timestamps are microseconds.
    truncates = family == "timestamp" and values.type.unit == "ns"
    try:
        converted = values.cast(field.type, safe=not truncates)
    except (pa.ArrowException, ValueError, TypeError):
        raise refused from None  # PyArrow's message quotes values from the data
    if declared == "float" and family == "floating":
        # A double beyond a float's range becomes infinite without a word.
        if (pc.sum(pc.is_inf(converted)).as_py() or 0) > (pc.sum(pc.is_inf(values)).as_py() or 0):
            raise refused
    return converted


def _read_rows(source_path: str, columns: Sequence[IcebergColumn], schema: Any) -> Any:
    """The landed file as an Arrow table of exactly the declared columns and types."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from pyiceberg.io.pyarrow import schema_to_pyarrow

    if not os.path.isfile(source_path):
        raise IcebergPublishError(f"The data file {source_path} was not written.")
    data = pq.read_table(source_path, partitioning=None)
    # No field ids: PyIceberg then places each column by name, with the table's own ids.
    # Ids counted from the contract put values in other columns once another engine has
    # added, dropped or moved a column.
    target_schema = schema_to_pyarrow(schema, include_field_ids=False)
    arrays: List[Any] = []
    for position, column, field in zip(
        _match_columns(columns, data.column_names, source_path),
        columns,
        target_schema,
        strict=True,
    ):
        values = _column_values(data.column(position), column, field)
        if column.required and values.null_count:
            raise IcebergPublishError(
                f"Column {column.name!r} is required but has {values.null_count} null values.",
                f"Remove the nulls, or declare {column.name!r} as not required.",
            )
        arrays.append(values)
    return pa.Table.from_arrays(arrays, schema=target_schema)


def _load_table(catalog: Any, identifier: Tuple[str, ...]) -> Any:
    from pyiceberg.exceptions import NoSuchTableError

    try:
        return catalog.load_table(identifier)
    except NoSuchTableError:
        return None


def _refuse_equality_deletes(table: Any, name: str) -> None:
    """Refuse a table whose current snapshot holds equality deletes, before anything is written.

    A change-data-capture sink that applies changes (``sink.changes: apply``) commits an
    equality delete for every key it writes. PyIceberg cannot plan the files of such a table,
    and replacing its data files would leave the deletes behind, so the publish stops here
    with what to do instead of PyIceberg's own error.
    """
    snapshot = table.current_snapshot()
    summary = getattr(snapshot, "summary", None)
    try:
        held = int((summary.get("total-equality-deletes") if summary is not None else 0) or 0)
    except (TypeError, ValueError):
        held = 0
    if held > 0:
        raise IcebergPublishError(
            f"The table {name} holds equality deletes, which a change-data-capture sink that "
            "applies changes writes, and the local writer cannot read or replace a table "
            "that holds them.",
            "Publish to another table, or compact this one (rewrite its data files) with an "
            "engine that reads equality deletes first.",
        )


def _check_existing(table: Any, schema: Any, target: PublishTarget, create_only: bool) -> None:
    name = target.fq_table
    if create_only:
        raise IcebergPublishError(
            f"The table {name} already exists, and the apply mode is create-only.",
            "Apply with a mode that may replace the table's rows.",
        )
    _refuse_location_provider(table.properties)
    _refuse_equality_deletes(table, name)
    if not table.spec().is_unpartitioned():
        raise IcebergPublishError(
            f"The table {name} is partitioned, and the local writer writes unpartitioned "
            "tables only.",
            "Publish to another table, or write this one with an engine that partitions it.",
        )

    def described(fields: Any) -> List[Tuple[str, str]]:
        return [(f.name, f"{f.field_type}{' required' if f.required else ''}") for f in fields]

    live, wanted = described(table.schema().fields), described(schema.fields)
    if live == wanted:
        return
    have, want = dict(live), dict(wanted)
    parts = [
        f"{column} is {have[column]} in the table and {kind} in the contract"
        for column, kind in want.items()
        if column in have and have[column] != kind
    ]
    parts += [f"{column} is not in the table" for column in want if column not in have]
    parts += [f"{column} is not in the contract" for column in have if column not in want]
    raise IcebergPublishError(
        f"The table {name} does not match contract.schema: "
        f"{'; '.join(parts) or 'the column order differs'}.",
        "The local writer does not change a table's schema: change contract.schema to match, "
        "or publish to a new table.",
    )


def _create_namespaces(catalog: Any, levels: Tuple[str, ...]) -> None:
    """Each level of a dotted namespace, outermost first: a catalogue may require parents."""
    for depth in range(1, len(levels) + 1):
        catalog.create_namespace_if_not_exists(levels[:depth])


def _create(
    catalog: Any,
    identifier: Tuple[str, ...],
    schema: Any,
    rows: Any,
    identity: Dict[str, str],
) -> Tuple[Any, bool]:
    """Create the table and its first rows in one commit."""
    _create_namespaces(catalog, identifier[:-1])
    transaction = catalog.create_table_transaction(
        identifier, schema=schema, properties=dict(identity)
    )
    _refuse_location_provider(transaction.table_metadata.properties)
    if rows.num_rows:
        transaction.append(rows, snapshot_properties=dict(identity))
    return transaction.commit_transaction(), rows.num_rows > 0


def _replace(
    table: Any, rows: Any, identity: Dict[str, str], write_data_files: Callable[..., Any]
) -> Tuple[Any, bool]:
    """Replace the table's rows in one commit that records one snapshot."""
    # PyIceberg retries a conflicting commit on top of the other writer's snapshot, which
    # would keep that writer's files beside ours. Set in memory only, never sent.
    table.metadata.properties["commit.retry.num-retries"] = "0"
    old_files = [task.file for task in table.scan().plan_files()]
    stale = [key for key in IDENTITY_KEYS if key in table.properties and key not in identity]
    writes = bool(old_files) or rows.num_rows > 0
    with table.transaction() as tx:
        if writes:
            with tx.update_snapshot(snapshot_properties=dict(identity)).overwrite() as snapshot:
                for data_file in old_files:
                    snapshot.delete_data_file(data_file)
                if rows.num_rows:  # the helper cannot write an empty table
                    for data_file in write_data_files(
                        table_metadata=tx.table_metadata,
                        df=rows,
                        io=table.io,
                        write_uuid=snapshot.commit_uuid,
                    ):
                        snapshot.append_data_file(data_file)
        if stale:
            tx.remove_properties(*stale)
        if identity:
            tx.set_properties(dict(identity))
    return table, writes


class PyIcebergWriter:
    """Writes through PyIceberg. ``catalog_factory(target)`` returns the catalogue."""

    def __init__(self, catalog_factory: Optional[Callable[[PublishTarget], Any]] = None) -> None:
        self._catalog_factory = catalog_factory or guarded_rest_catalog

    @contextlib.contextmanager
    def _catalog(self, target: PublishTarget) -> Iterator[Any]:
        catalog = self._catalog_factory(target)
        try:
            yield catalog
        finally:
            with contextlib.suppress(Exception):
                catalog.close()

    def preflight(self, target: PublishTarget, *, create_only: bool = False) -> None:
        """Connect, check an existing table and that its files can be read. Writes nothing.

        Raises:
            IcebergPublishError: the publish would not run.
        """
        _data_file_writer()
        with _refusals(target):
            schema = _iceberg_schema(target.columns)
            with self._catalog(target) as catalog:
                table = _load_table(catalog, (*target.namespace.split("."), target.table))
                if table is not None:
                    _check_existing(table, schema, target, create_only)
                    # Keys the store does not take stop here, before the engine writes.
                    snapshot = table.current_snapshot()
                    if snapshot is not None:
                        table.io.new_input(snapshot.manifest_list).exists()

    def publish(
        self,
        target: PublishTarget,
        source_path: str,
        *,
        identity: Mapping[str, str],
        create_only: bool = False,
    ) -> PublishResult:
        """Replace the rows of ``target`` with the Parquet file at ``source_path``.

        Raises:
            IcebergPublishError: nothing was committed, unless the message says the
                outcome is not known.
        """
        write_data_files = _data_file_writer()
        stamps = dict(identity)
        with _refusals(target):
            schema = _iceberg_schema(target.columns)
            # Read first, so data the table cannot take stops before anything is written.
            rows = _read_rows(source_path, target.columns, schema)
            identifier = (*target.namespace.split("."), target.table)
            with self._catalog(target) as catalog:
                table = _load_table(catalog, identifier)
                if table is None:
                    table, wrote = _create(catalog, identifier, schema, rows, stamps)
                else:
                    _check_existing(table, schema, target, create_only)
                    table, wrote = _replace(table, rows, stamps, write_data_files)
                snapshot = table.current_snapshot()
        return PublishResult(
            table=target.fq_table,
            snapshot_id=snapshot.snapshot_id if snapshot else None,
            rows=rows.num_rows,
            operation=snapshot.summary.operation.value if wrote and snapshot else None,
        )
