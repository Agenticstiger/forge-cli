# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""How a file of a source is read: what ``source.reader.format`` says, else its ending."""

from __future__ import annotations

import logging
import os
from typing import Any, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from fluid_build._schema_versions import from_08_on
from fluid_build.observability.secret_redactor import redact_secret_text
from fluid_build.util.location_scheme import url_scheme

from ._embedded_sql_io import _SUFFIX_FORMATS

#: Formats an acquisition build does not read. Their files are not read as CSV either.
_UNREAD = ("avro", "orc", "xlsx")
_ENDINGS = {**_SUFFIX_FORMATS, ".txt": "csv", **{f".{name}": name for name in _UNREAD}}
_COMPRESSED = (".gz", ".zst", ".bz2")
#: Other words for a format, as ``source.connection.format`` may spell it.
_WORDS = {"ndjson": "json", "jsonl": "json", "pq": "parquet", "tsv": "csv", "txt": "csv"}
_FORMATS = ("csv", "json", "parquet", *_UNREAD)

_MISPLACED = (
    "source.connection.format is not read for a file source: name the format in "
    "source.reader.format."
)


def _ending(address: str) -> str:
    """The ending that says the format, lower-cased: a compression ending is skipped, and so is
    an http(s) query or fragment."""
    if (url_scheme(address) or "").lower() in ("http", "https"):
        address = urlsplit(address).path
    rest, ending = os.path.splitext(address.lower())
    return os.path.splitext(rest)[1] if ending in _COMPRESSED else ending


def source_file_format(declared: Optional[str], address: str) -> str:
    """``declared``, the contract's ``reader.format``, else what the ending of ``address`` says,
    else ``csv``."""
    return declared or _ENDINGS.get(_ending(address), "csv")


def is_json_document(declared: Optional[str], address: str) -> bool:
    """Whether the file is JSON, which may be one list of rows, and not JSON lines by name."""
    return declared == "json" if declared else _ending(address) == ".json"


def stream_address(source: Any, stream: str) -> str:
    """The file ``stream`` reads. Where the source names a ``connection.uri``, every stream reads
    that address."""
    return str(dict(source.connection.raw).get("uri") or stream)


def stream_format(source: Any, stream: str) -> str:
    """:func:`source_file_format` of the file ``stream`` reads."""
    declared = source.reader.format if source.reader else None
    return source_file_format(declared, stream_address(source, stream))


def options_not_read(source: Any, engine: str, newer: bool) -> Tuple[List[str], str]:
    """The names of ``source.reader.options`` that reach no read of ``engine``, ``duckdb`` or
    ``dlt``, and why. Of those of a CSV source DuckDB is given no list, mapping or null, which is
    said for a contract from FLUID 0.8 on, ``newer``: it can declare the types of the columns."""
    options = dict(source.reader.options) if source.reader else {}
    if engine != "duckdb":
        return [str(name) for name in options], f"{engine} is given none of them."
    of_csv = source.kind in ("filesystem", "http") and any(
        stream_format(source, stream).lower() == "csv" for stream in source.streams or [""]
    )
    if not of_csv:
        return [str(name) for name in options], "DuckDB is given the options of a CSV source only."
    names = [
        str(n) for n, value in options.items() if not isinstance(value, (bool, int, float, str))
    ]
    return names if newer else [], "The CSV reader is given no list, mapping or null."


#: What to do about them.
OPTIONS_WAY_OUT = (
    "Take them away. Declare the types of the columns in the expose's contract.schema."
)


def warn_options_not_read(ctx: Any, engine: str, log: logging.Logger) -> None:
    """One warning of a run with :func:`options_not_read`. It holds no value."""
    newer = from_08_on(ctx.contract.get("fluidVersion"))
    names, why = options_not_read(ctx.source, engine, newer)
    if names:
        log.warning(
            "%s.reader.option_not_read option=%s: %s %s",
            engine,
            ",".join(names),
            why,
            OPTIONS_WAY_OUT,
        )


def shown_address(address: str) -> str:
    """The file as the contract writes it; a URL without its user and query, which can sign it."""
    if url_scheme(address):
        parts = urlsplit(address)
        address = urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
    return redact_secret_text(address)


def _refusal(declared: Optional[str], said: str, address: str) -> Optional[str]:
    """Why the file at ``address`` is not read, else ``None``. ``said`` is
    ``source.connection.format``, which decides nothing where the ending names a format."""
    if declared:
        return None
    file = shown_address(address)
    ending = _ENDINGS.get(_ending(address))
    if ending in _UNREAD:
        return (
            f"{file} ends in .{ending}, a format that is not read. Give the source a CSV, JSON or "
            "Parquet file, or, if the file holds one of these, name it in source.reader.format "
            "(csv, json, ndjson or parquet)."
        )
    named = _WORDS.get(said, said)
    if ending or named == "csv" or named not in _FORMATS:
        return None
    start = f"{file}: the name does not say the format, and source.connection.format, which"
    if named in _UNREAD:
        return (
            f"{start} is not read for a file source, says {said}. An acquisition build does "
            f"not read {said}: give it a CSV, JSON or Parquet file."
        )
    write = "ndjson" if said in ("ndjson", "jsonl") else named
    return (
        f"{start} says {said}, is not read for a file source. Write source.reader.format: {write}."
    )


def check_files(
    declared: Optional[str], connection_format: Any, addresses: Sequence[str]
) -> Tuple[Optional[str], List[str]]:
    """Why a file of ``addresses`` is not read, else ``None``, and the warnings to give."""
    said = str(connection_format or "").strip().lower()
    warnings = [_MISPLACED] if said else []
    said_csv = _WORDS.get(said, said) == "csv"
    for address in addresses:
        refusal = _refusal(declared, said, address)
        if refusal:
            return refusal, []
        if not declared and not said_csv and _ending(address) not in _ENDINGS:
            warnings.append(
                f"The name of {shown_address(address)} does not say its format, so it is read "
                "as CSV. Say the format in source.reader.format."
            )
    return None, list(dict.fromkeys(warnings))


def no_row_landed(address: str, size: Optional[int]) -> str:
    """The warning for a file of which no row landed; ``size`` is None where it is not known."""
    known = "" if size is None else f", which has {size} bytes"
    return (
        f"No row landed from {shown_address(address)}{known}. If it holds only a header, "
        "nothing is missing."
    )
