# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Dataset names, one way: what a binding location names, and what two spellings of it share.

A dataset is a namespace and a name (the OpenLineage dataset naming spec,
https://openlineage.io/docs/spec/naming/): an object store by its bucket and key, a database
table by its host, database and schema-qualified table, a warehouse table by its project or
database, schema and table. :func:`location_parts` picks the parts a location names (the
lineage emitter writes them as a dotted name). The rest of this module folds the spellings of
one dataset into one value, so that two bindings that name it differently compare equal: the
object store schemes ``s3``, ``s3a`` and ``s3n`` (and ``gs`` and ``gcs``, and Azure's ``abfs``,
``abfss``, ``wasb`` and ``wasbs``), a bucket and a path beside a URL, the ``https`` form of an
object, a trailing or doubled slash, the case of a scheme and a host, identifiers that are quoted
or not and that fold to the case their engine folds them to, and the schema a table is in when it
names none. A spelling not folded here names another dataset, and so does an ``https`` host past
what DNS allows (253 characters, 63 to a label), which no store has.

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
    "is_google",
    "location_parts",
    "object_identity",
    "split_identifier",
    "table_identities",
    "text_table_identities",
]

#: The port of a database engine's default listener.
DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306}
#: The schema a table named without one is in, by engine (``dues`` and ``public.dues`` are one).
DEFAULT_SCHEMAS = {"postgres": "public"}
_OBJECT_SCHEMES = {"s3": "s3", "s3a": "s3", "s3n": "s3", "gs": "gs", "gcs": "gs"}
_AZURE_SCHEMES = frozenset({"abfs", "abfss", "wasb", "wasbs"})
_AZURE_HOST = re.compile(r"([a-z0-9]+)\.(?:blob|dfs)\.core\.windows\.net")
_GCS_PLATFORMS = frozenset({"gcp", "gcs", "google", "bigquery"})
_POSTGRES_PLATFORMS = frozenset({"postgres", "postgresql", "pgvector"})
_QUOTES = '"`'
_LABEL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
#: The longest host and the longest label of one that DNS allows: a longer one is no store's.
MAX_HOST = 253
MAX_LABEL = 63
_GCS_PATH_HOSTS = frozenset({"storage.googleapis.com", "storage.cloud.google.com"})
_GCS_BUCKET_HOST = re.compile(r"(.+)\.storage\.googleapis\.com")


def is_google(platform: Any) -> bool:
    """Whether a binding's *platform* is Google Cloud, by any of its names."""
    return str(platform or "").lower() in _GCS_PLATFORMS


def _is_label(text: str) -> bool:
    return bool(text) and all(each in _LABEL_CHARS for each in text)


def _is_s3_token(label: str) -> bool:
    """``s3``, or ``s3-`` and a region or qualifier: the label an Amazon S3 host starts at."""
    return label == "s3" or (label.startswith("s3-") and len(label) > 3 and _is_label(label))


def _amazon_labels(host: str) -> Optional[List[str]]:
    """The labels of an ``amazonaws.com`` host before that domain, or ``None`` for any other."""
    labels = host.split(".")
    return labels[:-2] if labels[-2:] == ["amazonaws", "com"] else None


def _before_dashed_domain(host: str) -> Optional[List[str]]:
    """The labels before ``s3-amazonaws.com`` (``s3-`` abutting the domain, no region)."""
    labels = host.split(".")
    return labels[:-2] if labels[-2:] == ["s3-amazonaws", "com"] else None


def _s3_path_host(host: str) -> bool:
    """Whether the host is Amazon S3's own (``s3.amazonaws.com``, ``s3-fips.<region>...``).

    One pass over the labels, so no host makes it do more work than its length.
    """
    labels = _amazon_labels(host)
    if labels is None:
        return host == "s3-amazonaws.com"
    return bool(labels and _is_s3_token(labels[0]) and all(_is_label(each) for each in labels[1:]))


def _s3_bucket_host(host: str) -> Optional[str]:
    """The bucket of a virtual host style Amazon S3 host (``<bucket>.s3.<region>.amazonaws.com``).

    The bucket is everything before the last label that starts an S3 host, as the longest
    match is, and every label after it must be a plain label. Linear in the host.
    """
    labels = _amazon_labels(host)
    if labels is None:
        return ".".join(_before_dashed_domain(host) or ()) or None
    for at in range(len(labels) - 1, 0, -1):
        if _is_s3_token(labels[at]):
            return ".".join(labels[:at]) or None
        if not _is_label(labels[at]):
            return None
    return None


def _within_dns_limits(host: str) -> bool:
    return len(host) <= MAX_HOST and all(len(each) <= MAX_LABEL for each in host.split("."))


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
    its quotes; an unquoted one folds to lower case, and on Snowflake to upper case. BigQuery
    keeps the case of every identifier, and a quoted piece of it is split on its dots (a whole
    path in backticks names the same table as its three parts).
    """
    if not text:
        return ()
    keeps = engine in ("postgres", "snowflake")
    out = []
    for name, quoted in _pieces(text):
        if engine == "bigquery":
            out.extend(name.split(".") if quoted else [name])
        elif quoted and keeps:
            out.append(name)
        else:
            out.append(name.upper() if engine == "snowflake" else name.lower())
    return tuple(out)


def _key(path: str) -> str:
    """An object key with its empty and dot segments dropped and its trailing slash gone."""
    return posixpath.normpath("/" + path).strip("/") if path.strip("/") else ""


def object_identity(where: str) -> Optional[Tuple[Any, ...]]:
    """The object store dataset a URL names, or ``None`` for any other text.

    ``s3``, ``s3a`` and ``s3n`` are one scheme, ``gs``, ``gcs`` and the ``https`` form of a
    bucket (path or host style) are one, the bucket is part of the identity, and the scheme and
    the bucket are in lower case. The key keeps its case, without a trailing or a doubled slash.
    An Azure object is its account (in lower case), container and key, whether it is named by
    ``abfs``, ``abfss``, ``wasb`` or ``wasbs`` (``container@account.<host>``) or by the
    ``https`` form of the blob or dfs host.
    """
    try:
        parts = urlsplit(where.strip())
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme in _AZURE_SCHEMES:
        container = (parts.username or "").lower()
        return ("object", "azure", host.partition(".")[0], container, _key(parts.path))
    if scheme in _OBJECT_SCHEMES:
        return ("object", _OBJECT_SCHEMES[scheme], host, _key(parts.path))
    if scheme not in ("http", "https"):
        return None
    if not _within_dns_limits(host):
        return None  # no store has a host longer than DNS allows: it is its own name
    path = unquote(parts.path)
    azure = _AZURE_HOST.fullmatch(host)
    if azure is not None:
        container, _, key = path.lstrip("/").partition("/")
        return ("object", "azure", azure.group(1), container.lower(), _key(key))
    if host in _GCS_PATH_HOSTS or _s3_path_host(host):
        store = "gs" if host in _GCS_PATH_HOSTS else "s3"
        bucket, _, key = path.lstrip("/").partition("/")
        return ("object", store, bucket.lower(), _key(key))
    found = _GCS_BUCKET_HOST.fullmatch(host)
    if found is not None:
        return ("object", "gs", found.group(1), _key(path))
    named = _s3_bucket_host(host)
    if named is not None:
        return ("object", "s3", named, _key(path))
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
    scheme = "gs" if is_google(platform) else "s3"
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
    except (TypeError, ValueError, OverflowError):
        # a port that is not a number (NaN, infinity, a list) names no port
        return None


def _postgres_table(
    location: Mapping[str, Any], first: Optional[str], second: Optional[str], third: Optional[str]
) -> Hashable:
    """A Postgres table named by a mapping: the identity the same table's URL gives."""
    host = location.get("host")
    named = ".".join(each for each in (second, third) if each)
    database = first
    if database is None:
        pieces = _pieces(named) if named else []
        if len(pieces) == 3:
            database = pieces[0][0].lower()
            named = ".".join(_requote(*each) for each in pieces[1:])
    return database_identity(
        "postgres",
        host if isinstance(host, str) else "",
        _port(location.get("port")),
        f"/{database}" if database else "",
        named,
    )


def _requote(name: str, quoted: bool) -> str:
    return '"' + name.replace('"', '""') + '"' if quoted else name


def table_identities(location: Any, platform: Any) -> List[Hashable]:
    """What a mapping location names by its database, schema and table, as every identity it has.

    The platform label picks the rules: a Postgres table (``postgres``, ``postgresql`` or
    ``pgvector``) is the one a URL names (default schema ``public``), a Snowflake table folds its
    unquoted identifiers to upper case (and has its account), a Google Cloud or BigQuery table
    keeps its case, and any other keeps its parts in lower case. A dotted ``table`` names the
    parts it holds. The format is not part of the identity.

    A location that is not BigQuery's also has a second identity that no platform label, account
    or host is part of: its parts in lower case, when none of them is quoted. A table that one
    binding labels as one platform and another labels as another is the same table through it. A
    quoted identifier keeps its case on the first identity only, so two tables that differ in the
    case of a quoted name are not the same.
    """
    if not isinstance(location, Mapping):
        return []
    first, second, third = (
        None if each is None else str(each) for each in location_parts(location)
    )
    if first is None and second is None and third is None:
        return []
    kind = str(platform or "").lower()
    wholly = ".".join(each for each in (first, second, third) if each)
    host = location.get("host")
    host = host if isinstance(host, str) else ""
    bigquery = kind in _GCS_PLATFORMS or bool(
        location.get("project") and location.get("dataset") and not location.get("database")
    )
    if bigquery:
        return [("table", "bigquery", *split_identifier(wholly, "bigquery"))]
    if kind in _POSTGRES_PLATFORMS:
        found: List[Hashable] = [_postgres_table(location, first, second, third)]
    elif kind == "snowflake":
        account = location.get("account")
        which = account.lower() if isinstance(account, str) else ""
        found = [("table", "snowflake", which, *split_identifier(wholly, "snowflake"))]
    else:
        found = [
            ("table", host.lower(), *(each.lower() for each in (first, second, third) if each))
        ]
    pieces = _pieces(wholly)
    if not any(quoted for _, quoted in pieces):
        found.append(("table", None, *(name.lower() for name, _ in pieces)))
    return found


def text_table_identities(where: str, platform: Any) -> List[Hashable]:
    """What a dotted table name written as the whole location names, under its platform.

    ``GYM.PUBLIC.DUES`` for a Snowflake or Postgres binding, ``project.dataset.table`` for a
    Google Cloud or BigQuery one: the identities the same table gives as a mapping. Any other
    text, a path or a URL, names no table here.
    """
    kind = str(platform or "").lower()
    if "/" in where or "\\" in where or "://" in where:
        return []
    if kind == "bigquery" or (kind in _GCS_PLATFORMS and where.count(".") == 2):
        return table_identities({"table": where}, kind)
    if kind == "snowflake" or kind in _POSTGRES_PLATFORMS:
        return table_identities({"table": where}, kind)
    return []
