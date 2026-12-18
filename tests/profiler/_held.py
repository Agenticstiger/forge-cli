# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A read of Python lists, held in DuckDB instead, as a file or a database read is held.

For tests that build their records in Python (the oracles' worlds): the same records, typed as
DuckDB would read them from a file, so the profile measures them where they are held.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from fluid_build.profiler import sources


def _type_of(values: Sequence[Any]) -> Optional[str]:
    present = [value for value in values if value is not None]
    if not present:
        return "VARCHAR"
    if all(isinstance(value, bool) for value in present):
        return "BOOLEAN"
    if all(isinstance(value, int) and not isinstance(value, bool) for value in present):
        return "BIGINT"
    if all(isinstance(value, str) for value in present):
        return "VARCHAR"
    return None


def as_held(read: sources.SourceColumns) -> sources.SourceColumns:
    """*read* held in DuckDB, or *read* itself when a column holds values of mixed kinds.

    Held on a connection opened as a file's read opens its own: the sandbox, no file or network.
    """
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    if isinstance(read.values, sources.HeldColumns) or read.owners is not None:
        return read
    names = list(read.values)
    types: Dict[str, str] = {}
    for name in names:
        found = _type_of(read.values[name])
        if found is None:
            return read
        types[name] = found
    con = secure_duckdb_connect(
        ":memory:", allow=DuckDBAllowlist.none(), config={"threads": sources.MEASURE_THREADS}
    )
    if names:
        columns = ", ".join(f"unnest(?::{types[name]}[]) AS c{at}" for at, name in enumerate(names))
        lists: List[List[Any]] = [list(read.values[name]) for name in names]
        con.execute(f"CREATE TEMP TABLE fluid_profile_read AS SELECT {columns}", lists)
    held = sources.HeldColumns(con, names, types, read.description)
    return sources.SourceColumns(read.description, read.row_count, held)
