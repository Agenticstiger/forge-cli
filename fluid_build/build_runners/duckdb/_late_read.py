# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The read of a stream in a run, with what comes late in its files (:mod:`._late_values`).

:func:`first_read` is before the declared types are, as the reader is handed both together, and
:func:`whole_read` after them. Each answer is kept for the run: the schema gate, the masking check
and the load ask for the same stream, and each look reads the files, or fetches a URL, again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

from fluid_build._schema_versions import from_08_on
from fluid_build.api.source import AcquisitionMode
from fluid_build.providers._duckdb_compat import (
    json_read,
    names_several_files,
    reads_every_record,
)

from . import _declared_types, _late_csv
from ._declared_types import DeclaredValueError, MapType, describe
from ._late_csv import LookFailedError, csv_as_written, ends_early, types_of, with_types
from ._late_values import (
    JSON_ENDS,
    Around,
    Found,
    Late,
    Table,
    Why,
    beside,
    late_in_csv,
    late_in_files,
    late_in_json,
    more_in_json,
    named,
    told,
    without_parts,
)
from ._spellings import names_of, other_spellings, told_by, without_keys

LOG = logging.getLogger(__name__)

_FIRST, _WHOLE, _LEFT = "late_first_reads", "late_whole_reads", "late_values_left"
_FAILED, _TOLD = "late_looks_failed", "late_values_told"
_OTHERS, _NAMES = "late_other_spellings", "names_in_the_source"
_HELD = "late_values_held_back"
_T = TypeVar("_T")


@dataclass(frozen=True)
class Stream:
    """A stream of a run, and what its columns are in besides the files."""

    con: Any
    ctx: Any
    name: str
    reader: str
    expose: Optional[Mapping[str, Any]]
    map_type: MapType
    cursor: str  # lower-cased
    watched: AbstractSet[str]  # lower-cased: a cursor, a mask, a partition or a check is on it
    hidden: AbstractSet[str]  # lower-cased: the contract masks or restricts it
    plain: Callable[[], str]  # its select with the options of the contract and nothing else
    table: Callable[[], Table]  # the one that an incremental load adds rows to

    @property
    def newer(self) -> bool:
        return from_08_on(self.ctx.contract.get("fluidVersion"))

    @property
    def adds(self) -> bool:
        return self.ctx.source.mode is not AcquisitionMode.FULL_REFRESH

    @property
    def declares_nothing(self) -> str:
        """What the advice to declare a column needs besides: under ``evolve_all`` no contract
        before FLUID 0.8 is read as it declares."""
        if self.newer or not _declared_types.lands_as_read(self.expose):
            return ""
        return " Set schemaPolicy to evolve_safe too: evolve_all reads no column as declared."

    def describe(self, select_sql: str) -> List[Any]:
        return describe(self.con, self.ctx, select_sql)

    def of_its_table(self, select_sql: str) -> Tuple[str, str, str]:
        """What an answer about ``select_sql`` is kept for. Two streams can read one address, and an
        incremental load asks each of their tables."""
        return self.ctx.run_id, self.name if self.adds else "", select_sql

    def kept(self, what: str) -> Dict[Any, Any]:
        """What the run keeps of each stream under the name ``what``."""
        found: Dict[Any, Any] = self.ctx.extras.setdefault(what, {})
        return found

    def once(self, what: str, of: Tuple[str, ...], make: Callable[[], str]) -> str:
        """The select that ``make`` gives, or what it raises, which holds for the run: the schema
        gate, the masking check and the load ask for the same one."""
        kept: Dict[Any, Union[str, DeclaredValueError]] = self.kept(what)
        key = (self.ctx.run_id, self.name, *of)
        if key not in kept:
            try:
                kept[key] = make()
            except DeclaredValueError as exc:
                kept[key] = exc
        found = kept[key]
        if isinstance(found, DeclaredValueError):
            raise DeclaredValueError(str(found))
        return found

    def others(self, names: Sequence[str]) -> List[str]:
        """Those of ``names``, the columns of a read of it, that are another spelling of a column
        that the contract masks or restricts (:mod:`._spellings`). The source is asked once."""

        def told(names: Sequence[str], asked: Sequence[str]) -> Mapping[str, AbstractSet[str]]:
            kept = self.kept(_NAMES)
            key = (self.ctx.run_id, self.name, *names)
            if key not in kept:
                select_sql = self.plain()
                if self.reader == "csv":
                    select_sql = files_with_a_byte(self, select_sql) or select_sql
                said = told_by(self.con, self.reader, select_sql)(names, asked)
                folders = self.folders() if self.reader == "json" else frozenset()
                # DuckDB 1.5 gives a number to the name of a folder that a key has already.
                kept[key] = {
                    name: keys or folders.intersection(text.lower() for text in names_of(name))
                    for name, keys in said.items()
                }
            found: Mapping[str, AbstractSet[str]] = kept[key]
            return found

        return other_spellings(names, self.hidden, told)

    def folders(self) -> FrozenSet[str]:
        """The columns, lower-cased, that the folders of its files name."""
        return frozenset(_declared_types.folder_keys(self.con, self.ctx, self.name, self.reader))

    def without_ruled_keys(self, select_sql: str, types: Mapping[str, str]) -> str:
        """``select_sql``, a read of it with the columns ``types``, without the keys that the
        contract masks or restricts where each record lands as a whole in a column ``json`` that
        has no rule."""
        if (
            self.reader != "json"
            or "json" not in types
            or "json" in self.hidden
            or not _declared_types.is_one_column(self.con, self.ctx, self.plain())
        ):
            return select_sql

        def look() -> str:
            sql = twice(lambda: without_keys(self.con, select_sql, types["json"], self.hidden))
            if sql is None:
                raise DeclaredValueError(
                    "a record that is no object, such as a list, holds a key that the contract "
                    "masks or restricts, and lands in a column 'json' without a rule. Nothing of "
                    f"stream '{self.name}' was written and its position did not move. Write each "
                    "record as an object."
                )
            if sql != select_sql:
                LOG.warning(
                    "duckdb.json.keys_left_out stream=%s: a record lands in one column 'json', "
                    "without the keys that the contract masks or restricts.",
                    self.name,
                )
            return sql

        return self.once("ruled_keys", (select_sql,), look)


def twice(look: Callable[[], _T]) -> _T:
    """What ``look`` gives, which is asked once more where it fails: an address can fail once. The
    second answer holds for the run. With a third one, the load could land what the schema gate,
    which goes on without a look that fails, has not seen."""
    try:
        return look()
    except DeclaredValueError:
        raise
    except Exception:  # noqa: BLE001 - the second time it is told
        return look()


def files_with_a_byte(stream: Stream, select_sql: str) -> Optional[str]:
    """:func:`._late_csv.files_with_a_byte`, which a run asks once. Where the contract declares no
    column, DuckDB ends at such a file only if it is the first one, and each folder counts for the
    type of its column."""
    kept = stream.kept("csv_files_with_a_byte")
    key = (stream.ctx.run_id, select_sql)
    if key not in kept:
        declared = _declared_types.declared_ducks(stream.expose, stream.map_type)
        asked = " LIMIT 10" if declared else " LIMIT 1"
        try:
            kept[key] = _late_csv.files_with_a_byte(stream.con, select_sql, asked)
        except Exception:  # noqa: BLE001 - the read itself says why
            return select_sql
    found: Optional[str] = kept[key]
    return found


def first_read(stream: Stream, select_sql: str) -> str:
    """``select_sql``, the read of a CSV or JSON file, with what its first rows do not say: the
    quotes of a CSV file and the numbers of its columns, and the fields of every JSON record where
    no column of the first ones changes."""
    kept = stream.kept(_FIRST)
    key = stream.of_its_table(select_sql)
    if key not in kept:
        as_it_is = {"csv": _csv_as_written, "json": _json_as_a_whole}[stream.reader]

        def look() -> Tuple[str, Dict[str, Why]]:
            stream.describe(select_sql)
            return as_it_is(stream, select_sql)

        try:
            sql, left = twice(look)
        except Exception as exc:  # noqa: BLE001 - whole_read says so, or the source cannot be read
            sql, left = select_sql, {}
            stream.kept(_FAILED)[key] = exc
        kept[key] = sql
        stream.kept(_LEFT)[stream.of_its_table(sql)] = left
    return str(kept[key])


def _json_as_a_whole(stream: Stream, select_sql: str) -> Tuple[str, Dict[str, Why]]:
    """The read of every record, where it only has more than ``select_sql``."""
    select_sql = _declared_types.columns_of_records(
        stream.con, stream.ctx, stream.name, select_sql, stream.expose
    )
    sql = select_sql
    left: Dict[str, Why] = {}
    held: Dict[str, str] = {}
    if not stream.adds:
        sql = json_read(stream.con, select_sql, stream.describe, tells=False)
    if sql == select_sql:
        sql, left, held = more_in_json(stream.con, select_sql, stream.describe, _around(stream))
    if sql != select_sql:
        had = types_of(stream.describe(select_sql))
        now = types_of(stream.describe(sql))
        others = stream.others(list(now))
        more = [name for name, said in now.items() if had.get(name) != said]
        _say_taken(stream, [name for name in more if name not in others and name not in held])
    stream.kept(_HELD)[stream.of_its_table(sql)] = held
    return sql, left


def _csv_as_written(stream: Stream, select_sql: str) -> Tuple[str, Dict[str, Why]]:
    con, ctx = stream.con, stream.ctx
    select_sql = _with_every_row(stream, select_sql)
    declared = _declared_types.declared_ducks(stream.expose, stream.map_type)
    numbers = frozenset(name for name, duck in declared.items() if _declared_types.is_number(duck))
    folders = _declared_types.folder_keys(con, ctx, stream.name, "csv")
    times: Dict[str, str] = {}
    if stream.newer:
        times = _declared_types.times_as_declared(
            stream.describe(select_sql), stream.expose, stream.map_type
        )
    # Each other declared column is judged where it is read as declared.
    judged = declared.keys() - {name.lower() for name in times}
    select_sql, found = csv_as_written(
        con,
        select_sql,
        stream.describe,
        frozenset(judged if stream.newer else ()),
        frozenset((*folders, *_file_names(ctx))),
        times,
    )
    late = late_in_csv(found, _around(stream), numbers)
    if not late.taken:
        return select_sql, late.left
    sql = with_types(select_sql, late.taken)
    if names_several_files(con, select_sql):
        stream.describe(sql)  # raises where a file does not have a column that gets a type
    # What a DESCRIBE of it would say: it is not asked, as that fetches a URL once more.
    _declared_types.described_as(ctx, sql, stream.describe(select_sql), late.taken)
    return sql, late.left


def _with_every_row(stream: Stream, select_sql: str) -> str:
    """The read of several CSV files of which the first one has lines before its header. Where
    DuckDB leaves out as many of a file that has none, each file is read with its own lines from
    FLUID 0.8 on, and before that a warning names the files."""
    con = stream.con
    lines = _late_csv.lines_before_the_header(con, select_sql)
    if not lines:
        return select_sql
    try:
        rows = twice(lambda: _late_csv.rows_of(con, select_sql))
    except Exception:  # noqa: BLE001 - the run's own read says why
        return select_sql
    with_a_byte = _late_csv.files_with_a_byte(con, select_sql, "") or select_sql
    by_name = _late_csv.by_name(con, with_a_byte)[0]
    if rows >= _late_csv.rows_of(con, by_name):
        return select_sql
    files = _late_csv.files_without_such_lines(con, with_a_byte)
    if not files:
        return select_sql
    what = (
        f"file {named(files)}: {lines} line(s) at the start are left out, as in the first "
        "file, which has them before its header. Here they are the header and rows."
    )
    way_out = "Take them out of the first file, or write as many in each file."
    if not stream.newer:
        LOG.warning(
            "duckdb.csv.lines_left_out stream=%s %s %s From FLUID 0.8 on each file is read with "
            "its own.",
            stream.name,
            what,
            way_out,
        )
        return select_sql
    first, every = types_of(stream.describe(select_sql)), types_of(stream.describe(by_name))
    # A date that the later file writes otherwise is a text by name.
    dates = [name for name, said in first.items() if said.startswith(("DATE", "TIME"))]
    if all(every.get(name) == first[name] for name in dates):
        return by_name
    raise DeclaredValueError(
        f"{what} Nothing of stream '{stream.name}' was written and its position did not move. "
        "Write as many lines in each file, as the later ones write their dates otherwise."
    )


def _file_names(ctx: Any) -> List[str]:
    """The column that the option ``filename`` adds to a CSV file, lower-cased."""
    options = ctx.source.reader.options if ctx.source.reader else {}
    given = {str(key).lower(): value for key, value in dict(options).items()}.get("filename")
    return [] if not given else ["filename" if given is True else str(given).lower()]


def whole_read(stream: Stream, select_sql: str, read_sql: str) -> str:
    """``read_sql``, the read of ``stream`` with its declared types, and beside it what comes late.
    ``select_sql`` is the read without them. Raises from FLUID 0.8 on where something that comes
    late is not taken, or cannot be looked at, and warns before that."""
    return stream.once(
        _WHOLE, (select_sql, read_sql), lambda: _whole_read(stream, select_sql, read_sql)
    )


def _whole_read(stream: Stream, select_sql: str, read_sql: str) -> str:
    stream.describe(select_sql)  # raises where the source cannot be read
    held = stream.kept(_HELD).get(stream.of_its_table(select_sql))
    if held:
        rows = stream.describe(read_sql)
        read_sql, types = without_parts(read_sql, types_of(rows), held)
        kept = [row for row in rows if str(row[0]) in types]
        _declared_types.described_as(stream.ctx, read_sql, kept, types)
    failed = stream.kept(_FAILED).get(stream.of_its_table(select_sql))

    def look() -> Tuple[Found, str]:
        found = _look(stream, select_sql)
        return found, _beside(stream, read_sql, found) if found[2].taken else read_sql

    try:
        if failed is not None:
            raise failed
        found, sql = twice(look)
    except DeclaredValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - its text can hold a value
        if not isinstance(exc, LookFailedError) or _reads_to_its_end(stream, read_sql):
            _not_looked_at(stream, exc)
        return read_sql  # where it ends early, the load itself says why
    # A column that an earlier contract reads as declared lands as that.
    as_declared = _declared_types.read_as_declared(stream.ctx, stream.name)
    of_csv = stream.kept(_LEFT).get(stream.of_its_table(select_sql), {})
    left = {n: why for n, why in of_csv.items() if stream.newer or n not in as_declared}
    left.update(found[2].left)
    stream.kept(_OTHERS)[(stream.ctx.run_id, stream.name)] = list(found[2].others)
    _say_taken(stream, list(found[2].taken))
    stream.kept(_TOLD)[(stream.ctx.run_id, stream.name)] = frozenset(left)
    if left:
        _tell(stream, left)
    return sql


def _reads_to_its_end(stream: Stream, read_sql: str) -> bool:
    """Whether the run gets the last row of ``read_sql``, which is asked with the columns that the
    run takes of it: DuckDB 1.5 ends at a key that the first records do not have only where every
    column of the file is read, and not where a declared type replaces one."""
    try:
        ends_early(stream.con, read_sql, list(types_of(stream.describe(read_sql))))
    except LookFailedError:
        return True
    return False


def has_other_values(stream: Stream, name: str) -> bool:
    """Whether later values of the column ``name`` are of another kind than those that land."""
    return name in stream.kept(_TOLD).get((stream.ctx.run_id, stream.name), ())


def other_spellings_later(ctx: Any, stream: str) -> List[str]:
    """The ``other_spellings`` of a masked or a restricted column that only a later record or file
    of ``stream`` has, which :func:`whole_read` left out."""
    return list(ctx.extras.get(_OTHERS, {}).get((ctx.run_id, stream), ()))


def _say_taken(stream: Stream, names: List[str]) -> None:
    if names:
        LOG.info(
            "duckdb.late_values.taken stream=%s columns %s: they come from later records or files.",
            stream.name,
            named(names),
        )


def _nothing() -> Found:
    return "", {}, Late({}, {})


def _look(stream: Stream, select_sql: str) -> Found:
    """Another read of the same files, and what comes late in it."""
    if stream.reader in ("csv", "parquet"):
        return late_in_files(stream.con, select_sql, stream.describe, _around(stream))
    if stream.reader != "json" or reads_every_record(select_sql):
        return _nothing()
    declared = {n.lower() for n in _declared_types.read_as_declared(stream.ctx, stream.name)}
    return late_in_json(stream.con, select_sql, stream.describe, _around(stream), declared)


def _beside(stream: Stream, read_sql: str, found: Found) -> str:
    """:func:`._late_values.beside`, with each column that the contract declares as declared."""
    con, ctx, name = stream.con, stream.ctx, stream.name
    second_sql, second, late = found
    rows = stream.describe(read_sql)
    first, taken = types_of(rows), dict(late.taken)
    if stream.newer and stream.reader != "parquet":
        expose, map_type = stream.expose, stream.map_type
        new = list(taken)
        second_sql, ducks = _declared_types.typed_columns(
            con, ctx, name, stream.reader, second_sql, new, expose, map_type
        )
        taken.update(ducks)
        second = {**second, **ducks}
        _declared_types.refuse_another_type(
            con, ctx, name, second_sql, expose, map_type, ducks, names=new
        )
    ends = JSON_ENDS if stream.reader == "json" else ()
    sql, types = beside(read_sql, first, second_sql, second, taken, ends)
    _declared_types.described_as(ctx, sql, rows, types)
    return sql


def _around(stream: Stream) -> Around:
    def refused(name: str, said: str) -> bool:
        """From FLUID 0.8 on the gate itself stops the run. An earlier contract landed, and lands."""
        return not stream.newer and _declared_types.gate_refuses(stream.expose, name, said)

    says = _declared_types.declared_ducks(stream.expose, stream.map_type)
    table = stream.table() if stream.adds else None
    declared = frozenset(says if stream.newer else ())
    closed = stream.adds and not stream.newer
    others = stream.others
    return Around(stream.cursor, stream.watched, others, refused, says, declared, closed, table)


def _tell(stream: Stream, left: Mapping[str, Why]) -> None:
    if stream.newer:
        raise DeclaredValueError(
            f"values that come late in the files are not read: {told(left)}. Nothing of stream "
            f"'{stream.name}' was written and its position did not move."
        )
    LOG.warning(
        "duckdb.late_values.left_out stream=%s %s.%s What comes after the first 20,480 rows or "
        "records, the first 32 JSON files, or in later CSV or Parquet files, is rounded, null or "
        "left out there. From FLUID 0.8 on it lands, or the run stops.",
        stream.name,
        told(left),
        stream.declares_nothing,
    )


def _not_looked_at(stream: Stream, exc: Exception) -> None:
    why = type(exc).__name__  # its text can hold a value
    if stream.newer:
        raise DeclaredValueError(
            f"what comes late in the files could not be looked at ({why}), and a value of it could "
            f"be lost. Nothing of stream '{stream.name}' was written and its position did not "
            "move. Run it again. Where it stops again, correct the source: DuckDB has to read "
            "every row and every record of it."
        ) from None
    LOG.warning(
        "duckdb.%s.later_values_not_checked stream=%s err=%s: what comes late in the files may be "
        "rounded, null or left out. From FLUID 0.8 on such a run stops.",
        stream.reader,
        stream.name,
        why,
    )
