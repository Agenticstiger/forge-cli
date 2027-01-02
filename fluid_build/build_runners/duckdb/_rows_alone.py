# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where an incremental load goes on when its place holds rows and no position is kept for them.

That is so after a full refresh, and on a machine that did not keep the folder ``.fluid``. The run
would read the whole source and add every row a second time, with success. From FLUID 0.8 on it
goes on after the greatest value of the ``cursor_field`` in the place. dbt asks its table the same
question, ``select max(updated_at) from {{ this }}``
(https://docs.getdbt.com/docs/build/incremental-models).

The value counts only where the column has the same order in the source and in the place. Where it
does not, the run stops before it writes: to add rows a second time has to be somebody's choice.

Rows can share the greatest value, and some of them can be missing in the place. Nobody can tell
which, so none of them is loaded, as in every incremental load, and the run says how many.
"""

from __future__ import annotations

import contextlib
import glob
import logging
import os
from pathlib import Path
from typing import Any, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from fluid_build.api.state import Cursor

from .._acquisition_common import utc_now_iso

LOG = logging.getLogger("fluid.acquire.duckdb")

_WHOLE = frozenset(
    f"{sign}{width}"
    for sign in ("", "U")
    for width in ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT")
)
#: Both are kept as the text of an instant in UTC.
_INSTANT = frozenset({"TIMESTAMP", "TIMESTAMP WITH TIME ZONE"})
#: BigQuery's names for the types a cursor can have there.
_OF_BIGQUERY = {
    "INTEGER": "BIGINT",
    "INT64": "BIGINT",
    "FLOAT": "DOUBLE",
    "FLOAT64": "DOUBLE",
    "STRING": "VARCHAR",
    "DATETIME": "TIMESTAMP",
    "TIMESTAMP": "TIMESTAMP WITH TIME ZONE",
}


class Greatest(NamedTuple):
    """The greatest cursor value in a place, its type there, and how many rows have it."""

    value: Any
    type: str
    rows: int


class NoOrder(Exception):
    """Why the greatest value in the place does not say where the run goes on."""


# ── the place, on every date ─────────────────────────────────────────────


def files_on_any_date(ctx: Any, path: str) -> List[str]:
    """``path``, or the files that are there at the same place on any date, where its name has one
    (:func:`.._position.undated`). Raises when a bucket cannot be listed."""
    from .._position import any_date, undated
    from . import runner

    if any_date(path) == path or runner._partition_columns(ctx):
        return [path]
    if not runner._is_remote_uri(path):
        found = glob.glob(any_date(glob.escape(path)))
    else:
        con = runner._connect_for_destination(ctx)
        try:
            found = runner._list_files(ctx, con, any_date(path))
        finally:
            con.close()
        if any_date(path) in found:
            raise LookupError("the connection takes * as it is")
    return sorted(file for file in found if undated(file) == undated(path))


def holds_rows(ctx: Any, path: str, sink_format: str) -> Optional[bool]:
    """Whether the place of ``path`` holds rows, on any date. ``None`` when a look at it fails."""
    from . import runner

    own = runner._place_has_rows(ctx, path, sink_format)
    if own is not False:
        return own
    try:
        return any(file != path for file in files_on_any_date(ctx, path))
    except Exception as exc:  # noqa: BLE001 - what cannot be looked at is not known to be empty
        LOG.info("duckdb.position.place_not_read err=%s", type(exc).__name__)
        return None


@contextlib.contextmanager
def _rows_in(ctx: Any, path: str, sink_format: str, *, late: bool) -> Iterator[Tuple[Any, str]]:
    """A connection and what it reads the rows of the place of ``path`` from: on any date, and with
    ``late`` also from the file of late rows beside each."""
    from fluid_build.providers._sql_safety import quote_ansi_string_literal

    from . import runner

    reader = runner._SINK_READERS[sink_format]
    files = files_on_any_date(ctx, path)
    if late:
        beside = [runner._late_file_path(file) for file in files]
        files += [file for file in beside if os.path.isfile(file)]
    con = runner._connect_for_destination(ctx, also=files)
    try:
        if len(files) == 1:
            rows = runner._landed_relation_of(
                ctx, con, files[0], reader, runner._partition_columns(ctx)
            )
        else:
            names = ", ".join(quote_ansi_string_literal(file) for file in files)
            rows = f"{reader}([{names}], union_by_name = true)"
        yield con, rows
    finally:
        con.close()


def count_rows(ctx: Any, path: str, sink_format: str) -> Optional[int]:
    """How many rows the place of ``path`` holds, on any date. ``None`` for a bucket, where the
    answer would read every file, and when a look at it fails."""
    from . import runner

    if runner._is_remote_uri(path):
        return None
    try:
        # Another build can split off late rows, whatever this one does.
        with _rows_in(ctx, path, sink_format, late=True) as (con, rows):
            return int(con.execute(f"SELECT count(*) FROM {rows}").fetchall()[0][0])
    except Exception as exc:  # noqa: BLE001 - what cannot be looked at is not counted
        LOG.info("duckdb.position.place_not_read err=%s", type(exc).__name__)
        return None


# ── the greatest value there ─────────────────────────────────────────────


def _greatest_in_files(ctx: Any, stream: str, field: str) -> Optional[Greatest]:
    from . import runner

    sink_format = (ctx.sink.format or "parquet").lower()
    path = runner._resolve_destination_path(ctx, stream, sink_format, Path(ctx.workdir) / "out")
    late = runner._late_split_plan(ctx) is not None
    with _rows_in(ctx, path, sink_format, late=late) as (con, rows):
        columns = con.execute(f"DESCRIBE SELECT * FROM {rows}").fetchall()
        types = {str(column[0]).lower(): str(column[1]).upper() for column in columns}
        if field.lower() not in types:
            if runner._holds_no_row(con, rows):
                return None
            raise NoOrder(f"the rows there have no column '{field}'")
        named, numbers = runner._as_a_name(field), "0"
        if types[field.lower()] == "VARCHAR":
            numbers = f"count_if(regexp_full_match(trim({named}), '[+-]?[0-9]+([.,][0-9]+)?'))"
        top, count, as_numbers = con.execute(
            f"SELECT arg_max({named}, {named}), count(*), {numbers} FROM {rows}"
        ).fetchall()[0]
        if not count:
            return None
        _refuse_text_of_numbers(as_numbers)
        shared = con.execute(
            f"SELECT count(*) FROM {rows} WHERE {named} = (SELECT arg_max({named}, {named}) "
            f"FROM {rows})"
        ).fetchall()[0][0]
    return Greatest(top, types[field.lower()], int(shared))


def _refuse_text_of_numbers(count: Any) -> None:
    if count:
        raise NoOrder("it is text that holds numbers, and as text 10 comes before 9")


def _greatest(ctx: Any, stream: str, field: str) -> Optional[Greatest]:
    """``None`` when the place turns out to hold no row."""
    from . import runner

    target = runner._bigquery_target(ctx)
    if target is None:
        found = _greatest_in_files(ctx, stream, field)
    else:
        from .._bigquery_load import greatest_value

        asked = greatest_value(target, field)
        if asked is None:
            raise NoOrder(f"the table has no column '{field}'")
        value, kind, shared, as_numbers, count = asked
        _refuse_text_of_numbers(as_numbers)
        found = Greatest(value, _OF_BIGQUERY.get(kind, kind), shared) if count else None
    if found is not None and found.value is None:
        raise NoOrder("it is empty in every row there")
    return found


# ── what the run does ────────────────────────────────────────────────────


def _same_order(source: Optional[str], there: str) -> bool:
    """Whether two columns hold the same values in the same order: one type, or two widths of a
    whole number. A double in the place can be a rounded decimal of the source."""
    return source == there or any({source, there} <= family for family in (_WHOLE, _INSTANT))


def _take_position(con: Any, ctx: Any, stream: str, refreshed: bool) -> None:
    """Let ``stream`` go on after the greatest value in its place, whose rows are those of a full
    refresh if ``refreshed``. Raises :class:`NoOrder` where that value says nothing."""
    from fluid_build.providers._sql_safety import validate_ident

    from . import runner

    if not ctx.source.cursor_field:
        return  # the run refuses it by itself
    field = validate_ident(ctx.source.cursor_field)
    try:
        found = _greatest(ctx, stream, field)
    except NoOrder:
        raise
    except Exception as exc:  # noqa: BLE001 - the engine's text can hold a value or a credential
        raise NoOrder(f"the place cannot be read ({type(exc).__name__})") from None
    if found is None:
        return
    source = runner._select_for_stream(con, ctx, stream)
    named = runner._as_a_name(field)
    kind = runner._cursor_column_type(con, source, named)
    if not _same_order(kind, found.type):
        raise NoOrder(f"it is {found.type} there and {kind or 'of no known type'} in the source")
    value = runner._canonical_cursor_text(found.value)
    same = runner._cursor_comparison(named, value, kind, "=")
    shared = con.execute(f"SELECT count(*) FROM ({source}) WHERE {same}").fetchall()[0][0]
    position = Cursor(stream=stream, value=value, updated_at=utc_now_iso())
    ctx.state_store.go_on_after(ctx.product_id, ctx.build_id, position)
    file = ctx.state_store.position_file(ctx.product_id, ctx.build_id, stream)
    LOG.log(
        # Only a full refresh is known to have brought every row that the source had.
        logging.INFO if refreshed else logging.WARNING,
        "acquisition.position.from_the_place stream=%s: the place holds rows, and no position is "
        "kept for them, so this run goes on after the greatest %s there. A row with a lower value "
        "that is missing there stays missing. To have every row once, empty the place, delete the "
        "file %s beside the contract and run again. Keep the folder .fluid from one run to the "
        "next, and no run has to look.",
        stream,
        field,
        file,
    )
    if shared > found.rows:
        LOG.warning(
            "acquisition.position.shared_value stream=%s: the source has %d rows with the greatest "
            "%s of the place, and the place has %d. Which of them are new cannot be told, so none "
            "of them is loaded. To have each row once, empty the place, delete the file %s beside "
            "the contract and run again.",
            stream,
            shared,
            field,
            found.rows,
            file,
        )


def take_positions(
    con: Any, ctx: Any, streams: Sequence[str], refreshed: Sequence[str] = ()
) -> str:
    """Let each of ``streams``, whose places hold rows without a position, go on after them. Those
    of ``refreshed`` hold the rows of a full refresh. Returns why one of them cannot, else ``""``.
    Nothing has been written then."""
    for stream in streams:
        try:
            _take_position(con, ctx, stream, stream in refreshed)
        except NoOrder as why:
            return (
                f"position: the place of stream '{stream}' holds rows, and no position is kept for "
                f"them. This run would add every row again, and the greatest "
                f"{ctx.source.cursor_field} there does not say where to go on: {why}. Bring back "
                "the folder .fluid that the last run wrote, or empty the place: then this run "
                "loads every row once."
            )
    return ""
