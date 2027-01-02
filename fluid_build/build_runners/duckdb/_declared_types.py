# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a DuckDB build reads a CSV or JSON file, an SQLite table, or the ``key=value`` folders of a
file, with: the declared types.

DuckDB guesses the type of a column of a file from a sample, and SQLite's is the table's. From
FLUID 0.8 on every column the expose declares is read as declared. An earlier contract reads as
it did, except where its load stops today: in a run the schema gate refuses, the columns it
refuses are read as declared. A declared type is taken only where it changes no value without a
word; a decimal with more places than declared is rounded, and the run says how many were.

A column that a folder names (``year=2026``) is the text of the folder, also for a Parquet file,
whose other columns have their own types.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from fluid_build._errors import FluidUserError
from fluid_build._schema_versions import from_08_on
from fluid_build.api.schema import EvolutionAction, SchemaColumn, SchemaPolicy
from fluid_build.providers._duckdb_compat import (
    IN_FEW_RECORDS,
    MANY_FIELDS,
    has_no_value,
    names_several_files,
    objects_of,
    reads_every_record,
    shapes,
    types_of_every_record,
)
from fluid_build.providers._duckdb_types import (
    NO_VALUE,
    Tree,
    bare,
    converted,
    parts_of,
    quoted,
    text_of,
    tree_of,
)
from fluid_build.providers._sql_safety import quote_ansi_string_literal
from fluid_build.util.location_scheme import url_scheme

from .._acquisition_common import gate_baseline
from .._masking import masked_column_types
from .._schema_evolution import _same_type_family, diff_columns, resolve
from .._source_format import shown_address, stream_address, stream_format
from ._late_csv import TIMES, holds_more_than, sizes_of, with_folder_types, with_types

LOG = logging.getLogger(__name__)

#: ``{column, lower-cased: (DuckDB type, type as declared)}``.
Declared = Dict[str, Tuple[str, str]]
#: A type of the contract to DuckDB's, as the runner's ``_json_column_type`` reads it.
MapType = Callable[[str, str], str]

_WHOLE = ("INTEGER", "BIGINT", "SMALLINT", "TINYINT")
#: What the CSV reader may take a column of whole numbers for. ``VARCHAR``: a leading zero, a
#: space. ``DOUBLE``: "3.0", or a fraction, which stops the stream.
_MAY_BE_WHOLE = (*_WHOLE, "HUGEINT", "DOUBLE", "VARCHAR")
#: The guesses a temporal type is read over without dropping a time or an offset.
_DROPS_NOTHING = {
    "DATE": ("DATE",),
    "TIME": ("TIME",),
    "TIMESTAMP": ("TIMESTAMP", "DATE"),
    "TIMESTAMPTZ": ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP", "DATE"),
}
#: The text of a date or a time that a cast keeps whole.
_TEMPORAL_TEXT = {
    "DATE": r"^\d{4}-\d{2}-\d{2}$",
    "TIME": r"^\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?$",
    "TIMESTAMP": r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?)?$",
    "TIMESTAMPTZ": (
        r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}(:?\d{2})?)?)?$"
    ),
}
_FRACTION = "TRY_CAST({column} AS DECIMAL(38,18)) % 1 <> 0"
_INEXACT = ("DOUBLE", "FLOAT")
_WIDTHS = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT")
_WHOLE_GUESSED = ("BIGINT", "HUGEINT", "UBIGINT")
#: The text of a date or a time whose order is that of the text, where all are of one length.
_SORTS_AS_TEXT = r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?Z?)?$"
_DECIMAL = re.compile(r"DECIMAL\((\d+),(\d+)\)")
#: The entries of ``ctx.extras`` that keep what a run has read of each stream.
_READS = "declared_type_reads"
_DESCRIBED = "declared_type_describes"


class DeclaredValueError(RuntimeError):
    """A value the declared type would change. The text holds no value."""


#: How a file gets another type. With the position of the last run it would get the newer rows only.
_ANEW = (
    "Move the file aside, and with it the position of this stream, a file under .fluid/runs "
    "beside the contract, and load it again"
)


class DeclaredAppendError(RuntimeError):
    """An append that would change the rows an earlier run wrote."""


@dataclass
class _Read:
    """What one stream of a run is read with."""

    sql: str
    stopped: str = ""
    #: ``{column as the source spells it: (DuckDB type, type as declared)}``.
    as_declared: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    of: str = ""  # the read without the declared types


def reader_of(ctx: Any, stream: str) -> Optional[str]:
    """``csv``, ``json``, ``sqlite`` or ``parquet``, the readers that take declared types. A Parquet
    file takes them for the columns its folders name only."""
    if ctx.source.kind == "sqlite":
        return "sqlite"
    if ctx.source.kind not in ("filesystem", "http"):
        return None
    said = stream_format(ctx.source, stream).lower()
    return {"csv": "csv", "json": "json", "ndjson": "json", "parquet": "parquet"}.get(said)


def describe(con: Any, ctx: Any, select_sql: str) -> List[Any]:
    """``DESCRIBE`` of ``select_sql``, asked once a run: each one reads the file, or fetches the
    URL, again."""
    kept: Dict[Tuple[str, str], List[Any]] = ctx.extras.setdefault(_DESCRIBED, {})
    key = (ctx.run_id, select_sql)
    if key not in kept:
        kept[key] = con.execute(f"DESCRIBE {select_sql}").fetchall()
    return kept[key]


def described_as(ctx: Any, sql: str, rows: Sequence[Any], types: Mapping[str, str]) -> None:
    """Keep what a ``DESCRIBE`` of ``sql`` says, without asking it: ``rows``, those of the read it
    was made of, with the ``types``, and a row for each column that ``rows`` lack."""
    had = {str(row[0]) for row in rows}
    kept: Dict[Tuple[str, str], List[Any]] = ctx.extras.setdefault(_DESCRIBED, {})
    kept[(ctx.run_id, sql)] = [
        *((row[0], types.get(str(row[0]), row[1]), *row[2:]) for row in rows),
        *((name, said, "YES", None, None, None) for name, said in types.items() if name not in had),
    ]


def gate_refuses(expose: Optional[Mapping[str, Any]], name: str, said: str) -> bool:
    """Whether the schema gate refuses a column ``name`` of the type ``said``, or a new one."""
    compared = gate_baseline((expose or {}).get("contract") or {})
    if compared is None:
        return False
    declared, policy = compared
    of_it = [column for column in declared if column.name.lower() == name.lower()]
    was = [SchemaColumn(name=name, type=column.type) for column in of_it[:1]]
    plan = _gate_plan((was, policy), expose or {}, [(name, said)])
    return any(one.action is EvolutionAction.FAIL for one in plan.decisions)


def without_a_record(
    con: Any,
    ctx: Any,
    select_sql: str,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> Optional[str]:
    """:func:`without_a_row`, where ``select_sql``, the read of a JSON source, finds no record:
    DuckDB then has a column ``json``, which is none of the table. ``None`` where it finds one."""
    if "json" not in [str(row[0]) for row in describe(con, ctx, select_sql)]:
        return None
    if con.execute(f"SELECT 1 FROM ({select_sql}) LIMIT 1").fetchall():  # nosec B608
        return None
    return without_a_row(expose, map_type)


def without_a_row(expose: Optional[Mapping[str, Any]], map_type: MapType) -> Optional[str]:
    """The declared columns without a row, ``None`` where the contract declares none."""
    ducks = declared_ducks(expose, map_type)
    columns = [name for name, _said in _columns(expose) if name.lower() in ducks]
    if not columns:
        return None
    listed = (f"CAST(NULL AS {ducks[name.lower()]}) AS {quoted(name)}" for name in columns)
    return f"SELECT {', '.join(listed)}{_NO_ROW}"  # nosec B608


_NO_ROW = " WHERE false"


def is_one_column(con: Any, ctx: Any, select_sql: str) -> bool:
    """Whether ``select_sql``, the plain read of a JSON source, gives each record as a whole in a
    column ``json``: as a map, or as it is where a record is no object. A field can have that name
    too, and then DuckDB finds records."""
    if "json" not in [str(row[0]) for row in describe(con, ctx, select_sql)]:
        return False
    found: Dict[Any, bool] = ctx.extras.setdefault("json_in_one_column", {})
    key = (ctx.run_id, select_sql)
    if key not in found:
        try:
            describe(con, ctx, f"{select_sql[:-1]}, records=true)")
            found[key] = False
        except Exception:  # noqa: BLE001 - it expects records, and there are none
            found[key] = True
    return found[key]


def is_one_map(con: Any, ctx: Any, select_sql: str) -> bool:
    """Whether that column is there, and is a map of each record."""
    types = {str(row[0]): str(row[1]) for row in describe(con, ctx, select_sql)}
    return types.get("json", "").startswith("MAP(") and is_one_column(con, ctx, select_sql)


#: So many keys that the contract does not declare are data, and as columns they need gigabytes.
MANY_KEYS = 200


def columns_of_records(
    con: Any, ctx: Any, stream: str, select_sql: str, expose: Optional[Mapping[str, Any]]
) -> str:
    """``select_sql``, the read of a JSON source, with a column for each key of its records where a
    contract from FLUID 0.8 on declares columns, and DuckDB makes one map of a record, as it has
    more than 200 keys, or as each of them is in few records. Raises where more than
    :data:`MANY_KEYS` are not declared. In any other contract the map lands, and a warning says so,
    but where a column ``json`` is declared."""
    declared = {name.lower() for name, _said in _columns(expose)}
    if "json" in declared or not is_one_map(con, ctx, select_sql):
        return select_sql
    if not declared or not from_08_on(ctx.contract.get("fluidVersion")):
        LOG.warning(
            "duckdb.json.records_as_map stream=%s: a record lands in one column 'json', as a map of "
            "its keys. DuckDB does that with more than 200 keys, and where each of them is in few "
            "records. Put the keys that are data into one object of the record, or, in a full "
            "refresh, declare a column json with the type json. From FLUID 0.8 on, where the "
            "contract declares columns, each key is a column, or the run stops.",
            stream,
        )
        return select_sql
    of_each_key = f"{select_sql[:-1]}{MANY_FIELDS})"
    if is_one_map(con, ctx, of_each_key):  # as each of them is in few records
        of_each_key = f"{select_sql[:-1]}{MANY_FIELDS}{IN_FEW_RECORDS})"
        records = objects_of(select_sql)
        names = f"SELECT unnest(json_keys(json)) AS name FROM ({records})"  # nosec B608
        known = ", ".join(map(quote_ansi_string_literal, declared))
        found = con.execute(
            f"SELECT DISTINCT name FROM ({names}) WHERE lower(name) NOT IN ({known}) "  # nosec B608
            f"LIMIT {MANY_KEYS + 1}"
        )
        others = len(found.fetchall())
    else:
        rows = describe(con, ctx, of_each_key)
        others = sum(str(row[0]).lower() not in declared for row in rows)
    if others <= MANY_KEYS:
        if is_one_map(con, ctx, of_each_key):  # DuckDB 2.0 makes no column of such a key
            raise DeclaredValueError(
                f'a record has a key without a name, "", and more than {MANY_KEYS} others, or '
                f"each of them is in few records. {_kept(stream)} DuckDB reads such records as one "
                "map. Take the key out of the source, or give it a name."
            )
        return of_each_key
    raise DeclaredValueError(
        f"more than {MANY_KEYS} keys of the records are not declared. {_kept(stream)} As columns "
        "they need gigabytes. Put the keys that are data into one object of the record, which the "
        "contract declares as json, and declare the others. Or, in a full refresh, declare one "
        "column json with the type json: each record then lands in it as a map."
    )


def has_no_row(select_sql: str) -> bool:
    """Whether ``select_sql`` is one of :func:`without_a_row`."""
    return select_sql.endswith(_NO_ROW)


def lands_as_read(expose: Optional[Mapping[str, Any]]) -> bool:
    """Whether the contract names ``evolve_all``: a column lands in the type that it is read in."""
    contract = (expose or {}).get("contract") or {}
    return bool(contract.get("schemaPolicy") == SchemaPolicy.EVOLVE_ALL.value)


def declared_ducks(expose: Optional[Mapping[str, Any]], map_type: MapType) -> Dict[str, str]:
    """``{column, lower-cased: DuckDB type}`` of the declared columns that have one."""
    return {name: _spelled(duck) for name, (duck, _said) in _declared(expose, map_type).items()}


def times_as_declared(
    rows: Sequence[Any], expose: Optional[Mapping[str, Any]], map_type: MapType
) -> Dict[str, str]:
    """``{column: type}`` of the declared dates and times in ``rows``, the ``DESCRIBE`` of a CSV
    read, that :func:`_typed_csv` hands over, as the first rows say the same: a later text can hold
    more than that type keeps."""
    declared = _declared(expose, map_type)
    ducks = {str(row[0]): declared.get(str(row[0]).lower(), ("", ""))[0] for row in rows}
    guesses = {str(row[0]): _guess(row) for row in rows}
    return {
        name: _spelled(duck)
        for name, duck in ducks.items()
        if guesses[name] in _DROPS_NOTHING.get(duck, ())
    }


def is_number(duck: str) -> bool:
    return duck in _WHOLE or duck in _INEXACT or duck.startswith("DECIMAL")


def read_as_declared(ctx: Any, stream: str) -> List[str]:
    """The columns of ``stream`` that are read as declared, as the source spells them."""
    read = ctx.extras.get(_READS, {}).get((ctx.run_id, stream))
    return list(read.as_declared) if read else []


def typed_columns(
    con: Any,
    ctx: Any,
    stream: str,
    reader: str,
    select_sql: str,
    names: Sequence[str],
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> Tuple[str, Dict[str, str]]:
    """``select_sql``, another read of ``stream``, with those of ``names`` that the contract declares
    as declared, and their DuckDB types. What does not fit raises, as in the read itself."""
    declared = _declared(expose, map_type)
    asked = {name.lower(): declared[name.lower()] for name in names if name.lower() in declared}
    if not asked:
        return select_sql, {}
    typed = {"csv": _typed_csv, "json": _typed_json}[reader]
    sql, taken = typed(con, ctx, stream, select_sql, asked)
    read: Optional[_Read] = ctx.extras.get(_READS, {}).get((ctx.run_id, stream))
    if read:
        read.as_declared.update(taken)
    return sql, {name: _spelled(duck) for name, (duck, _said) in taken.items()}


def described(ctx: Any, select_sql: str) -> Optional[List[Any]]:
    """What :func:`describe` already has of ``select_sql``, else ``None``."""
    kept: Dict[Tuple[str, str], List[Any]] = ctx.extras.get(_DESCRIBED, {})
    return kept.get((ctx.run_id, select_sql))


def _spelled(duck: str) -> str:
    """``duck`` as ``DESCRIBE`` says it."""
    return "TIMESTAMP WITH TIME ZONE" if duck == "TIMESTAMPTZ" else duck


def _type_of(name: str, said: str, map_type: MapType) -> Optional[str]:
    """The DuckDB type of the declared type ``said``, else ``None``."""
    if said.strip().lower() == "json":
        return "JSON"
    try:
        return map_type(name, said)
    except FluidUserError:
        return None  # no type the runner is sure of: the reader's guess and the gate have it


def _columns(expose: Optional[Mapping[str, Any]]) -> List[Tuple[str, str]]:
    schema = ((expose or {}).get("contract") or {}).get("schema") or []
    return [
        (str(c["name"]), str(c.get("type") or ""))
        for c in schema
        if isinstance(c, Mapping) and c.get("name")
    ]


def names_declared(expose: Optional[Mapping[str, Any]]) -> List[str]:
    return [name for name, _said in _columns(expose)]


def _declared(expose: Optional[Mapping[str, Any]], map_type: MapType) -> Declared:
    """The expose's columns that have a DuckDB type to hand over. A masked column is read as its
    text, which is what gets masked."""
    masked = masked_column_types(expose)
    found: Declared = {}
    for name, said in _columns(expose):
        duck = "VARCHAR" if name.lower() in masked else _type_of(name, said, map_type)
        if duck:
            found[name.lower()] = (duck, said)
    return found


def _guess(row: Sequence[Any]) -> str:
    """The type a row of a ``DESCRIBE`` says. A column without any value is ``JSON``, as DuckDB
    1.5 has it, so that it is read as declared."""
    said = str(row[1])
    return "JSON" if has_no_value(said) else said


def _gate_plan(
    compared: Tuple[List[SchemaColumn], SchemaPolicy],
    expose: Mapping[str, Any],
    rows: Sequence[Any],
) -> Any:
    """What the schema gate decides of a source that DuckDB describes as ``rows``."""
    baseline, policy = compared
    masked = masked_column_types(expose)
    current = [
        SchemaColumn(name=str(r[0]), type=masked.get(str(r[0]).lower(), _guess(r))) for r in rows
    ]
    overrides = (expose.get("contract") or {}).get("evolutionOverrides") or {}
    return resolve(baseline, current, policy, overrides=overrides)


def _refused(
    con: Any,
    ctx: Any,
    select_sql: str,
    first_select: Callable[[], str],
    expose: Optional[Mapping[str, Any]],
) -> List[str]:
    """The columns of ``select_sql`` whose type the schema gate refuses, in a run it refuses
    today; it looks at the first stream. None in a run it passes, nor in one it refuses also for
    a column that is missing or new, which no type repairs."""
    compared = gate_baseline((expose or {}).get("contract") or {})
    if compared is None:
        return []
    try:
        first = _gate_plan(compared, expose or {}, describe(con, ctx, first_select()))
        failed = [d.event for d in first.decisions if d.action is EvolutionAction.FAIL]
        if not failed or not all(event.startswith("type_") for event in failed):
            return []
        plan = _gate_plan(compared, expose or {}, describe(con, ctx, select_sql))
    except Exception:  # noqa: BLE001 - a source that cannot be described is reported by its run
        return []
    return [
        d.column
        for d in plan.decisions
        if d.action is EvolutionAction.FAIL and d.event.startswith("type_")
    ]


def select_as_declared(
    con: Any,
    ctx: Any,
    stream: str,
    select_sql: str,
    first_select: Callable[[], str],
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> str:
    """``select_sql``, the read of ``stream``, with the declared types where they apply.
    ``first_select`` gives the read of the first stream, which the schema gate looks at.

    The answer is kept for the run: the gate, the masking check and the load ask for the same
    stream, and each ``DESCRIBE`` and check reads the file, or fetches the URL, again. Not where the
    stream is then read in another way, as its address could not be looked at before."""
    reader = reader_of(ctx, stream)
    if reader is None:
        return select_sql
    kept: Dict[Tuple[str, str], _Read] = ctx.extras.setdefault(_READS, {})
    key = (ctx.run_id, stream)
    if key not in kept or kept[key].of != select_sql:
        try:
            kept[key] = _decide(
                con, ctx, stream, reader, select_sql, first_select, expose, map_type
            )
        except DeclaredValueError as exc:
            kept[key] = _Read(select_sql, stopped=str(exc))
        kept[key].of = select_sql
    if kept[key].stopped:
        raise DeclaredValueError(kept[key].stopped)
    return kept[key].sql


def _decide(
    con: Any,
    ctx: Any,
    stream: str,
    reader: str,
    select_sql: str,
    first_select: Callable[[], str],
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> _Read:
    declared = _declared(expose, map_type)
    newer = from_08_on(ctx.contract.get("fluidVersion"))
    if not newer:
        refused = _refused(con, ctx, select_sql, first_select, expose)
        # Only what the gate refuses, by the name it compares: every other column keeps its guess.
        declared = {n.lower(): declared[n.lower()] for n in refused if n.lower() in declared}
    keys = folder_keys(con, ctx, stream, reader) if declared else {}
    if reader == "parquet":  # it has its own types: only its folders have none
        declared = {name: declared[name] for name in declared if name in keys}
    read = _Read(select_sql)
    if declared:
        try:
            read.sql, read.as_declared = _typed(
                con, ctx, stream, reader, select_sql, keys, declared
            )
            _refuse_text_cursor(con, ctx, stream, select_sql, read)
        except DeclaredValueError:
            raise
        except Exception:
            if newer:
                raise
            # An earlier contract stopped at the gate here: it still does.
            LOG.debug("duckdb.declared_types.not_read stream=%s", stream)
    if reader != "parquet":
        if not newer:
            _warn_not_as_declared(con, ctx, stream, select_sql, read, expose, map_type)
        elif not _gate_looks(expose) or first_select() != select_sql:
            refuse_another_type(con, ctx, stream, select_sql, expose, map_type, read.as_declared)
    return read


def _gate_looks(expose: Optional[Mapping[str, Any]]) -> bool:
    """Whether the schema gate stops a column of another type, in the first stream."""
    compared = gate_baseline((expose or {}).get("contract") or {})
    return compared is not None and compared[1] is not SchemaPolicy.EVOLVE_ALL


def refuse_another_type(
    con: Any,
    ctx: Any,
    stream: str,
    select_sql: str,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
    taken: Mapping[str, Any],
    names: Optional[Sequence[str]] = None,
) -> None:
    """Stop a stream with a column that cannot be read as declared, such as a date with a word in
    it. The schema gate does so too, but it looks at the first stream only, and ``evolve_all`` lets
    the type change. ``taken``: the columns read as declared, which need no look. A masked column
    lands as the text that its strategy makes."""
    said_of = {name.lower(): said for name, said in _columns(expose) if said}
    masked = masked_column_types(expose)
    for row in describe(con, ctx, select_sql):
        name, guess = str(row[0]), str(row[1])
        said = said_of.get(name.lower())
        if said is None or name in taken or name.lower() in masked or has_no_value(guess):
            continue
        if names is not None and name not in names:
            continue
        duck = _type_of(name, said, map_type)
        if not _is_another_type(said, duck, guess) or _has_no_value(con, select_sql, name, guess):
            continue
        raise DeclaredValueError(
            f"a value that does not fit its declared type: "
            f"{where(con, ctx, stream, select_sql, name, _unlike(name, duck, guess))}, column "
            f"'{name}', declared {said}. {_kept(stream)} {_way_out(duck, guess)}"
        )


def _has_no_value(con: Any, select_sql: str, name: str, guess: str) -> bool:
    """Whether a column of ``guess`` text is empty in every row: DuckDB takes it for one of text."""
    if guess != "VARCHAR":
        return False
    found = con.execute(f"SELECT count({quoted(name)}) FROM ({select_sql})")  # nosec B608
    return not found.fetchall()[0][0]


#: The declared names of a number without a size, which is no DuckDB type of its own.
_A_NUMBER = re.compile(r"(big)?numeric|u?hugeint|dec(imal)?|number|bignum", re.IGNORECASE)
_ONE_OF_NUMBERS = re.compile(
    r"(U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|BIGNUM|DECIMAL\(.*|DOUBLE|FLOAT)\Z"
)


def _is_another_type(said: str, duck: Optional[str], guess: str) -> bool:
    """Whether a column read as ``guess`` is not what ``said`` declares, by the names that the
    schema gate compares."""
    if duck is None:  # only of a number it is known what it is
        return bool(_A_NUMBER.fullmatch(said.strip())) and not _ONE_OF_NUMBERS.match(guess)
    was, now = SchemaColumn(name="c", type=said), SchemaColumn(name="c", type=guess)
    return any(what in ("type_changed", "type_narrowed") for what, *_ in diff_columns([was], [now]))


def _unlike(name: str, duck: Optional[str], guess: str) -> str:
    """Whether a value of ``name``, read as ``guess``, is no ``duck``."""
    column = quoted(name)
    if duck in _TEMPORAL_TEXT and guess in ("VARCHAR", "JSON"):
        return _no_such_time(f"({column} ->> '$')" if guess == "JSON" else column, str(duck))
    if guess == "VARCHAR":
        return f"TRY_CAST({column} AS DOUBLE) IS NULL AND {column} IS NOT NULL"
    return f"{column} IS NOT NULL"


def _way_out(duck: Optional[str], guess: str) -> str:
    if duck == "VARCHAR":  # SQLite has a type of its own there, and no text that is sure
        return f"Declare the column as the source has it, as {guess.lower()}."
    return "Correct the value, or declare a type that holds it (text holds every value)."


def _typed(
    con: Any,
    ctx: Any,
    stream: str,
    reader: str,
    select_sql: str,
    keys: Mapping[str, str],
    declared: Declared,
) -> Tuple[str, Declared]:
    """``select_sql`` with ``declared``, and the columns that are read as declared: the columns the
    folders of ``keys`` name as their text, the others as ``reader`` takes types."""
    base, folders = _folders_as_text(con, ctx, select_sql, keys, declared)
    sql = base
    taken: Declared = {}
    rest = {name: declared[name] for name in declared if name not in keys}
    if rest and reader != "parquet":
        typed = {"csv": _typed_csv, "json": _typed_json, "sqlite": _typed_sqlite}[reader]
        sql, taken = typed(con, ctx, stream, base, rest)
    sql, of_folders = _cast_folders(con, ctx, stream, sql, folders)
    return sql, {**taken, **of_folders}


# ── Folders ──────────────────────────────────────────────────────────────


def _is_pattern(address: str) -> bool:
    """Whether ``address`` may stand for more than one file. The ``?`` of a URL starts its query."""
    if (url_scheme(address) or "").lower() in ("http", "https"):
        return False
    return any(c in address for c in "*?[")


def _keys_of(path: str) -> List[str]:
    """The keys of the ``key=value`` folders of ``path``, as DuckDB takes them."""
    return [
        part.partition("=")[0]
        for part in re.split(r"[/\\]", path)[:-1]
        if part.count("=") == 1 and not part.startswith("=")
    ]


def folder_keys(con: Any, ctx: Any, stream: str, reader: str) -> Dict[str, str]:
    """``{key, lower-cased: as the path spells it}`` of the folders DuckDB adds as columns: those
    every file of ``stream`` has, told by the names of the files alone, with no read of one. Empty
    where the CSV reader options turn the folders off. A key ``hive_types`` names is spelled ``""``:
    the contract has said its type."""
    if reader == "sqlite":
        return {}
    options = dict(ctx.source.reader.options) if reader == "csv" and ctx.source.reader else {}
    asked = options.get("hive_types")
    if str(options.get("hive_partitioning")).lower() in ("false", "0") or isinstance(asked, str):
        return {}
    address = stream_address(ctx.source, stream)
    files = [address]
    if _is_pattern(address):
        try:
            files = [
                str(r[0]) for r in con.execute("SELECT file FROM glob(?)", [address]).fetchall()
            ]
            if reader == "csv" and len({frozenset(_keys_of(file)) for file in files}) > 1:
                # A file without a byte is not read.
                files = [file for file, size in sizes_of(con, files).items() if size]
        except Exception:  # noqa: BLE001 - the read itself reports it
            return {}
    found = {frozenset(_keys_of(file)) for file in files}
    if len(found) != 1:  # files that differ in their folders get no column from any
        return {}
    own = {str(name).lower() for name in asked} if isinstance(asked, Mapping) else set()
    return {key.lower(): "" if key.lower() in own else key for key in found.pop()}


def _folders_as_text(
    con: Any, ctx: Any, select_sql: str, keys: Mapping[str, str], declared: Declared
) -> Tuple[str, Declared]:
    """``select_sql`` with the declared columns that folders name read as the text of the folder,
    and those columns as the source spells them."""
    if not set(keys) & set(declared):
        return select_sql, {}
    rows = describe(con, ctx, select_sql)
    folders = {
        str(r[0]): declared[str(r[0]).lower()]
        for r in rows
        if keys.get(str(r[0]).lower()) and str(r[0]).lower() in declared
    }
    if not folders:
        return select_sql, {}
    base = with_folder_types(select_sql, {keys[name.lower()]: "VARCHAR" for name in folders})
    # What a DESCRIBE of it would say: it is not asked, as that reads the file once more.
    ctx.extras[_DESCRIBED][(ctx.run_id, base)] = [
        (r[0], "VARCHAR", *r[2:]) if str(r[0]) in folders else r for r in rows
    ]
    return base, folders


def _cast_folders(
    con: Any, ctx: Any, stream: str, select_sql: str, folders: Declared
) -> Tuple[str, Declared]:
    """A cast around ``select_sql``, which gives the columns of ``folders`` as text, each value
    judged first; and the columns that are read as declared."""
    taken = {name: cast for name, cast in folders.items() if cast[0] == "VARCHAR"}
    casts = {
        name: ("VARCHAR", duck, said) for name, (duck, said) in folders.items() if duck != "VARCHAR"
    }
    cast = _judge_casts(con, ctx, stream, select_sql, casts, taken, False)
    return _casted(select_sql, cast), taken


def _casted(select_sql: str, cast: Sequence[Tuple[str, str]]) -> str:
    """``select_sql`` with each ``(column, type)`` of ``cast`` cast."""
    if not cast:
        return select_sql
    replaced = ", ".join(
        f"CAST({quoted(name)} AS {duck}) AS " f"{quoted(name)}" for name, duck in cast
    )
    return f"SELECT * REPLACE ({replaced}) FROM ({select_sql})"  # nosec B608


def _refuse_text_cursor(con: Any, ctx: Any, stream: str, select_sql: str, read: _Read) -> None:
    """Stop an incremental load that would compare its cursor as text where the source holds
    numbers, or dates spelled in another order: ``10`` comes before ``9``, and the next load would
    leave rows out without a word."""
    if not ctx.source.cursor_field or not ctx.source.mode.value.startswith("incremental_"):
        return
    for name, (duck, said) in read.as_declared.items():
        if name.lower() != ctx.source.cursor_field.lower() or duck != "VARCHAR":
            continue
        guess = next(str(r[1]) for r in describe(con, ctx, select_sql) if str(r[0]) == name)
        if guess in ("VARCHAR", "JSON"):
            return
        holds, declare = "numbers: as text, 10 comes before 9", "a number type, such as bigint"
        if guess in ("DATE", "TIME") or guess.startswith("TIMESTAMP"):
            column = quoted(name)
            pattern = quote_ansi_string_literal(_SORTS_AS_TEXT)
            other, short, long = con.execute(  # nosec B608
                f"SELECT count_if(NOT regexp_matches({column}, {pattern})), "
                f"min(length({column})), max(length({column})) FROM ({read.sql})"
            ).fetchall()[0]
            if not other and short == long:
                return
            holds, declare = "dates or times that sort otherwise as text", "date or timestamp"
        source = _table(ctx, stream) if ctx.source.kind == "sqlite" else _file(ctx, stream)
        raise DeclaredValueError(
            f"the cursor_field '{name}' is declared {said}, but {source} holds {holds}. A later "
            f"load would leave rows out. {_kept(stream)} Declare '{name}' as {declare}."
        )


def _warn_not_as_declared(
    con: Any,
    ctx: Any,
    stream: str,
    select_sql: str,
    read: _Read,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> None:
    """One warning naming the columns that ``evolve_all`` lands with another type than declared."""
    compared = gate_baseline((expose or {}).get("contract") or {})
    if compared is None or compared[1] is not SchemaPolicy.EVOLVE_ALL:
        return
    rows = described(ctx, select_sql)
    if rows is None:
        if ctx.source.kind != "sqlite" and url_scheme(stream_address(ctx.source, stream)):
            return  # another URL than the gate's: it is not fetched once more for a warning
        try:
            rows = describe(con, ctx, select_sql)
        except Exception:  # noqa: BLE001 - the stream's own run reports it
            return
    said_of = {name.lower(): said for name, said in _columns(expose)}
    masked = masked_column_types(expose)
    other: List[str] = []
    for row in rows:
        name, guess = str(row[0]), str(row[1])
        said = said_of.get(name.lower())
        if said is None or name in read.as_declared or name.lower() in masked:
            continue
        if has_no_value(guess):
            continue
        duck = _type_of(name, said, map_type)
        if duck:
            same = _spelled(duck) == guess
        else:
            same = said.lower() == guess.lower() or _same_type_family(said, guess)
        if not same:
            other.append(f"column '{name}' lands as {guess}, declared {said}")
    if other:
        LOG.warning(
            "duckdb.declared_types.not_as_declared stream=%s: %s. schemaPolicy evolve_all lands "
            "what the source is read as.",
            stream,
            "; ".join(other),
        )


def declared_names(
    ctx: Any, stream: str, rows: Sequence[Any], expose: Optional[Mapping[str, Any]] = None
) -> List[Any]:
    """``rows`` of a ``DESCRIBE`` for the schema gate: a column that was read as declared has the
    declared name of its type. ``int64`` is BIGINT, not another type. So has a column of
    ``expose`` without any value, which has no type of its own."""
    read = ctx.extras.get(_READS, {}).get((ctx.run_id, stream))
    if read is None:
        return list(rows)
    said_of = {name.lower(): said for name, said in _columns(expose) if said}
    named: List[Any] = []
    for row in rows:
        if has_no_value(str(row[1])):
            row = (row[0], said_of.get(str(row[0]).lower(), row[1]), *row[2:])
        duck, said = read.as_declared.get(str(row[0]), ("", ""))
        if duck and str(row[1]) == _spelled(duck) and said.lower() != str(row[1]).lower():
            row = (row[0], said, *row[2:])
        named.append(row)
    return named


# ── CSV ──────────────────────────────────────────────────────────────────


def _typed_csv(
    con: Any, ctx: Any, stream: str, select_sql: str, declared: Declared
) -> Tuple[str, Declared]:
    """A ``read_csv_auto`` call with the declared types handed to the reader."""
    typed: Dict[str, str] = {}
    judged: Declared = {}
    taken: Declared = {}
    # Only names the file has: the reader refuses a type for any other.
    for row in describe(con, ctx, select_sql):
        name, guess = str(row[0]), str(row[1])
        duck, said = declared.get(name.lower(), ("", ""))
        if duck in _WHOLE:
            if guess in _MAY_BE_WHOLE:  # judged: the reader rounds "3.7" to 4 without a word
                judged[name] = (duck, said)
        elif duck in _DROPS_NOTHING:
            if guess in _DROPS_NOTHING[duck]:
                typed[name] = duck
                taken[name] = (duck, said)
            elif guess == "VARCHAR":  # text, or a column with no value at all
                judged[name] = (duck, said)
        elif duck.startswith("DECIMAL") or duck == "JSON":
            judged[name] = (duck, said)
        elif duck in _INEXACT and guess in _WHOLE_GUESSED:
            judged[name] = (duck, said)
        elif duck:
            typed[name] = duck
            taken[name] = (duck, said)
    if judged:
        for name, duck in _judged(con, ctx, stream, select_sql, judged).items():
            typed[name] = duck
            taken[name] = judged[name]
    return (with_types(select_sql, typed) if typed else select_sql), taken


def _judged(con: Any, ctx: Any, stream: str, select_sql: str, judged: Declared) -> Dict[str, str]:
    """The types of ``judged`` to hand over, told by the text of the whole file, not a sample of
    it, in one read. A whole number with a fraction raises; a temporal column the reader takes
    for text is typed only when it holds no other text; the values a decimal rounds are counted."""
    read = with_types(select_sql, dict.fromkeys(judged, "VARCHAR"))
    options = dict(ctx.source.reader.options) if ctx.source.reader else {}
    point = options.get("decimal_separator")
    asked: List[str] = []
    for name, (duck, _said) in judged.items():
        column = quoted(name)
        if duck in _WHOLE:
            asked.append(f"count_if({_FRACTION.format(column=column)})")
        elif duck.startswith("DECIMAL"):
            text = column
            if isinstance(point, str) and point != ".":
                text = f"replace({column}, {quote_ansi_string_literal(point)}, '.')"
            asked.append(f"count_if({_rounded_text(text, duck)})")
        elif duck == "JSON":
            asked.append(f"count_if({column} IS NOT NULL AND NOT json_valid({column}))")
        elif duck in _INEXACT:
            asked.append(f"count_if({_loses_digits(column, duck)})")
        else:
            asked.append(f"count_if({_no_such_time(column, duck)})")
    counts = con.execute(f"SELECT {', '.join(asked)} FROM ({read})").fetchall()[0]  # nosec B608
    typed: Dict[str, str] = {}
    rounded: Dict[str, int] = {}
    for (name, (duck, said)), count in zip(judged.items(), counts, strict=True):
        if duck.startswith("DECIMAL"):
            typed[name] = duck
            if count:
                rounded[name] = count
        elif not count:
            typed[name] = duck
        elif duck in (*_WHOLE, *_INEXACT, "JSON"):
            column = quoted(name)
            bad = f"NOT json_valid({column})"
            what = "a value that is no JSON in a column of JSON"
            if duck in _WHOLE:
                bad = _FRACTION.format(column=column)
                what = "a number with a fraction in a column of whole numbers"
            elif duck in _INEXACT:
                bad = _loses_digits(column, duck)
                what = "a whole number with more digits than its declared type holds"
            raise DeclaredValueError(
                f"{what}: {where(con, ctx, stream, read, name, bad)}, column '{name}', declared "
                f"{said}. {_kept(stream)} Correct the value in the file, or declare a type that "
                "holds it."
            )
    _say_rounded(stream, rounded, judged)
    return typed


def _loses_digits(text: str, duck: str) -> str:
    """Whether the whole number written in ``text`` is another one as a ``duck``: a double holds
    every whole number up to 2**53."""
    whole = f"TRY_CAST({text} AS HUGEINT)"
    return (
        f"(regexp_matches({text}, '^\\s*[+-]?\\d+\\s*$') AND "
        f"TRY_CAST(TRY_CAST({text} AS {duck}) AS HUGEINT) IS DISTINCT FROM {whole})"
    )


def _rounded_text(text: str, duck: str) -> str:
    """Whether the number written in ``text`` has more places than the DECIMAL ``duck`` keeps."""
    scale = int(_DECIMAL.fullmatch(duck)[2])  # type: ignore[index]
    plain = quote_ansi_string_literal(rf"^\s*[+-]?\d*\.\d{{{scale}}}\d*[1-9]\d*\s*$")
    wide = f"TRY_CAST({text} AS DECIMAL(38,{max(scale, 18)}))"
    return (
        f"regexp_matches({text}, {plain}) OR "
        f"(regexp_matches({text}, '[0-9][eE]') AND {wide} <> TRY_CAST({wide} AS {duck}))"
    )


def _say_rounded(stream: str, rounded: Mapping[str, int], judged: Declared) -> None:
    """One line for a stream of which a declared decimal rounded values. No value."""
    if rounded:
        LOG.warning(
            "duckdb.declared_types.rounded stream=%s: %s. The other places are not kept.",
            stream,
            "; ".join(
                f"column '{name}', declared {judged[name][1]}, values rounded: {count}"
                for name, count in rounded.items()
            ),
        )


# ── JSON and SQLite ──────────────────────────────────────────────────────

#: ``{column: (type it is judged as, DuckDB type, type as declared)}``.
Casts = Dict[str, Tuple[str, str, str]]
#: The guesses whose value the text of the same record gives again, in any version of DuckDB.
_TELLS_THE_VALUE = ("BIGINT", "HUGEINT", "UBIGINT", "DOUBLE", "BOOLEAN", "VARCHAR")
_CHANGED = "the file changed while it was read"


def _typed_json(
    con: Any, ctx: Any, stream: str, select_sql: str, declared: Declared
) -> Tuple[str, Declared]:
    """A ``read_json_auto`` call, and beside it the declared columns as their text.

    The reader takes types for all columns together, and a guessed type handed back reads
    otherwise than the guess: a timestamp loses its offset, a key that first comes late is
    dropped. So the read stays as it is, and only the declared columns come from a second read
    of the file, joined row by row; a row of which the two do not hold the same stops the load."""
    guesses = {str(r[0]): _guess(r) for r in describe(con, ctx, select_sql)}
    every = _types_over_all_records(con, ctx, select_sql)
    newer = from_08_on(ctx.contract.get("fluidVersion"))
    casts: Casts = {}
    read_as: Dict[str, str] = {}
    taken: Declared = {}
    for name, guess in guesses.items():
        duck, said = declared.get(name.lower(), ("", ""))
        if not duck or is_a_twin(name, guesses):
            continue
        # The reader makes 1.0 of a later ``true`` in a column of DOUBLE, and ``true`` of a 5. Of a
        # time with a date or an offset it takes the time: an earlier contract is told that.
        changes = ("DOUBLE", "BOOLEAN", "TIME") if newer else ("DOUBLE", "BOOLEAN")
        as_read = duck not in changes or every.get(name) == guess
        if guess == _spelled(duck) and duck not in _WHOLE and as_read:
            taken[name] = (duck, said)
        elif duck not in _DROPS_NOTHING or guess in (*_DROPS_NOTHING[duck], "VARCHAR", "JSON"):
            casts[name] = (guess, duck, said)
            read_as[name] = "JSON" if duck == "JSON" else "VARCHAR"
    if not casts:
        return select_sql, taken
    whole = every
    if names_several_files(con, select_sql) and not reads_every_record(select_sql):
        # The read does not end at a key of a later file (:mod:`._late_values`).
        whole = _types_over_the_first_files(con, ctx, select_sql, guesses)
    if whole.keys() - guesses.keys():
        raise DeclaredValueError(
            f"a key that first comes after the records the columns are read from: "
            f"{_file(ctx, stream)}. {_kept(stream)} Put the key into the first record."
        )
    for name in _held_by_the_guess(ctx, stream, whole, casts):
        _was, duck, said = casts.pop(name)
        taken[name] = (duck, said)
        del read_as[name]
    if not casts:
        return select_sql, taken
    columns = ", ".join(
        f"{quote_ansi_string_literal(name)}: {quote_ansi_string_literal(duck)}"
        for name, duck in read_as.items()
    )
    # A record that is one column has none of its own, and each value would be null.
    records = "" if is_one_column(con, ctx, select_sql) else "records=true, "
    text = f"{select_sql[:-1]}, {records}columns={{{columns}}})"
    # A column a folder names keeps the type DuckDB gives it, whatever is asked for. Those of
    # ``_folders_as_text`` are not here; any other is left as guessed, and the gate has it.
    given = {str(r[0]): str(r[1]) for r in describe(con, ctx, text)}
    casts = {name: cast for name, cast in casts.items() if given.get(name) == read_as[name]}
    cast = _judge_casts(con, ctx, stream, text, casts, taken, True)
    if not cast:
        return select_sql, taken
    replaced = ", ".join(
        _of_the_same_row(name, guesses[name], duck, every.get(name, "")) for name, duck in cast
    )
    joined = f"({select_sql}) AS w POSITIONAL JOIN ({text}) AS t"
    return f"SELECT w.* REPLACE ({replaced}) FROM {joined}", taken  # nosec B608


def _types_over_all_records(con: Any, ctx: Any, select_sql: str) -> Dict[str, str]:
    """``{column: type}`` over every record of every file, in the words in which
    :mod:`._late_values` asks for them, so that it is asked once. Empty where DuckDB does not say:
    that module tells it."""
    first = {str(r[0]): str(r[1]) for r in describe(con, ctx, select_sql)}
    if reads_every_record(select_sql):
        return first
    try:
        found = types_of_every_record(
            select_sql, first, lambda sql: describe(con, ctx, sql), maps=True
        )
    except Exception:  # noqa: BLE001 - its text can hold a value
        return {}
    return found[1] if found else {}


def _types_over_the_first_files(
    con: Any, ctx: Any, select_sql: str, guesses: Mapping[str, str]
) -> Dict[str, str]:
    """``{column: type}`` over every record of the files that DuckDB looks at."""
    types: Dict[str, str] = {}
    for shape in dict.fromkeys(("", shapes(select_sql)[-1])):
        rows = describe(con, ctx, f"{select_sql[:-1]}{shape}, sample_size=-1)")
        types = {str(r[0]): str(r[1]) for r in rows}
        if types.keys() >= guesses.keys():
            break  # else DuckDB made one map of a record whose fields are in few records
    return types


def _held_by_the_guess(ctx: Any, stream: str, whole: Mapping[str, str], casts: Casts) -> List[str]:
    """The columns of ``casts`` whose text is not needed: ``whole``, the DESCRIBE over the whole
    file, says they hold whole numbers only, and the declared type holds the guessed one, so no
    value can change. None of a pattern, of which DuckDB looks at 32 files only."""
    if _is_pattern(stream_address(ctx.source, stream)):
        return []
    return [
        name
        for name, (guess, duck, _said) in casts.items()
        if duck in _WHOLE
        and whole.get(name) == guess
        and guess in _WIDTHS
        and _WIDTHS.index(guess) <= _WIDTHS.index(duck)
    ]


def _of_the_same_row(name: str, guess: str, duck: str, every: str) -> str:
    """The cast of the text ``t`` holds of ``name``, which raises where ``w`` holds another value
    in that row. Of a date only whether there is one: the reader knows more spellings. ``w`` is not
    asked where ``every``, the type over all records, shows a value that is no ``guess``: the
    reader ends at a text after numbers, which a column of text or JSON holds."""
    column = quoted(name)
    cast = f"CAST(t.{column} AS {duck})"
    text = f"(t.{column} ->> '$')" if duck == "JSON" else f"t.{column}"
    numbers = guess in _WHOLE_GUESSED and every in (*_WHOLE_GUESSED, "DOUBLE")
    if guess not in (every, "VARCHAR") and not numbers:
        return f"{cast} AS {column}"
    if guess in _TELLS_THE_VALUE:
        same = f"TRY_CAST({text} AS {guess}) IS NOT DISTINCT FROM w.{column}"
        if guess in _WHOLE_GUESSED:
            # A fraction that comes after whole numbers: the reader makes 0 of 0.5, and a cast 1.
            apart = f"abs(TRY_CAST({text} AS DOUBLE) - CAST(w.{column} AS DOUBLE))"
            same = f"({same} OR regexp_matches({text}, '[.eE]') AND {apart} <= 0.5)"
    elif guess in _DROPS_NOTHING["TIMESTAMPTZ"]:
        same = f"(t.{column} IS NULL) = (w.{column} IS NULL)"
    else:
        return f"{cast} AS {column}"
    stop = f"error({quote_ansi_string_literal(_CHANGED)})"
    return f"CASE WHEN {same} THEN {cast} ELSE {stop} END AS {column}"


def is_a_twin(name: str, names: Mapping[str, str]) -> bool:
    """Whether ``name`` is what DuckDB calls a second key that differs only in case (``A_1``
    beside ``a``): no key of the file, so it cannot be asked for by name."""
    base, _, number = name.rpartition("_")
    return number.isdigit() and any(o != base and o.lower() == base.lower() for o in names)


def _typed_sqlite(
    con: Any, ctx: Any, stream: str, select_sql: str, declared: Declared
) -> Tuple[str, Declared]:
    """A cast around the scan of the table, for the columns that have another type."""
    casts: Casts = {}
    taken: Declared = {}
    for row in describe(con, ctx, select_sql):
        name, guess = str(row[0]), str(row[1])
        duck, said = declared.get(name.lower(), ("", ""))
        if not duck:
            continue
        if guess == _spelled(duck):
            taken[name] = (duck, said)
        elif _can_cast(guess, duck):
            casts[name] = (guess, duck, said)
    cast = _judge_casts(con, ctx, stream, select_sql, casts, taken, False)
    return _casted(select_sql, cast), taken


def _can_cast(guess: str, duck: str) -> bool:
    """Whether DuckDB casts an SQLite column of ``guess`` to ``duck`` at all, and without
    dropping a part of every value. Bytes have no text of their own, and of a date or a time the
    scanner gives its own spelling, not the table's."""
    if duck == "VARCHAR":
        return guess in ("BIGINT", "DOUBLE", "BOOLEAN")
    if duck in _DROPS_NOTHING:
        return guess == "VARCHAR" or guess in _DROPS_NOTHING[duck]
    if duck in ("UUID", "JSON"):
        return guess == "VARCHAR"
    return guess in ("BIGINT", "DOUBLE", "BOOLEAN", "VARCHAR")


def _unfit(column: str, source: str, duck: str) -> str:
    """Whether a value of ``column``, of type ``source``, cannot be a ``duck`` unchanged."""
    if duck == "JSON":
        return f"NOT json_valid({column})"
    unfit = f"(TRY_CAST({column} AS {duck}) IS NULL AND {column} IS NOT NULL)"
    if duck in _WHOLE and source in ("DOUBLE", "VARCHAR"):
        unfit += f" OR {_FRACTION.format(column=column)}"
    if duck in _INEXACT and source in ("BIGINT", "VARCHAR"):
        unfit += f" OR {_loses_digits(f'CAST({column} AS VARCHAR)', duck)}"
    if duck == "BOOLEAN" and source == "VARCHAR":
        unfit += f" OR lower({column}) NOT IN ('true', 'false', '0', '1')"
    elif duck == "BOOLEAN" and source != "BOOLEAN":
        unfit += f" OR {column} NOT IN (0, 1)"
    return unfit


def _no_such_time(text: str, duck: str) -> str:
    """Whether ``text`` is no ``duck`` as it is written: a word, another spelling, 30 February."""
    pattern = quote_ansi_string_literal(_TEMPORAL_TEXT[duck])
    no_value = f"TRY_CAST({text} AS {duck}) IS NULL AND {text} IS NOT NULL"
    return f"(NOT regexp_matches({text}, {pattern}) OR ({no_value}))"


def _too_long(column: str, duck: str) -> str:
    """Whether a double of ``column`` has digits past what it holds exactly, 2**53 in the last
    place ``duck`` keeps: the JSON reader and the SQLite scanner give a number with a fraction as
    one, so the file's digits are already gone."""
    found = _DECIMAL.fullmatch(duck)
    limit = 2**53 / 10 ** (int(found[2]) if found else 0)
    return f"abs(TRY_CAST({column} AS DOUBLE)) >= {limit}"


def _judge_casts(
    con: Any,
    ctx: Any,
    stream: str,
    read: str,
    casts: Casts,
    taken: Declared,
    of_json: bool,
) -> List[Tuple[str, str]]:
    """The columns of ``casts`` to cast, each value judged first, in one read of ``read``: what
    cannot be cast raises, a date or time written another way is left to the gate, the values a
    decimal rounds are counted. ``of_json``: ``read`` gives the text of a JSON file."""
    asked: Dict[str, Tuple[str, str]] = {}  # name -> (unfit, rounded)
    for name, (guess, duck, _said) in casts.items():
        column = quoted(name)
        source = "VARCHAR" if of_json else guess
        newer = from_08_on(ctx.contract.get("fluidVersion"))
        written = duck in _DROPS_NOTHING and guess in ("VARCHAR", "JSON")
        if of_json and duck == "JSON":
            unfit = "false"
        elif written and newer:
            unfit = _no_such_time(column, duck)
        elif written:
            pattern = quote_ansi_string_literal(_TEMPORAL_TEXT[duck])
            unfit = f"NOT regexp_matches({column}, {pattern})"
        else:
            unfit = _unfit(column, source, duck)
            if of_json and guess != "VARCHAR" and duck not in ("DOUBLE", "FLOAT", "BOOLEAN"):
                # Only a number written with a point or an exponent: a whole one keeps its text.
                fraction = f"regexp_matches({column}, '[.eE]')"
                unfit += f" OR {fraction} AND {_too_long(column, duck)}"
                if newer and duck in TIMES:
                    unfit += f" OR {holds_more_than(duck, column)}"
            elif guess == "DOUBLE" and duck.startswith("DECIMAL"):
                unfit += f" OR {_too_long(column, duck)}"
        rounded = "false"
        if duck.startswith("DECIMAL"):
            exact = f"TRY_CAST({column} AS {duck}) <> {column}"
            rounded = _rounded_text(column, duck) if source == "VARCHAR" else exact
        asked[name] = (unfit, rounded)
    if not asked:
        return []
    listed = ", ".join(f"count_if({unfit}), count_if({lost})" for unfit, lost in asked.values())
    counts = con.execute(f"SELECT {listed} FROM ({read})").fetchall()[0]  # nosec B608
    cast: List[Tuple[str, str]] = []
    rounded_counts: Dict[str, int] = {}
    for index, (name, (guess, duck, said)) in enumerate(casts.items()):
        bad, lost = counts[2 * index], counts[2 * index + 1]
        if bad and duck in _DROPS_NOTHING and guess in ("VARCHAR", "JSON"):
            continue  # text that is no date or time as written: the gate has it
        if bad:
            fix = "Correct the value, or declare a type that holds it (text holds every value)."
            if duck == "VARCHAR":
                fix = (
                    "The JSON reader keeps about 15 digits of a number with a point or an exponent: "
                    "write it as text in the file, in quotes."
                )
            raise DeclaredValueError(
                f"a value that does not fit its declared type: "
                f"{where(con, ctx, stream, read, name, asked[name][0])}, column '{name}', "
                f"declared {said}. {_kept(stream)} {fix}"
            )
        cast.append((name, duck))
        taken[name] = (duck, said)
        if lost:
            rounded_counts[name] = lost
    _say_rounded(stream, rounded_counts, taken)
    return cast


def where(con: Any, ctx: Any, stream: str, read: str, name: str, unfit: str) -> str:
    """The file or table and the row of the first value of ``name`` that is ``unfit``. Files
    behind a pattern are counted as one, so no row is named for them."""
    sqlite = ctx.source.kind == "sqlite"
    source = _table(ctx, stream) if sqlite else _file(ctx, stream)
    if not sqlite and any(c in source for c in "*?["):
        return source
    column = quoted(name)
    number = quoted(f"{name} row")  # no name that the column can have
    rows = con.execute(  # nosec B608
        f"SELECT {number} FROM (SELECT row_number() OVER () AS {number}, {column} FROM ({read})) "
        f"WHERE {unfit} LIMIT 1"
    ).fetchall()
    return f"{source}, {'row' if sqlite else 'data row'} {rows[0][0]}" if rows else source


# ── Appends ──────────────────────────────────────────────────────────────


def newly_declared(ctx: Any, stream: str) -> List[str]:
    """The columns of ``stream`` read as declared that an earlier release may have written as
    guessed: all but a CSV file of a contract from 0.8 on, read so before."""
    read = ctx.extras.get(_READS, {}).get((ctx.run_id, stream))
    if read is None or (
        reader_of(ctx, stream) == "csv" and from_08_on(ctx.contract.get("fluidVersion"))
    ):
        return []
    return list(read.as_declared)


def _keeps(old: str, joined: str) -> bool:
    """Whether a file's column of type ``old`` keeps its values as a column of type ``joined``."""
    if old == joined or (old, joined) == ("FLOAT", "DOUBLE"):
        return True
    if old in _WIDTHS and joined in _WIDTHS:
        return _WIDTHS.index(old) < _WIDTHS.index(joined)
    before, after = _DECIMAL.fullmatch(old), _DECIMAL.fullmatch(joined)
    if not before or not after:
        return False
    whole, places = int(before[1]) - int(before[2]), int(before[2])
    return int(after[2]) >= places and int(after[1]) - int(after[2]) >= whole


def kept_as_they_are(
    con: Any, path: str, columns: Mapping[str, str], new: Mapping[str, str]
) -> List[str]:
    """Those of ``columns``, ``{name: declared type}``, of which an append would write an earlier
    value of the JSON output at ``path``, a SQL literal, otherwise: it reads them back by the
    declared type, and writes them in the one that the column gets beside the ``new`` types. A
    contract before FLUID 0.8 lands ``3.7`` where whole numbers are declared, and the next run wrote
    ``4``, and ``8.0`` for ``8``."""
    looked_at = {name: duck for name, duck in columns.items() if duck != "JSON"}
    if not looked_at:
        return []
    asked = []
    for name, duck in looked_at.items():
        column = quoted(name)
        value = f"TRY_CAST(({column} ->> '$') AS {duck})"
        beside = _joined_type(con, duck, new.get(name, duck)) or duck
        as_it_is = f"CAST({column} AS VARCHAR)"
        other = f"CAST(to_json(CAST({value} AS {beside})) AS VARCHAR) <> {as_it_is}"
        if is_number(duck):  # a number that is a text there gets its declared type, as ever
            other += f" AND {as_it_is} NOT LIKE '\"%'"
        asked.append(f"count_if(({column} ->> '$') IS NOT NULL AND ({value} IS NULL OR {other}))")
    as_json = ", ".join(f"{quote_ansi_string_literal(name)}: 'JSON'" for name in looked_at)
    read = f"read_json({path}, format = 'newline_delimited', columns = {{{as_json}}})"
    try:
        counts = con.execute(f"SELECT {', '.join(asked)} FROM {read}").fetchall()[0]  # nosec B608
    except Exception:  # noqa: BLE001 - an empty or a broken file: its own read decides
        return []
    return [name for name, count in zip(looked_at, counts, strict=True) if count]


def _joined_type(con: Any, was: str, now: str) -> str:
    """The type of a column with values of both types, ``""`` where DuckDB cannot join them."""
    both = f"SELECT CAST(NULL AS {was}) AS c UNION ALL SELECT CAST(NULL AS {now}) AS c"
    try:
        return str(con.execute(f"DESCRIBE {both}").fetchall()[0][1])  # nosec B608
    except Exception:  # noqa: BLE001 - asked only whether it raises
        return ""


def structures(con: Any, select_sql: str, names: Sequence[str]) -> Dict[str, Any]:
    """What DuckDB says of the values of the columns ``names``, as JSON has them: ``"NULL"`` for a
    part in which ``select_sql`` has no value, such as the elements of empty lists."""
    if not names:
        return {}
    listed = ", ".join(f"json_group_structure(to_json({quoted(name)}))" for name in names)
    (found,) = con.execute(f"SELECT {listed} FROM ({select_sql})").fetchall()  # nosec B608
    return {n: json.loads(said) if said else "NULL" for n, said in zip(names, found, strict=True)}


def beside_json(
    con: Any, old_sql: str, new_sql: str, declared: Sequence[str], newer: bool = True
) -> Tuple[str, str]:
    """``old_sql``, the rows of a Parquet file, and ``new_sql``, those that are added, with one type
    for a column that one of them has as JSON, or for a part of it.

    JSON holds every kind of value, so what the file has as JSON stays it, also where it has no
    value yet, and each new value is written as JSON. New rows without a value get the type of the
    file. A column of ``declared`` has a type of its own, and a file without a value of it takes
    that one.

    Without ``newer``, for a contract before FLUID 0.8, this is only for a column at which the plain
    ``UNION ALL`` ends: each other one gets the type that it always got."""
    old = {str(r[0]): str(r[1]) for r in con.execute(f"DESCRIBE {old_sql}").fetchall()}
    new = {str(r[0]): str(r[1]) for r in con.execute(f"DESCRIBE {new_sql}").fetchall()}
    called = {name.lower(): name for name in new}
    both = {
        name: called[name.lower()]
        for name, was in old.items()
        if name.lower() in called and was != new[called[name.lower()]]
        if "JSON" in was + new[called[name.lower()]] and not has_no_value(was)
        if not has_no_value(new[called[name.lower()]])
    }
    if not newer:
        joined = {name: _joined_type(con, old[name], new[there]) for name, there in both.items()}
        ends = {name for name, said in joined.items() if not said}
        ends.update(_ending_casts(con, old_sql, {n: joined[n] for n in both if n not in ends}))
        rows = {there: joined[name] for name, there in both.items() if name not in ends}
        ended = set(_ending_casts(con, new_sql, rows))
        both = {name: there for name, there in both.items() if name in ends or there in ended}
    held = structures(con, old_sql, list(both))
    added = structures(con, new_sql, list(both.values()))
    own = {name.lower() for name in declared}
    of_file, of_rows = [], []
    for name, there in both.items():
        was, now, is_own = tree_of(old[name]), tree_of(new[there]), name.lower() in own
        in_file, in_rows = _beside(was, now, held[name], added[there], is_own)
        if in_file != was:
            of_file.append(f"{converted(quoted(name), was, in_file)} AS {quoted(name)}")
        if in_rows != now and (not is_own or added[there] == "NULL"):
            of_rows.append(f"{converted(quoted(there), now, in_rows)} AS {quoted(there)}")
    if of_file:
        old_sql = f"SELECT * REPLACE ({', '.join(of_file)}) FROM ({old_sql})"  # nosec B608
    if of_rows:
        new_sql = f"SELECT * REPLACE ({', '.join(of_rows)}) FROM ({new_sql})"  # nosec B608
    return old_sql, new_sql


def _ending_casts(con: Any, select_sql: str, types: Mapping[str, str]) -> List[str]:
    """The columns of ``types`` at which a cast of ``select_sql`` to their type ends."""

    def ends(names: Sequence[str]) -> bool:
        listed = ", ".join(f"max(hash(CAST({quoted(n)} AS {types[n]})))" for n in names)
        try:
            con.execute(f"SELECT {listed} FROM ({select_sql})").fetchall()  # nosec B608
        except Exception:  # noqa: BLE001 - its text can hold a value
            return True
        return False

    return [name for name in types if ends([name])] if types and ends(list(types)) else []


def _beside(was: Tree, now: Tree, held: Any, added: Any, own: bool) -> Tuple[Tree, Tree]:
    """The types that a column gets in the file, which has it as ``was``, and in the new rows, which
    have it as ``now``. ``held`` and ``added`` are what :func:`structures` says of both, and an
    ``own`` column is read as declared."""
    if held == "NULL" and (own or was != "JSON"):
        return now, now
    if "NULL" in (held, added) or was == "JSON":
        return was, was
    if was[0] == "MAP" and was[2] == "JSON" and now[0] == "STRUCT":  # an object without a field
        return was, was
    if isinstance(was, str) or isinstance(now, str) or was[0] != now[0]:
        return was, now
    parts, there = dict(parts_of(was)), dict(parts_of(now))
    for name in parts.keys() & there.keys():
        sides = _inside(was, name, held), _inside(now, name, added)
        parts[name], there[name] = _beside(parts[name], there[name], *sides, own)
    if was[0] == "STRUCT":
        return ("STRUCT", parts), ("STRUCT", there)
    return (was[0], *parts.values()), (was[0], *there.values())


def types_of_values(con: Any, select_sql: str) -> Dict[str, str]:
    """``{column, lower-cased: type}`` of ``select_sql``, the rows of a Parquet file. A column that
    has no value yet is not there, and a part of one is ``"NULL"``: they take any type
    (:func:`beside_json`)."""
    types = {str(r[0]): str(r[1]) for r in con.execute(f"DESCRIBE {select_sql}").fetchall()}
    found = structures(con, select_sql, [name for name, said in types.items() if "JSON" in said])
    kept = {name: _with_no_value(tree_of(said), found.get(name)) for name, said in types.items()}
    return {name.lower(): text_of(tree) for name, tree in kept.items() if tree != NO_VALUE}


def _with_no_value(tree: Tree, found: Any) -> Tree:
    """``tree`` with :data:`NO_VALUE` for each part in which there is none, as ``found``, what
    :func:`structures` says of the column, has it."""
    if found == "NULL":
        return NO_VALUE
    if isinstance(tree, str) or tree[0] not in ("[]", "STRUCT"):
        return tree
    parts = {n: _with_no_value(part, _inside(tree, n, found)) for n, part in parts_of(tree)}
    return ("STRUCT", parts) if tree[0] == "STRUCT" else ("[]", *parts.values())


def _inside(tree: Tree, name: str, found: Any) -> Any:
    """What ``found`` says of the part ``name`` of ``tree``."""
    if tree[0] == "[]":
        return found[0] if isinstance(found, list) else None
    return found.get(bare(name)) if tree[0] == "STRUCT" and isinstance(found, dict) else None


def stops_at_a_changed_value(ctx: Any) -> bool:
    """Whether an append stops where it would change a value: from FLUID 0.8 on, and before it in a
    run that the schema gate would have refused, of which a column is read as declared instead. Any
    other run ended with success so far, and goes on with a warning."""
    reads: Dict[Tuple[str, str], _Read] = ctx.extras.get(_READS, {})
    return from_08_on(ctx.contract.get("fluidVersion")) or any(
        read.as_declared for (run_id, _stream), read in reads.items() if run_id == ctx.run_id
    )


def refuse_changing_append(
    con: Any,
    old_sql: str,
    new_sql: str,
    columns: Sequence[str],
    stops: bool = True,
    newer: bool = True,
) -> None:
    """Refuse an append of ``new_sql`` to the rows of ``old_sql``, a Parquet file, that would give
    one of ``columns``, as an earlier run wrote it, another type, or change a value of any column,
    in these rows or in the new ones: one fraction makes a ``DOUBLE`` of whole numbers, which holds
    not every one above 2**53. Without ``stops``, for a contract before FLUID 0.8, a changed value
    is only told, and without ``newer`` a new one of ``columns``: such a run ended with success."""
    old = {str(r[0]): str(r[1]) for r in con.execute(f"DESCRIBE {old_sql}").fetchall()}
    new = {str(r[0]).lower(): str(r[1]) for r in con.execute(f"DESCRIBE {new_sql}").fetchall()}
    declared = {name.lower(): name for name in columns}
    others: List[Tuple[str, str, str]] = []
    added: List[Tuple[str, str, str]] = []
    for name, was in old.items():
        now = new.get(name.lower(), was)
        if was == now or has_no_value(was):
            continue
        column = quoted(name)
        try:
            joined = str(
                con.execute(  # nosec B608
                    f"DESCRIBE SELECT CAST(NULL AS {was}) AS {column} UNION ALL "
                    f"SELECT CAST(NULL AS {now}) AS {column}"
                ).fetchall()[0][1]
            )
        except Exception:  # noqa: BLE001 - two types DuckDB cannot join
            joined = ""
        stored = _in_parquet(joined)
        if name.lower() not in declared:
            if stored and not _keeps(was, stored):
                others.append((name, was, joined))
        elif not _keeps(was, joined):
            raise DeclaredAppendError(
                f"column '{declared[name.lower()]}' is read as {now}, as declared, but the file "
                f"holds it as {was} from an earlier run: appending would change the earlier rows. "
                f"Nothing was written and the position did not move. {_ANEW}, or declare the "
                f"column as {was}."
            )
        if stored and _in_parquet(now) != stored and not _keeps(now, stored):
            added.append((name, now, joined))
    other_type = (
        f"Declare the column as decimal(38,9), or as string where it is no cursor. {_ANEW}."
    )
    changed = [
        (
            f"column '{name}' of the file is {was}, and with the new rows it is "
            f"{_in_parquet(joined)}, which changes {count} of its earlier values.",
            other_type,
            stops,
        )
        for name, was, joined, count in _changed_values(con, old_sql, others)
    ]
    changed += [
        (
            f"column '{name}' of the new rows is {now}, and in the file it is "
            f"{_in_parquet(joined)}, which changes {count} of its new values.",
            f"{_ANEW}." if name.lower() in declared else other_type,
            stops and (newer or name.lower() not in declared),
        )
        for name, now, joined, count in _changed_values(con, new_sql, added, new=True)
    ]
    for what, advice, refused in changed:
        if refused:
            raise DeclaredAppendError(
                f"{what} Nothing was written and the position did not move. {advice}"
            )
        LOG.warning(
            "duckdb.append.changes_values %s From FLUID 0.8 on such a run stops. %s", what, advice
        )


def _in_parquet(said: str) -> str:
    """The type that a Parquet file has for ``said``: none for a HUGEINT, for which DuckDB writes a
    DOUBLE."""
    return re.sub(r"\bU?HUGEINT\b", "DOUBLE", said)


#: What has no quotes as JSON, and what is JSON already.
_WITHOUT_QUOTES = re.compile(
    r"(U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?|BIGNUM|DECIMAL\(.*|DOUBLE|FLOAT|BOOLEAN|JSON|\"NULL\")\Z"
)


def _gets_quotes(was: Tree, stored: Tree) -> bool:
    """Whether a date or a time in ``was`` is ``JSON`` in ``stored``, where it gets quotes."""
    if isinstance(was, str):
        return stored == "JSON" and was != "VARCHAR" and not _WITHOUT_QUOTES.match(was)
    if was[0] == "STRUCT" and stored[0] == "MAP":
        return any(_gets_quotes(part, stored[2]) for _, part in parts_of(was))
    return any(_gets_quotes(part, other) for part, other in _pairs(was, stored))


def _is_a_map_now(was: Tree, stored: Tree) -> bool:
    """Whether an object in ``was`` is a map in ``stored``, which DuckDB makes of objects with many
    different fields. All of its values have one type, the one of the other objects."""
    if was[0] == "STRUCT" and stored[0] == "MAP" and not isinstance(was, str):
        return True
    return any(_is_a_map_now(part, other) for part, other in _pairs(was, stored))


def _pairs(was: Tree, stored: Tree) -> List[Tuple[Tree, Tree]]:
    """What is directly in ``was``, and the same in ``stored``."""
    if isinstance(was, str) or isinstance(stored, str) or was[0] != stored[0]:
        return []
    there = dict(parts_of(stored))
    return [(part, there[name]) for name, part in parts_of(was) if name in there]


def _with_text(was: Tree, stored: Tree, new: bool) -> Tree:
    """``was``, with text for what ``stored`` writes otherwise: ``true`` that is 1 there, and a date
    or a time that gets quotes, which is no change for a ``new`` one."""
    if isinstance(was, str):
        a_number = was == "BOOLEAN" and stored not in ("BOOLEAN", "JSON", "VARCHAR")
        as_json = not new and _gets_quotes(was, stored)
        return "VARCHAR" if as_json or a_number else was
    if isinstance(stored, str):
        return was
    if was[0] == "STRUCT" and stored[0] == "MAP":
        return ("STRUCT", {n: _with_text(part, stored[2], new) for n, part in parts_of(was)})
    if was[0] != stored[0]:
        return was
    there = dict(parts_of(stored))
    kept = {n: _with_text(part, there.get(n, part), new) for n, part in parts_of(was)}
    return ("STRUCT", kept) if was[0] == "STRUCT" else (was[0], *kept.values())


def _same_value(column: str, was: str, joined: str, new: bool) -> str:
    """Whether ``column``, of the type ``was``, holds the same value as ``joined``, and then in the
    file: in its own type, so a field that only ``joined`` has is no change. A date or a time that
    gets quotes is another one. In a column that the file has as ``JSON`` already, every other has
    them, and so has a ``new`` one."""
    stored = _in_parquet(joined)
    then = f"TRY_CAST({column} AS {joined})"
    if stored != joined:
        then = f"TRY_CAST({then} AS {stored})"
    if new and stored == "JSON":
        as_json = f"CASE WHEN {column} IS NOT NULL THEN CAST(to_json({column}) AS VARCHAR) END"
        return f"CAST({then} AS VARCHAR) IS NOT DISTINCT FROM {as_json}"
    tree, other = tree_of(was), tree_of(stored)
    compared = text_of(_with_text(tree, other, new), "VARCHAR")
    if _is_a_map_now(tree, other):
        if not new and _gets_quotes(tree, other):
            return f"{column} IS NULL"
        # From a map there is no cast to an object.
        back = f"from_json(to_json({then}), {quote_ansi_string_literal(json.dumps(compared))})"
        return f"{back} IS NOT DISTINCT FROM TRY_CAST({column} AS {compared})"
    return f"TRY_CAST({then} AS {compared}) IS NOT DISTINCT FROM TRY_CAST({column} AS {compared})"


def holds_every_value(con: Any, select_sql: str, name: str, said: str, stored: str) -> bool:
    """Whether each value of the column ``name`` of ``select_sql``, of the type ``said``, is the
    same as ``stored``."""
    column = quoted(name)
    alone = f"SELECT {column} FROM ({select_sql})"  # nosec B608
    return said == stored or not _changed_values(con, alone, [(name, said, stored)], new=True)


def _changed_values(
    con: Any, select_sql: str, columns: Sequence[Tuple[str, str, str]], new: bool = False
) -> List[Tuple[str, str, str, int]]:
    """The ``columns``, ``(name, type, type beside the others)``, of which a value of ``select_sql``
    is another one in the file, with the number of them. A date is the same as a timestamp, and a
    text in quotes is another: as ``JSON`` is how DuckDB has a time beside a number."""
    if not columns:
        return []
    asked = ", ".join(
        f"count_if(NOT ({_same_value(quoted(name), was, joined, new)}))"
        for name, was, joined in columns
    )
    (counts,) = con.execute(f"SELECT {asked} FROM ({select_sql})").fetchall()  # nosec B608
    return [(*column, count) for column, count in zip(columns, counts, strict=True) if count]


# ── What is said ─────────────────────────────────────────────────────────


def _file(ctx: Any, stream: str) -> str:
    """The file ``stream`` reads, as it is shown."""
    return shown_address(stream_address(ctx.source, stream))


def _table(ctx: Any, stream: str) -> str:
    """The table ``stream`` reads and the database it is in."""
    conn = dict(ctx.source.connection.raw)
    path = str(conn.get("uri") or conn.get("path") or conn.get("database") or "")
    return f"table '{stream}' of {shown_address(path)}"


def _kept(stream: str) -> str:
    return f"Nothing of stream '{stream}' was written and its position did not move."


def said_without_values(
    exc: BaseException,
    ctx: Any,
    stream: str,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> Optional[str]:
    """What the build says of a read that failed, in place of DuckDB's own text, which prints
    values, the whole line of a file and its path. ``None`` for any other error."""
    reader = reader_of(ctx, stream)
    read = ctx.extras.get(_READS, {}).get((ctx.run_id, stream))
    newer = from_08_on(ctx.contract.get("fluidVersion"))
    newer = newer and reader != "parquet"
    if reader is None or not (newer or (read is not None and read.as_declared)):
        return None
    if reader == "csv":
        return _said_of_csv(str(exc), ctx, stream, expose, map_type)
    import duckdb

    quoting = (
        duckdb.ConversionException,
        duckdb.InvalidInputException,
        duckdb.OutOfRangeException,
        duckdb.TypeMismatchException,
    )
    if not isinstance(exc, quoting):
        return None
    source = _table(ctx, stream) if reader == "sqlite" else _file(ctx, stream)
    if _CHANGED in str(exc):
        return f"{_CHANGED}: {source}. {_kept(stream)} Load it again."
    line = re.search(r"\bin line (\d+)", str(exc))
    if line:
        source = f"{source}, line {line[1]}"
    return (
        f"the source cannot be read with the declared types: {source}. {_kept(stream)} Correct "
        "the value or the line, or declare types that hold it."
    )


def _said_of_csv(
    text: str,
    ctx: Any,
    stream: str,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> Optional[str]:
    if "CSV Error on Line" not in text and "Original Line" not in text:
        return None
    file = _file(ctx, stream)
    line = re.search(r"CSV Error on Line: (\d+)", text)
    if line:
        many = " of one of its files" if any(c in file for c in "*?[") else ""
        file = f"{file}, line {line[1]}{many}"
    column = re.search(r'Error when converting column "(.*?)"\. Could not convert', text, re.S)
    if column is None:
        what = f"the file cannot be read as CSV: {file} does not fit its layout (number of "
        what += "columns, quoting or encoding)"
        fix = "Correct the line, or set source.reader.options."
    else:
        _duck, said = _declared(expose, map_type).get(column[1].lower(), ("", ""))
        if said:
            what = f"a value does not fit its declared type: {file}, column '{column[1]}', "
            what += f"declared {said}"
            fix = "Correct the value in the file, or declare a type that holds it."
        else:
            what = f"a value does not fit the type read from the first rows: {file}, column "
            what += f"'{column[1]}'"
            fix = "Declare the column's type in the expose's contract.schema, or correct it."
    return f"{what}. {_kept(stream)} {fix}"
