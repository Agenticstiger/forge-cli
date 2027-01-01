# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Bind a local file to a DuckDB view, as one statement.

Extracted from ``providers/local/local.py::_register_one``, which built this
SQL and executed it in the same breath. The string and the execution now
separate, because two callers need the same statement for different reasons:
the local provider executes it during ``fluid apply``, and the sql engine
writes it into the generated script so the script runs standalone.

Keeping one copy matters: the two would otherwise drift, and `fluid apply`
succeeding while the generated script fails is exactly the split this
module exists to close.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, Optional, Sequence, Union

from ._duckdb_compat import json_read
from ._sql_safety import quote_ansi_string_literal, validate_ident

_CSV_SUFFIXES = {".csv", ".tsv"}
_JSON_FORMATS = {"json", "ndjson", "jsonl"}
_JSON_SUFFIXES = {".json", ".ndjson", ".jsonl"}


def build_register_view_sql(
    table: str,
    path: Union[str, Path],
    fmt: str,
    options: Optional[Dict[str, Any]] = None,
    *,
    quote_identifier: bool = False,
    files: Optional[Sequence[str]] = None,
    describe: Optional[Callable[[str], Sequence[Any]]] = None,
) -> str:
    """Return ``CREATE OR REPLACE VIEW <table> AS SELECT * FROM read_*(...)``.

    ``files`` names the objects ``path`` (a glob) stands for, listed by the caller; the reader
    then takes that list, each name quoted, in place of the glob.

    ``describe`` gives the rows of the ``DESCRIBE`` of a select. With it a JSON file is read so
    that a field which is null at first keeps its later values (:func:`json_read`).

    ``table`` is a contract-supplied identifier and ``path`` a
    contract-supplied string, so both route through the central SQL-safety
    helpers -- identifiers through :func:`validate_ident`, the path through
    :func:`quote_ansi_string_literal`.

    ``path`` may be an object-store URI (``s3://bucket/prefix/*.parquet``) as a
    ``str``: a ``Path`` would fold ``s3://`` into ``s3:/``, which DuckDB cannot
    read. ``quote_identifier`` emits the view name double-quoted, so a name
    that is a SQL keyword (``order``) still registers; it has passed
    :func:`validate_ident` first, so it can hold no quote to escape.

    Format is taken from ``fmt`` first and the suffix second, matching what
    the local provider has always done; ``json`` / ``ndjson`` read through
    ``read_json_auto`` (newline-delimited, what the duckdb runner lands);
    anything unrecognised falls back to ``read_csv_auto``, which is DuckDB's
    own most forgiving reader.
    """
    suffix = (path.suffix if isinstance(path, Path) else PurePosixPath(path).suffix).lower()
    ident = validate_ident(table)
    if quote_identifier:
        ident = f'"{ident}"'
    if files:
        literal = "[" + ", ".join(quote_ansi_string_literal(str(name)) for name in files) + "]"
    else:
        literal = quote_ansi_string_literal(str(path))

    if fmt in {"csv", "tsv"} or suffix in _CSV_SUFFIXES:
        delim = "," if (fmt != "tsv" and suffix != ".tsv") else "\t"
        opt: Dict[str, Any] = {"AUTO_DETECT": True, "DELIM": delim}
        opt.update({k.upper(): v for k, v in (options or {}).items()})
        # The option KEY is a DuckDB named-parameter name interpolated as
        # ``KEY:=value``. ``options`` is contract-supplied, so route each key
        # through ``validate_ident`` to reject DDL smuggled via a key -- the
        # value already routes through ``quote_ansi_string_literal``.
        opt_sql = ", ".join(
            f"{validate_ident(k)}:="
            f"{json.dumps(v) if not isinstance(v, str) else quote_ansi_string_literal(v)}"
            for k, v in opt.items()
        )
        return (
            f"CREATE OR REPLACE VIEW {ident} AS SELECT * FROM read_csv_auto({literal}, {opt_sql});"
        )

    if fmt in {"parquet", "pq"} or suffix == ".parquet":
        return f"CREATE OR REPLACE VIEW {ident} AS SELECT * FROM read_parquet({literal});"

    if fmt in _JSON_FORMATS or suffix in _JSON_SUFFIXES:
        select = f"SELECT * FROM read_json_auto({literal})"
        if describe is not None:
            select = json_read(select, describe)
        return f"CREATE OR REPLACE VIEW {ident} AS {select};"

    return f"CREATE OR REPLACE VIEW {ident} AS SELECT * FROM read_csv_auto({literal});"
