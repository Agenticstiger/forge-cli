# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A read of Python lists, held in DuckDB instead, as a file or a database read is held.

For tests that build their records in Python (the oracles' worlds): the same records, typed as
DuckDB would read them from a file, so the profile measures them where they are held.
"""

from __future__ import annotations

from fluid_build.profiler import sources


def as_held(read: sources.SourceColumns) -> sources.SourceColumns:
    """*read* held in DuckDB, or *read* itself when a column holds values of mixed kinds.

    Held as a small read is held beside a held one (:func:`sources.held_beside`): on a
    connection opened as a file's read opens its own, the sandbox, no file or network.
    """
    return sources.held_beside(read)
