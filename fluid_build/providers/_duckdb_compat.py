# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Version-compat seam for the DuckDB Python client (1.5.x and 2.x).

forge-cli takes ``duckdb>=1.5.0,<3`` (the floor is the sandbox's,
:data:`fluid_build.providers._duckdb_sandbox.MIN_DUCKDB_VERSION`). What differs between the
versions lives here.

These 2.0 changes reach the engine (duckdb-python v2.0.0 release notes,
"Upgrading from 1.x"; https://duckdb.org/docs/2.0/clients/python/migration.html):

* A ``con.execute()`` result streams, and owns its connection until it is read
  to the end. ``fetchone()`` on a one-row ``COUNT(*)`` leaves it open, and the
  next relation read, ``register`` or ``create_function`` on that connection
  raises ``ResourceInUseException``. Relations lost ``fetchone()`` and
  ``fetchmany()`` outright. :func:`first_row` reads to the end on both.
* ``con.sql()`` of SQL whose last statement returns no rows (``CREATE TABLE
  ... AS``, an ``INSERT`` without ``RETURNING``) returns a relation where 1.5
  returned ``None``: over the statement's row count, or, after an earlier
  query in the same SQL, over that query's rows. Written out as a contract's
  result, that is a one-row ``Count`` file or stale rows. It also runs the
  statements ahead of one that does not parse, where 1.5 runs none, and a
  relation of SQL that ends in a comment after its ``;`` fails to aggregate,
  limit or write ("syntax error at or near ';'"). :func:`query_relation`
  answers as 1.5 does on both.
* A relation whose rows 2.0 already holds (its SQL ran when the relation was
  made: a ``PIVOT`` without an ``IN`` list, a ``SELECT`` calling
  ``nextval()``, ``... RETURNING``) cannot back a view ("it reads rows held in
  this process"). :func:`relation_view` puts those rows in a table instead.
* A database file 2.0 creates uses storage version 2.0, which no 1.5 process can
  open ("can only read versions between 64 and 68"). :func:`storage_compat_config`
  has 2.x write the format 1.5 itself writes, so a file forge-cli creates is the
  same whichever DuckDB created it.
* A field of a JSON file that is null in every record the reader samples (20,480 records, 32
  files) is a column of type ``"NULL"`` where 1.5 made it ``JSON``, and every value the field
  has further down is read as null, without an error. :func:`json_read` takes the types of the
  whole file there. A field without any value keeps that type, which is like no declared one:
  :func:`has_no_value` tells it.
* A field of several JSON files that first comes after the sample (in the 33rd file, or after
  20,480 records of one) is left out of every record, without an error. 1.5 ends the read there
  ("has unknown key"), as 2.0 does for a single file. :func:`json_read` looks at every record of
  several files.

Nothing here imports duckdb at module level: callers pass what they hold, and
:func:`query_relation` reads the installed version when it runs.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from typing import (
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

LOG = logging.getLogger(__name__)

#: Storage version 64, the one DuckDB 1.5 writes by default (its own setting
#: reads ``v0.10.2``, which writes the same version), and which DuckDB 1.0 and
#: later open. Database files forge-cli creates on DuckDB 2.x are written in
#: it, so a 1.5 install (a tool or an environment pinned below 2) opens them, and
#: a 2.x connection accepts the same SQL on them as 1.5 does (a VARIANT column,
#: which needs storage v1.5.0, is refused on both).
STORAGE_COMPATIBILITY_VERSION = "v1.0.0"


#: What this process has already said once, by key: a warning that would otherwise repeat on every
#: connection. A set that is added to, so no function needs a ``global`` statement to record one.
_REPORTED: Set[str] = set()

_NO_ZONE_SETTING = "no_time_zone_setting"


def pin_session_zone_to_utc(con: Any) -> bool:
    """Set the session time zone of ``con``, and of its cursors, to UTC; ``False`` when this
    DuckDB has no ``TimeZone`` setting.

    DuckDB takes its session zone from the machine, and everything a zone touches goes through
    it: a ``TIMESTAMP WITH TIME ZONE`` is written to a CSV file as text in that zone's offset,
    a cast of it to a ``TIMESTAMP`` or a ``DATE`` and ``CURRENT_DATE`` read it. So the same
    contract over the same input landed different bytes on two machines in two zones. A
    connection that writes a contract's output calls this before the sandbox locks the
    configuration (``before_lock``).

    ``SET GLOBAL`` once connected, never a start-up ``TimeZone`` option: a DuckDB whose zone
    support is a separate ICU extension loads it while it connects, which needs a network or a
    writable home folder the sandbox does not allow, and the connection fails. ``GLOBAL``
    reaches the cursors of the connection, which are connections of their own.

    A DuckDB built without ICU has no ``TimeZone`` setting. Nothing is pinned there; the
    refusal is let go and reported once as a warning, so the one case in which a run's bytes
    could still follow the machine is not silent. Any other error is raised: a pin is never
    dropped by accident.
    """
    import duckdb

    try:
        con.execute("SET GLOBAL TimeZone = 'UTC'")
    except duckdb.Error as exc:
        text = str(exc)
        # Only the refusal of a setting DuckDB does not have is let go. Others name TimeZone too:
        # "Cannot change configuration option "TimeZone" - the configuration has been locked" is
        # a pin run too late, and a failure to load ICU is a run whose bytes would follow the
        # machine without anyone being told.
        if "TimeZone" not in text or not (
            "unrecognized configuration parameter" in text.lower()
            or "not recognized" in text.lower()
        ):
            raise
        if _NO_ZONE_SETTING not in _REPORTED:
            _REPORTED.add(_NO_ZONE_SETTING)
            LOG.warning(
                "duckdb.no_time_zone_setting err=%s: this DuckDB has no TimeZone setting (it is "
                "built without ICU), so its session zone cannot be pinned to UTC; what it writes "
                "is not guaranteed to be the same on a machine in another zone",
                type(exc).__name__,
            )
        return False
    return True


def first_row(result: Any) -> Optional[Tuple[Any, ...]]:
    """The first row of ``result`` (a ``con.execute()`` result or a relation), or ``None``.

    Reads the whole result, so give it a query of one row (``COUNT(*)``,
    ``LIMIT 1``). ``fetchone()`` does not do: on DuckDB 2.0 a result read only
    partway keeps its connection busy, and a relation has no ``fetchone()``.
    """
    rows = result.fetchall()
    return rows[0] if rows else None


def one_row(result: Any) -> Tuple[Any, ...]:
    """The row of a query that always returns exactly one (an aggregate, ``COUNT(*)``).

    :func:`first_row`, for the callers that index the row straight away: an
    aggregate without ``GROUP BY`` returns one row even over no input, so an
    empty result is a bug and raises ``ValueError`` rather than passing ``None``.
    """
    row = first_row(result)
    if row is None:
        raise ValueError("an aggregate query returned no row")
    return row


#: How DuckDB 2.0 says that it saw no value of a JSON field, of an element of a list or of a
#: field of an object: ``"NULL"``, ``"NULL"[]``, ``STRUCT(a "NULL")``. A field that is named
#: ``NULL`` has its type after the name.
_NO_VALUE_SEEN = re.compile(r'"NULL"(?=$|[,)\[])')
#: The options with which ``read_json`` types a column by every record of every file.
_EVERY_RECORD = ", sample_size=-1, maximum_sample_files=-1)"


def json_read(
    con: Any,
    select_sql: str,
    describe: Optional[Callable[[str], Sequence[Any]]] = None,
    *,
    adds: bool = True,
    tells: bool = True,
) -> str:
    """``select_sql``, a ``SELECT * FROM read_json(...)``, with the types of the whole file where
    a field is null in every record DuckDB samples and has a value after them, and with those of
    every record of several files.

    DuckDB 2.0 reads the values of such a field as null, and leaves out a field that only comes
    after the sample of several files, both without an error. Any other file is read as it was:
    also one in which the field has no value at all, for which the file is read once more.
    ``describe`` gives the rows of the ``DESCRIBE`` of a select, for a caller that keeps them.

    Each column of the sample stays, and an object in it stays an object. DuckDB makes one ``MAP``
    of a whole record when few records have most of its fields, so a file that brings many new
    ones would turn the table into a single column (:data:`_SHAPES`). A column also keeps its type:
    DuckDB makes ``JSON`` of a text where one record has a number, and every text then lands in
    quotes; of whole numbers it makes ``DOUBLE`` for one fraction, and an append would make that of
    the rows an earlier run landed too. Where the types of every record would change a column that
    the first ones read, the read stays as it was, with a warning that names the fields it leaves
    out. ``adds=False`` only gives the warning: an append would give the rows that an earlier run
    landed the type of a value that comes late. ``tells=False`` is for a caller that
    looks at what is left out itself.
    """
    if reads_every_record(select_sql):
        return select_sql
    if describe is None:

        def describe(sql: str) -> Sequence[Any]:
            return con.execute(f"DESCRIBE {sql}").fetchall()

    sampled = {str(row[0]): str(row[1]) for row in describe(select_sql)}
    if not names_several_files(con, select_sql):
        unseen = [name for name, said in sampled.items() if _NO_VALUE_SEEN.search(said)]
        if not unseen:
            return select_sql
        if all(has_no_value(sampled[name]) for name in unseen):
            # A scan for a value is some times faster than one for the types.
            if not _has_a_value(con, select_sql, unseen):
                return select_sql
    every = types_of_every_record(select_sql, sampled, describe)
    if every is None and not tells:
        return select_sql
    if every is None:
        whole = f"{select_sql[:-1]}{shapes(select_sql)[-1]}{_EVERY_RECORD}"
        _warn_sample_only(
            [str(row[0]) for row in describe(whole) if str(row[0]) not in sampled],
            "Many fields of these records are in few of them, and with every record DuckDB would "
            "read an object, or the whole record, as a map",
        )
        return select_sql
    whole, found = every
    if found == sampled:
        return select_sql
    changes = _changes(sampled, found)
    if changes.late and not changes.others and adds:
        return whole
    if not tells:
        return select_sql
    if not changes.late and all(other.holds_all for other in changes.others):
        return select_sql  # the types of the first records hold every value, as they are
    other = next((one for one in changes.others if not one.holds_all), None)
    other = other or next(iter(changes.others), None)
    if other:
        why = f"With every record {other.field} would change from {other.was} to {other.now}"
    else:
        why = "An incremental load keeps the types of the rows that an earlier run landed"
    _warn_sample_only(changes.late, why)
    return select_sql


def json_view(con: Any, select_sql: str) -> str:
    """:func:`json_read` for a view, and ``select_sql`` itself where the look at every record fails:
    a query that reads the file up to a broken line goes on, and one that reads on reports it."""
    try:
        return json_read(con, select_sql)
    except Exception:  # noqa: BLE001 - the query over the view reports it
        return select_sql


def _warn_sample_only(late: Sequence[str], why: str) -> None:
    LOG.warning(
        "duckdb.json.sample_only late_fields=%d%s. %s. It reads the columns and the types that the "
        "first records have: a field that first comes, or first has a value, after 20,480 records "
        "or 32 files is left out, and a later value of another type is converted (a fraction in "
        "whole numbers is rounded), or stops the load.",
        len(late),
        f" ({', '.join(late[:10])}{', ...' if len(late) > 10 else ''})" if late else "",
        why,
    )


#: The options with which each field of a record is a column, and each field of an object a field,
#: however few records have it and however many there are. By default DuckDB makes one ``MAP`` of
#: those whose fields are in fewer than a tenth of the records on average, and of more than 200.
EVERY_FIELD = ", field_appearance_threshold=0, map_inference_threshold=-1"
#: The option with which a field is one also where it is in few records.
IN_FEW_RECORDS = ", field_appearance_threshold=0"
#: What is tried for the types of every record, until the columns are those of the sample.
_SHAPES = ("", IN_FEW_RECORDS, EVERY_FIELD)


#: The option with which each of more than 200 fields is one, where they are in many records.
MANY_FIELDS = ", map_inference_threshold=1000000000"


def objects_of(select_sql: str) -> str:
    """``select_sql``, the read of a JSON file, with each record as it is, in a column ``json``. No
    value of it is cast, so none of another kind ends the read."""
    return re.sub(r"read_json(?:_auto)?\(", "read_json_objects(", select_sql, count=1)


def shapes(select_sql: str) -> Sequence[str]:
    """What can be added to ``select_sql``, the read of a JSON file, for other columns."""
    if IN_FEW_RECORDS in select_sql:
        return _SHAPES[:1]
    return _SHAPES[:-1] if MANY_FIELDS in select_sql else _SHAPES


def types_of_every_record(
    select_sql: str,
    first: Mapping[str, str],
    describe: Callable[[str], Sequence[Any]],
    *,
    maps: bool = False,
) -> Optional[Tuple[str, Dict[str, str]]]:
    """``select_sql``, a ``SELECT * FROM read_json(...)``, with the types of every record of every
    file, and these types. ``None`` where DuckDB would then read as a map what is an object, or the
    whole record, for the records that gave the types ``first``. With ``maps``, a map of these can
    be an object in the types."""
    for shape in shapes(select_sql):
        whole = f"{select_sql[:-1]}{shape}{_EVERY_RECORD}"
        found = {str(row[0]): str(row[1]) for row in describe(whole)}
        if _keeps_the_shape(first, found):
            return whole, found
    return (whole, found) if maps and first.keys() <= found.keys() else None


def _keeps_the_shape(sampled: Mapping[str, str], found: Mapping[str, str]) -> bool:
    """Whether each column of ``sampled`` is in ``found``, its objects and maps what they were."""
    return all(
        name in found and _objects_and_maps(said) <= _objects_and_maps(found[name])
        for name, said in sampled.items()
    )


class _Other(NamedTuple):
    """A field that the types of every record give another type than those of the first records."""

    field: str
    was: str
    now: str
    holds_all: bool  # whether ``was`` holds every value of the field as it is


class _Changes(NamedTuple):
    """What the types of every record change in those of the first records."""

    late: List[str]  # the columns with a field, or the first value of one, that comes later
    others: List[_Other]


def _changes(sampled: Dict[str, str], found: Dict[str, str]) -> _Changes:
    late = [name for name in found if name not in sampled]
    others: List[_Other] = []
    for name, said in sampled.items():
        was, now = _plain_types(said), _plain_types(found[name])
        unseen = {path for path, kind in was.items() if kind.startswith('"NULL"')}
        # A field below a text or a JSON value of the first records is not new: that holds it.
        known = [path for path, kind in was.items() if path in unseen or _HOLDS_ALL.match(kind)]
        new = [p for p in now if p not in was and not any(p[: len(one)] == one for one in known)]
        if new or any(now.get(path) != was[path] for path in unseen):
            late.append(name)
        for path, kind in was.items():
            other = now.get(path, "an object")
            if path in unseen or other == kind:
                continue
            # DuckDB calls whole numbers of both signs HUGEINT, and a BIGINT holds both.
            wider = [kind.replace("VARCHAR", "JSON", 1), kind.replace("BIGINT", "HUGEINT", 1)]
            holds_all = bool(_HOLDS_ALL.match(kind)) or other in wider
            others.append(_Other(".".join((name, *path)), kind, other, holds_all))
    return _Changes(late, others)


#: The types that hold any value of a JSON file as it is, and any list.
_HOLDS_ALL = re.compile(r"VARCHAR\Z|JSON")


_PART = re.compile(r'"(?:[^"]|"")*"|[(),]|[^\s(),"]+')


def _objects_and_maps(said: str) -> Set[Tuple[str, ...]]:
    """Each ``STRUCT`` and ``MAP`` of the type ``said``, after the fields that lead to it:
    ``STRUCT(box MAP(VARCHAR, BIGINT))`` has ``("STRUCT",)`` and ``("box", "MAP")``."""
    found: Set[Tuple[str, ...]] = set()
    kinds: List[str] = []
    fields: List[str] = []
    before = ""
    for part in _PART.findall(said):
        if part == "(":
            if before in ("STRUCT", "MAP"):
                found.add((*fields, before))
            kinds.append(before)
            fields.append("")
        elif part == ")":
            kinds.pop()
            fields.pop()
        elif before in ("(", ",") and kinds[-1] == "STRUCT":
            fields[-1] = part
        before = part
    return found


def _plain_types(said: str) -> Dict[Tuple[str, ...], str]:
    """Each type in ``said`` that is no object and no map, after the fields that lead to it:
    ``STRUCT(a BIGINT, box MAP(VARCHAR, DATE[]))`` has ``("a",)``, ``("box", "key")`` and
    ``("box", "value")``. A list of objects has its ``[]`` there too."""
    found: Dict[Tuple[str, ...], str] = {}
    kinds: List[str] = []
    fields: List[str] = []
    words: List[str] = []
    for part in [*_PART.findall(said), ","]:
        if part == "(":
            kinds.append(words.pop())
            fields.append("" if kinds[-1] == "STRUCT" else "key")
        elif part in (",", ")"):
            if words:
                found[tuple(fields)] = " ".join(words)
            words = []
            if part == ")":
                kinds.pop()
                fields.pop()
            elif kinds:
                fields[-1] = "" if kinds[-1] == "STRUCT" else "value"
        elif fields and not fields[-1]:
            fields[-1] = part
        else:
            words.append(part)
    return found


#: The first argument of a read, where it is a list of files or a pattern.
_SEVERAL = re.compile(r"[^(]*\((\[|'(?!https?:)(?:[^']|'')*[*?\[](?:[^']|'')*')", re.IGNORECASE)


def names_several_files(con: Any, select_sql: str) -> bool:
    """Whether the read of ``select_sql`` names more than one file, by a list or a pattern."""
    named = _SEVERAL.match(select_sql)
    if not named:
        return False
    if named[1] == "[":
        return True
    try:
        files = con.execute(f"SELECT file FROM glob({named[1]}) LIMIT 2").fetchall()  # nosec B608
    except Exception:  # noqa: BLE001 - a store that lists no files: as if there were several
        return True
    return len(files) != 1


def _has_a_value(con: Any, select_sql: str, names: Sequence[str]) -> bool:
    """Whether a field of ``names`` is anything else than null in the JSON of ``select_sql``."""
    from ._sql_safety import quote_ansi_string_literal, quote_identifier_for

    # DuckDB calls the second of two keys that differ only in case ``A_1``: no key of the file.
    if any(re.search(r"_\d+$", name) for name in names):
        return True
    listed = ", ".join(f"{quote_ansi_string_literal(name)}: 'JSON'" for name in names)
    counts = ", ".join(f"count({quote_identifier_for('duckdb', name)})" for name in names)
    read = f"{select_sql[:-1]}, columns={{{listed}}})"
    return any(one_row(con.execute(f"SELECT {counts} FROM ({read})")))  # nosec B608


def has_no_value(said: str) -> bool:
    """Whether ``said`` is the type DuckDB 2.0 gives a column that is null in every row. It is no
    type of the data, so it contradicts no declared one."""
    return said == '"NULL"'


def reads_every_record(select_sql: str) -> bool:
    """Whether ``select_sql`` is a read :func:`json_read` gave the types of the whole file."""
    return select_sql.endswith(_EVERY_RECORD)


#: Statement types whose result is a query result, whatever it holds: DuckDB 1.5
#: returns a relation for these even when it is a ``Success`` flag
#: (``CHECKPOINT`` is a ``CALL``). Not ``MULTI``, 2.0's type for a ``PIVOT``
#: with columns it must look up first: a bare ``PIVOT`` returns rows, a
#: ``CREATE TABLE ... AS PIVOT`` does not, so its shape decides.
_QUERY_STATEMENTS = frozenset({"SELECT", "EXPLAIN", "CALL", "PRAGMA"})
#: What 2.0 holds for a statement with no query result: the changed-row count
#: (``INSERT``, ``UPDATE``, ``DELETE``, ``MERGE``, ``COPY``), or a success flag.
_NO_RESULT_SHAPES = frozenset({(("Count",), ("BIGINT",)), (("Success",), ("BOOLEAN",))})


#: What the engine says when SQL meant to produce a result ends in a statement
#: that returns no rows (``query_relation`` answered ``None``).
NO_ROWS_TO_WRITE = (
    "The SQL ends in a statement that returns no rows (CREATE, INSERT, UPDATE, ...), so "
    "there is no result to write. End it with the SELECT of the result: for "
    "CREATE TABLE t AS SELECT ..., write just the SELECT ..."
)


def query_relation(con: Any, sql: str) -> Any:
    """``con.sql(sql)``, or ``None`` when the SQL's last statement returns no rows.

    What DuckDB 1.5 answers itself: a relation for a query (``SELECT``,
    ``CALL``, ``EXPLAIN``, ``PRAGMA``, a ``RETURNING`` clause), ``None`` for a
    statement that only changes things, so on 1.5 this is ``con.sql``. DuckDB
    2.0 returns a relation for both, and for SQL of several statements the
    relation of the last one that returned rows, which need not be the last
    statement. On 2.x every statement but the last therefore runs first, and
    the last one alone decides: a query type keeps its relation, and any other
    statement is judged by the shape 2.0 gives one without a query result (a
    ``Count`` of changed rows, or a ``Success`` flag; every DDL, ``SET``,
    ``ATTACH``, ``LOAD`` and transaction statement returns one of the two).
    Each statement runs once, and SQL that does not parse raises before any of
    it runs, as on 1.5. One case stays apart: a ``RETURNING`` clause whose only
    column is a ``BIGINT`` named ``Count``, or a ``BOOLEAN`` named ``Success``,
    reads as no rows on 2.x.
    """
    import duckdb

    # The sandbox imports this module.
    from ._duckdb_sandbox import confine_connection_sql, duckdb_version

    # Contract SQL: a path it names is confined as the file system resolves it.
    confine_connection_sql(con, sql)
    if duckdb_version(duckdb) < (2, 0, 0):
        return con.sql(sql)
    # Parses the whole SQL first: a statement that does not parse raises here,
    # before any runs (2.0's con.sql() would run the statements ahead of it).
    statements = con.extract_statements(sql)
    if not statements:  # empty, or only comments
        return con.sql(sql)
    for statement in statements[:-1]:
        con.execute(statement.query)
        # To its end without reading its rows into Python (2.0's complete()):
        # a SELECT ahead of the last statement is run for its effects only.
        con.complete()
    last = statements[-1]
    rel = con.sql(_without_trailing_comments(last.query))
    if last.type.name in _QUERY_STATEMENTS:
        return rel
    shape = (tuple(rel.columns), tuple(str(t) for t in rel.types))
    return None if shape in _NO_RESULT_SHAPES else rel


def is_one_statement(con: Any, sql: str) -> bool:
    """Whether *sql* is exactly one statement, so that a failed run left nothing behind.

    DuckDB runs one statement in full or not at all, so it can run again after a
    transient error. In SQL of several statements the ones before the error are
    committed, and a second run would repeat them. SQL that does not parse is
    ``False``: no other run of it succeeds. DuckDB 1.5 splits a ``PIVOT`` into
    several statements, so one reads as ``False`` there.
    """
    import duckdb

    try:
        return len(con.extract_statements(sql)) == 1
    except duckdb.Error:
        return False


def _without_trailing_comments(statement: str) -> str:
    """``statement`` without the comments that end it.

    DuckDB 2.0 keeps a statement's text with the relation ``con.sql()`` makes
    and reads it again inside the SQL of ``aggregate``, ``limit`` or
    ``write_csv``, where a comment after the closing ``;`` no longer parses.
    ``duckdb.tokenize`` tells a comment from a ``--`` inside a string, and
    gives each token's offset in bytes.
    """
    import duckdb

    cut = None
    for offset, kind in reversed(duckdb.tokenize(statement)):
        if kind != duckdb.token_type.comment:
            break
        cut = offset
    if cut is None:
        return statement
    return statement.encode("utf-8")[:cut].decode("utf-8").rstrip()


@contextmanager
def relation_view(con: Any, rel: Any, name: str) -> Iterator[str]:
    """``name`` reads ``rel`` while the block runs (a view), for SQL such as ``COPY``.

    DuckDB 2.0 refuses a view over a relation whose rows it already holds (see
    the module docstring); those rows go to a table of that name instead. The
    view or table is dropped when the block ends. ``name`` is an identifier the
    caller owns.
    """
    import duckdb

    try:
        rel.create_view(name, replace=True)
        kind = "VIEW"
    except duckdb.InvalidInputException:
        con.execute(f"DROP TABLE IF EXISTS {name}")
        rel.to_table(name)
        kind = "TABLE"
    try:
        yield name
    finally:
        con.execute(f"DROP {kind} IF EXISTS {name}")


def storage_compat_config(version: Tuple[int, int, int]) -> Dict[str, str]:
    """``duckdb.connect`` config that keeps files DuckDB ``version`` creates readable by 1.5.

    Empty before 2.0, where the client's own default is the format 1.5 writes.
    From 2.0, ``storage_compatibility_version`` set at connect (a ``SET`` once
    the file is open is too late) makes each database file the connection
    creates, ``ATTACH`` included, use that format. A file that exists keeps the
    format it has.
    """
    if version >= (2, 0, 0):
        return {"storage_compatibility_version": STORAGE_COMPATIBILITY_VERSION}
    return {}


__all__ = [
    "EVERY_FIELD",
    "IN_FEW_RECORDS",
    "MANY_FIELDS",
    "NO_ROWS_TO_WRITE",
    "STORAGE_COMPATIBILITY_VERSION",
    "first_row",
    "has_no_value",
    "json_read",
    "json_view",
    "objects_of",
    "one_row",
    "query_relation",
    "reads_every_record",
    "relation_view",
    "storage_compat_config",
]
