# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A read of Python lists, held in DuckDB instead, as a file or a database read is held.

For tests that build their records in Python (the oracles' worlds): the same records, typed as
DuckDB would read them from a file, so the profile measures them where they are held.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Tuple

from fluid_build.profiler import sources


def as_held(read: sources.SourceColumns) -> sources.SourceColumns:
    """*read* held in DuckDB, or *read* itself when a column holds values of mixed kinds.

    Held as a small read is held beside a held one (:func:`sources.held_beside`): on a
    connection opened as a file's read opens its own, the sandbox, no file or network.
    """
    return sources.held_beside(read)


def decimal_summaries(
    path: Path, decimal: str, rows: int
) -> Tuple[sources.SourceColumns, Dict[str, Any]]:
    """A Parquet file of a whole number ``a`` and the SQL expression *decimal* as ``b``, read as
    a profile reads it, and what DuckDB summarised of the two columns, ``b`` with its mean.

    ``range`` in *decimal* is the row's number, from 0. The caller sets ``HOLD_FROM_ROWS``.
    """
    import duckdb

    from fluid_build.profiler import _duck_measure, disclosure, runner

    con = duckdb.connect()
    try:
        con.execute(f"COPY (SELECT range AS a, {decimal} AS b FROM range({rows})) TO '{path}'")
    finally:
        con.close()
    read = sources.read_columns(str(path), ["a", "b"])
    found = _duck_measure.summarise(
        read.values,
        [("a", "number"), ("b", "number")],
        levels=runner.DEFAULT_QUANTILE_LEVELS,
        fractional_bits=16,
        rule=disclosure.ACRO_DEFAULT,
        means=["b"],
    )
    return read, found
