# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Read the columns of one table where it lives, once, whole.

``--source`` names the table's records in one of three ways:

* a newline-delimited JSON file (``.ndjson``, ``.jsonl``): the committed-slice
  format of flux-engine's fidelity check (SEAM-FIDELITY-SPEC §4), read with the
  standard library: one JSON object per line, blank lines skipped, keys in NFC.
  A JSON number is read exactly, as the decimal it spells and never as a binary
  float: ``12.50`` is ``Decimal("12.50")``, an exponent form such as ``1.25e1`` is
  written out (``12.5``), and ``NaN`` and the infinities are refused. A column
  whose type states a scale (the *scales* of :func:`read_columns`) takes its
  numbers at that scale, as a Parquet decimal column of the same table holds them,
  and a number with a fraction digit past it is refused. A string is passed on as
  it is written (``"12.50"``). A line ends at ``\\n``, as the NDJSON format says;
  ``read_slice`` uses ``str.splitlines``, which also ends one at U+2028 inside a
  string, a line this reader keeps whole.
* a CSV or Parquet file, through DuckDB, inside the sandbox ``fluid init
  --discover`` reads with (:mod:`fluid_build.providers._duckdb_sandbox`), allowed
  that one file and nothing else. A CSV is read with every column as text
  (``all_varchar``), so a decimal arrives as the digits the file holds, and a date
  as its text, which the runner reads as the contract's ``date`` type says.
* a ``postgres://``, ``mysql://`` or ``sqlite:///`` database, attached by
  :func:`fluid_build.cli.discover._jdbc_introspect.attach_jdbc_source`, the one
  place ``fluid init --discover`` opens such a source.

Values are handed on as such a file would hold them, and the statistic
registry's reader decides what each means (``fluid_build.profiler._stats``). The
only conversions here are for driver types that have no text of their own: a
timestamp becomes RFC 3339 in UTC (a zone-less one is taken as UTC, as FLUX's
clock is), a date that day's midnight in UTC, and a UUID its text. Everything
else (a Decimal, an integer, a string, a boolean, a binary float the reader will
refuse) passes as it came.

Nothing here samples: every record of the table is read, so the statistics
describe the table and not a sample of it. The asked-for columns are held in memory
while the registry measures them (its ``measure`` takes a column's values whole), so
a table larger than memory is out of reach until the registry measures in parts.

A message from here names a column, a line number, a path or a masked URI, never
a record's value. A DuckDB error that can quote a record (a conversion or a
parse error) is reported by its class alone.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
import weakref
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

from fluid_build.profiler import _kafka_range, holding
from fluid_build.profiler._kafka_range import is_topic_source, topic_of

__all__ = [
    "DATABASE_SCHEMES",
    "FILE_FORMATS",
    "HELD_AS_INSTANTS",
    "HeldColumns",
    "SourceColumns",
    "SourceError",
    "describe_source",
    "check_not_missing",
    "local_file",
    "midnight_utc",
    "read_columns",
    "topic_of",
]

#: The file suffixes ``--source`` reads, and the reader each one takes.
FILE_FORMATS: Mapping[str, str] = {
    ".ndjson": "ndjson",
    ".jsonl": "ndjson",
    ".csv": "csv",
    ".parquet": "parquet",
}

#: The URI schemes of a database ``--source``, and the scanner each one attaches with.
DATABASE_SCHEMES: Mapping[str, str] = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "sqlite": "sqlite",
}

#: The DuckDB column types that can hold +-infinity, which the driver would read as
#: the largest or smallest date it has.
_MAY_BE_INFINITE = frozenset(
    {
        "DATE",
        "TIMESTAMP",
        "TIMESTAMP WITH TIME ZONE",
        "TIMESTAMP_S",
        "TIMESTAMP_MS",
        "TIMESTAMP_NS",
    }
)


class SourceError(Exception):
    """The source cannot be read; the message names where, never a record's value."""


@dataclass(frozen=True)
class SourceColumns:
    """What one read of a table returns: its row count and the asked-for columns."""

    description: str
    row_count: int
    values: Mapping[str, List[Any]]
    #: What the registry read out of ``values``, kept so a column is read once however many
    #: statistics ask for it (a date span, a date pair and a relationship's keys read the same
    #: values). Never part of what a read is.
    decoded: Dict[Any, Any] = field(default_factory=dict, repr=False, compare=False)
    #: When the table declares a contributor key: each record's contributor, read from the key
    #: columns (which are not among ``values`` unless the profile reads them too). Never published.
    owners: Optional[holding.Owners] = field(default=None, repr=False, compare=False)


_KAFKA_LOGIN = re.compile(r"kafka\s*:.*@.*", re.IGNORECASE | re.DOTALL)


def _scheme(source: str) -> str:
    return source.split("://", 1)[0].lower() if "://" in source else ""


def describe_source(source: str) -> str:
    """*source* as it may be shown: a database URI with its password masked, and a Kafka
    source only when it is a topic's name.

    A URI after a leading ``<name>=`` is masked too, so a ``--source`` paired with an
    exposeId, or with a mistyped one, never shows its password. A URI's own ``=`` (its
    query) sits after ``://``.
    """
    if _scheme(source) in DATABASE_SCHEMES:
        from fluid_build.cli.discover._jdbc_introspect import _masked_uri

        return _masked_uri(source)
    topic = _kafka_range.masked(source)
    if topic is not None:
        return topic
    head, sep, rest = source.partition("=")
    if sep and "://" not in head and ("://" in rest or is_topic_source(rest)):
        return f"{head}={describe_source(rest)}"
    if "@" in source:
        # a misspelled topic source (a space, a second "=") may still hold a login
        return _KAFKA_LOGIN.sub("kafka:<not a topic name>", source)
    return source


def local_file(source: str, *, cwd: Optional[Path] = None) -> Optional[Path]:
    """The local file *source* reads (a file, or a sqlite database), or ``None``."""
    if is_topic_source(source):
        return None
    scheme = _scheme(source)
    here = cwd or Path.cwd()
    if scheme == "sqlite":
        from fluid_build.cli.discover._jdbc_introspect import _parse_uri

        try:
            path = Path(_parse_uri(source, "sqlite")["path"])
        except ValueError:
            return None
        return path if path.is_absolute() else here / path
    if scheme in DATABASE_SCHEMES:
        return None
    try:
        return _local_path(source, here)
    except SourceError:
        return None


def check_not_missing(source: str, *, cwd: Optional[Path] = None) -> None:
    """Refuse a source that could not be read as a file, without opening it.

    A database URI is not checked (nothing is connected to); a path, a ``file://`` URL or a
    sqlite database must name a file that exists. Only the file system is asked: no record is read.
    """
    scheme = _scheme(source)
    here = cwd or Path.cwd()
    if scheme in DATABASE_SCHEMES and scheme != "sqlite":
        return
    path = local_file(source, cwd=here) if scheme == "sqlite" else _local_path(source, here)
    if path is None:
        return
    try:
        found = path.is_file()
    except OSError as exc:
        raise SourceError(f"{path} could not be checked: {exc.strerror}") from None
    if not found:
        raise SourceError(f"{path} is not a file")


def read_columns(
    source: str,
    columns: Sequence[str],
    *,
    table: Optional[str] = None,
    cwd: Optional[Path] = None,
    scales: Optional[Mapping[str, int]] = None,
    hold: bool = True,
    offsets: Optional[str] = None,
) -> SourceColumns:
    """Read every record of the table *source* names, keeping *columns*.

    With *hold* false a file is never held in DuckDB (:data:`HOLD_FROM_ROWS`): for a caller
    that brings every column into Python, so measuring in DuckDB would gain it nothing.

    *table* names the table of a database source (``name`` or ``schema.name``)
    and is refused for a file, which is one table. A relative path is read
    against *cwd* (default: the process's working directory).

    *scales* gives the scale some columns' types state (``decimal(10,2)`` is 2, an
    integer type 0). A JSON-lines file and a Kafka topic take the numbers of such a column
    at that scale and refuse one with a fraction digit past it; any other source holds its
    values already typed and ignores it.

    *offsets* gives the range of each partition of a Kafka topic (:mod:`._kafka_range`), and
    is refused for any other source. A caller that gives none reads no topic.
    """
    if not columns:
        raise SourceError("no column to read")
    if is_topic_source(source):
        return _read_topic(source, columns, offsets, scales or {})
    if offsets is not None:
        raise SourceError("--offsets names records of a kafka:<topic> --source")
    scheme = _scheme(source)
    if scheme in DATABASE_SCHEMES:
        if not table:
            raise SourceError(
                f"--source {describe_source(source)} is a database: name its table with --table"
            )
        return _read_database(source, DATABASE_SCHEMES[scheme], table, columns)
    if table:
        raise SourceError("--table names a table of a database --source; a file is one table")
    path = _local_path(source, cwd or Path.cwd())
    suffix = path.suffix.lower()
    kind = FILE_FORMATS.get(suffix)
    if kind is None:
        known = ", ".join(sorted(FILE_FORMATS))
        raise SourceError(
            f"{path} is not a file --source reads: give a {known} file, or a "
            "postgres://, mysql:// or sqlite:/// database"
        )
    if not path.is_file():
        raise SourceError(f"{path} is not a file")
    if kind == "ndjson":
        return _read_ndjson(path, columns, scales or {})
    return _read_file_with_duckdb(path, kind, columns, hold=hold)


def _read_topic(
    source: str, columns: Sequence[str], offsets: Optional[str], scales: Mapping[str, int]
) -> SourceColumns:
    if offsets is None:
        raise SourceError(
            f"--source {describe_source(source)} is a Kafka topic: only fluid profile reads "
            "one, with --offsets; write its records to a Parquet file and give that"
        )
    from fluid_build.profiler import _kafka_source

    return _kafka_source.read_topic(source, columns, offsets, scales)


def _local_path(source: str, cwd: Path) -> Path:
    if "://" not in source:
        try:
            path = Path(source).expanduser()
        except RuntimeError:
            raise SourceError(
                f"--source {source} names a home directory that does not exist"
            ) from None
        return path if path.is_absolute() else cwd / path
    parsed = urlparse(source)
    if parsed.scheme.lower() != "file":
        raise SourceError(
            f"--source does not read {parsed.scheme}:// in this release: give a local file "
            "(a path or a file:// URL), or a postgres://, mysql:// or sqlite:/// database"
        )
    if parsed.netloc not in ("", "localhost"):
        raise SourceError("a file:// --source names no host other than localhost")
    return Path(unquote(parsed.path))


# ---------------------------------------------------------------------------
# Values as a file would hold them
# ---------------------------------------------------------------------------


def _rfc3339(moment: datetime) -> str:
    """RFC 3339 in UTC; milliseconds when they hold every digit, microseconds otherwise.

    A zone-less timestamp is taken as UTC. Sub-millisecond digits are kept, not
    dropped: the reader refuses a precision FLUX's millisecond clock cannot hold,
    rather than this module rounding it away.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    micro = moment.microsecond
    fraction = f"{micro // 1000:03d}" if micro % 1000 == 0 else f"{micro:06d}"
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}.{fraction}Z"
    )


def midnight_utc(day: date) -> str:
    """A date as the registry reads it: that day's midnight in UTC, in RFC 3339."""
    return f"{day.year:04d}-{day.month:02d}-{day.day:02d}T00:00:00.000Z"


def _wire(value: Any) -> Any:
    if isinstance(value, datetime):
        return _rfc3339(value)
    if isinstance(value, date):
        return midnight_utc(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


# ---------------------------------------------------------------------------
# Newline-delimited JSON, read as flux-engine reads a committed slice
# ---------------------------------------------------------------------------


#: The most digits a JSON number may need written out without an exponent. The statistics
#: reader refuses a longer one (``flux_stats.spelling.MOST_DIGITS``); it is refused here,
#: before the digits are formed, because ``1e999999999`` is twelve characters and names a
#: number of a billion digits.
_MOST_DIGITS = 1000


class _NotFinite(Exception):
    pass


class _TooLong(Exception):
    pass


def _exact_number(text: str) -> Decimal:
    """A JSON number that is not an integer, as the exact decimal it spells, without an exponent.

    ``4e7`` is ``40000000`` and ``1.5E-3`` is ``0.0015``; the digits written are kept
    (``12.50`` stays ``12.50``), and minus zero is zero. Refuses (:class:`_TooLong`) a number
    that needs more than :data:`_MOST_DIGITS` digits written out.
    """
    try:
        parsed = Decimal(text)
        _, digits, exponent = parsed.as_tuple()
    except (InvalidOperation, ValueError, OverflowError):
        raise _TooLong from None
    if not isinstance(exponent, int):  # a JSON number is never NaN or infinite here
        raise _NotFinite
    if not any(digits):  # zero keeps the fraction digits it writes, and has no sign
        if -exponent > _MOST_DIGITS:
            raise _TooLong
        return Decimal((0, (0,), min(exponent, 0)))
    written = len(digits) + exponent if exponent >= 0 else max(len(digits), -exponent)
    if written > _MOST_DIGITS:
        raise _TooLong
    return Decimal(format(parsed, "f"))


def _refuse_constant(_text: str) -> Any:
    raise _NotFinite


#: What :func:`_at_scale` returns for a number with a fraction digit past the scale.
_PAST_SCALE = object()


def _at_scale(value: Any, scale: int) -> Any:
    """A JSON number of a column whose type states *scale*, held at that scale; else *value* as it is.

    A scale of 0 gives an integer; any other gives the decimal with exactly *scale* fraction
    digits. Returns :data:`_PAST_SCALE` for a number with a fraction digit past the scale. A
    string, a boolean, a null and anything else that is not a number is returned as it came.
    """
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return value
    if isinstance(value, int):
        return value if scale == 0 else Decimal(f"{value}.{'0' * scale}")
    text = format(value, "f")
    whole, _, fraction = text.partition(".")
    fraction = fraction.rstrip("0")
    if len(fraction) > scale:
        return _PAST_SCALE
    if scale == 0:
        return int(whole)
    return Decimal(f"{whole}.{fraction.ljust(scale, '0')}")


def _is_too_long(value: Any) -> bool:
    """Whether *value*, an integer or a decimal, needs more than :data:`_MOST_DIGITS` digits
    written out (an integer is read by ``json`` up to 4300 digits; a scale pads zeros)."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value.bit_length() > 3322 and len(str(abs(value))) > _MOST_DIGITS
    if isinstance(value, Decimal):
        _, digits, exponent = value.as_tuple()
        if not isinstance(exponent, int):
            return False
        return (len(digits) + exponent if exponent >= 0 else max(len(digits), -exponent)) > (
            _MOST_DIGITS
        )
    return False


def _held(item: Any, scale: Optional[int], where: str, name: str) -> Any:
    """The value of one cell, held at its column's *scale* when the type states one.

    Refuses a number too long to write out, and one with a fraction digit past the scale,
    naming the column and the record's place and never the value.
    """
    held = item if scale is None else _at_scale(item, scale)
    if _is_too_long(held):
        raise SourceError(f"{where}: column {name!r} holds a number too long to read")
    if held is _PAST_SCALE:
        raise SourceError(
            f"{where}: column {name!r} holds a number with more fraction digits than the scale of "
            f"{scale} its type states"
        )
    return held


def _read_ndjson(path: Path, columns: Sequence[str], scales: Mapping[str, int]) -> SourceColumns:
    values: Dict[str, List[Any]] = {name: [] for name in columns}
    stated = {name: scales[name] for name in columns if name in scales}
    rows = 0
    try:
        handle = path.open("r", encoding="utf-8", newline="\n")
    except OSError as exc:
        raise SourceError(f"{path} could not be opened: {exc.strerror}") from None
    try:
        with handle:
            for number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                cells = _json_cells(line, columns, stated, f"{path} line {number}")
                for name, item in zip(columns, cells, strict=True):
                    values[name].append(item)
                rows += 1
    except UnicodeDecodeError:
        raise SourceError(f"{path} is not UTF-8 text") from None
    except OSError as exc:
        raise SourceError(f"{path} could not be read: {exc.strerror}") from None
    return SourceColumns(description=str(path), row_count=rows, values=values)


def _json_cells(
    text: str, columns: Sequence[str], scales: Mapping[str, int], where: str
) -> List[Any]:
    """The cells of *columns* in the JSON object *text* holds, each at its scale in *scales*.

    One record of a JSON-lines file and of a Kafka topic are read here alike. *where* names the
    record in a refusal (a file and a line, a topic and an offset); no value is ever repeated.
    """
    record = _json_object(text, where)
    row = {unicodedata.normalize("NFC", str(key)): item for key, item in record.items()}
    cells: List[Any] = []
    for name in columns:
        if name not in row:
            raise SourceError(f"column {name!r} is absent from {where}")
        cells.append(_held(_wire(row[name]), scales.get(name), where, name))
    return cells


def _json_object(line: str, where: str) -> Mapping[str, Any]:
    try:
        record = json.loads(line, parse_float=_exact_number, parse_constant=_refuse_constant)
    except _NotFinite:
        raise SourceError(
            f"{where} carries a number that is not a finite number: "
            "write a number as digits, with a decimal point or an exponent if it needs one"
        ) from None
    except _TooLong:
        raise SourceError(f"{where} holds a number too long to read") from None
    except json.JSONDecodeError as exc:
        raise SourceError(f"{where} is not JSON: {exc.msg}") from None
    except RecursionError:
        raise SourceError(f"{where} nests too deeply to read") from None
    except ValueError:
        # Python refuses an integer of more than 4300 digits (CVE-2020-10735).
        raise SourceError(f"{where} holds an integer too long to read") from None
    if not isinstance(record, dict):
        raise SourceError(f"{where} is a JSON {type(record).__name__}, not an object")
    return record


# ---------------------------------------------------------------------------
# DuckDB: CSV and Parquet files, and attached databases
# ---------------------------------------------------------------------------


def _quote_ident(name: str) -> str:
    """*name* as a quoted DuckDB identifier; a name with a control character is refused."""
    from fluid_build.providers._sql_safety import reject_control_chars

    try:
        reject_control_chars(name, "column or table name")
    except ValueError:
        raise SourceError("a column or table name holds a control character") from None
    return '"' + name.replace('"', '""') + '"'


def _selected(name: str, column_type: str) -> str:
    """The select expression for one column.

    A ``TIMESTAMP WITH TIME ZONE`` is selected as the UTC timestamp it denotes: the
    driver would otherwise build zone-aware values through ``pytz``, which the extra
    does not install, and the reading is the same instant either way.
    """
    quoted = _quote_ident(name)
    if column_type == "TIMESTAMP WITH TIME ZONE":
        return f"timezone('UTC', {quoted})"
    return quoted


def _described_error(exc: BaseException, subject: str, uri: Optional[str]) -> SourceError:
    """An error from ``DESCRIBE``, before any record is read, as a :class:`SourceError`.

    A catalog or binder error names a table or a column, and its text is kept. For a
    file, so is the text of an I/O or a permission error, which names the file. For a
    database (*uri* given), an I/O error can carry the server's own message, which can
    quote a value, so it is named by its class, like any other error (a CSV sniffing
    error quotes a line). A kept text has the URI's password masked.
    """
    import duckdb

    named: Tuple[type, ...] = (duckdb.CatalogException, duckdb.BinderException)
    if uri is None:
        named += (duckdb.IOException, duckdb.PermissionException)
    if not isinstance(exc, named):
        return _read_error(exc, subject)
    text = str(exc)
    if uri is not None:
        from fluid_build.cli.discover._jdbc_introspect import _error_text

        text = _error_text(exc, uri)
    return SourceError(f"{subject}: {text}")


def _read_error(exc: BaseException, subject: str) -> SourceError:
    """An error while records are read, named by its class alone: it can depend on a record."""
    return SourceError(
        f"{subject}: DuckDB raised {type(exc).__name__}; its message is not shown, "
        "because it can quote a record"
    )


#: DuckDB's threads on a held read's connection: for the read, and for the measuring a held read
#: is kept for. Each thread keeps its own state for a distinct count or a quantile, so memory grows
#: with the threads: measuring a million records of sixteen columns peaks near 0.7 GB on one
#: thread, 0.8 GB on two and 1.1 GB on four, about 1.6 times faster on two than on one.
MEASURE_THREADS = 2

#: The held types whose values come into Python as RFC 3339 instants, never as other text.
HELD_AS_INSTANTS = frozenset({"DATE", "TIMESTAMP", "TIMESTAMP_S", "TIMESTAMP_MS", "TIMESTAMP_NS"})

#: The name of the table a read is held in, on the read's own connection.
_HELD = "fluid_profile_read"

#: The types of a relation formed from another read and held beside this one: keys and counts.
_MOVED_TYPES = frozenset({"BIGINT", "HUGEINT", "INTEGER", "VARCHAR", "BOOLEAN"})

#: From how many records a Parquet file's read is held in DuckDB (:class:`HeldColumns`) and its
#: columns measured there; ``None`` holds no read. A CSV file is never held: it is read as text,
#: which DuckDB does not measure as the reader reads it. A smaller read runs as it always has: every column comes
#: into Python in one read (:func:`_fetch`) on DuckDB's own settings, and the connection is closed.
#: A held read keeps a DuckDB instance of its own and the measuring's working memory, a few tens of
#: megabytes that a small read's columns in Python do not reach; from about a hundred thousand
#: records measuring in DuckDB is faster and holds less than the columns in Python would.
HOLD_FROM_ROWS: Optional[int] = 100_000


class HeldColumns(Mapping[str, List[Any]]):
    """The columns of one read, held in a DuckDB table and brought into Python when asked.

    The records of a file are read once, whole, into a table on the read's own in-memory
    connection, which has no database scanner loaded (a database's records are brought into
    Python whole, and its connection closed), so every later question is asked of the same
    records. A column becomes a Python list (each value as the wire carries it, :func:`_wire`)
    the first time it is asked for, and is kept: a profile that measures a column in DuckDB
    never holds it in Python at all. Asking whether a column is here brings nothing into Python.

    *types* are the DuckDB types of the held columns. :meth:`query` runs SQL against the
    held table, named :data:`_HELD`, where each column is held under the name :meth:`sql`
    gives (``c0``, ``c1``, ...): a source column named ``rowid`` would otherwise stand in for
    the table's own row number, by which every column is read back in the read's order.
    """

    def __init__(
        self,
        con: Any,
        columns: Sequence[str],
        types: Mapping[str, str],
        subject: str,
        converted: Optional[Mapping[str, Callable[[Any], Any]]] = None,
        owner: Optional["_Owner"] = None,
    ) -> None:
        self._order = list(dict.fromkeys(columns))
        self._held_as = {name: _held_name(at) for at, name in enumerate(self._order)}
        self.types: Dict[str, str] = {name: types[name] for name in self._order}
        self._subject = subject
        self._converted: Dict[str, Callable[[Any], Any]] = dict(converted or {})
        # The columns this view has given. A column as held is kept by the owner, which every view
        # of these records (converting() makes more) shares, so it comes into Python once whichever
        # view asks; a converted one is kept by this view alone. The owner closes the connection
        # when the last view goes.
        self._lists: Dict[str, List[Any]] = {}
        self._owner = owner if owner is not None else _Owner(con)

    @property
    def _con(self) -> Any:
        return self._owner.con

    def __getitem__(self, name: str) -> List[Any]:
        held = self._lists.get(name)
        if held is not None:
            return held
        if name not in self.types:
            raise KeyError(name)
        alias = self._held_as[name]
        convert = self._converted.get(name)
        if convert is None:
            held = self._owner.column(alias, self._subject)
            self._lists[name] = held
            return held
        # Converted, the column is kept converted only: its values as held are kept when a view
        # asks for them as they are, not on the way to a conversion.
        found = self._owner.cached(alias)
        if found is None:
            found = self._owner.fetch(alias, self._subject)
        held = [convert(value) for value in found]
        self._lists[name] = held
        return held

    def __contains__(self, name: object) -> bool:
        return name in self.types

    def converting(self, converted: Mapping[str, Callable[[Any], Any]]) -> "HeldColumns":
        """The same held records, with each value of a column in *converted* passed through its
        function as the column is brought into Python, after any function this view already
        passes it through. A column so converted is no longer the held table's own values, so
        :meth:`converts` names it for the measuring in DuckDB."""
        functions = dict(self._converted)
        for name, function in converted.items():
            earlier = functions.get(name)
            functions[name] = function if earlier is None else _then(earlier, function)
        return HeldColumns(
            self._owner.con, self._order, self.types, self._subject, functions, self._owner
        )

    def converts(self, name: str) -> bool:
        """Whether column *name*'s values are converted on their way into Python."""
        return name in self._converted

    def __iter__(self) -> Iterator[str]:
        return iter(self._order)

    def __len__(self) -> int:
        return len(self._order)

    def in_python(self, name: str) -> bool:
        """Whether column *name*, as this view gives it, has been brought into Python."""
        if name in self._lists:
            return True
        return (
            name in self.types
            and name not in self._converted
            and self._owner.cached(self._held_as[name]) is not None
        )

    def sql(self, name: str) -> str:
        """Column *name* as SQL in the held table: the name it is held under."""
        return self._held_as[name]

    def query(self, sql: str, parameters: Sequence[Any] = ()) -> List[Tuple[Any, ...]]:
        """The rows of *sql*, asked of the held table (:data:`_HELD`, columns by :meth:`sql`).

        The SQL first passes the check every place that runs SQL from a contract makes
        (:func:`~fluid_build.providers._duckdb_sandbox.confine_connection_sql`): it refuses any
        SQL on a connection with a database scanner loaded. A failure is reported by its class
        alone, as a read's is: its text can quote a record.
        """
        from fluid_build.providers._duckdb_sandbox import confine_connection_sql

        self._owner.check_open()
        confine_connection_sql(self._owner.con, sql)
        try:
            rows: List[Tuple[Any, ...]] = self._owner.con.execute(sql, list(parameters)).fetchall()
        except Exception as exc:  # noqa: BLE001 - as a read's failure: it can depend on a record
            raise _read_error(exc, self._subject) from None
        return rows

    def same_records(self, other: object) -> bool:
        """Whether *other* is a view of the same held records (:meth:`converting` makes more)."""
        return isinstance(other, HeldColumns) and other._owner is self._owner

    def close(self) -> None:
        """Close the connection now. A column already in Python stays; no other can be asked."""
        self._owner.close()


def hold_rows(held: HeldColumns, types: Sequence[str], lists: Sequence[Sequence[Any]]) -> str:
    """Hold a relation formed elsewhere (another read's counts) beside the held read *held*.

    *lists* are its columns, one list each, of equal length, typed *types* (each one of
    :data:`_MOVED_TYPES`). They reach DuckDB as data (:func:`_move`), never as SQL. Returns the
    name of the table, whose columns are ``m0``, ``m1``, ...; it lives as long as the read.
    """
    owner, subject = held._owner, held._subject
    if len(types) != len(lists) or not types:
        raise ValueError("one type for each column, and at least one column")
    owner.check_open()
    name = owner.next_moved()
    try:
        _move(owner.con, name, [(f"m{at}", kind, lists[at]) for at, kind in enumerate(types)])
    except NotMoved:
        raise
    except Exception as exc:  # noqa: BLE001 - as a read's failure: it can depend on a record
        raise _read_error(exc, subject) from None
    return name


#: How the values of each type moved into DuckDB are laid out for it: a NumPy dtype, and what
#: stands in for a null (the null itself travels in a mask beside the values).
_MOVED_LAYOUT: Dict[str, Tuple[str, Any]] = {
    "BIGINT": ("int64", 0),
    "HUGEINT": ("int64", 0),  # values beyond 64 bits are refused: not moved this way
    "INTEGER": ("int64", 0),
    "BOOLEAN": ("bool", False),
    "VARCHAR": ("object", ""),
}


def _utf8(value: Any) -> bool:
    """Whether *value* is a string UTF-8 holds as it is: not one with a lone surrogate."""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class NotMoved(ValueError):
    """A value that does not fit the type it would be moved into DuckDB as: kept in Python."""


def _move(con: Any, table: str, columns: Sequence[Tuple[str, str, Sequence[Any]]]) -> None:
    """Create the temporary *table* on *con* from *columns*: ``(name, type, values)`` each.

    The values travel as NumPy arrays registered on the connection for one statement, a null as
    a mask beside them, so none is written into SQL and none is bound as a list parameter
    (DuckDB 1.5 binds a list of a few hundred thousand values in minutes; this takes
    milliseconds on 1.5 and 2.0 alike). The registered arrays are dropped as soon as the table
    holds the values. A value that does not fit its type exactly (a whole number past 64 bits,
    text that is not a string) raises :class:`NotMoved`, so the caller keeps it in Python.
    """
    import numpy as np

    from fluid_build.providers._duckdb_sandbox import confine_connection_sql

    arrays: Dict[str, Any] = {}
    selected: List[str] = []
    for at, (name, kind, values) in enumerate(columns):
        if kind not in _MOVED_TYPES:
            raise NotMoved(f"no relation of type {kind!r} is held")
        dtype, filler = _MOVED_LAYOUT[kind]
        present = [value is not None for value in values]
        filled = [filler if value is None else value for value in values]
        if kind == "VARCHAR" and not all(_utf8(value) for value in filled):
            raise NotMoved("text moved into DuckDB is strings that UTF-8 holds only")
        if kind == "BOOLEAN" and not all(isinstance(value, bool) for value in filled):
            raise NotMoved("booleans moved into DuckDB are booleans only")
        if dtype == "int64" and not all(
            isinstance(value, int) and not isinstance(value, bool) and -(2**63) <= value < 2**63
            for value in filled
        ):
            raise NotMoved("whole numbers moved this way fit 64 bits")
        arrays[f"v{at}"] = np.array(filled, dtype=dtype)
        arrays[f"n{at}"] = np.array([not each for each in present], dtype="bool")
        selected.append(f"CASE WHEN n{at} THEN NULL ELSE v{at}::{kind} END AS {name}")
    source = f"{table}_source"
    sql = f"CREATE TEMP TABLE {table} AS SELECT {', '.join(selected)} FROM {source}"
    confine_connection_sql(con, sql)
    con.register(source, arrays)
    try:
        con.execute(sql)
    finally:
        con.unregister(source)


def _listed_type(values: Sequence[Any]) -> Optional[str]:
    """The DuckDB type that holds every one of *values* as it is, or ``None``: whole numbers,
    text or booleans only, so a value comes back out exactly as it went in."""
    present = [value for value in values if value is not None]
    if not present or all(isinstance(value, str) for value in present):
        return "VARCHAR"
    if all(isinstance(value, bool) for value in present):
        return "BOOLEAN"
    if all(isinstance(value, int) and not isinstance(value, bool) for value in present) and all(
        -(2**63) <= value < 2**63 for value in present
    ):
        return "BIGINT"
    return None


def held_beside(read: SourceColumns) -> SourceColumns:
    """*read*, already in Python, held in DuckDB as well, or *read* itself.

    For a small read that a relationship joins to a read held in DuckDB, so that the two are
    counted there together. Held only when every column holds whole numbers, text or booleans
    alone (what comes back out of DuckDB is then the very values that went in) and the read
    declares no contributor: anything else stays as it is. Held on a connection of its own, as a
    file's read is, with no file or network.
    """
    if isinstance(read.values, HeldColumns) or read.owners is not None:
        return read
    names = list(read.values)
    if not names:
        return read
    types: Dict[str, str] = {}
    for name in names:
        found = _listed_type(read.values[name])
        if found is None:
            return read
        types[name] = found
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect

    try:
        con = secure_duckdb_connect(
            ":memory:", allow=DuckDBAllowlist.none(), config={"threads": MEASURE_THREADS}
        )
    except Exception:  # noqa: BLE001 - kept in Python, as it was read
        return read
    try:
        _move(
            con,
            _HELD,
            [(_held_name(at), types[name], read.values[name]) for at, name in enumerate(names)],
        )
    except Exception:  # noqa: BLE001 - kept in Python, as it was read
        con.close()
        return read
    held = HeldColumns(con, names, types, read.description)
    for at, name in enumerate(names):
        # the values already in Python are the ones a fetch would give back: kept, not fetched
        held._owner.keep(_held_name(at), list(read.values[name]))
    return replace(read, values=held)


def _held_name(at: int) -> str:
    """The name the column at position *at* of a read is held under: never a source's name."""
    return f"c{at}"


def _then(first: Callable[[Any], Any], second: Callable[[Any], Any]) -> Callable[[Any], Any]:
    """*first*, then *second*: one conversion passed through after another."""

    def both(value: Any) -> Any:
        return second(first(value))

    return both


class _Owner:
    """A read's connection, and its columns brought into Python as they are held.

    Every view of the read shares this. The connection closes when nothing holds this any more,
    or when :meth:`close` is called.
    """

    def __init__(self, con: Any) -> None:
        self.con = con
        self._columns: Dict[str, List[Any]] = {}
        self._closer = weakref.finalize(self, _close_quietly, con)
        self._moved = 0

    def next_moved(self) -> str:
        """The name of the next relation held beside the read (:func:`hold_rows`)."""
        name = f"{_HELD}_moved_{self._moved}"
        self._moved += 1
        return name

    def keep(self, alias: str, values: List[Any]) -> None:
        """Keep *values* as the column held as *alias*, in Python already."""
        self._columns[alias] = values

    def cached(self, alias: str) -> Optional[List[Any]]:
        """The column held as *alias*, if it is in Python already."""
        return self._columns.get(alias)

    def column(self, alias: str, subject: str) -> List[Any]:
        """The column held as *alias* in Python, brought there once and kept."""
        held = self._columns.get(alias)
        if held is None:
            held = self.fetch(alias, subject)
            self._columns[alias] = held
        return held

    def fetch(self, alias: str, subject: str) -> List[Any]:
        """The column held as *alias*, read from the connection, not kept here."""
        self.check_open()
        return _held_list(self.con, alias, subject)

    def check_open(self) -> None:
        if not self._closer.alive:
            raise RuntimeError("the read was closed: only its columns already in Python remain")

    def close(self) -> None:
        self._closer()


def _close_quietly(con: Any) -> None:
    try:
        con.close()
    except Exception:  # noqa: BLE001, S110 - closing at collection must not raise
        pass


def _fetch(
    con: Any,
    relation: str,
    columns: Sequence[str],
    *,
    subject: str,
    uri: Optional[str] = None,
) -> Tuple[int, Dict[str, List[Any]]]:
    """Read *columns* of *relation* (already quoted SQL) whole, in one read.

    One ``fetchall()``, never ``fetchmany()``: on DuckDB 2.0 a result read only
    partway keeps its connection busy (``providers/_duckdb_compat.first_row``).
    Every value is held in memory to be measured anyway.
    """
    try:
        described = con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
    except Exception as exc:  # noqa: BLE001 - every DuckDB failure is reported
        raise _described_error(exc, subject, uri) from None
    types = {row[0]: str(row[1]).upper() for row in described}
    missing = [name for name in columns if name not in types]
    if missing:
        raise SourceError("the source has no column " + ", ".join(repr(name) for name in missing))
    selected = [_selected(name, types[name]) for name in columns]
    # The driver reads +-infinity as the largest or smallest date it has, a real
    # date, so infinity is asked of DuckDB beside each date or timestamp column.
    infinite = [name for name in columns if types[name] in _MAY_BE_INFINITE]
    selected += [f"isinf({_quote_ident(name)})" for name in infinite]
    values: Dict[str, List[Any]] = {name: [] for name in columns}
    try:
        records = con.execute(f"SELECT {', '.join(selected)} FROM {relation}").fetchall()
        rows = len(records)
        for record in records:
            for name, flag in zip(infinite, record[len(columns) :], strict=True):
                if flag:
                    raise SourceError(
                        f"column {name!r} holds an infinite date or timestamp, "
                        "which FLUX cannot read"
                    )
            for name, item in zip(columns, record[: len(columns)], strict=True):
                values[name].append(_wire(item))
    except SourceError:
        raise
    except Exception as exc:  # noqa: BLE001 - every DuckDB failure is reported, none quoted
        raise _read_error(exc, subject) from None
    return rows, values


def _fetch_held(
    con: Any,
    relation: str,
    columns: Sequence[str],
    *,
    subject: str,
) -> Tuple[int, "HeldColumns"]:
    """Read *columns* of *relation* (already quoted SQL) whole, in one read, into a table.

    The records are copied into a table of *con*, which the returned columns keep open:
    they are read from the source once, and every later question (a column brought into
    Python, a measure run in DuckDB) is asked of that one copy. *con* is a file read's own
    connection, which has no database scanner loaded: a database's records come into Python
    through :func:`_fetch` instead, on the connection that reads it. A column asked for twice
    is held once.
    """
    columns = list(dict.fromkeys(columns))
    try:
        described = con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
    except Exception as exc:  # noqa: BLE001 - every DuckDB failure is reported
        raise _described_error(exc, subject, None) from None
    types = {row[0]: str(row[1]).upper() for row in described}
    missing = [name for name in columns if name not in types]
    if missing:
        raise SourceError("the source has no column " + ", ".join(repr(name) for name in missing))
    held_as = [_held_name(at) for at in range(len(columns))]
    try:
        rows, held_types = _hold(con, relation, columns, types, held_as)
    except SourceError:
        _drop_held(con)
        raise
    except Exception as exc:  # noqa: BLE001 - every DuckDB failure is reported, none quoted
        _drop_held(con)
        raise _read_error(exc, subject) from None
    return rows, HeldColumns(con, columns, held_types, subject)


def _hold(
    con: Any,
    relation: str,
    columns: Sequence[str],
    types: Mapping[str, str],
    held_as: Sequence[str],
) -> Tuple[int, Dict[str, str]]:
    """Copy *columns* of *relation* into the held table, each under its name in *held_as*.

    Returns the number of records and each column's type as held. A column that may hold an
    infinite value is refused here, naming the column as the source spells it.
    """
    pairs = list(zip(columns, held_as, strict=True))
    selected = [f"{_selected(name, types[name])} AS {alias}" for name, alias in pairs]
    con.execute(f"CREATE TEMP TABLE {_HELD} AS SELECT {', '.join(selected)} FROM {relation}")
    from fluid_build.providers._duckdb_compat import one_row

    rows = one_row(con.execute(f"SELECT count(*) FROM {_HELD}"))[0]
    by_alias = {row[0]: str(row[1]).upper() for row in con.execute(f"DESCRIBE {_HELD}").fetchall()}
    _refuse_infinite(
        con, [(name, alias) for name, alias in pairs if types[name] in _MAY_BE_INFINITE]
    )
    return rows, {name: by_alias[alias] for name, alias in pairs}


def _drop_held(con: Any) -> None:
    """Drop the held table, if there is one, leaving the connection as it was before the read."""
    try:
        con.execute(f"DROP TABLE IF EXISTS {_HELD}")
    except Exception:  # noqa: BLE001, S110 - the connection is closed by its owner anyway
        pass


def _held_list(con: Any, alias: str, subject: str) -> List[Any]:
    """The column held as *alias*, each value as the wire carries it, in the read's order."""
    try:
        rows = con.execute(f"SELECT {alias} FROM {_HELD} ORDER BY rowid").fetchall()
        return [_wire(item) for (item,) in rows]
    except Exception as exc:  # noqa: BLE001 - as a read's failure: it can depend on a record
        raise _read_error(exc, subject) from None


def _refuse_infinite(con: Any, infinite: Sequence[Tuple[str, str]]) -> None:
    """Refuse a date or timestamp column that holds +-infinity, naming the first one read.

    The driver reads +-infinity as the largest or smallest date it has, a real date, so
    infinity is asked of DuckDB: the first record that holds one, in the order the records
    were read, names the first of its columns that does. *infinite* pairs each such column's
    name with the name it is held under.
    """
    if not infinite:
        return
    flags = [f"isinf({alias})" for _, alias in infinite]
    from fluid_build.providers._duckdb_compat import first_row

    found = first_row(
        con.execute(
            f"SELECT {', '.join(flags)} FROM {_HELD} WHERE {' OR '.join(flags)} "
            "ORDER BY rowid LIMIT 1"
        )
    )
    if found is None:
        return
    name = next(name for (name, _), flag in zip(infinite, found, strict=True) if flag)
    raise SourceError(
        f"column {name!r} holds an infinite date or timestamp, which FLUX cannot read"
    )


def _read_file_with_duckdb(
    path: Path, kind: str, columns: Sequence[str], *, hold: bool = True
) -> SourceColumns:
    from fluid_build._optional import require

    require("duckdb", "profile", "fluid profile")
    from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist, secure_duckdb_connect
    from fluid_build.providers._sql_safety import quote_ansi_string_literal

    location = str(path)
    reader = (
        f"read_csv({quote_ansi_string_literal(location)}, all_varchar = true, header = true)"
        if kind == "csv"
        else f"read_parquet({quote_ansi_string_literal(location)})"
    )
    subject = f"{path} could not be read as {kind.upper()}"
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none().with_paths(location))
    try:
        if (
            not hold
            or HOLD_FROM_ROWS is None
            or kind != "parquet"
            or _count(con, reader) < HOLD_FROM_ROWS
        ):
            # Not held: the read every column comes into Python whole from, and the connection
            # closed, on DuckDB's own settings.
            rows, whole = _fetch(con, reader, columns, subject=subject)
            return SourceColumns(description=location, row_count=rows, values=whole)
    finally:
        con.close()
    held_con = secure_duckdb_connect(
        ":memory:",
        allow=DuckDBAllowlist.none().with_paths(location),
        config={"threads": MEASURE_THREADS},
    )
    try:
        rows, held = _fetch_held(held_con, reader, columns, subject=subject)
    except BaseException:
        held_con.close()
        raise
    return SourceColumns(description=location, row_count=rows, values=held)


def _count(con: Any, reader: str) -> int:
    """The records *reader* reads (from the Parquet file's metadata), or ``-1`` if it cannot count
    them: the whole read then runs and reports why, as before."""
    from fluid_build.providers._duckdb_compat import one_row

    try:
        return int(one_row(con.execute(f"SELECT count(*) FROM {reader}"))[0])
    except Exception:  # noqa: BLE001 - the read that follows reports it, by its own rules
        return -1


def _table_reference(alias: str, table: str) -> str:
    parts = table.split(".")
    if not 1 <= len(parts) <= 2 or not all(parts):
        raise SourceError("--table is a table name or schema.name")
    return ".".join([alias] + [_quote_ident(part) for part in parts])


def _read_database(source: str, kind: str, table: str, columns: Sequence[str]) -> SourceColumns:
    from fluid_build._optional import require

    require("duckdb", "profile", "fluid profile")
    from fluid_build.cli.discover._jdbc_introspect import _error_text, attach_jdbc_source

    shown = describe_source(source)
    if kind == "sqlite":
        # DuckDB's sqlite scanner creates a database at a path that does not exist.
        from fluid_build.cli.discover._jdbc_introspect import _parse_uri

        if not Path(_parse_uri(source, "sqlite")["path"]).is_file():
            raise SourceError(f"{shown} names no sqlite database file")
    try:
        # Typed by the operator on the command line, so it authenticates as the
        # operator's own client does (see build_attach_dsn). Read-only: a profile
        # reads, and nothing it runs can write to the source.
        attached = attach_jdbc_source(kind, source, operator_supplied=True, read_only=True)
    except ImportError as exc:
        raise SourceError(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - every connect failure is reported, masked
        # Nothing has been read yet, so a connect error quotes no record; its text
        # is shown with every reading of the URI's password masked.
        raise SourceError(f"{shown} could not be opened: {_error_text(exc, source)}") from None
    con = attached.connection
    try:
        relation = _table_reference(attached.alias, table)
        rows, values = _fetch(
            con,
            relation,
            columns,
            subject=f"table {table!r} of {shown} could not be read",
            uri=source,
        )
    finally:
        con.close()
    return SourceColumns(description=f"{shown} table {table}", row_count=rows, values=values)
