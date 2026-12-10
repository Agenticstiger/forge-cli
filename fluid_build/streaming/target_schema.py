# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Does the table a session build writes to match the contract?

The operator's job runs ``ForgeSqlRunner``, which compares the contract's schema, read back
through Iceberg, with the existing table and refuses a difference before any write. A job
sent through a SQL Gateway gets the same check here, from ``DESCRIBE`` on the target.

``DESCRIBE`` prints each column's name, Flink type and nullability, with the nested
nullability inside the type text (``ROW<`a` INT NOT NULL>``). The expected side is what the
contract's types become after Iceberg: every timestamp is stored with microseconds,
and a map's key is always required. Both sides are compared as text with the spaces dropped,
in column order, as the runner compares row types.

A cluster whose ``DESCRIBE`` this was not measured on is refused rather than trusted.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from fluid_build.streaming.types import LogicalType

#: Flink versions whose ``DESCRIBE`` output was read for every type forge writes.
DESCRIBE_VERSIONS = frozenset({(1, 18), (1, 19), (1, 20)})
_COLUMNS = ("name", "type", "null")
_MAX_LINES = 5

_PHYSICAL = {"binary": "BYTES", "timestamp": "TIMESTAMP(6)", "timestamp_ltz": "TIMESTAMP_LTZ(6)"}


def physical_sql(dtype: LogicalType, *, top: bool = True) -> str:
    """The type as ``DESCRIBE`` prints it for a column Iceberg stores. ``top`` leaves off the
    outer NOT NULL, which ``DESCRIBE`` reports in its own column."""
    if dtype.kind == "struct":
        body = ", ".join(
            f"`{name}` {physical_sql(child, top=False)}" for name, child in dtype.fields
        )
        text = f"ROW<{body}>"
    elif dtype.kind == "array" and dtype.element is not None:
        text = f"ARRAY<{physical_sql(dtype.element, top=False)}>"
    elif dtype.kind == "map" and dtype.key is not None and dtype.value is not None:
        key = physical_sql(dtype.key, top=False)
        text = f"MAP<{key}, {physical_sql(dtype.value, top=False)}>"
    elif dtype.kind == "decimal":
        text = f"DECIMAL({dtype.precision}, {dtype.scale})"
    elif dtype.kind in _PHYSICAL:
        text = _PHYSICAL[dtype.kind]
    else:
        text = dtype.sql().removesuffix(" NOT NULL")
    return text if top or not dtype.required else f"{text} NOT NULL"


def _flat(text: str) -> str:
    return "".join(str(text).split()).upper()


def _truthy(flag: Any) -> bool | None:
    if isinstance(flag, bool):
        return flag
    if isinstance(flag, str) and flag.upper() in {"TRUE", "FALSE"}:
        return flag.upper() == "TRUE"
    return None


def differences(
    expected: Sequence[tuple[str, LogicalType]], described: Iterable[Mapping[str, Any]]
) -> list[str]:
    """What differs between the contract's columns and a table's ``DESCRIBE`` rows.

    An unreadable row raises ``ValueError``: nothing is guessed. Names and types are in the
    text, never a value.
    """
    rows = list(described)
    for row in rows:
        if not all(key in row for key in _COLUMNS) or _truthy(row["null"]) is None:
            raise ValueError("DESCRIBE did not return name, type and null for each column")
        if not isinstance(row["name"], str) or not isinstance(row["type"], str):
            raise ValueError("DESCRIBE returned a column name or type that is not text")
    found: list[str] = []
    have = [str(row["name"]) for row in rows]
    want = [name for name, _ in expected]
    if have != want:
        missing = [n for n in want if n not in have]
        extra = [n for n in have if n not in want]
        if missing:
            found.append(f"the table has no column {', '.join(map(repr, missing))}")
        if extra:
            found.append(f"the table has column {', '.join(map(repr, extra))} the contract lacks")
        if not missing and not extra:
            found.append(f"the columns are in another order (table: {', '.join(have)})")
        return found
    for (name, dtype), row in zip(expected, rows, strict=True):
        nullable = _truthy(row["null"])
        if _flat(row["type"]) != _flat(physical_sql(dtype)):
            found.append(
                f"column {name!r} is {row['type']} in the table; the contract says "
                f"{physical_sql(dtype)}"
            )
        elif nullable == dtype.required:
            was, now = ("optional", "required") if dtype.required else ("required", "optional")
            found.append(f"column {name!r} is {was} in the table; the contract says {now}")
    return found


def describe_message(target: str, found: Sequence[str]) -> str:
    shown = "; ".join(found[:_MAX_LINES])
    more = f" (and {len(found) - _MAX_LINES} more)" if len(found) > _MAX_LINES else ""
    return (
        f"The existing table {target} differs from the contract: {shown}{more}. No job was "
        "started. Migrate the table, or point the output at a new table"
    )
