# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the first rows of a CSV file do not say of the others.

DuckDB looks at the first 20,480 rows, and what it finds there holds for the whole file:

* Where none of them has a text in quotes, it takes the file for one without quotes, by design
  (duckdb/duckdb#17599): a text in quotes further down keeps them, and one that holds the delimiter
  ends the read. Spark and pandas take ``"`` there, and so does :func:`csv_as_written`.
* In the first rows ``3.7`` makes ``DOUBLE`` of a column, and ``007`` or ``+41791234567`` a text.
  After them, in a column that had only whole numbers, the reader rounds ``3.7`` to ``4``, and drops
  the nought and the plus sign, without a word. So the text of every row is asked.
* In a column of dates it drops the time of ``2026-01-05 10:00:00``, in one of times the date, and
  in one of times without an offset the offset. Before DuckDB 2.0 a text that is no time at all is
  null in a column of times with an offset.
"""

from __future__ import annotations

import glob
import re
import unicodedata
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
    Tuple,
)

from fluid_build.providers._duckdb_compat import first_row, names_several_files, one_row
from fluid_build.providers._duckdb_types import quoted as _column
from fluid_build.providers._sql_safety import quote_ansi_string_literal as _quoted

#: The rows of the ``DESCRIBE`` of a select.
Describe = Callable[[str], Sequence[Any]]
#: The quote of a CSV file as RFC 4180 has it, and as DuckDB's ``COPY`` writes it.
CSV_QUOTE = "quote = '\"', escape = '\"'"
#: What DuckDB calls a column of whole numbers.
WHOLE_GUESSED = ("BIGINT", "HUGEINT", "UBIGINT")
#: What DuckDB 2.0 calls one with a mark for thousands, as in ``1,000``, or with 39 digits and more.
_LONG = "BIGNUM"
#: The texts of a number that DuckDB takes for a text where it looks at them.
_TAKEN_FOR_TEXT = r"^\s*(\+|0[0-9]|[0-9][0-9_]*_)"
#: The types of which a text can hold more than they keep: what every such text has, which is told
#: fast, and the pattern of one: a time of day, a date or an offset, where it is not nought.
TIMES = {
    "DATE": ("length({0}) > 10", "[T ]([0-9]*[1-9][0-9]*:|[0-9]+:.*[1-9])"),
    "TIME": (
        "length({0}) > 8",
        "[0-9][-/][0-9]+[-/][0-9]|[+-][0-9:]*[1-9]",
    ),
    "TIMESTAMP": (
        "contains({0}, '+') OR contains(substr({0}, 11), '-')",
        r":[0-9.]+\s*[+-][0-9:]*[1-9]",
    ),
}
_WITH_AN_OFFSET = "TIMESTAMP WITH TIME ZONE"
#: The options with which the contract says how the dates of a type are written. DuckDB ends at one
#: that is written otherwise.
_FORMATS = {
    "DATE": ("dateformat", "date_format"),
    "TIMESTAMP": ("timestampformat", "timestamp_format"),
    _WITH_AN_OFFSET: ("timestampformat", "timestamp_format"),
}
#: The ``types`` of a read, as :func:`with_types` writes them, and one of them.
_ONE_TYPE = "'(?:[^']|'')*': '(?:[^']|'')*'"
_TYPES = re.compile(rf", types=\{{({_ONE_TYPE}(?:, {_ONE_TYPE})*)\}}")
_TYPE = re.compile(r"'((?:[^']|'')*)': '((?:[^']|'')*)'")


def types_of(described: Sequence[Any]) -> Dict[str, str]:
    """``{column: type}`` of the rows of a ``DESCRIBE``."""
    return {str(row[0]): str(row[1]) for row in described}


class _Seen(NamedTuple):
    """What the text of every row says."""

    rows: int
    texts: Any  # a sum over the texts, without the quotes in them
    quotes: int
    unlike: Dict[str, int]  # of columns of whole numbers or times: the rows that may hold more


def csv_as_written(
    con: Any,
    select_sql: str,
    describe: Describe,
    skip: AbstractSet[str] = frozenset(),
    added: AbstractSet[str] = frozenset(),
    times: Mapping[str, str] = MappingProxyType({}),
) -> Tuple[str, Dict[str, LateNumbers]]:
    """``select_sql``, a ``SELECT * FROM read_csv...(...)``, with the usual quotes where they first
    come late, and its :func:`late_numbers`. A file without either is read once for it.

    The quote is taken where ``select_sql`` names none and DuckDB finds none. A file that has no
    quote at all, that cannot be read with it, or that gives other rows then but for these quotes,
    is read as it was: so is one of several files that has its texts in ``'``. ``skip`` and
    ``added`` are lower-cased names: of columns whose numbers are not looked at, and of those that
    are not in the file, as a folder names them, or the option ``filename``. ``times`` are columns of
    dates and times with the type that they are read in."""
    described = types_of(describe(select_sql))
    columns = {
        name: times.get(name, said) for name, said in described.items() if name.lower() not in added
    }
    looked_at = _looked_at(select_sql, columns, skip)
    seen = _seen(con, select_sql, list(columns), looked_at)
    if (seen is None or seen.quotes) and _finds_no_quote(con, select_sql):
        quoted = with_option(select_sql, CSV_QUOTE)
        # Another header or other types: a quote in the first rows that is text.
        if list(types_of(describe(quoted)).items()) == list(described.items()):
            now = _seen(con, quoted, list(columns), looked_at)
            if now and (seen is None or (now[:2] == seen[:2] and now.quotes < seen.quotes)):
                select_sql, seen = quoted, now
    if seen is None:
        ends_early(con, select_sql, list(columns))
        return select_sql, {}
    read = with_types(select_sql, times) if times else select_sql
    return select_sql, _late(con, read, looked_at, seen.unlike)


class LookFailedError(RuntimeError):
    """A second read of a source ends before the last row, and the first one does not."""


def ends_early(con: Any, select_sql: str, columns: Sequence[str]) -> None:
    """Raise where ``select_sql`` reads its last row: then the look beside it has failed, and the
    run does not end by itself."""
    asked = f"SELECT sum(hash({', '.join(_column(name) for name in columns)}))"
    try:
        con.execute(f"{asked} FROM ({select_sql})").fetchall()  # nosec B608
    except Exception:  # noqa: BLE001 - the run's own read says why
        return
    raise LookFailedError


def _finds_no_quote(con: Any, select_sql: str) -> bool:
    """Whether the read names no quote, and DuckDB finds none."""
    if _option(select_sql, "quote"):
        return False
    if names_several_files(con, select_sql):  # sniff_csv looks at one file only
        return True
    call = select_sql.split("(", 1)[1]
    sniffed = first_row(con.execute(f"SELECT Quote FROM sniff_csv({call}"))  # nosec B608
    return bool(sniffed and sniffed[0] == "(empty)")


def _seen(
    con: Any, select_sql: str, columns: Sequence[str], looked_at: Mapping[str, str]
) -> Optional[_Seen]:
    """``None`` where a row has another number of columns."""
    # A text of two quotes is no value with quotes, and a text without.
    bare = ", ".join(f"""coalesce(replace({_column(name)}, '"', ''), '')""" for name in columns)
    texts = ", ".join(_column(name) for name in columns)
    unlike = [f"count_if({_unlike(name, said)})" for name, said in looked_at.items()]
    quotes = f"sum(length(concat({texts})) - length(concat({bare})))"
    asked = ", ".join(["count(*)", f"sum(hash({bare}))", quotes, *unlike])
    try:
        row = first_row(con.execute(f"SELECT {asked} FROM ({_as_text(select_sql)})"))  # nosec B608
    except Exception:  # noqa: BLE001 - its text can hold a value
        return None
    if not row:
        return None
    return _Seen(row[0], row[1], int(row[2] or 0), dict(zip(looked_at, row[3:], strict=True)))


# ── Numbers and times ────────────────────────────────────────────────────


class LateNumbers(NamedTuple):
    """What a column of whole numbers holds besides plain ones, and one of dates or times besides
    what its type keeps."""

    texts: int = 0  # numbers that are a text in the first rows, such as 007
    fractions: int = 0
    large: int = 0  # whole numbers that a double does not hold
    others: int = 0  # whole numbers that are none for a double, such as 0x1F
    times: int = 0  # dates with a time, times with a date or an offset, and what is no time


def late_numbers(
    con: Any, select_sql: str, types: Mapping[str, str], skip: AbstractSet[str] = frozenset()
) -> Dict[str, LateNumbers]:
    """The columns of ``select_sql``, a ``SELECT * FROM read_csv...(...)`` with the ``types``, that
    the first rows show as whole numbers, dates or times, and another row shows to be more.
    ``skip``: lower-cased names of columns that are not looked at."""
    looked_at = _looked_at(select_sql, types, skip)
    asked = {name: _unlike(name, said) for name, said in looked_at.items()}
    return _late(con, select_sql, looked_at, _counted(con, select_sql, asked))


def _looked_at(select_sql: str, types: Mapping[str, str], skip: AbstractSet[str]) -> Dict[str, str]:
    times = [
        said
        for said in (*TIMES, _WITH_AN_OFFSET)
        if not _option(select_sql, *_FORMATS.get(said, ("no option",)))
    ]
    return {
        name: said
        for name, said in types.items()
        if said in (*WHOLE_GUESSED, _LONG, *times) and name.lower() not in skip
    }


def _unlike(name: str, said: str) -> str:
    """Whether ``name`` holds no plain whole number, which is the text of itself, or may hold more
    than a date or a time: this is told some times faster than a pattern."""
    column = _column(name)
    if said == _WITH_AN_OFFSET:
        return f"{column} IS NOT NULL AND TRY_CAST({column} AS TIMESTAMPTZ) IS NULL"
    if said in TIMES:
        return TIMES[said][0].format(column)
    return f"CAST(TRY_CAST({column} AS {said}) AS VARCHAR) IS DISTINCT FROM {column}"


def _late(
    con: Any, select_sql: str, types: Mapping[str, str], unlike: Mapping[str, int]
) -> Dict[str, LateNumbers]:
    """What the columns of ``types`` hold late, of those with an ``unlike`` row."""
    found = [name for name, count in unlike.items() if count]
    times = {
        name: holds_more_than(types[name], _column(name)) for name in found if types[name] in TIMES
    }
    counts = {
        **_counted(con, select_sql, times),
        **_no_times(con, select_sql, [name for name in found if types[name] == _WITH_AN_OFFSET]),
    }
    numbers = _numbers(
        con, select_sql, [name for name in found if types[name] in (*WHOLE_GUESSED, _LONG)]
    )
    # A Parquet file has a text for a BIGNUM, and another type would change that one.
    counts.update(
        (name, late.texts + late.fractions)
        for name, late in numbers.items()
        if types[name] == _LONG
    )
    return {
        **numbers,
        **{name: LateNumbers(times=count) for name, count in counts.items() if count},
    }


def holds_more_than(said: str, text: str) -> str:
    """Whether ``text``, the SQL of one, holds more than the type ``said`` of :data:`TIMES` keeps."""
    return f"regexp_matches(trim({text}), {_quoted(TIMES[said][1])})"


def _no_times(con: Any, select_sql: str, names: Sequence[str]) -> Dict[str, int]:
    """In how many rows the read has nothing for a text of each column. DuckDB 2.0 ends there, or
    drops the row where the contract says ``ignore_errors``."""
    if not names or is_on(select_sql, "ignore_errors"):
        return {}
    asked = ", ".join(
        f"count_if(w.{column} IS NULL AND t.{column} IS NOT NULL)" for column in map(_column, names)
    )
    rows = f"({select_sql}) AS w POSITIONAL JOIN ({_as_text(select_sql)}) AS t"
    try:
        counts = first_row(con.execute(f"SELECT {asked} FROM {rows}"))  # nosec B608
    except Exception:  # noqa: BLE001 - its text can hold a value
        ends_early(con, select_sql, names)
        return {}
    return dict(zip(names, counts or (), strict=True))


def _numbers(con: Any, select_sql: str, names: Sequence[str]) -> Dict[str, LateNumbers]:
    asked: Dict[str, str] = {}
    for name in names:
        text, double, decimal = _column(name), *_as_numbers(name, select_sql)
        pattern = _TAKEN_FOR_TEXT
        if "." not in (_point(select_sql), *_option(select_sql, "thousands")):
            pattern += r"|\."
        asked[f"{name} texts"] = f"regexp_matches({text}, {_quoted(pattern)})"
        asked[f"{name} fractions"] = (
            f"(isfinite({double}) AND {double} % 1 <> 0) OR {decimal} % 1 <> 0"
        )
        asked[f"{name} large"] = _too_large(name, select_sql)
        asked[f"{name} others"] = f"{double} IS NULL AND {text} IS NOT NULL"
    counts = _counted(con, select_sql, asked)
    found = {
        name: LateNumbers(*(counts[f"{name} {what}"] for what in LateNumbers._fields[:4]))
        for name in names
    }
    return {name: late for name, late in found.items() if late.texts or late.fractions}


def too_large_for_a_double(con: Any, select_sql: str, names: Sequence[str]) -> List[str]:
    """Those of ``names`` that hold a whole number that a double does not."""
    asked = {name: _too_large(name, select_sql) for name in names}
    return [name for name, count in _counted(con, select_sql, asked).items() if count]


def not_of_their_type(con: Any, select_sql: str, types: Mapping[str, str]) -> List[str]:
    """The columns of ``types`` with a text that is none of its type as SQL writes it."""
    asked = {
        name: f"TRY_CAST({_column(name)} AS {said}) IS NULL AND {_column(name)} IS NOT NULL"
        for name, said in types.items()
        if said != "VARCHAR"
    }
    return [name for name, count in _counted(con, select_sql, asked).items() if count]


def _as_numbers(name: str, select_sql: str) -> Tuple[str, str]:
    number = _as_written_in_sql(_column(name), select_sql)
    return f"TRY_CAST({number} AS DOUBLE)", f"TRY_CAST({number} AS DECIMAL(38,18))"


def _too_large(name: str, select_sql: str) -> str:
    double, decimal = _as_numbers(name, select_sql)
    number = _as_written_in_sql(_column(name), select_sql)
    return (
        f"({decimal} IS NULL OR {decimal} % 1 = 0) AND "
        f"TRY_CAST({double} AS HUGEINT) <> TRY_CAST({number} AS HUGEINT)"
    )


def _counted(con: Any, select_sql: str, asked: Mapping[str, str]) -> Dict[str, int]:
    """In how many rows each condition of ``asked`` holds for the text of the columns."""
    if not asked:
        return {}
    listed = ", ".join(f"count_if({condition})" for condition in asked.values())
    read = f"SELECT {listed} FROM ({_as_text(select_sql)})"  # nosec B608
    return dict(zip(asked, con.execute(read).fetchall()[0], strict=True))


def _as_text(select_sql: str) -> str:
    """``select_sql``, the read of a CSV file, with each column as its text. Not by ``types``: of
    several files each has to have a column that they name, and an empty one has none."""
    call, options = _call_and_options(select_sql)
    options = re.sub(_FLAG.format("all_varchar"), "", _TYPES.sub("", options), flags=re.IGNORECASE)
    return f"{call}{options}, all_varchar=true)"


def with_types(select_sql: str, types: Mapping[str, str]) -> str:
    """``select_sql``, the read of a CSV file, with ``types`` for its columns, and those that it
    names already for others."""
    call, options = _call_and_options(select_sql)
    had = _TYPES.search(options)
    said = {name.replace("''", "'"): kind for name, kind in _TYPE.findall(had[1])} if had else {}
    asked = {name.lower() for name in types}
    said = {**{name: kind for name, kind in said.items() if name.lower() not in asked}, **types}
    listed = ", ".join(f"{_quoted(name)}: {_quoted(kind)}" for name, kind in said.items())
    rest = options[: had.start()] + options[had.end() :] if had else options
    return f"{call}{rest}, types={{{listed}}})"


def with_option(select_sql: str, option: str) -> str:
    """``select_sql``, the read of a file, with one more ``option``, before the others."""
    call, options = _call_and_options(select_sql)
    return f"{call}, {option}{options})"


_TEXT = "'(?:[^']|'')*'"
#: The options of a read, after the file or the list of files.
_FILES = rf"\[{_TEXT}(?:, {_TEXT})*\]|{_TEXT}"
_OPTIONS = re.compile(rf".*?read_\w+\((?:{_FILES})(.*)\)\Z", re.DOTALL)


def _call_and_options(select_sql: str) -> Tuple[str, str]:
    """``SELECT * FROM read_csv('a.csv'`` and ``, header=true``, without the bracket after it."""
    call = _OPTIONS.match(select_sql)
    return (select_sql[: call.start(1)], call[1]) if call else (select_sql[:-1], "")


def _option(select_sql: str, *names: str) -> List[str]:
    """What the read is given for the option of one of these ``names``."""
    call = _OPTIONS.match(select_sql)
    asked = rf", (?:{'|'.join(names)})\s*:?=\s*'((?:[^']|'')*)'"
    return re.findall(asked, call[1], re.IGNORECASE) if call else []


_FLAG = r", {0}\s*:?=\s*'?(-?\w+)'?"


def is_on(select_sql: str, name: str) -> bool:
    """Whether the read has the option ``name``, and not as false."""
    call = _OPTIONS.match(select_sql)
    given = re.findall(_FLAG.format(name), call[1], re.IGNORECASE) if call else []
    return any(value.lower() not in ("false", "0") for value in given)


#: What ``sniff_csv`` finds out about a CSV file, and the options that say it. DuckDB holds every
#: file to the date formats of the first one. The rest it takes for a later one too where that gives
#: the same columns, and else finds it out anew.
_DATES = {
    "DateFormat": ("dateformat", "date_format"),
    "TimestampFormat": ("timestampformat", "timestamp_format"),
}
_DIALECT = {
    **_DATES,
    "Delimiter": ("delim", "sep", "delimiter"),
    "Quote": ("quote",),
    "Escape": ("escape",),
    "HasHeader": ("header",),
}
#: The options without which a line of a file is read otherwise, or not at all.
_OF_A_LINE = (
    r", (compression|encoding|comment|new_line|null_padding|ignore_errors|strict_mode"
    r"|max_line_size|maximum_line_size|buffer_size)\s*:?=\s*('(?:[^']|'')*'|\w+)"
)
#: The options for a table of rejected rows, which a read by name cannot have.
_REJECTS = r", (?:store_rejects|rejects_\w+)\s*:?=\s*(?:'(?:[^']|'')*'|\w+)"


def by_name(con: Any, select_sql: str) -> List[str]:
    """``select_sql``, the read of several files, with the columns of each of them by name: the
    ways to read it, of which the first one is right that holds the same rows. By name DuckDB finds
    out about each CSV file by itself. ``05/01/2026`` is then January in one file and May in
    another, and ``x;1`` in a file of one column is two values."""
    call, options = _call_and_options(select_sql)
    off = re.sub(_FLAG.format("union_by_name"), "", options, flags=re.IGNORECASE)
    if is_on(select_sql, "store_rejects"):
        off = re.sub(_REJECTS, "", off, flags=re.IGNORECASE) + ", ignore_errors=true"
    found: Dict[str, str] = {}
    if "read_csv" in call.lower():
        found = _of_the_first_file(con, call.split("(", 1)[1], options)
    dates = [said for what, said in found.items() if what in _DATES]
    ways = [dates] if len(dates) == len(found) else [dates, list(found.values())]
    return [with_option(f"{call}{off})", ", ".join(["union_by_name=true", *way])) for way in ways]


_NO_PATTERN = re.compile(r"\[([*?\[])\]")


def as_a_file(name: str) -> str:
    """``name``, as DuckDB lists it, in its SQL, where ``a[1].csv`` is a pattern for ``a1.csv``."""
    return _quoted(glob.escape(name))


def files_with_a_byte(con: Any, select_sql: str, asked: str = " LIMIT 10") -> Optional[str]:
    """``select_sql``, the read of CSV files, without those that do not have a byte, or ``None``
    where none has one. Such a file has no column, and DuckDB, which asks the first ten files for a
    column that it is given the type of, ends at it. It is a file without rows. ``asked`` says how
    many files are looked at first: where each of them has a byte, the read stays as it is."""
    call, options = _call_and_options(select_sql)
    read, files = call.split("(", 1)
    if re.match(r"'https?:", files, re.IGNORECASE):
        return select_sql
    first = _files(con, files, "" if is_on(select_sql, "files_to_sniff") else asked)
    if not first or all(sizes_of(con, first).values()):
        return select_sql
    sizes = sizes_of(con, _files(con, files))
    kept = [as_a_file(file) for file, size in sizes.items() if size]
    if not kept:
        return None
    listed = kept[0] if len(kept) == 1 else f"[{', '.join(kept)}]"
    every = _types_of_folders(con, files, options)
    now = _types_of_folders(con, listed, options)
    other = {name: every[name] for name, said in now.items() if every.get(name, said) != said}
    return with_folder_types(f"{read}({listed}{options})", other)


def _types_of_folders(con: Any, files: str, options: str) -> Dict[str, str]:
    """The types that DuckDB gives the columns which the folders of ``files`` name. Each folder
    counts, and no file is read: the one column has a name that no folder can have."""
    said = "".join(re.findall(r", hive_\w+\s*:?=\s*'?\w+'?", options))
    line = "columns={'/': 'VARCHAR'}, auto_detect=false, header=false"
    found = con.execute(f"DESCRIBE SELECT * FROM read_csv({files}, {line}{said})")  # nosec B608
    return {name: kind for name, kind in types_of(found.fetchall()).items() if name != "/"}


_FOLDER_TYPES = re.compile(r", hive_types=\{(.*)\}\)\Z", re.DOTALL)


def with_folder_types(select_sql: str, types: Mapping[str, str]) -> str:
    """``select_sql``, a read of files, with ``types`` for columns that the folders name, as the
    folders spell them, and with those that this function gave it before."""
    given = _FOLDER_TYPES.search(select_sql)
    every = dict(re.findall(r"('(?:[^']|'')*'): (\w+)", given[1])) if given else {}
    every.update((_quoted(name), kind) for name, kind in types.items())
    if not every:
        return select_sql
    listed = ", ".join(f"{name}: {kind}" for name, kind in every.items())
    return f"{select_sql[: given.start() if given else -1]}, hive_types={{{listed}}})"


def sizes_of(con: Any, files: Sequence[str]) -> Dict[str, int]:
    """``{file: its bytes}``, in the order of ``files``. The content is not read."""
    listed = ", ".join(map(as_a_file, files))
    rows = con.execute(f"SELECT filename, size FROM read_blob([{listed}])").fetchall()  # nosec B608
    found = {str(row[0]): int(row[1]) for row in rows}
    return {file: found.get(file, 1) for file in files}


def lines_before_the_header(con: Any, select_sql: str) -> int:
    """How many lines DuckDB leaves out before the header of the first of several files, where the
    read does not say it. DuckDB 2.0 leaves out as many of a later file that has none."""
    call, options = _call_and_options(select_sql)
    said = re.search(r", skip\s*:?=", options, re.IGNORECASE)
    if said or is_on(select_sql, "union_by_name") or not names_several_files(con, select_sql):
        return 0
    return _lines_of(con, _first_file(con, call.split("(", 1)[1]), options)


def rows_of(con: Any, select_sql: str) -> int:
    return int(one_row(con.execute(f"SELECT count(*) FROM ({select_sql})"))[0])  # nosec B608


def files_without_such_lines(con: Any, select_sql: str) -> List[str]:
    """The later files that have no line before their header."""
    call, options = _call_and_options(select_sql)
    later = _files(con, call.split("(", 1)[1])[1:]
    return [file for file in later if not _lines_of(con, as_a_file(file), options)]


def _lines_of(con: Any, file: str, options: str) -> int:
    asked = f"SELECT SkipRows FROM sniff_csv({file}{options})"  # nosec B608
    return int((first_row(con.execute(asked)) or (0,))[0])


def _files(con: Any, files: str, most: str = "") -> List[str]:
    """The names of ``files``, the argument of a read, which is no URL."""
    if files.startswith("["):  # as :func:`files_with_a_byte` writes them
        rows = con.execute(f"SELECT unnest({files}){most}").fetchall()  # nosec B608
        return [_NO_PATTERN.sub(r"\1", str(row[0])) for row in rows]
    rows = con.execute(f"SELECT file FROM glob({files}){most}").fetchall()  # nosec B608
    return [str(row[0]) for row in rows]


def _each_file(con: Any, files: str, most: str = "") -> List[str]:
    """Each of ``files``, the argument of a read, in SQL. A URL is one file."""
    if re.match(r"'https?:", files, re.IGNORECASE):
        return [files]
    return [as_a_file(name) for name in _files(con, files, most)]


def _first_file(con: Any, files: str) -> str:
    return (_each_file(con, files, " LIMIT 1") or ["''"])[0]


def headers(
    con: Any, select_sql: str, names: AbstractSet[str]
) -> Iterator[Tuple[List[str], List[str]]]:
    """The columns of each CSV file of ``select_sql`` that has one of ``names``, lower-cased, and
    the texts of its header. DuckDB takes the spaces around these away."""
    call, options = _call_and_options(select_sql)
    for file in _each_file(con, call.split("(", 1)[1]):
        asked = (
            f"SELECT Columns, SkipRows, Delimiter, Quote, Escape FROM sniff_csv({file}{options})"
        )
        found, skip, *marks = one_row(con.execute(asked))  # nosec B608
        columns = [str(column["name"]) for column in found]
        if not any(column.lower() in names for column in columns):
            continue
        said = dict(re.findall(_OF_A_LINE, options, re.IGNORECASE))
        if is_on(select_sql, "store_rejects"):
            said["ignore_errors"] = "true"
        for name, mark in zip(("delim", "quote", "escape"), marks, strict=True):
            said[name] = _quoted("" if mark == "(empty)" else str(mark))
        said = {**said, "skip": str(skip), "header": "false", "all_varchar": "true"}
        listed = ", ".join(f"{name}={value}" for name, value in said.items())
        row = one_row(
            con.execute(f"SELECT * FROM read_csv({file}, {listed}) LIMIT 1")
        )  # nosec B608
        texts = [str("" if text is None else text).strip() for text in row]
        if is_on(select_sql, "normalize_names"):
            texts = [_normalized(text) for text in texts]
        yield columns, [*texts, *[""] * (len(columns) - len(texts))]


def _normalized(text: str) -> str:
    """``text`` as the option ``normalize_names`` makes a name of it."""
    plain = re.sub(r"[^\w\s]", "", unicodedata.normalize("NFKD", text), flags=re.ASCII)
    return re.sub(r"\s+", "_", plain.strip()).lower()


def _of_the_first_file(con: Any, files: str, options: str) -> Dict[str, str]:
    """What DuckDB finds out about the first of ``files``, the argument of a read, as the options of
    one, but for what ``options`` name."""
    try:
        sniffed = con.execute(
            f"SELECT {', '.join(_DIALECT)} "  # nosec B608
            f"FROM sniff_csv({_first_file(con, files)}{options})"
        )
        found = first_row(sniffed) or ()
    except Exception:  # noqa: BLE001 - the read by name then finds it out, or fails
        return {}
    said = {}
    for (what, names), value in zip(_DIALECT.items(), found, strict=False):
        if value is None or re.search(rf", (?:{'|'.join(names)})\s*:?=", options, re.IGNORECASE):
            continue
        text = "" if value == "(empty)" else str(value)
        said[what] = f"{names[0]}={text.lower() if isinstance(value, bool) else _quoted(text)}"
    return said


def _point(select_sql: str) -> str:
    return (_option(select_sql, "decimal_separator", "dec") or ["."])[0]


def _as_written_in_sql(text: str, select_sql: str) -> str:
    """``text``, a number as the file writes it, as a cast takes it."""
    for thousands in _option(select_sql, "thousands"):
        text = f"replace({text}, {_quoted(thousands)}, '')"
    point = _point(select_sql)
    return text if point == "." else f"replace({text}, {_quoted(point)}, '.')"
