"""List the objects under an S3 prefix forge built itself, on a connection of its own.

DuckDB 1.5.x has no setting that switches the ``?s3_endpoint=...`` URL form off, so the
sandbox turns on ``s3_url_compatibility_mode`` for every connection that runs contract SQL. Under
that mode ``glob()`` and ``read_parquet`` read ``*`` as part of a key, so forge's own listings (the
files of a partitioned table, the objects under an upstream's prefix) found nothing there.

A listing therefore does not run on a contract connection. It runs here, on a fresh in-memory
connection that never executes contract text: the one statement is ``glob(?)`` over a pattern
this module checks first (a literal prefix with no glob character, ``?`` or ``#``, then only
``*``, ``/``, ``=`` and name characters), under the operator's bucket allow list, with forge's own
credential secret. The connection is closed on the way out.
"""

from __future__ import annotations

import re
from typing import Any, Callable, List, Optional

from ._sql_safety import quote_ansi_string_literal

#: A character a literal prefix may not hold: DuckDB would read it as a glob or as the start of
#: a per-request setting (``?s3_endpoint=...``, ``#``) in the URL.
_PREFIX_REFUSED = re.compile(r"[?#*\[\]{}\\]")

#: What forge itself adds after the prefix: validated names, ``=``, ``/``, ``*`` and an extension.
_TAIL_ALLOWED = re.compile(r"[A-Za-z0-9_.=*/-]*")


class S3ListingError(ValueError):
    """A pattern this module does not list: not forge-built, or not an S3 URL."""


def _split_pattern(pattern: str) -> tuple[str, str]:
    """``(prefix, tail)``: the literal text before the first ``*``, and the rest.

    Raises :class:`S3ListingError` unless ``pattern`` is ``s3://bucket/...``, its prefix holds no
    glob character, ``?``, ``#`` or backslash, and its tail only the characters forge adds.
    """
    if not pattern[:5].lower() == "s3://":
        raise S3ListingError("only an s3:// location is listed here")
    cut = pattern.find("*")
    prefix, tail = (pattern, "") if cut < 0 else (pattern[:cut], pattern[cut:])
    if _PREFIX_REFUSED.search(prefix):
        raise S3ListingError("an S3 prefix to list may not hold *, ?, #, [, ], {, } or a backslash")
    if _TAIL_ALLOWED.fullmatch(tail) is None:
        raise S3ListingError("an S3 pattern to list names only keys, =, / and * after its prefix")
    bucket = prefix[5:].split("/", 1)[0]
    if not bucket:
        raise S3ListingError("an S3 pattern to list names a bucket")
    return prefix, tail


def _open(duckdb: Any) -> Any:
    con = duckdb.connect(":memory:")
    con.execute("SET allow_persistent_secrets = false")
    con.execute("SET allow_community_extensions = false")
    return con


def _prepare(
    con: Any,
    duckdb: Any,
    prefix: str,
    region: Optional[str],
    authenticate: Optional[Callable[[Any], None]],
) -> None:
    """Load the extensions, take the operator's settings on, and authenticate."""
    from fluid_build.build_runners.duckdb.runner import _required_extensions, attach_object_store

    from ._duckdb_sandbox import duckdb_version

    if authenticate is None:
        bucket = prefix[5:].split("/", 1)[0]
        # Allow list, extensions and the credential-chain secret, as a contract connection gets.
        attach_object_store(con, prefix, region=region, scope=f"s3://{bucket}", name="__fluid_list")
    else:
        from ._object_store_policy import check_object_store_location

        check_object_store_location(prefix)
        for ext in _required_extensions("filesystem", prefix):
            try:
                con.execute(f"LOAD {ext}")
            except duckdb.Error:
                con.execute(f"INSTALL {ext}")
                con.execute(f"LOAD {ext}")
        authenticate(con)
    # The URL-parameter form stays off, as on a contract connection. Compat mode is left at its
    # default (off) on 1.5.x: there the prefix check above is what keeps a parameter out of a URL.
    if duckdb_version(duckdb) >= (2, 0, 0):
        con.execute("SET GLOBAL s3_enable_deprecated_url_parameters = false")
    else:
        con.execute("SET GLOBAL s3_url_compatibility_mode = false")


def list_s3_pattern(
    pattern: str,
    *,
    region: Optional[str] = None,
    authenticate: Optional[Callable[[Any], None]] = None,
) -> List[str]:
    """The ``s3://`` keys matching ``pattern``, sorted; empty when none match.

    ``pattern`` is built by forge from a validated location and validated names: see
    :func:`_split_pattern` for what it may hold. ``authenticate`` replaces the default
    credential-chain secret (a contract's own ``connection.s3`` block, say) and runs on the
    listing connection after its extensions are loaded.
    """
    prefix, _ = _split_pattern(pattern)
    import duckdb

    from ._object_store_policy import check_object_store_location

    check_object_store_location(prefix)
    con = _open(duckdb)
    try:
        _prepare(con, duckdb, prefix, region, authenticate)
        rows = con.execute(f"SELECT file FROM glob({quote_ansi_string_literal(pattern)})")
        return sorted(str(row[0]) for row in rows.fetchall())
    finally:
        con.close()
