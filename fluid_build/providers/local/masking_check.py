# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The outcome check of a masked expose the local provider writes.

A SQL build on this provider writes its output as the SQL returns it, so a
``policy.privacy.masking`` rule is met only when the build's own SQL treats the column.
The provider writes the output to the ``tmp_`` sibling DuckDB's own overwrite uses (the one
path the sandbox grants beside the output), runs this check on that file, and moves it into
place only when it passes. What the check reads is the file that would be put in place, never
a second run of the SQL.

The shape is ``MaskingRule.shape``, the table ``fluid verify`` (``cli/_verify_masking``)
reads too: there is one shape table. The refusal counts values and never quotes
one (``planner.local_masking_data_error``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping

from fluid_build.providers._sql_safety import quote_ansi_string_literal

#: Rows of the file a preview shows.
PREVIEW_ROWS = 50


def relation_sql(path: Path, fmt: str) -> str:
    """The query that reads the file written at ``path`` back, every CSV column as text.

    Text, not an inferred type: the shape is a property of the characters written.
    """
    literal = quote_ansi_string_literal(path.as_posix())
    if fmt == "parquet":
        return f"SELECT * FROM read_parquet({literal})"
    return f"SELECT * FROM read_csv({literal}, header = true, all_varchar = true)"


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def refuse_unshaped(con: Any, path: Path, fmt: str, expose: Mapping[str, Any]) -> None:
    """Raise ``LocalPlanError`` (``local_masking_unapplied``) when a masked column of the file
    at ``path`` holds a value without its strategy's shape, or is missing.

    ``con`` is the run's sandboxed connection; the file is one it may read. The shape is
    ``MaskingRule.shape`` (the one table ``fluid verify`` reads too), matched in full by
    DuckDB's ``regexp_full_match``; a null has no shape to lack.
    """
    from fluid_build.build_runners._masking import masking_rules

    from .planner import local_masking_data_error

    rules = [r for r in masking_rules(expose, allow_unsupported=True) if r.appliable and r.shape]
    if not rules:
        return
    query = relation_sql(path, fmt)
    present = {str(c).lower(): str(c) for c in con.sql(query).columns}
    failed: List[Dict[str, Any]] = []
    queried: List[Any] = []
    selects: List[str] = []
    for rule in rules:
        actual = present.get(rule.column.lower())
        entry = {"column": rule.column, "strategy": rule.strategy}
        entry["expected_shape"] = rule.shape_description
        if actual is None:
            failed.append({**entry, "offending": None, "non_null": None})
            continue
        ident = _quote(actual)
        pattern = quote_ansi_string_literal(rule.shape)
        selects += [
            f"count({ident})",
            f"count(*) FILTER (WHERE {ident} IS NOT NULL AND NOT "
            f"regexp_full_match(CAST({ident} AS VARCHAR), {pattern}))",
        ]
        queried.append(entry)
    if selects:
        from fluid_build.providers._duckdb_compat import one_row

        row = one_row(con.execute(f"SELECT {', '.join(selects)} FROM ({query})"))
        for n, entry in enumerate(queried):
            non_null, offending = int(row[2 * n] or 0), int(row[2 * n + 1] or 0)
            if offending:
                failed.append({**entry, "offending": offending, "non_null": non_null})
    if failed:
        raise local_masking_data_error(expose, failed)


def write_preview(con: Any, path: Path, fmt: str, preview: Path) -> None:
    """Write the first rows of the checked file at ``path`` to ``preview`` as CSV."""
    con.sql(f"{relation_sql(path, fmt)} LIMIT {PREVIEW_ROWS}").write_csv(str(preview))
