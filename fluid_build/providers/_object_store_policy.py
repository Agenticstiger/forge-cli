# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which object stores this operator lets a contract read from or write to.

The bucket in an ``s3://`` location comes from the contract, and the credential that opens it is
the operator's own (the ambient AWS chain). So running ``fluid apply`` or ``fluid verify`` on a
contract someone else wrote lets its author choose any bucket those credentials reach: ``verify``
prints the row count, the column names and the masked-column shapes of the object it opens.

:data:`ALLOWLIST_ENV` is the operator's answer, one setting for every command that opens an
object store (the DuckDB landing, the embedded-SQL build and ``fluid verify`` all go through
``attach_object_store``). When it is set, a bucket it does not list is refused before any
extension is loaded, any credential secret is created or any request is made. When it is unset
nothing changes: the contract chooses the bucket, and the help of those commands says so.

* The value is a comma-separated list of ``scheme://bucket`` entries (``s3://garden-lake``). A
  bucket is a whole: an entry has no key prefix, because an attach is made per bucket.
* The scheme is read in any case and ``gcs://`` is ``gs://``.
* It is operator-only: its name ends in ``_ALLOWLIST``, so ``credentials/protected_env.py`` keeps a
  ``.env`` beside the contract from setting it.
* A link-local or cloud-metadata address is never an object store, listed or not: neither as the
  host of a location nor as the endpoint an ``AWS_ENDPOINT_URL[_S3]`` override points the store at.
* Unset, the first object-store location of a run prints one warning saying so.

The grammar and the deny-unless-named shape follow ``secrets/policy.py`` and
``FLUID_PLUGINS_ALLOWLIST``; no external tool offers a client-side bucket allow list (IAM bucket
policies enforce on the server, which an ambient-credential client run cannot rely on).

Stdlib only.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from fluid_build._errors import FluidUserError, doc_url
from fluid_build.util.location_scheme import url_scheme

#: The operator setting: ``s3://bucket-a,s3://bucket-b``.
ALLOWLIST_ENV = "FLUID_OBJECT_STORE_ALLOWLIST"

#: The SDKs' endpoint overrides (the DuckDB landing points its secret at them).
_ENDPOINT_ENV_VARS = ("AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL")

#: Set once the unset-list warning has been printed in this process.
_WARNED_UNSET = False

_ENTRY_RE = re.compile(r"^(?P<scheme>[a-z][a-z0-9+.-]*)://(?P<bucket>[^/?#\s]+)/?$", re.IGNORECASE)
_SAME_STORE = {
    "gcs": "gs",
    "s3a": "s3",
    "s3n": "s3",
    "abfs": "azure",
    "abfss": "azure",
    "az": "azure",
}
#: Schemes that name a bucket or container. ``http(s)://`` hosts are not buckets: only the
#: metadata-address rule applies to them.
_OBJECT_STORE_SCHEMES = frozenset(
    {"s3", "s3a", "s3n", "gs", "gcs", "azure", "az", "abfs", "abfss", "r2"}
)
_BUCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
#: The schemes DuckDB reads through its S3 file system, and what it expands as a glob there.
_S3_FAMILY = frozenset({"s3", "s3a", "s3n", "gs", "gcs", "r2"})
_GLOB_RE = re.compile(r"\*|\[[^\]]*\]|\{[^}]*,[^}]*\}")


@dataclass
class ObjectStoreNotAllowedError(FluidUserError):
    """A contract names an object store the operator's allow list does not hold."""

    code: str = "ObjectStoreNotAllowed"


def _canonical(scheme: str, bucket: str) -> Tuple[str, str]:
    scheme = scheme.lower()
    return _SAME_STORE.get(scheme, scheme), bucket.lower()


def allowed_buckets(environ: Optional[os._Environ] = None) -> Optional[List[Tuple[str, str]]]:
    """The ``(scheme, bucket)`` pairs the operator allows, or ``None`` when no list is set.

    A malformed entry is refused by name: skipping it would quietly widen what is allowed (an
    allow list that lost an entry refuses more, but one that is misread must never allow more).
    """
    raw = (environ if environ is not None else os.environ).get(ALLOWLIST_ENV, "")
    if not raw.strip():
        return None
    pairs: List[Tuple[str, str]] = []
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue
        match = _ENTRY_RE.fullmatch(entry)
        if match is None:
            raise ObjectStoreNotAllowedError(
                what=f"{ALLOWLIST_ENV} holds the entry {entry!r}, which is not scheme://bucket",
                why=(
                    "Each entry names one whole bucket, as the contract's location does: a key "
                    "prefix cannot be enforced, because an object store is attached per bucket."
                ),
                fix=f"Write each entry as s3://bucket-name, comma-separated, in {ALLOWLIST_ENV}.",
                doc=doc_url(),
            )
        pairs.append(_canonical(match.group("scheme"), match.group("bucket")))
    return pairs


def shown_location(location: str) -> str:
    """The location without anything after ``?``, ``#`` or userinfo: never echo a secret."""
    head = re.split(r"[?#]", location, maxsplit=1)[0]
    return re.sub(r"//[^/@]*@", "//<userinfo>@", head)[:120]


def _hostname(url: str) -> str:
    """The host of ``url`` (``//host`` when it has no scheme), or ``""`` when it does not parse."""
    try:
        return urlparse(url if "://" in url else f"//{url}").hostname or ""
    except ValueError:
        return ""


#: What an http(s) authority may not hold: a resolver and DuckDB's HTTP client read ``%xx``,
#: a backslash and non-ASCII text out of a host in ways ``urlparse`` does not, so the host that
#: is checked could differ from the host that is called.
_AUTHORITY_REFUSED = re.compile(r"[%\\\x00-\x20\x7f]|[^\x00-\x7f]")


def _refuse_odd_authority(url: str, what: str) -> None:
    """Refuse an http(s) URL whose authority holds ``%``, a backslash, a control character,
    a space or non-ASCII text, before its host is read."""
    rest = url.split("://", 1)[1] if "://" in url else url
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    # No host in it (``http:///host/x``): a client reads the next path segment as the host.
    host_part = authority.rsplit("@", 1)[-1]
    if _AUTHORITY_REFUSED.search(authority) or host_part == "" or host_part.startswith(":"):
        raise ObjectStoreNotAllowedError(
            what=f"{what} is not written as a plain host",
            why="A % escape, a backslash, a space or non-ASCII text in the host is read one way "
            "by the check and another by the HTTP client.",
            fix="Write the host as plain ASCII, such as minio.internal:9000.",
            doc=doc_url(),
        )


def _refuse_metadata_host(host: str, what: str) -> None:
    from fluid_build._net import _hostname_is_link_local

    host = host.rstrip(".")  # ``host.`` is the same host to an HTTP client
    try:
        link_local = bool(host) and _hostname_is_link_local(host.strip("[]"))
    except (UnicodeError, ValueError):
        # A host name no resolver accepts (an empty or over-long label) cannot be reached: the
        # request fails on its own with the transport's message, not a traceback from here.
        return
    if link_local:
        raise ObjectStoreNotAllowedError(
            what=f"{what} {host!r} is a link-local or cloud-metadata address",
            why=(
                "Instance metadata answers there with the machine's own credentials. It is "
                f"never an object store, so even {ALLOWLIST_ENV} cannot allow it."
            ),
            fix="Point the location, or AWS_ENDPOINT_URL[_S3], at the object store's own host.",
            doc=doc_url(),
        )


def _refuse_metadata_endpoints() -> None:
    if os.environ.get("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "").strip().lower() == "true":
        return
    for var in _ENDPOINT_ENV_VARS:
        raw = os.environ.get(var, "").strip()
        if raw:
            _refuse_odd_authority(raw, f"the endpoint {var}")
            _refuse_metadata_host(_hostname(raw), f"the endpoint {var} names the host")


def _warn_unset_once() -> None:
    global _WARNED_UNSET
    if _WARNED_UNSET:
        return
    _WARNED_UNSET = True
    # Written to the stream, not logged: a log level or a handler must not hide it.
    import sys

    with contextlib.suppress(AttributeError, OSError, ValueError):  # no stderr, or a closed one
        sys.stderr.write(
            f"warning: {ALLOWLIST_ENV} is not set, so any bucket the contract names is opened "
            "with your credentials; set it to restrict the buckets.\n"
        )


def _duckdb_expands_s3_globs() -> bool:
    """Whether the installed DuckDB expands a glob in an S3 URL once URL parameters are off.

    DuckDB 2.x does; on 1.5.x the sandbox turns on ``s3_url_compatibility_mode``, which reads
    ``*``, ``[..]`` and ``{a,b}`` literally. A DuckDB that is missing, or whose version cannot
    be read, refuses nothing here.
    """
    try:
        import duckdb
    except ImportError:
        return True
    match = re.match(r"^(\d+)\.", str(getattr(duckdb, "__version__", "")))
    return match is None or int(match.group(1)) >= 2


def refuse_s3_glob(location: Optional[str]) -> None:
    """Refuse an S3 URL that holds a glob (``*``, ``**``, ``[..]``, ``{a,b}``) on DuckDB 1.5.x."""
    scheme = url_scheme(location)
    if scheme not in _S3_FAMILY or location is None:
        return
    if _GLOB_RE.search(location[len(scheme) + 3 :]) is None or _duckdb_expands_s3_globs():
        return
    raise ObjectStoreNotAllowedError(
        what=f"the location {shown_location(location)!r} names objects with a glob",
        why=(
            "S3 globs need DuckDB 2.x (Python 3.11 or newer) with this forge version. "
            "This DuckDB reads * as part of a key."
        ),
        fix=(
            "On Python 3.11 or newer, upgrade DuckDB to 2.x. On Python 3.10, which stays on "
            "DuckDB 1.5.x, name each object, or bind an upstream prefix in consumes[] or a "
            "partitioned table: forge lists those itself."
        ),
        doc=doc_url(),
    )


def is_object_store_url(location: Optional[str]) -> bool:
    """Whether ``location`` is ``scheme://...`` for an object-store scheme (any case)."""
    return url_scheme(location) in _OBJECT_STORE_SCHEMES


def check_object_store_location(location: Optional[str]) -> None:
    """Refuse ``location`` when the operator set an allow list and its bucket is not on it.

    Anything that is not ``scheme://bucket/...`` is left to the caller. With no list set every
    bucket is allowed (the contract chooses), with a warning the first time in a run.
    """
    scheme = url_scheme(location)
    if scheme is None or location is None:
        return
    refuse_s3_glob(location)
    rest = location[len(scheme) + 3 :]
    bucket = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    _refuse_metadata_endpoints()
    if scheme in ("http", "https"):
        _refuse_odd_authority(location, "the location")
        _refuse_metadata_host(_hostname(location), "the location's host")
    if scheme not in _OBJECT_STORE_SCHEMES:
        return
    allowed = allowed_buckets()
    if allowed is None:
        _warn_unset_once()
        return
    # With a list, the location must be exactly ``scheme://bucket/key``. DuckDB reads a query
    # string of an s3 URL (``?s3_endpoint=...``) over the secret's endpoint, so ``?`` and ``#``
    # would send a signed request wherever the contract says, and a bucket with userinfo or any
    # other character is not a name the operator listed.
    if "?" in location or "#" in location or _BUCKET_RE.fullmatch(bucket) is None:
        raise ObjectStoreNotAllowedError(
            what=f"the location {shown_location(location)!r} is not a plain {scheme}://bucket/key",
            why=(
                f"{ALLOWLIST_ENV} is set, and a query string, a fragment or userinfo in the "
                "location could point the signed request somewhere the list does not name."
            ),
            fix=f"Write the location as {scheme}://bucket/key with no ?, # or @.",
            doc=doc_url(),
        )
    if _canonical(scheme, bucket) in allowed:
        return
    raise ObjectStoreNotAllowedError(
        what=(
            f"the bucket {bucket!r} ({scheme}://) is not in {ALLOWLIST_ENV}, "
            "so nothing was read or written there"
        ),
        why=(
            "The contract names this location and the operator's credentials would open it. "
            f"{ALLOWLIST_ENV} lists the buckets this operator lets a contract use."
        ),
        fix=(
            f"Use a listed bucket, or ask the operator to add {scheme}://{bucket} to "
            f"{ALLOWLIST_ENV} (in the environment, not in a file beside the contract)."
        ),
        doc=doc_url(),
    )
