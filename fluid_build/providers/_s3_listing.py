# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""List the objects under an S3 prefix forge built itself, on a connection of its own.

DuckDB 1.5.x has no setting that switches the ``?s3_endpoint=...`` URL form off, so the
sandbox turns on ``s3_url_compatibility_mode`` for every connection that runs contract SQL. Under
that mode ``glob()`` and ``read_parquet`` read ``*`` as part of a key, so forge's own listings (the
files of a partitioned table, the objects under an upstream's prefix) found nothing there.

A listing therefore does not run on a contract connection. It runs here, on a fresh in-memory
connection that never executes contract text: the one statement is ``glob(?)`` over a pattern
this module checks first (a literal prefix with no glob character, ``?`` or ``#``, then only
``*``, ``/``, ``=`` and name characters), under the operator's bucket allow list, with forge's own
credential secret. The connection is the sandbox's, confined to the one bucket, and is closed on
the way out.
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


#: The most objects one listing returns. Every name is held in memory and written into one SQL
#: list by the readers, so a larger prefix is refused instead of read in full.
MAX_LISTED = 100_000

#: A character a listed name may not hold when it is handed to a reader: DuckDB 2.x expands ``*``,
#: ``?`` and ``[..]`` again in each name of a list.
_NAME_REFUSED = re.compile(r"[?#*\[\]{}\\\x00-\x1f\x7f]")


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
    bucket, slash, _ = prefix[5:].partition("/")
    if not bucket or not slash:
        # The whole bucket name sits before the first ``*``, so the allow list reads all of it.
        raise S3ListingError("an S3 pattern to list names a bucket and a / after it")
    return prefix, tail


def _prepare(
    con: Any,
    prefix: str,
    region: Optional[str],
    authenticate: Optional[Callable[[Any], None]],
) -> None:
    """Load the extensions and authenticate: the set-up that runs before the lock."""
    from fluid_build.build_runners.duckdb.runner import _required_extensions, attach_object_store

    if authenticate is None:
        bucket = prefix[5:].split("/", 1)[0]
        # Allow list, extensions and the credential-chain secret, as a contract connection gets.
        attach_object_store(con, prefix, region=region, scope=f"s3://{bucket}", name="__fluid_list")
        return
    for ext in _required_extensions("filesystem", prefix):
        try:
            con.execute(f"LOAD {ext}")
        except Exception:  # noqa: BLE001 - not installed yet
            con.execute(f"INSTALL {ext}")
            con.execute(f"LOAD {ext}")
    authenticate(con)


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
    # One spelling for the grant (``_remote`` lowercases the scheme) and the listing.
    pattern = "s3://" + pattern[5:]
    prefix = "s3://" + prefix[5:]
    from ._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect
    from ._object_store_policy import check_object_store_location

    check_object_store_location(prefix)
    bucket = prefix[5:].split("/", 1)[0]
    # The sandbox, as every connection has it: no file, no other host, a locked configuration. Its
    # one difference is ``s3_listing``, which leaves ``*`` expandable on DuckDB 1.5.x.
    con = secure_duckdb_connect(
        ":memory:",
        allow=DuckDBAllowlist.none().with_remote(f"s3://{bucket}/"),
        before_lock=lambda opened: _prepare(opened, prefix, region, authenticate),
        s3_listing=True,
    )
    try:
        # One more than the cap, so a prefix over it is seen without reading the rest.
        rows = con.execute(
            f"SELECT file FROM glob({quote_ansi_string_literal(pattern)}) LIMIT {MAX_LISTED + 1}"
        )
        names = sorted(str(row[0]) for row in rows.fetchall())
    finally:
        con.close()
    if len(names) > MAX_LISTED:
        raise S3ListingError(
            f"more than {MAX_LISTED} objects match under {prefix}; narrow the prefix"
        )
    return names


def refuse_unreadable_names(names: List[str]) -> List[str]:
    """``names`` unchanged, or :class:`S3ListingError` when one holds a character a reader
    would expand or a control character: an object so named is not read."""
    for name in names:
        if _NAME_REFUSED.search(name):
            raise S3ListingError(
                "an object under the prefix has a *, ?, #, [, ], {, }, backslash or control "
                "character in its name, which a read would take for a pattern; rename it"
            )
    return names
