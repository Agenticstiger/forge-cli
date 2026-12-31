# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A CSV file has no types: what a DuckDB build of a FLUID 0.8 contract reads it with.

DuckDB guesses the type of a CSV column from a sample. From 0.8 on the type the expose declares
is handed to the reader (``types =``), so the schema gate and the load see what the contract
says. A declared type is handed over only where it changes no value without a word. An earlier
contract reads as it did.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

from fluid_build._errors import FluidUserError
from fluid_build._schema_versions import from_08_on
from fluid_build.observability.secret_redactor import redact_secret_text
from fluid_build.providers._sql_safety import quote_ansi_string_literal, quote_identifier_for
from fluid_build.util.location_scheme import url_scheme

from .._masking import masked_column_types

#: ``{column, lower-cased: (DuckDB type, type as declared)}``.
Declared = Dict[str, Tuple[str, str]]
#: A type of the contract to DuckDB's, as the runner's ``_json_column_type`` reads it.
MapType = Callable[[str, str], str]

_WHOLE = ("INTEGER", "BIGINT")
#: What the reader may take a column of whole numbers for. ``VARCHAR``: a leading zero, a space.
#: ``DOUBLE``: "3.0", or a fraction, which stops the stream.
_MAY_BE_WHOLE = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "DOUBLE", "VARCHAR")
#: The guesses a temporal type is read over without dropping a time or an offset.
_DROPS_NOTHING = {
    "DATE": ("DATE",),
    "TIME": ("TIME",),
    "TIMESTAMP": ("TIMESTAMP", "DATE"),
    "TIMESTAMPTZ": ("TIMESTAMP WITH TIME ZONE", "TIMESTAMP", "DATE"),
}
_FRACTION = "TRY_CAST({column} AS DECIMAL(38,18)) % 1 <> 0"
#: The entry of ``ctx.extras`` that keeps what each stream of a run is read with.
_READS = "csv_declared_types"


class CsvValueError(RuntimeError):
    """A value the declared type would change. The text holds no value."""


def applies(ctx: Any) -> bool:
    """Whether the build reads CSV with the declared types: a file or URL, from FLUID 0.8 on."""
    reader = ctx.source.reader
    return (
        ctx.source.kind in ("filesystem", "http")
        and ((reader.format if reader else None) or "csv").lower() == "csv"
        and from_08_on(ctx.contract.get("fluidVersion"))
    )


def warn_options_not_read(ctx: Any, log: logging.Logger) -> None:
    """One warning naming the reader options that are a list or a mapping, which reach no read."""
    if not applies(ctx) or ctx.source.reader is None:
        return
    names = [
        str(name)
        for name, value in dict(ctx.source.reader.options).items()
        if not isinstance(value, (bool, int, float, str))
    ]
    if names:
        log.warning(
            "duckdb.reader.option_not_read option=%s: the CSV reader is handed no list or "
            "mapping. Declare the column types in the expose's contract.schema.",
            ",".join(names),
        )


def _declared(expose: Optional[Mapping[str, Any]], map_type: MapType) -> Declared:
    """The expose's columns that have a DuckDB type to hand over. A masked column is read as its
    text, which is what gets masked."""
    masked = masked_column_types(expose)
    found: Declared = {}
    for column in ((expose or {}).get("contract") or {}).get("schema") or []:
        if not isinstance(column, Mapping) or not column.get("name"):
            continue
        name, said = str(column["name"]), str(column.get("type") or "")
        try:
            duck = "VARCHAR" if name.lower() in masked else map_type(name, said)
        except FluidUserError:
            continue  # no type the runner is sure of: the reader's guess and the gate have it
        found[name.lower()] = (duck, said)
    return found


def select_as_declared(
    con: Any,
    ctx: Any,
    stream: str,
    select_sql: str,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> str:
    """``select_sql``, a ``read_csv_auto`` call, with the declared types handed to the reader.

    The answer is kept for the run: the gate, the masking check and the load ask for the same
    stream, and each DESCRIBE and check reads the file, or fetches the URL, again."""
    kept: Dict[Tuple[str, str, str], Tuple[str, str]] = ctx.extras.setdefault(_READS, {})
    key = (ctx.run_id, stream, select_sql)
    if key not in kept:
        try:
            declared = _declared(expose, map_type)
            kept[key] = _typed_read(con, ctx, stream, select_sql, declared), ""
        except CsvValueError as exc:
            kept[key] = select_sql, str(exc)
    read, stopped = kept[key]
    if stopped:
        raise CsvValueError(stopped)
    return read


def _typed_read(con: Any, ctx: Any, stream: str, select_sql: str, declared: Declared) -> str:
    if not declared:
        return select_sql
    typed: Dict[str, str] = {}
    judged: Declared = {}
    # Only names the file has: the reader refuses a type for any other.
    for row in con.execute(f"DESCRIBE {select_sql}").fetchall():
        name, guess = str(row[0]), str(row[1])
        duck, said = declared.get(name.lower(), ("", ""))
        if duck in _WHOLE:
            if guess in _MAY_BE_WHOLE:  # judged: the reader rounds "3.7" to 4 without a word
                judged[name] = (duck, said)
        elif duck in _DROPS_NOTHING:
            if guess in _DROPS_NOTHING[duck]:
                typed[name] = duck
            elif guess == "VARCHAR":  # text, or a column with no value at all
                judged[name] = (duck, said)
        elif duck:
            typed[name] = duck
    if judged:
        typed.update(_judged(con, ctx, stream, select_sql, judged))
    return _with_types(select_sql, typed) if typed else select_sql


def _with_types(select_sql: str, types: Mapping[str, str]) -> str:
    listed = ", ".join(
        f"{quote_ansi_string_literal(name)}: {quote_ansi_string_literal(duck)}"
        for name, duck in types.items()
    )
    return f"{select_sql[:-1]}, types={{{listed}}})"


def _judged(con: Any, ctx: Any, stream: str, select_sql: str, judged: Declared) -> Dict[str, str]:
    """The types of ``judged`` to hand over, told by the text of the whole file, not a sample of
    it. A whole number with a fraction raises; a temporal column the reader takes for text is
    typed only when it has no value."""
    read = _with_types(select_sql, dict.fromkeys(judged, "VARCHAR"))
    asked: List[str] = []
    for name, (duck, _said) in judged.items():
        column = quote_identifier_for("duckdb", name)
        fraction = _FRACTION.format(column=column)
        asked.append(f"count_if({fraction})" if duck in _WHOLE else f"count({column})")
    counts = con.execute(f"SELECT {', '.join(asked)} FROM ({read})").fetchall()[0]  # nosec B608
    typed: Dict[str, str] = {}
    for (name, (duck, said)), count in zip(judged.items(), counts, strict=True):
        if not count:
            typed[name] = duck
        elif duck in _WHOLE:
            column = quote_identifier_for("duckdb", name)
            row = con.execute(  # nosec B608
                f"SELECT n FROM (SELECT row_number() OVER () AS n, {column} FROM ({read})) "
                f"WHERE {_FRACTION.format(column=column)} LIMIT 1"
            ).fetchall()[0][0]
            raise CsvValueError(
                f"a number with a fraction in a column of whole numbers: {_file(ctx, stream)}, "
                f"data row {row}, column '{name}', declared {said}. {_kept(stream)} Correct the "
                "value in the file, or declare a type that holds it."
            )
    return typed


def _file(ctx: Any, stream: str) -> str:
    """The file as the contract writes it; a URL without its user and query, which can sign it."""
    written = str(dict(ctx.source.connection.raw).get("uri") or stream)
    if url_scheme(written):
        parts = urlsplit(written)
        written = urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
    return redact_secret_text(written)


def _kept(stream: str) -> str:
    return f"Nothing of stream '{stream}' was written and its position did not move."


def said_without_values(
    exc: BaseException,
    ctx: Any,
    stream: str,
    expose: Optional[Mapping[str, Any]],
    map_type: MapType,
) -> Optional[str]:
    """What the build says of a CSV read that failed, in place of DuckDB's own text, which
    prints the whole line of the file and its path. ``None`` for any other error."""
    text = str(exc)
    if not applies(ctx) or ("CSV Error on Line" not in text and "Original Line" not in text):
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
