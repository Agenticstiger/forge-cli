# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whole numbers for which a Parquet file has no type.

DuckDB reads the whole numbers of a JSON file as ``HUGEINT`` where they have both signs, or where one
is 2**63 or more, and DuckDB 2.0 those of a CSV file in the second case. A Parquet file has no such
type, and DuckDB writes ``DOUBLE`` there, which does not hold every whole number above 2**53:
9007199254740993 landed as 9007199254740992, and no run said so. A CSV and a JSON file hold each
digit.

From FLUID 0.8 on such a column lands as ``BIGINT``, and a value that does not fit stops the stream.
An earlier contract lands it as it did, with a warning where a value loses digits.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fluid_build.providers._duckdb_types import (
    Tree,
    parts_of,
    quoted,
    text_of,
    tree_of,
    without_a_name,
)

from .._masking import masked_column_types
from . import _declared_types
from ._declared_types import DeclaredValueError
from ._late_csv import types_of
from ._late_read import Stream, has_other_values, twice
from ._late_values import named

LOG = logging.getLogger(__name__)
_WIDE = "HUGEINT"
#: Whether one of the whole numbers in the text ``json`` is another one as a ``DOUBLE``. What is in
#: quotes is no number.
_NUMBERS_CHANGE = (
    r"""len([n FOR n IN regexp_extract_all("""
    r"""regexp_replace({json}, '"(?:[^"\\]|\\.)*"', '""', 'g'), '-?[0-9][0-9.eE+-]*') """
    r"""IF regexp_matches(n, '^-?[0-9]+$') """
    r"""AND CAST(TRY_CAST(n AS DOUBLE) AS HUGEINT) IS DISTINCT FROM TRY_CAST(n AS HUGEINT)]) > 0"""
)
_WHOLE_WORD = re.compile(rf"\b{_WIDE}\b")


def as_parquet_has_them(stream: Stream, select_sql: str, folders: Sequence[str] = ()) -> str:
    """``select_sql``, the read of ``stream`` as it lands, with its whole numbers in a type that a
    Parquet file has. Raises from FLUID 0.8 on where a value does not fit, and warns before that
    where one changes. A masked column, and one of ``folders``, those that the names of the folders
    hold, land as a text with each digit."""
    if (stream.ctx.sink.format or "parquet").lower() != "parquet":
        return select_sql
    return stream.once("whole_numbers", (select_sql,), lambda: _landed(stream, select_sql, folders))


def _landed(stream: Stream, select_sql: str, folders: Sequence[str]) -> str:
    rows = stream.describe(select_sql)
    as_text = {name.lower() for name in (*masked_column_types(stream.expose), *folders)}
    wide = {
        name: said
        for name, said in types_of(rows).items()
        if _WIDE in said and _with(tree_of(said), "BIGINT") != tree_of(said)
        if name.lower() not in as_text
    }
    if not wide:
        return select_sql
    unfit = {name: _changed(name, said, "BIGINT") for name, said in wide.items()}
    if not stream.newer:
        file = stream.table().written if stream.adds else {}
        told = [n for n, said in wide.items() if not _in_json(file.get(n.lower()), tree_of(said))]
        if told:
            _warn(stream, select_sql, {n: wide[n] for n in told}, {n: unfit[n] for n in told})
        return select_sql
    # Where they cannot be counted, the cast itself stops at a value that does not fit.
    for name, count in zip(wide, _counted(stream, select_sql, list(unfit.values())), strict=True):
        if count:
            where = _declared_types.where(
                stream.con, stream.ctx, stream.name, select_sql, name, unfit[name]
            )
            raise DeclaredValueError(
                f"a whole number that {_why(wide[name])}: {where}, column {named([name])}. "
                f"Nothing of stream '{stream.name}' was written and its position did not move. "
                f"Declare the column as {_holds_all(stream, name, wide[name])}."
            )
    fits = {
        name: text_of(_with(tree_of(said), "BIGINT"))
        for name, said in wide.items()
        if not without_a_name(tree_of(said))
    }
    if not fits:
        return select_sql
    casts = ", ".join(f"CAST({quoted(n)} AS {kind}) AS {quoted(n)}" for n, kind in fits.items())
    sql = f"SELECT * REPLACE ({casts}) FROM ({select_sql})"  # nosec B608
    _declared_types.described_as(stream.ctx, sql, rows, fits)
    return sql


def _in_json(file: Optional[Tree], rows: Tree) -> bool:
    """Whether the ``file`` has as JSON what is a ``HUGEINT`` in the new ``rows``. It holds each
    digit then."""
    was = tree_of(file) if isinstance(file, str) else file
    if was == "JSON" or _WIDE not in text_of(rows):
        return True
    if was is None or isinstance(was, str) or isinstance(rows, str) or was[0] != rows[0]:
        return False
    had = dict(parts_of(was))
    return all(_in_json(had.get(name), part) for name, part in parts_of(rows))


def _with(tree: Tree, kind: str) -> Tree:
    """``tree`` with ``kind`` for each ``HUGEINT`` in it."""
    if isinstance(tree, str):
        inside = without_a_name(tree)
        return _WHOLE_WORD.sub(kind, tree) if inside or tree == _WIDE else tree
    parts: Dict[str, Tree] = {name: _with(part, kind) for name, part in parts_of(tree)}
    return ("STRUCT", parts) if tree[0] == "STRUCT" else (tree[0], *parts.values())


def _changed(name: str, said: str, kind: str) -> str:
    """The condition that a value of the column ``name``, of the type ``said``, is another one with
    ``kind`` for its whole numbers, or as a ``DOUBLE`` where there is no cast to such a type."""
    column, other = quoted(name), text_of(_with(tree_of(said), kind))
    if without_a_name(tree_of(said)):
        return _NUMBERS_CHANGE.format(json=f"CAST(to_json({column}) AS VARCHAR)")
    return f"TRY_CAST(TRY_CAST({column} AS {other}) AS {said}) IS DISTINCT FROM {column}"


def _why(said: str) -> str:
    """Why a whole number of a column of the type ``said`` cannot land."""
    if without_a_name(tree_of(said)):
        return 'can be another one as a DOUBLE, which DuckDB writes in an object with the key ""'
    return "does not fit a BIGINT"


def _holds_all(stream: Stream, name: str, said: str) -> str:
    """The declared type that holds every whole number of the column ``name``, and what else comes
    later in it: of an object or a list only its text. A cursor cannot be a text."""
    if said != _WIDE:
        return "json"
    number = "decimal(38,9)" if has_other_values(stream, name) else "decimal(38,0)"
    return number if name.lower() == stream.cursor else f"{number} or as string"


def _counted(stream: Stream, select_sql: str, asked: Sequence[str]) -> List[Optional[int]]:
    """In how many rows each condition of ``asked`` holds, ``None`` where the source cannot be read:
    the load then says why."""
    listed = ", ".join(f"count_if({condition})" for condition in asked)

    def look() -> List[Any]:
        rows = stream.con.execute(f"SELECT {listed} FROM ({select_sql})").fetchall()  # nosec B608
        return list(rows[0])

    try:
        return twice(look)
    except Exception:  # noqa: BLE001 - its text can hold a value
        return [None] * len(asked)


def _warn(
    stream: Stream, select_sql: str, wide: Mapping[str, str], unfit: Mapping[str, str]
) -> None:
    """One warning that names the columns of which a value is another one as ``DOUBLE``."""
    rounded = [_changed(name, said, "DOUBLE") for name, said in wide.items()]
    counts = _counted(stream, select_sql, [*rounded, *unfit.values()])
    told = []
    for name, lost, large in zip(wide, counts, counts[len(wide) :], strict=False):
        if lost != 0:
            fits = large == 0 and wide[name] == _WIDE and not has_other_values(stream, name)
            way_out = "bigint" if fits else _holds_all(stream, name, wide[name])
            rows = "not counted" if lost is None else lost
            told.append(
                f"column {named([name])}, rows with another value: {rows}: declare it as {way_out}"
            )
    if told:
        LOG.warning(
            "duckdb.whole_numbers.rounded stream=%s %s.%s DuckDB has a type for whole numbers of "
            "both signs, or of 2**63 and more, that a Parquet file does not have. They land as "
            "DOUBLE, which does not hold every one above 2**53. From FLUID 0.8 on they land as "
            "BIGINT, and a value that does not fit stops the run.",
            stream.name,
            "; ".join(told),
            stream.declares_nothing,
        )
