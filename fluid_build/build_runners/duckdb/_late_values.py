# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What comes late in the files of a source, beside the read of them.

DuckDB takes the types of a file from its first 20,480 rows or records, and those of several JSON
files from the first 32. The columns of several CSV or Parquet files are those of the first one.
What comes later is read with that: a field that has its first value there is null, a new field or
column is left out, ``3.7`` is 4 in a column of whole numbers, and no run says so.

The read stays what it is, for every column and every value that it has right. A second read of the
same files has the types of every record, or the columns of every file, and only what comes late is
taken from it, row by row (:func:`beside`). A row in which the two reads do not hold the same stops
the load.

* A new column, a new field of an object, and the values of a column that has none in the first
  records are only added.
* A column of whole numbers with a later fraction is one of ``DOUBLE``, as it is where the fraction
  comes early. In an incremental load it is not: that would change the table it adds rows to.
* A column with a cursor, a mask, a partition or a check stays as it is read. Another type gives a
  masked value another hash, and a folder another name.
* A later value that needs any other type is not taken: a time in a column of dates, a text among
  numbers, or the decimals of a later Parquet file where the first one has whole numbers.

What is not taken is told with the name of its column. From FLUID 0.8 on it stops the stream, and
before that it is a warning, as with a value that an append would change.
"""

from __future__ import annotations

import logging
import re
from types import MappingProxyType
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.providers._duckdb_compat import (
    first_row,
    names_several_files,
    types_of_every_record,
)
from fluid_build.providers._duckdb_types import (
    NO_VALUE,
    Tree,
    converted,
    field_name,
    field_of,
    parts_of,
    quoted,
    text_of,
    tree_of,
)
from fluid_build.providers._sql_safety import quote_ansi_string_literal
from fluid_build.util.excerpt import excerpt

from ._declared_types import holds_every_value
from ._late_csv import (
    Describe,
    LateNumbers,
    LookFailedError,
    as_a_file,
    by_name,
    ends_early,
    is_on,
    late_numbers,
    not_of_their_type,
    too_large_for_a_double,
    types_of,
    with_types,
)

LOG = logging.getLogger(__name__)

WHOLE = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "UBIGINT", "HUGEINT")
#: What holds any value of a JSON file as it is.
_HOLDS_ALL = ("VARCHAR", "JSON")
#: A later text in a column of one of these types is one of it for the JSON reader, which takes a
#: time without an offset for one in UTC, or the run ends at it.
JSON_ENDS = ("DATE", "TIMESTAMP", "TIMESTAMP WITH TIME ZONE", "UUID")
#: So many new keys of a record, or of an object in it, are data. DuckDB makes a map of an object
#: from the same number on. As columns or fields, each of them costs memory in each record.
MANY_FIELDS = 200
_NOT_IN_STEP = "the two reads of the source do not hold the same rows"


class Table(NamedTuple):
    """The table that an incremental load adds its rows to."""

    types: Optional[Mapping[str, str]]  # by lower-cased name, ``None`` where they are not known
    columns: Optional[AbstractSet[str]] = None  # lower-cased: the only ones that it can have
    of_each: Optional[str] = None  # what holds each value as it is, in a file without types
    written: Mapping[str, str] = MappingProxyType({})  # ``types`` as a Parquet file says them


class Why(NamedTuple):
    """Why something that comes late is not taken, and what helps."""

    text: str
    way_out: str


class Late(NamedTuple):
    """What is done with the columns in which something comes late."""

    taken: Dict[str, str]  # column: the type it lands with
    left: Dict[str, Why]  # column: why its late values are not taken
    others: Sequence[str] = ()  # a masked or a restricted column in another spelling


#: Another read of the same files, its types, and what comes late in it.
Found = Tuple[str, Dict[str, str], Late]


def _nothing() -> Found:
    return "", {}, Late({}, {})


WATCHED = Why(
    "it has a cursor, a mask, a partition or a check, and stays as it is read",
    "declare it, under a mask as string and else with a type that holds all of them",
)
NO_FIT = Why(
    "it does not fit the table that the rows go to",
    "declare it with the type of these values, such as double or string, and load everything anew "
    "into an empty place",
)
NOT_DECLARED = Why(
    "a JSON file that is added to takes only the columns that the contract declares", "declare it"
)
NOT_KNOWN = Why(
    "the types of the table that the rows go to are not known here",
    "declare it with the type that it has there",
)
OTHER_TYPE = Why(
    "its later values have another type than the first ones",
    "declare it with a type that holds all of them, such as string",
)
OTHER_FILES = Why(OTHER_TYPE.text, "write these files anew with one type for it")
TOO_LARGE = Why(
    "a DOUBLE does not hold every other number of it", "declare it as decimal(38,9) or as string"
)
_REFUSED = "the schemaPolicy of the contract refuses the type that they need"
TOO_MANY = Why(
    "its later records have so many other fields that these are data", "declare it as json"
)
TOO_MANY_KEYS = Why(
    "the later records have so many other keys that these are data",
    "declare each of them, or put them into one object of the record and declare that as json",
)
APART = Why(
    "DuckDB reads a later file otherwise than the first one, such as its dates or its quotes",
    "name dateformat, timestampformat, quote or delim in source.reader.options",
)


_UNDECLARED = (
    "only later records or files have it, and before FLUID 0.8 an incremental load adds no column "
    "that the contract does not declare, as a later contract can declare another type for it"
)


_A_PART = (
    "only later records or files have a part of it, such as a field, and before FLUID 0.8 an "
    "incremental load adds none to a column that the contract does not declare"
)


def _refuses(said: str, text: str = _REFUSED) -> Why:
    """The gate, or what ``text`` says, refuses a column in the DuckDB type ``said``."""
    word = {"VARCHAR": "string", "TIMESTAMP WITH TIME ZONE": "timestamptz"}.get(said, said.lower())
    nested = not isinstance(tree_of(said), str)
    return Why(text, f"declare it as {'json' if nested else word}")


class Around(NamedTuple):
    """What a column is in besides the files."""

    cursor: str  # lower-cased
    watched: AbstractSet[str]  # lower-cased: a cursor, a mask, a partition or a check is on it
    others: Callable[[Sequence[str]], List[str]]  # other spellings of a masked or restricted one
    refused: Callable[[str, str], bool]  # whether the contract has it in another type than this
    says: Mapping[str, str]  # by lower-cased name: the DuckDB type that the contract declares
    declared: AbstractSet[str]  # lower-cased: it lands as declared, so the table can take it
    closed: bool  # only a declared column can be added to the table
    table: Optional[Table]  # the one that an incremental load adds rows to, else ``None``


def late_in_json(
    con: Any,
    select_sql: str,
    describe: Describe,
    around: Around,
    declared: AbstractSet[str],
) -> Found:
    """The read of every record beside ``select_sql``, a ``SELECT * FROM read_json...(...)``, and
    what comes late in it. ``describe`` gives the rows of the ``DESCRIBE`` of a select.

    ``declared`` are the lower-cased names of the columns that are read as declared, which have
    every value already."""
    first = types_of(describe(select_sql))
    found = types_of_every_record(select_sql, first, describe, maps=True)
    if found is None:  # the whole record is one map, or its fields are in no column of their own
        raise LookFailedError
    whole, every = found
    if every == first:
        return _nothing()
    late = Late({}, {})
    had = {name: said for name, said in first.items() if name.lower() not in declared}
    asked = _with_another_type(had, every, JSON_ENDS)
    new = [name for name, said in every.items() if name not in first and tree_of(said) != NO_VALUE]
    others = around.others(list(every))
    asked, new = _without_data(
        late, (first, every), asked, [n for n in new if n not in others], around
    )
    _sort(con, late, select_sql, whole, (first, every), asked, new, around, JSON_ENDS)
    return whole, every, late._replace(others=[name for name in others if name not in first])


def more_in_json(
    con: Any, select_sql: str, describe: Describe, around: Around
) -> Tuple[str, Dict[str, Why], Dict[str, str]]:
    """The read of every record instead of ``select_sql``, where it only has more: columns that can
    all be taken, and fields of an object. Every other value has the type that it had. DuckDB ends
    the read of one file at a field that its first records do not have.

    With it why a part of a column is held back, and the type without it of each such column,
    ``""`` for a whole one: :func:`without_parts` takes them out of the read."""
    as_it_is: Tuple[str, Dict[str, Why], Dict[str, str]] = (select_sql, {}, {})
    first = types_of(describe(select_sql))
    found = types_of_every_record(select_sql, first, describe)
    if found is None or found[1] == first:
        return as_it_is
    whole, every = found
    trees = {name: tree_of(said) for name, said in first.items()}
    if not _only_more(("STRUCT", trees), ("STRUCT", {n: tree_of(t) for n, t in every.items()})):
        return as_it_is
    late = Late({}, {})
    others = around.others(list(every))  # the caller leaves them out
    more = [n for n, said in every.items() if first.get(n) != said and n not in others]
    _without_data(late, (first, every), [], more, around)
    valued = _with_a_value(con, whole, more)
    if late.left or late.taken or valued is None:
        return as_it_is  # DuckDB cannot read one of them to its end
    held: Dict[str, str] = {}
    why: Dict[str, Why] = {}
    for name in more:
        new, said = name not in first, every[name]
        kept = _held_back(around, name, tree_of(first.get(name, NO_VALUE)), tree_of(said))
        if kept != tree_of(said):
            held[name] = "" if new and kept == NO_VALUE else text_of(kept)
            if name in valued:
                why[name] = _not_declared(around, name, said, kept)
        if kept != NO_VALUE:
            _decide(con, late, lambda _name, _said: whole, name, said, False, around, new)
    # An append gives a number the type of a column of text or doubles, as it does to any other, and
    # an object the fields that only the table has.
    as_read = all(
        kept in ("VARCHAR", "DOUBLE") or _only_more(tree_of(every[name]), tree_of(kept))
        for name, kept in late.taken.items()
    )
    if late.left or not as_read:
        return as_it_is
    if held and (
        any(around.refused(name, every[name]) for name in held)
        or _reads_to_its_end(con, select_sql, list(first))
    ):
        return as_it_is  # :func:`late_in_json` tells what is held back
    return whole, why, held


def _not_declared(around: Around, name: str, said: str, kept: Tree) -> Why:
    """Why an earlier contract does not take all of the column ``name``, of the type ``said``, but
    ``kept``."""
    if kept != NO_VALUE and name.lower() in around.watched:
        return WATCHED
    if around.table and around.table.columns is not None:
        if name.lower() not in around.table.columns:
            return NOT_DECLARED
    return _refuses(said, _UNDECLARED if kept == NO_VALUE else _A_PART)


def _held_back(around: Around, name: str, first: Tree, every: Tree) -> Tree:
    """``every``, the type of the column ``name`` over all records or files, without what only later
    ones have, where nothing can be added to the table: what neither the ``first`` ones have, with a
    value, nor the table. Another type of a later run can then not end at it."""
    if not around.closed or name.lower() in around.says:
        return every
    types = (around.table and around.table.types) or {}
    return _without_later_parts(every, first, tree_of(types.get(name.lower(), NO_VALUE)))


def _without_later_parts(every: Tree, first: Tree, there: Tree) -> Tree:
    if first == NO_VALUE:
        if there == NO_VALUE:
            return NO_VALUE
        first = there
    if isinstance(every, str) or isinstance(first, str) or every[0] != first[0]:
        return every
    had = dict(parts_of(first))
    of_table = dict(parts_of(there)) if there[0] == every[0] else {}
    parts = {
        name: _without_later_parts(part, had.get(name, NO_VALUE), of_table.get(name, NO_VALUE))
        for name, part in parts_of(every)
    }
    if every[0] == "STRUCT":
        return ("STRUCT", {n: part for n, part in parts.items() if n in had or part != NO_VALUE})
    return (every[0], *parts.values())


def without_parts(
    select_sql: str, types: Mapping[str, str], held: Mapping[str, str]
) -> Tuple[str, Dict[str, str]]:
    """``select_sql``, of these ``types``, without what :func:`more_in_json` holds back, and its
    types."""
    out = [quoted(name) for name, kept in held.items() if not kept]
    other = {name: kept for name, kept in held.items() if kept and types[name] != kept}
    chosen = f"* EXCLUDE ({', '.join(out)})" if out else "*"
    if other:
        instead = (
            f"{converted(quoted(name), tree_of(types[name]), tree_of(kept))} AS {quoted(name)}"
            for name, kept in other.items()
        )
        chosen += f" REPLACE ({', '.join(instead)})"
    sql = f"SELECT {chosen} FROM ({select_sql})"  # nosec B608
    return sql, {n: other.get(n, said) for n, said in types.items() if held.get(n) != ""}


def _reads_to_its_end(con: Any, select_sql: str, columns: Sequence[str]) -> bool:
    """DuckDB before 2.0 ends at a key that the first records do not have, so what is held back has
    to come from the read of every record."""
    try:
        ends_early(con, select_sql, columns)
    except LookFailedError:
        return True
    return False


def _only_more(first: Tree, every: Tree) -> bool:
    """Whether ``every`` is ``first``, or has more fields that all have a value."""
    if first == every or isinstance(first, str) or isinstance(every, str) or first[0] != every[0]:
        return first == every
    had, there = dict(parts_of(first)), dict(parts_of(every))
    return had.keys() <= there.keys() and all(
        _only_more(had[name], part) if name in had else part != NO_VALUE
        for name, part in there.items()
    )


_Asked = Tuple[str, str, str]  # a column, its type in the first read, and the one that it gets


def _without_data(
    late: Late,
    types: Tuple[Mapping[str, str], Mapping[str, str]],
    asked: Sequence[_Asked],
    new: Sequence[str],
    around: Around,
) -> Tuple[List[_Asked], List[str]]:
    """``asked`` and ``new``, the columns of two reads with these ``types``, without those that are
    not looked at, as the look alone can need gigabytes: later records have too many other keys,
    which are data. They are left, but for a new one that the contract declares, which is read as
    that and has a value in a record."""
    first, every = types
    undeclared = [name for name in new if name.lower() not in around.declared]
    if len(undeclared) > MANY_FIELDS:
        late.left.update(dict.fromkeys(undeclared, TOO_MANY_KEYS))
    for name in [*(name for name, _, _ in asked), *new]:
        if name in late.left or not _adds_many(first.get(name, NO_VALUE), every[name]):
            continue
        if name not in first and name.lower() in around.declared:
            late.taken[name] = _settled(every[name])
        else:
            late.left[name] = TOO_MANY
    done = {*late.left, *late.taken}
    return [one for one in asked if one[0] not in done], [name for name in new if name not in done]


def _adds_many(first: str, every: str) -> bool:
    def adds(was: Tree, now: Tree) -> bool:
        had = dict(parts_of(was))
        more = [name for name, _ in parts_of(now) if name not in had]
        return len(more) > MANY_FIELDS or any(
            adds(had.get(name, NO_VALUE), part) for name, part in parts_of(now)
        )

    return first != every and adds(tree_of(first), tree_of(every))


def _sort(
    con: Any,
    late: Late,
    select_sql: str,
    second_sql: str,
    types: Tuple[Mapping[str, str], Mapping[str, str]],
    asked: Sequence[_Asked],
    new: Sequence[str],
    around: Around,
    ends: Sequence[str] = (),
) -> Late:
    """Put each column of ``asked`` and ``new`` into ``late``, of which a value comes late.
    ``types`` are those of ``select_sql`` and ``second_sql``."""
    if not asked and not new:
        return late
    first, every = types
    seen = _look(con, select_sql, second_sql, types, asked, new, ends)
    if seen is None:  # the caller knows the read of the run, which can need fewer columns
        raise LookFailedError
    if seen.apart:
        comes = [name for name, _, _ in asked if seen.changed[name].late]
        late.left.update(dict.fromkeys([*comes, *seen.new], APART))
        return late

    def lands(name: str, said: str) -> str:
        return beside(select_sql, first, second_sql, every, {name: said}, ends)[0]

    for name, said, kept in asked:
        if seen.changed[name].late:
            lossy = seen.changed[name].lossy
            _decide(con, late, lands, name, kept, lossy, around, first=said)
    for name in seen.new:
        _decide(con, late, lands, name, _settled(every[name]), False, around, True, first=NO_VALUE)
    return late


def _decide(
    con: Any,
    late: Late,
    lands: Callable[[str, str], str],
    name: str,
    said: str,
    lossy: bool,
    around: Around,
    new: bool = False,
    first: Optional[str] = None,
) -> None:
    """Put the column ``name`` among those of ``late`` that are taken, with its type, or among those
    that are not. ``said`` is the type that it gets with its late values, ``""`` where that is one
    that the first ones do not fit, and ``lands`` gives the select that has it with a type. A
    ``new`` one is in no row of the first read, so nothing but a cursor stands on it. ``first`` is
    the type of the first read, without what the caller holds back itself."""
    table, key = around.table, name.lower()
    if said and first is not None:
        kept_back = _held_back(around, name, tree_of(first), tree_of(said))
        if kept_back != tree_of(said):
            late.left[name] = _not_declared(around, name, said, kept_back)
            if kept_back in (NO_VALUE, tree_of(first)) or lossy or late.left[name] == WATCHED:
                return
            said = text_of(kept_back)
    there = None
    if table is not None and table.types is not None:
        there = table.types.get(key) or (None if new else table.of_each)
    why: Optional[Why] = None
    kept = said
    if key == around.cursor or (key in around.watched and not new):
        why = WATCHED
    elif not said:
        why = OTHER_TYPE
    elif lossy and there not in _HOLDS_ALL:
        why = TOO_LARGE
    elif table is not None and key not in around.declared:
        why, kept = _in_the_table(con, table, there, lands(name, said), name, said)
    if not why and around.refused(name, kept):
        why = _refuses(kept)
    if why:
        late.left[name] = why
    else:
        late.taken[name] = kept


def _in_the_table(
    con: Any, table: Table, there: Optional[str], select_sql: str, name: str, said: str
) -> Tuple[Optional[Why], str]:
    """Why ``table`` cannot take the column ``name`` of ``select_sql`` and stay what it is, and the
    type that the column has there where it can. ``there`` is its type now. Another field of an
    object is more of it, and no other type."""
    if table.types is None:
        return NOT_KNOWN, ""
    if table.columns is not None and name.lower() not in table.columns:
        return NOT_DECLARED, ""
    if there is None:
        return None, said
    joined = _joined(tree_of(there), tree_of(said), fractions=False, lacks=True)
    kept = there if joined is None else text_of(joined)
    return (None if holds_every_value(con, select_sql, name, said, kept) else NO_FIT), kept


# ── Types ────────────────────────────────────────────────────────────────


def _joined(
    first: Tree,
    every: Tree,
    fractions: bool = True,
    ends: Sequence[str] = (),
    lacks: bool = False,
) -> Optional[Tree]:
    """``first``, the type of the first records, with what ``every`` has more: fields, a type where
    there was no value, and with ``fractions`` ``DOUBLE`` for whole numbers. ``None`` where a value
    gets another type than that, or where a list or a map holds both, more and what only the first
    read has right. A text or a JSON value of the first records holds every other, and a type of
    ``ends`` any text at which the read does not end. With ``lacks``, ``every`` can have less."""
    if first == NO_VALUE:
        return _plain(every)
    if first == every or first in _HOLDS_ALL or (first in ends and every in _HOLDS_ALL):
        return first
    if isinstance(first, str) or isinstance(every, str):
        return _joined_number(first, every, fractions)
    if first[0] != every[0]:
        return first if _map_holds(first, every, ends) else None
    there = dict(parts_of(every))
    kept: Dict[str, Tree] = {}
    for name, part in parts_of(first):
        joined = part if lacks else None
        if name in there:
            joined = _joined(part, there[name], fractions, ends, lacks)
        if joined is None:
            return None
        kept[name] = joined
    if first[0] == "STRUCT":
        more = {n: _plain(p) for n, p in there.items() if n not in kept and p != NO_VALUE}
        return ("STRUCT", {**kept, **more})
    made = (first[0], *kept.values())
    return made if made == first or _by_a_cast(every, made) else None


def _joined_number(first: Tree, every: Tree, fractions: bool) -> Optional[Tree]:
    if first in WHOLE and every in WHOLE:
        return first
    return every if fractions and first in WHOLE and every == "DOUBLE" else None


def _map_holds(first: Tree, every: Tree, ends: Sequence[str]) -> bool:
    """Whether ``first`` is a map that holds every value of the object ``every``, which DuckDB has
    for it over all records."""
    if first[0] != "MAP" or every[0] != "STRUCT":
        return False
    values = [part for _, part in parts_of(every) if part != NO_VALUE]
    return all(_joined(first[2], part, ends=ends, lacks=True) == first[2] for part in values)


def _by_a_cast(every: Tree, kept: Tree) -> bool:
    """Whether a cast of a value of the type ``every`` to ``kept`` gives what the first read has of
    it. It does not for a text that is JSON there, or a time that is a text there."""
    if isinstance(every, str) or isinstance(kept, str):
        return every in (kept, NO_VALUE) or (every in WHOLE and kept in WHOLE)
    there = dict(parts_of(every))
    return every[0] == kept[0] and all(
        name not in there or _by_a_cast(there[name], part) for name, part in parts_of(kept)
    )


def _with_another_type(
    first: Mapping[str, str], every: Mapping[str, str], ends: Sequence[str] = ()
) -> List[_Asked]:
    """The columns of both reads that do not have one type, or ``""`` for the type that one gets
    where it is another than more of the first."""
    asked: List[_Asked] = []
    for name, said in first.items():
        was = tree_of(said)
        target = _joined(was, tree_of(every[name]), ends=ends) if name in every else was
        if target != was:
            asked.append((name, said, text_of(target) if target is not None else ""))
    return asked


def _plain(tree: Tree) -> Tree:
    """``tree`` as a type that a table can have: text for a field that never has a value."""
    return tree_of(text_of(tree, "VARCHAR"))


def _settled(said: str) -> str:
    return text_of(_plain(tree_of(said)))


# ── Rows ─────────────────────────────────────────────────────────────────


class _Change(NamedTuple):
    late: bool  # the first types lose a value of it
    lossy: bool  # the type it would get loses a value that the first types have right


class _Seen(NamedTuple):
    """What both reads say, row by row."""

    changed: Dict[str, _Change]  # the columns that they have in two types
    new: List[str]  # the columns that only the second one has, with a value
    apart: int  # rows that they do not have alike


def _look(
    con: Any,
    select_sql: str,
    second_sql: str,
    types: Tuple[Mapping[str, str], Mapping[str, str]],
    asked: Sequence[_Asked],
    new: Sequence[str],
    ends: Sequence[str],
) -> Optional[_Seen]:
    """Whether a value of each column of ``asked`` is another one in ``second_sql`` than in
    ``select_sql``, and whether each of ``new`` has one. ``None`` where one of the two cannot be
    read to its end."""
    first, every = types
    conditions: List[str] = []
    for name, said, kept in asked:
        was, now = f"w.{quoted(name)}", f"t.{quoted(name)}"
        conditions.append(_lost(was, now, tree_of(said), tree_of(every[name]), ends))
        then, back = f"TRY_CAST({was} AS {kept or 'VARCHAR'})", _settled(said)
        conditions.append(
            f"TRY_CAST({then} AS {back}) IS DISTINCT FROM TRY_CAST({was} AS {back})"
            if kept
            else "false"
        )
    conditions += [f"t.{quoted(name)} IS NOT NULL" for name in new]
    alike = [name for name in first if first[name] == every.get(name)]
    here, there = (", ".join(f"{side}.{quoted(name)}" for name in alike) for side in "wt")
    conditions.append(f"hash({here}) IS DISTINCT FROM hash({there})" if alike else "false")
    counted = ", ".join(f"count_if({condition})" for condition in conditions)
    joined = f"({select_sql}) AS w POSITIONAL JOIN ({second_sql}) AS t"
    try:
        row = first_row(con.execute(f"SELECT {counted} FROM {joined}"))  # nosec B608
    except Exception:  # noqa: BLE001 - its text can hold a value
        return None
    counts = iter(row or ())
    changed = {n: _Change(bool(next(counts)), bool(next(counts))) for n, _said, _kept in asked}
    return _Seen(changed, [name for name in new if next(counts)], next(counts))


def _with_a_value(con: Any, select_sql: str, names: Sequence[str]) -> Optional[List[str]]:
    """Those of ``names`` that have a value in ``select_sql``. ``None`` where DuckDB cannot read
    them to their end."""
    if not names:
        return []
    counted = ", ".join(f"count({quoted(name)})" for name in names)
    try:
        row = first_row(con.execute(f"SELECT {counted} FROM ({select_sql})"))  # nosec B608
    except Exception:  # noqa: BLE001 - its text can hold a value
        return None
    return [name for name, count in zip(names, row or (), strict=True) if count]


def _lost(was: str, now: str, first: Tree, every: Tree, ends: Sequence[str] = ()) -> str:
    """The condition that ``was``, a value of the type ``first``, does not have all of ``now``, the
    same one of the type ``every``. The fields of an object are asked one by one, and not the ones
    that the first read has right."""
    if first != NO_VALUE and _joined(first, every, ends=ends) == first:
        return "false"
    if first == NO_VALUE or (first[0] == "MAP" and every[0] == "STRUCT"):
        return f"{now} IS NOT NULL"
    # A number in quotes is that number, as the reader takes it.
    if every == "JSON" and first in WHOLE:
        text = f"({now} ->> '$')"
        return (
            f"(TRY_CAST({text} AS {first}) IS DISTINCT FROM {was} OR "
            f"TRY_CAST({text} AS DOUBLE) <> CAST({was} AS DOUBLE))"
        )
    if every == "JSON" and first == "DOUBLE":
        text = f"({now} ->> '$')"
        return (
            f"(TRY_CAST({text} AS DOUBLE) IS DISTINCT FROM {was} OR (NOT contains({text}, '.') "
            f"AND TRY_CAST({text} AS HUGEINT) IS DISTINCT FROM TRY_CAST({was} AS HUGEINT)))"
        )
    if every == ("[]", "JSON") and first[0] == "[]" and first[1] in (*WHOLE, "DOUBLE"):
        each = f"[TRY_CAST(x ->> '$' AS DOUBLE) FOR x IN {now}]"
        return f"{each} IS DISTINCT FROM CAST({was} AS DOUBLE[])"
    if isinstance(first, str) or isinstance(every, str) or not first[0] == every[0] == "STRUCT":
        both = text_of(every, "VARCHAR")
        return f"TRY_CAST({was} AS {both}) IS DISTINCT FROM TRY_CAST({now} AS {both})"
    had = dict(parts_of(first))
    asked = (
        _lost(field_of(was, name), field_of(now, name), had.get(name, NO_VALUE), part, ends)
        for name, part in parts_of(every)
    )
    return "(" + " OR ".join(asked) + ")"


def _value(
    was: str, now: str, first: Tree, every: Tree, kept: Tree, ends: Sequence[str] = ()
) -> str:
    """A value as it lands, of the type ``kept``: what the first read has right as it has it, and
    what comes late from the second."""

    def cast(value: str, said: Tree) -> str:
        if said == kept:
            return value
        return f"to_json({value})" if kept == "JSON" else f"CAST({value} AS {text_of(kept)})"

    if kept == NO_VALUE:
        return "NULL"
    if first == NO_VALUE:
        return cast(now, every)
    if kept == first or _joined(first, every, ends=ends) == first:
        return cast(was, first)
    if isinstance(first, str) or isinstance(kept, str) or not first[0] == kept[0] == "STRUCT":
        if every == kept:
            return now
        lost = _lost(was, now, first, every, ends)
        return f"CASE WHEN {lost} THEN {cast(now, every)} ELSE {cast(was, first)} END"
    had, there = dict(parts_of(first)), dict(parts_of(every))
    fields = []
    for name, part in parts_of(kept):
        value = f"CAST(NULL AS {text_of(part)})"  # a field that only the table has
        if name in there:
            before, after = field_of(was, name), field_of(now, name)
            value = _value(before, after, had.get(name, NO_VALUE), there[name], part, ends)
        fields.append(f"{field_name(name)} := {value}")
    return f"CASE WHEN {now} IS NOT NULL THEN struct_pack({', '.join(fields)}) END"


def beside(
    first_sql: str,
    first: Mapping[str, str],
    second_sql: str,
    second: Mapping[str, str],
    taken: Mapping[str, str],
    ends: Sequence[str] = (),
) -> Tuple[str, Dict[str, str]]:
    """``first_sql`` with the columns of ``taken`` from ``second_sql``, and its types. ``first`` and
    ``second`` are the types of the two reads. Every row has to hold the same in both, in the
    columns that they read alike, or whether there is a value where they read none alike."""

    def told(side: str) -> str:
        alike = [name for name in stay if first[name] == second[name]]
        if alike:
            return ", ".join(f"{side}.{quoted(name)}" for name in alike)
        return ", ".join(f"{side}.{quoted(name)} IS NULL" for name in stay)

    stay = [name for name in first if name not in taken and name in second]
    replaced = {
        name: _value(
            f"w.{quoted(name)}",
            f"t.{quoted(name)}",
            tree_of(first[name]) if name in first else NO_VALUE,
            tree_of(second[name]),
            tree_of(kept),
            ends,
        )
        for name, kept in taken.items()
    }
    if stay:
        stop = f"error({quote_ansi_string_literal(_NOT_IN_STEP)})"
        same = f"hash({told('w')}) IS NOT DISTINCT FROM hash({told('t')})"
        replaced[stay[0]] = f"CASE WHEN {same} THEN w.{quoted(stay[0])} ELSE {stop} END"
    instead = ", ".join(f"{sql} AS {quoted(n)}" for n, sql in replaced.items() if n in first)
    chosen = f"w.* REPLACE ({instead})" if instead else "w.*"
    more = [f"{replaced[name]} AS {quoted(name)}" for name in taken if name not in first]
    rows = f"({first_sql}) AS w POSITIONAL JOIN ({second_sql}) AS t"
    sql = f"SELECT {', '.join([chosen, *more])} FROM {rows}"  # nosec B608
    return sql, {**{name: taken.get(name, said) for name, said in first.items()}, **taken}


# ── CSV ──────────────────────────────────────────────────────────────────


def late_in_csv(
    found: Mapping[str, LateNumbers], around: Around, numbers: AbstractSet[str]
) -> Late:
    """What is done with the columns of whole numbers that a later row shows not to be: with a
    fraction, or a number such as ``007``, which DuckDB reads as a text where it sees it. In a
    column of ``numbers``, those declared as one, it is 7. A date or a time that holds more than its
    column keeps is not taken."""
    late = Late({}, {})
    for name, seen in found.items():
        as_text = seen.texts > 0 and name.lower() not in numbers
        if as_text or seen.fractions or seen.times:
            why, kept = _of_csv(name, seen, "VARCHAR" if as_text else "DOUBLE", around)
            if why:
                late.left[name] = why
            else:
                late.taken[name] = kept
    return late


def _of_csv(name: str, seen: LateNumbers, kept: str, around: Around) -> Tuple[Optional[Why], str]:
    """Why the late values of the column ``name`` are not taken as ``kept``, and the type that it
    lands with where they are."""
    table, there = around.table, None
    if table is not None and table.types is not None:
        there = table.types.get(name.lower()) or table.of_each
    why = None
    if name.lower() in around.watched:
        why = WATCHED
    elif seen.times or (kept == "DOUBLE" and seen.others):
        why = OTHER_TYPE
    elif table is not None and table.types is None:
        why = NOT_KNOWN
    elif there not in (None, *_HOLDS_ALL, kept):
        why = NO_FIT
    elif seen.large and "VARCHAR" not in (kept, there):
        why = TOO_LARGE
    elif around.refused(name, there or kept):
        why = _refuses(there or kept)
    return why, there or kept


# ── Several files ────────────────────────────────────────────────────────


def late_in_files(
    con: Any,
    select_sql: str,
    describe: Describe,
    around: Around,
) -> Found:
    """The read by name beside ``select_sql``, the read of several CSV or Parquet files, its types,
    and the columns, and the fields of an object, that only a later file has. The types of a Parquet
    file are in it, so a column of the first one can have another type in a later one.

    ``select_sql`` ends where a later file with a row lacks a column of the first one. So a column
    with a value in it has its name from a header. One without any value is not taken: where a file
    of one row has no header, DuckDB takes that row for one, and its values for names."""
    if is_on(select_sql, "union_by_name") or not names_several_files(con, select_sql):
        return _nothing()
    first = types_of(describe(select_sql))
    apart: Optional[Found] = None
    failed: Optional[Exception] = None
    for second_sql in by_name(con, select_sql):
        try:
            found = _by_name(con, select_sql, second_sql, first, describe, around)
        except Exception as exc:  # noqa: BLE001 - another way to read them can be right
            failed = exc
            continue
        if APART not in found[2].left.values():
            return found
        apart = apart or found
    if apart is None:
        raise failed or LookFailedError()
    return apart


def _by_name(
    con: Any,
    select_sql: str,
    second_sql: str,
    first: Mapping[str, str],
    describe: Describe,
    around: Around,
) -> Found:
    of_csv = "read_csv" in select_sql.split("(", 1)[0].lower()
    every = types_of(describe(second_sql))
    others = [name for name in around.others(list(every)) if name not in first]
    # Without the column of the cursor the run ends, as it always did.
    new = [
        name
        for name in every
        if name not in first and name.lower() != around.cursor and name not in others
    ]
    late = Late({}, {})
    asked = [] if of_csv else _with_another_type(first, every)
    if of_csv and new:
        kept = _types_that_hold(con, second_sql, every, new, around.says)
        second_sql = with_types(second_sql, kept)
        every = types_of(describe(second_sql))
    elif new:
        mixed = _in_two_types(con, select_sql, second_sql, every, new)
        late.left.update(dict.fromkeys(mixed, OTHER_FILES))
        new = [name for name in new if name not in mixed]
    _sort(con, late, select_sql, second_sql, (first, every), asked, new, around)
    left = {name: OTHER_FILES if why == OTHER_TYPE else why for name, why in late.left.items()}
    return second_sql, every, Late(late.taken, left, others)


def _types_that_hold(
    con: Any,
    second_sql: str,
    every: Mapping[str, str],
    names: Sequence[str],
    says: Mapping[str, str],
) -> Dict[str, str]:
    """A type for each new column of ``names`` that holds its values in every file: the one of
    ``every``, or text. They are asked together, as each look reads every file. A date is one where
    it is written as SQL writes it, or where the contract ``says`` so: DuckDB takes ``05/01/2026``
    for January in one file, and for May in another."""
    types = {name: every[name] for name in names}
    skip = {name.lower() for name in every if name not in types}
    for name, found in late_numbers(con, second_sql, every, skip).items():
        as_text = found.texts or found.times or found.others
        types[name] = "VARCHAR" if as_text else "DOUBLE"
    doubles = [name for name, said in types.items() if said == "DOUBLE"]
    types.update(dict.fromkeys(too_large_for_a_double(con, second_sql, doubles), "VARCHAR"))
    dates = {
        name: said
        for name, said in types.items()
        if said.startswith(("DATE", "TIME")) and says.get(name.lower()) != said
    }
    types.update(dict.fromkeys(not_of_their_type(con, second_sql, dates), "VARCHAR"))
    if _with_a_value(con, with_types(second_sql, types), names) is None:
        # A later value, or another file, has another type.
        types.update(dict.fromkeys(not_of_their_type(con, second_sql, types), "VARCHAR"))
    if _with_a_value(con, with_types(second_sql, types), names) is None:
        types = dict.fromkeys(names, "VARCHAR")
    return types


def _in_two_types(
    con: Any,
    select_sql: str,
    second_sql: str,
    every: Mapping[str, str],
    names: Sequence[str],
) -> List[str]:
    """Those of ``names``, columns that only later Parquet files have, that two files have in two
    types of which the one of ``every``, over all files, can change a value."""
    by_file: Dict[str, Dict[str, str]] = {}

    def type_in(file: str, name: str) -> Tree:
        if file not in by_file:
            read = f"SELECT * FROM read_parquet({as_a_file(file)})"  # nosec B608
            rows = con.execute(f"DESCRIBE {read}").fetchall()
            by_file[file] = {str(row[0]).lower(): str(row[1]) for row in rows}
        return tree_of(by_file[file][name.lower()])

    mixed = []
    kinds = _kinds_by_file(con, select_sql)
    for name in names:
        files = kinds.get(name.lower(), {})
        if len(files) == 1:
            continue
        types = [type_in(file, name) for file in files.values()]
        wide = tree_of(every[name])
        if types and all(_holds(wide, said) for said in types):
            continue
        whole = [said for said in types if said in WHOLE]
        if (
            wide == "DOUBLE"
            and whole
            and all(said in (*WHOLE, *_HOLDS["DOUBLE"]) for said in types)
        ):
            column = quoted(name)
            large = f"isfinite({column}) AND abs({column}) >= {2**53}"  # a DOUBLE holds the others
            asked = f"SELECT count_if({large}) FROM ({second_sql})"  # nosec B608
            if not con.execute(asked).fetchall()[0][0]:
                continue
        mixed.append(name)
    return mixed


_Kind = Tuple[Tuple[str, int, Optional[str]], ...]  # a column and its parts, as a file has them


def _kinds_by_file(con: Any, select_sql: str) -> Dict[str, Dict[_Kind, str]]:
    """``{column, lower-cased: {how a file has it: one of these files}}`` of the Parquet files of
    ``select_sql``."""
    found: Dict[str, Dict[_Kind, str]] = {}
    for file, name, kind in parquet_columns(con, select_sql):
        found.setdefault(name.lower(), {}).setdefault(kind, file)
    return found


def parquet_columns(con: Any, select_sql: str) -> Iterator[Tuple[str, str, _Kind]]:
    """Each column of the Parquet files of ``select_sql`` in order: its file, its name and how the
    file has it. The schema of a file is a list: an object, and then its fields, which can be named
    like a column."""
    files = select_sql.split("(", 1)[1]
    rows = con.execute(
        "SELECT file_name, column_id, name, coalesce(num_children, 0), duckdb_type "  # nosec B608
        f"FROM parquet_schema({files}"
    ).fetchall()
    rows.sort(key=lambda row: (row[0], row[1]))
    at = 0
    while at < len(rows):
        columns = int(rows[at][3])  # of the file
        at += 1
        for _ in range(columns):
            file, name, open_parts = str(rows[at][0]), str(rows[at][2]), 1
            parts: List[Tuple[str, int, Optional[str]]] = []
            while open_parts:
                _, _, part, below, said = rows[at]
                parts.append((str(part) if parts else "", int(below), said))
                open_parts += int(below) - 1
                at += 1
            yield file, name, tuple(parts)


_DECIMAL = re.compile(r"DECIMAL\((\d+),(\d+)\)")
_SMALL = ("TINYINT", "SMALLINT", "INTEGER", "UTINYINT", "USMALLINT", "UINTEGER")
#: How many digits a whole number of a type can have.
_DIGITS = {"TINYINT": 3, "UTINYINT": 3, "SMALLINT": 5, "USMALLINT": 5, "INTEGER": 10}
_DIGITS.update(UINTEGER=10, BIGINT=19, UBIGINT=20)
#: The types of which another one holds each value.
_HOLDS = {
    "DOUBLE": ("FLOAT", "DOUBLE", *_SMALL),
    "TIMESTAMP": ("DATE", "TIMESTAMP_S", "TIMESTAMP_MS"),
    "TIMESTAMP_NS": ("DATE", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP"),
}


def _holds(wide: Tree, said: Tree) -> bool:
    """Whether the type ``wide`` holds each value of the type ``said`` as it is."""
    if wide == said or said == NO_VALUE:
        return True
    if isinstance(wide, str) or isinstance(said, str):
        return isinstance(wide, str) and isinstance(said, str) and _holds_plain(wide, said)
    there = dict(parts_of(wide))
    return wide[0] == said[0] and all(
        name in there and _holds(there[name], part) for name, part in parts_of(said)
    )


def _holds_plain(wide: str, said: str) -> bool:
    if wide == "VARCHAR" or said in _HOLDS.get(wide, ()):
        return True
    decimal = _DECIMAL.fullmatch(wide)
    if decimal is None:
        return wide in WHOLE and said in (*WHOLE, *_SMALL)
    other = _DECIMAL.fullmatch(said)
    digits, places = map(int, decimal.groups())
    had, its_places = map(int, other.groups()) if other else (_DIGITS.get(said, 99), 0)
    return places >= its_places and digits - places >= had - its_places


# ── What is said ─────────────────────────────────────────────────────────


def told(left: Mapping[str, Why], most: int = 10) -> str:
    """The columns that are not taken, why, and what helps, for one line. A name is text of the
    source."""
    shown = list(left)[:most]
    parts = [
        f"column {named([n for n in shown if left[n] == why])} ({why.text}): {why.way_out}"
        for why in dict.fromkeys(left[name] for name in shown)
    ]
    more = len(left) - len(shown)
    return "; ".join(parts) + (f"; and {more} columns more" if more else "")


def named(names: Sequence[str], most: int = 10) -> str:
    more = len(names) - most
    listed = ", ".join(f"'{excerpt(name, 80)}'" for name in names[:most])
    return f"{listed} and {more} more" if more > 0 else listed
