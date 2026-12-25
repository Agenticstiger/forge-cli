# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The columns of a BigQuery table in a saved plan, and those an update deletes.

terraform-provider-google plans a column that is gone from ``schema`` as an update in place, and
runs ``ALTER TABLE ... DROP COLUMN`` for it: its values are deleted with it. The plan's summary
counts a change and no removal, so the data-loss gate has to read it from the plan
(:func:`dropped_columns`).
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Mapping, Optional

from fluid_build.util.excerpt import excerpt

_LOG = logging.getLogger(__name__)

TABLE = "google_bigquery_table"
#: ``schema`` of a table that has no column yet.
_NO_COLUMNS = (None, "", "null", "[]")
#: What a ``google_bigquery_table`` that keeps no rows of its own has set.
_WITHOUT_ROWS = ("view", "materialized_view", "external_data_configuration")


def columns_of(table: Any) -> Optional[Dict[str, Mapping[str, Any]]]:
    """``{path: field}`` of a table's ``schema``, nested fields too, ``None`` when it is not
    shown or cannot be read: it is JSON text, and unknown while a policy tag in it is new."""
    text = table.get("schema") if isinstance(table, Mapping) else None
    try:
        fields = json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None
    if not isinstance(fields, list):
        return None
    found: Dict[str, Mapping[str, Any]] = {}
    waiting = [("", field) for field in fields]
    while waiting:
        above, field = waiting.pop(0)
        if not isinstance(field, Mapping) or not isinstance(field.get("name"), str):
            return None
        path = f"{above}{field['name']}"
        found[path] = field
        waiting += [(f"{path}.", sub) for sub in field.get("fields") or []]
    return found


def declared_table(
    address: str, after: Mapping[str, Any], tables: Mapping[str, Mapping[str, Any]]
) -> Dict[str, Any]:
    """``after`` with its columns. Where the plan does not show them, they are the ones the
    module writes: ``tables`` are its ``google_bigquery_table`` by name."""
    if after.get("schema") is not None:
        return dict(after)
    return {**after, "schema": (tables.get(address.partition(".")[2]) or {}).get("schema")}


def dropped_columns(
    plan: Mapping[str, Any],
    tables: Mapping[str, Mapping[str, Any]],
    *,
    after_build: bool = False,
) -> List[str]:
    """One line for each live table that the plan updates without a column it has. A table whose
    columns are not shown counts, fail-closed.

    ``after_build``: the plan of the apply that follows a dbt build in the same run and puts the
    table's policies back. A column that is new since the state was written is the build's, and
    does not count there: the stop would leave the table without its policies."""
    lines: List[str] = []
    recorded = _recorded(plan)
    for change in plan.get("resource_changes") or []:
        if not isinstance(change, Mapping) or change.get("type") != TABLE:
            continue
        detail = change.get("change")
        if not isinstance(detail, Mapping) or list(detail.get("actions") or []) != ["update"]:
            continue
        before, after = detail.get("before") or {}, detail.get("after") or {}
        if any(before.get(kind) for kind in _WITHOUT_ROWS):
            continue
        name = excerpt(
            ".".join(str(before.get(key) or "") for key in ("project", "dataset_id", "table_id"))
        )
        address = str(change.get("address") or "")
        written = tables.get(address.partition(".")[2])
        if before.get("schema") in _NO_COLUMNS or (
            written is not None and not written.get("schema")
        ):
            continue  # nothing to drop, or a contract that says nothing of the columns
        live = columns_of(before)
        declared = columns_of(declared_table(address, after, tables))
        if live is None or declared is None:
            lines.append(f"{name}: its columns are not shown, so a drop cannot be ruled out")
            continue
        had = recorded.get(address, live)
        gone = [path for path in live if path not in declared]
        # A nested field goes with the column above it, which is named already.
        gone = [path for path in gone if path.rpartition(".")[0] not in gone]
        ours = [excerpt(path) for path in gone if path in had]
        theirs = ", ".join(excerpt(path) for path in gone if path not in had)
        if ours:
            lines.append(
                f"{name}: column(s) {', '.join(ours)} dropped, with their values in every row"
            )
        if theirs and after_build:
            _LOG.warning(
                "%s: column(s) %s, added since the first apply, are dropped again: the contract "
                "does not name them",
                name,
                theirs,
            )
        elif theirs:
            lines.append(
                f"{name}: column(s) {theirs} dropped, with their values in every row. The table "
                "has them and the contract does not: a build may have written them. To keep them, "
                "name them in the contract; if they are not wanted, take them out of the model's "
                "SQL as well, or the next build writes them again"
            )
    return lines


def _recorded(plan: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    """``{address: columns}`` as the state held them, of each table that is another one now
    (``resource_drift``, opentofu.org/docs/internals/json-format)."""
    found: Dict[str, Mapping[str, Any]] = {}
    for entry in plan.get("resource_drift") or []:
        detail = entry.get("change") if isinstance(entry, Mapping) else None
        if not isinstance(detail, Mapping) or entry.get("type") != TABLE:
            continue
        columns = columns_of(detail.get("before"))
        if columns is not None:
            found[str(entry.get("address") or "")] = columns
    return found
