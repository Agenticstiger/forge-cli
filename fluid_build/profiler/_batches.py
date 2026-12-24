# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Records that arrive one after another, held in DuckDB once there are many of them.

A file is read by DuckDB whole. A source forge reads record by record (a Kafka topic) brings its
values as Python values, which stay Python lists up to :data:`sources.HOLD_FROM_ROWS` records, as
a small file's do. From there on they move into a held table batch by batch, so the profile
measures them in DuckDB and only a batch of them is in Python at a time.

What comes back out of the table is the very values that went in, in the order they came. A
column's type is taken from its first batch: whole numbers of 64 bits, text, booleans, or a
decimal at the scale its contract type states. A later value that does not fit brings the whole
read back into Python, where the registry reads or refuses it as it does a file's.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fluid_build.profiler import sources

__all__ = ["BATCH_ROWS", "Batches"]

#: The records moved into the held table at a time, once the read is held.
BATCH_ROWS = 50_000

#: The digits a DuckDB decimal holds.
_DECIMAL_DIGITS = 38

_BATCH = "fluid_profile_batch"


class Batches:
    """The columns of one read, gathered record by record. Close it, or :meth:`finish` it."""

    def __init__(self, columns: Sequence[str], scales: Mapping[str, int], description: str) -> None:
        self._columns = list(dict.fromkeys(columns))
        self._scales = dict(scales)
        self._description = description
        self._pending: Dict[str, List[Any]] = {name: [] for name in self._columns}
        self._waiting = 0
        self._rows = 0
        self._con: Any = None
        self._types: Dict[str, str] = {}
        self._in_python = sources.HOLD_FROM_ROWS is None

    def add(self, cells: Sequence[Any]) -> None:
        """One record: its cells, in the order of the columns."""
        for name, cell in zip(self._columns, cells, strict=True):
            self._pending[name].append(cell)
        self._waiting += 1
        self._rows += 1
        if self._in_python:
            return
        if self._con is None:
            assert sources.HOLD_FROM_ROWS is not None
            if self._rows >= max(sources.HOLD_FROM_ROWS, 1):
                self._flush()
        elif self._waiting >= BATCH_ROWS:
            self._flush()

    def finish(self) -> sources.SourceColumns:
        """Every record given, held in DuckDB or as Python lists."""
        if self._con is not None and self._waiting:
            self._flush()
        if self._con is None:
            values: Mapping[str, List[Any]] = self._pending
        else:
            values = sources.HeldColumns(self._con, self._columns, self._types, self._description)
            self._con = None  # the held columns close it
        return sources.SourceColumns(
            description=self._description, row_count=self._rows, values=values
        )

    def close(self) -> None:
        """Let go of what was held, when the read did not finish."""
        if self._con is not None:
            self._con.close()
            self._con = None

    def _flush(self) -> None:
        """Move the pending records into the held table, or bring the read back into Python."""
        try:
            if self._con is None:
                self._open()
            self._move_pending()
        except Exception:  # noqa: BLE001 - kept in Python; the text of a failure can quote a value
            self._back_to_python()
            return
        self._pending = {name: [] for name in self._columns}
        self._waiting = 0

    def _open(self) -> None:
        from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

        types: Dict[str, str] = {}
        for name in self._columns:
            found = _type_of(self._pending[name], self._scales.get(name))
            if found is None:
                raise sources.NotMoved(f"column {name!r} is not held")
            types[name] = found
        con = secure_duckdb_connect(
            ":memory:",
            allow=DuckDBAllowlist.none(),
            config={"threads": sources.MEASURE_THREADS},
        )
        self._con, self._types = con, types
        held = ", ".join(
            f"{sources._held_name(at)} {types[name]}" for at, name in enumerate(self._columns)
        )
        con.execute(f"CREATE TEMP TABLE {sources._HELD} ({held})")

    def _move_pending(self) -> None:
        moved, selected = [], []
        for at, name in enumerate(self._columns):
            alias, kind, values = sources._held_name(at), self._types[name], self._pending[name]
            if kind.startswith("DECIMAL"):
                # as text, which DuckDB reads into a decimal digit for digit
                scale = self._scales[name]
                moved.append((alias, "VARCHAR", [_digits(value, scale) for value in values]))
                selected.append(f"{alias}::{kind}")
            else:
                moved.append((alias, kind, values))
                selected.append(alias)
        sources._move(self._con, _BATCH, moved)
        self._con.execute(
            f"INSERT INTO {sources._HELD} SELECT {', '.join(selected)} FROM {_BATCH} ORDER BY rowid"
        )
        self._con.execute(f"DROP TABLE {_BATCH}")

    def _back_to_python(self) -> None:
        """Every record as Python lists again: those held, then those pending."""
        self._in_python = True
        if self._con is None:
            return
        con, self._con = self._con, None
        earlier = sources.HeldColumns(con, self._columns, self._types, self._description)
        held_rows = self._rows - self._waiting
        for name in self._columns:
            self._pending[name] = earlier[name][:held_rows] + self._pending[name]
        self._waiting = self._rows


def _type_of(values: Sequence[Any], scale: Optional[int]) -> Optional[str]:
    """The DuckDB type a column is held as, by its first batch, or ``None`` to keep it in Python."""
    present = [value for value in values if value is not None]
    if scale and all(isinstance(value, Decimal) for value in present):
        return f"DECIMAL({_DECIMAL_DIGITS},{scale})" if scale <= _DECIMAL_DIGITS else None
    if scale == 0 and not present:
        return "BIGINT"
    return sources._listed_type(values)


def _digits(value: Any, scale: int) -> Optional[str]:
    """*value*, a decimal at *scale*, as the digits DuckDB reads; refuses one that would not fit."""
    if value is None:
        return None
    if not isinstance(value, Decimal):
        raise sources.NotMoved("a value of a decimal column is no decimal")
    _, digits, exponent = value.as_tuple()
    if exponent != -scale or len(digits) > _DECIMAL_DIGITS:
        raise sources.NotMoved("a decimal does not fit the type it is held as")
    return format(value, "f")
