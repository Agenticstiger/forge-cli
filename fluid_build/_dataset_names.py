# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dataset names, one way: what a binding location names, and what two spellings of it share.

A dataset is a namespace and a name (the OpenLineage dataset naming spec,
https://openlineage.io/docs/spec/naming/): an object store by its bucket and key, a database
table by its host, database and schema-qualified table, a warehouse table by its project or
database, schema and table. :func:`location_parts` picks the parts a location names (the
lineage emitter writes them as a dotted name). The rest of this module folds the spellings of
one dataset into one value, so that two bindings that name it differently compare equal: the
object store schemes ``s3``, ``s3a`` and ``s3n``, a bucket and a path beside a URL, the
``https`` form of a Google Cloud Storage object, a trailing or doubled slash, the case of a
scheme and a host, identifiers that are quoted or not and that fold to the case their engine
folds them to, and the schema a table is in when it names none.

Standard library only: this is imported on paths that must stay light.
"""

from __future__ import annotations

import posixpath
import re
from typing import Any, Hashable, List, Mapping, Optional, Tuple
from urllib.parse import unquote, urlsplit

__all__ = [
    "DEFAULT_PORTS",
    "bucket_url",
    "database_identity",
    "location_parts",
    "object_identity",
    "split_identifier",
    "table_identity",
]

#: The port of a database engine's default listener.
DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306}
#: The schema a table named without one is in, by engine (``dues`` and ``public.dues`` are one).
DEFAULT_SCHEMAS = {"postgres": "public"}
_OBJECT_SCHEMES = {"s3": "s3", "s3a": "s3", "s3n": "s3", "gs": "gs"}
_GCS_PLATFORMS = frozenset({"gcp", "gcs", "google", "bigquery"})
_POSTGRES_PLATFORMS = frozenset({"postgres", "postgresql"})
_QUOTES = '"`'
_S3_PATH_HOST = re.compile(r"s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com")
_S3_BUCKET_HOST = re.compile(r"(.+)\.s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com")
_GCS_PATH_HOSTS = frozenset({"storage.googleapis.com", "storage.cloud.google.com"})
_GCS_BUCKET_HOST = re.compile(r"(.+)\.storage\.googleapis\.com")


def location_parts(location: Mapping[str, Any]) -> List[Any]:
    """The three parts a binding location names: its database, its schema and its table.

    The first is the database, project or catalog, the second the schema or dataset, the third
    the table, view or topic; one a location does not name is ``None``.
    """
    return [
        location.get("database") or location.get("project") or location.get("catalog"),
        location.get("schema") or location.get("dataset"),
        location.get("table") or location.get("view") or location.get("topic"),
    ]


def _pieces(text: str) -> List[Tuple[str, bool]]:
    """The dot separated identifiers of *text*, each with whether it was quoted."""
    found: List[Tuple[str, bool]] = []
    at, end = 0, len(text)
    while True:
        if at < end and text[at] in _QUOTES:
            quote = text[at]
            at += 1
            name: List[str] = []
            while at < end:
                if text[at] == quote:
                    if at + 1 < end and text[at + 1] == quote:
                        name.append(quote)
                        at += 2
                        continue
                    at += 1
                    break
                name.append(text[at])
                at += 1
            while at < end and text[at] != ".":
                name.append(text[at])
                at += 1
            found.append(("".join(name), True))
        else:
            stop = text.find(".", at)
            stop = end if stop < 0 else stop
            found.append((text[at:stop].strip(), False))
            at = stop
        if at < end and text[at] == ".":
            at += 1
            continue
        return found


def split_identifier(text: str, engine: str) -> Tuple[str, ...]:
    """The identifiers of a dotted name, as the *engine* folds them.

    A quoted identifier keeps its case on an engine that does (Postgres and Snowflake) and loses
    its quotes; an unquoted one folds to lower case, and on Snowflake to upper case.
    """
    if not text:
        return ()
    keeps = engine in ("postgres", "snowflake")
    out = []
    for name, quoted in _pieces(text):
        if quoted and keeps:
            out.append(name)
        else:
            out.append(name.upper() if engine == "snowflake" else name.lower())
    return tuple(out)


def _key(path: str) -> str:
    """An object key with its empty and dot segments dropped and its trailing slash gone."""
    return posixpath.normpath("/" + path).strip("/") if path.strip("/") else ""


def object_identity(where: str) -> Optional[Tuple[Any, ...]]:
    """The object store dataset a URL names, or ``None`` for any other text.

    ``s3``, ``s3a`` and ``s3n`` are one scheme, ``gs`` and the ``https`` form of a bucket (path
    or host style) are one, the bucket is part of the identity, and the scheme and the bucket
    are in lower case. The key keeps its case, without a trailing or a doubled slash.
    """
    try:
        parts = urlsplit(where.strip())
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme in _OBJECT_SCHEMES:
        return ("object", _OBJECT_SCHEMES[scheme], host, _key(parts.path))
    if scheme not in ("http", "https"):
        return None
    path = unquote(parts.path)
    if host in _GCS_PATH_HOSTS or _S3_PATH_HOST.fullmatch(host):
        store = "gs" if host in _GCS_PATH_HOSTS else "s3"
        bucket, _, key = path.lstrip("/").partition("/")
        return ("object", store, bucket.lower(), _key(key))
    for pattern, store in ((_GCS_BUCKET_HOST, "gs"), (_S3_BUCKET_HOST, "s3")):
        found = pattern.fullmatch(host)
        if found is not None:
            return ("object", store, found.group(1), _key(path))
    return None


def bucket_url(location: Mapping[str, Any], platform: Any) -> Optional[str]:
    """The URL of the object a ``{bucket, path}`` location names, or ``None``.

    The platform picks the store: Google Cloud names ``gs``, anything else ``s3``.
    """
    bucket = location.get("bucket")
    if not isinstance(bucket, str) or not bucket:
        return None
    key = next(
        (location[k] for k in ("path", "key", "prefix") if isinstance(location.get(k), str)), ""
    )
    if "://" in key:
        return None
    scheme = "gs" if str(platform or "").lower() in _GCS_PLATFORMS else "s3"
    return f"{scheme}://{bucket}/{key}"


def database_identity(
    engine: str, host: str, port: Optional[int], path: str, table: Optional[str]
) -> Hashable:
    """A database table: its engine, host, port, database and schema-qualified table.

    The host is in lower case, the port the engine's default if none is named, and a table named
    without a schema is in the engine's default schema.
    """
    named = split_identifier(table or "", engine)
    schema = DEFAULT_SCHEMAS.get(engine)
    if schema is not None and len(named) == 1:
        named = (schema, *named)
    return ("database", engine, host.lower(), port or DEFAULT_PORTS.get(engine), path, named)


def _port(raw: Any) -> Optional[int]:
    try:
        return int(raw) if raw not in (None, "", True, False) else None
    except (TypeError, ValueError):
        return None


def table_identity(location: Any, platform: Any) -> Optional[Hashable]:
    """The table a mapping location names by its database, schema and table, or ``None``.

    The platform label only picks the rules: a Postgres table is the one a URL names (default
    schema ``public``), a Snowflake table folds its unquoted identifiers to upper case, a
    BigQuery table (project, dataset and table) keeps its case, and any other keeps its parts in
    lower case. The format and the platform are not part of the identity.
    """
    if not isinstance(location, Mapping):
        return None
    first, second, third = (
        None if each is None else str(each) for each in location_parts(location)
    )
    if first is None and second is None and third is None:
        return None
    kind = str(platform or "").lower()
    named = ".".join(each for each in (second, third) if each)
    host = location.get("host")
    host = host if isinstance(host, str) else ""
    if kind in _POSTGRES_PLATFORMS:
        return database_identity(
            "postgres", host, _port(location.get("port")), f"/{first}" if first else "", named
        )
    if kind == "snowflake":
        account = location.get("account")
        which = account.lower() if isinstance(account, str) else ""
        wholly = ".".join(each for each in (first, second, third) if each)
        return ("table", "snowflake", which, *split_identifier(wholly, "snowflake"))
    if location.get("project") and location.get("dataset") and not location.get("database"):
        return ("table", "bigquery", first, second, third)
    return ("table", host.lower(), *(each.lower() for each in (first, second, third) if each))
