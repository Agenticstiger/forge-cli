# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One column for the keys of a source that differ only in case.

A rule of the contract names a column, and a source can spell it in two ways: ``mail`` and ``Mail``
in two records, or in the header of a file. DuckDB has a column for each, and calls the second one
``Mail_1``. Where the contract masks or restricts the column, the first one is the column, and the
others are left out and named.

A source can have a ``mail_1`` of its own as well. So where a read has a column of such a name, the
source is asked what it calls it: each header of a CSV file, each schema of a Parquet file, the keys
of every record. A column of which it does not tell that is left out too.
"""

from __future__ import annotations

import json
import re
import unicodedata
from itertools import groupby
from typing import (
    AbstractSet,
    Any,
    Callable,
    Collection,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

from fluid_build.providers._duckdb_compat import objects_of
from fluid_build.providers._duckdb_types import quoted
from fluid_build.providers._sql_safety import quote_ansi_string_literal

from ._late_csv import as_a_file, headers
from ._late_values import parquet_columns

#: What is said of a column that is left out, after its name.
LEFT_OUT = (
    "left out. It is another spelling of a column that the contract masks or restricts, or cannot "
    "be told from one. Keys that differ only in case are one column, of which the first one is "
    "taken. Write the key in one way in the source, or give this column a rule of its own."
)
_NUMBERED = re.compile(r"(.+)_\d+", re.DOTALL)

#: For each column of the second list, all in the first one, which is a read, what the source can
#: call it. Nothing where that is not known.
Told = Callable[[Sequence[str], Sequence[str]], Mapping[str, AbstractSet[str]]]
#: The columns of a file or a table as DuckDB calls them, and as the source does, in one order.
Called = Tuple[Sequence[str], Sequence[str]]


def other_spellings(names: Sequence[str], rules: Collection[str], told: Told) -> List[str]:
    """Those of ``names``, the columns of a read, that are in another spelling a column of
    ``rules``, the lower-cased names that the contract masks or restricts. A column that has a rule
    of its own is none of them. DuckDB leaves a name as it is where a letter is not ASCII."""
    spelled = {_in_any_case(rule) for rule in rules}
    first: Dict[str, str] = {}
    asked = [
        name
        for name in names
        if (name.lower() not in rules or first.setdefault(name.lower(), name) != name)
        and any(_in_any_case(said) in spelled for said in names_of(name))
    ]
    of_the_source = told(names, asked) if asked else {}
    return [
        name
        for name in asked
        if not of_the_source.get(name)
        or any(_in_any_case(said) in spelled for said in of_the_source[name])
    ]


def without(select_sql: str, names: Sequence[str]) -> str:
    """``select_sql`` without the columns ``names``."""
    listed = ", ".join(quoted(name) for name in names)
    return f"SELECT * EXCLUDE ({listed}) FROM ({select_sql})" if names else select_sql  # nosec B608


def without_keys(con: Any, select_sql: str, said: str, rules: Collection[str]) -> Optional[str]:
    """``select_sql``, whose column ``json``, of the type ``said``, holds each record as a whole,
    without the keys that are ``rules`` in any spelling. The same where no record has one of them,
    and ``None`` where one is inside of a record that is no object."""
    spelled = {_in_any_case(rule) for rule in rules}

    def ruled(keys: str) -> List[str]:
        found = con.execute(f"SELECT DISTINCT key FROM ({keys})").fetchall()  # nosec B608
        texts = [str(row[0]) for row in found if row[0] is not None]
        return sorted(text for text in texts if _in_any_case(text) in spelled)

    if said.startswith("MAP(") and not _has_a_key_twice(con, select_sql):
        listed = ruled(f"SELECT unnest(map_keys(json)) AS key FROM ({select_sql})")  # nosec B608
        others = f"[e FOR e IN map_entries(json) IF e.key NOT IN ({_literals(listed)})]"
        kept = f"map_from_entries({others})"
    else:
        record = {"JSON": "json", "VARCHAR": "TRY_CAST(json AS JSON)"}.get(said, "to_json(json)")
        records = f"(SELECT {record} AS r FROM ({select_sql}))"  # nosec B608
        others = f"(SELECT r FROM {records} WHERE json_type(r) <> 'OBJECT')"  # nosec B608
        if ruled(f"SELECT key FROM {others}, json_tree(r)"):  # nosec B608
            return None
        keys = "unnest(json_keys(r)) AS key"
        listed = ruled(f"SELECT {keys} FROM {records} WHERE json_type(r) = 'OBJECT'")  # nosec B608
        patch = quote_ansi_string_literal(json.dumps(dict.fromkeys(listed)))  # null takes a key out
        kept = (
            f"CASE WHEN json_type({record}) = 'OBJECT' "
            f"AND list_has_any(json_keys({record}), [{_literals(listed)}]) "
            f"THEN CAST(json_merge_patch({record}, {patch}) AS {said}) ELSE json END"
        )
    if not listed:
        return select_sql
    return f"SELECT * REPLACE ({kept} AS json) FROM ({select_sql})"  # nosec B608


def _has_a_key_twice(con: Any, select_sql: str) -> bool:
    """Whether a map in the column ``json`` has a key twice, as DuckDB 1.5 reads it. It makes no
    such map itself, but it casts an object to one."""
    twice = "list_unique(map_keys(json)) < len(map_keys(json))"
    found = con.execute(f"SELECT 1 FROM ({select_sql}) WHERE {twice} LIMIT 1")  # nosec B608
    return bool(found.fetchall())


def _literals(texts: Iterable[str]) -> str:
    return ", ".join(map(quote_ansi_string_literal, texts))


def _in_any_case(name: str) -> str:
    """``name`` as each of its spellings has it. ``ß`` is ``SS`` in capitals, and a Turkish ``i``
    has its dot there."""
    folded = unicodedata.normalize("NFC", name).upper().casefold()
    return unicodedata.normalize("NFC", folded.replace("i\u0307", "i"))


def names_of(name: str) -> List[str]:
    """``name``, and what it is without the numbers that DuckDB puts behind a name it has already."""
    said = [name]
    while numbered := _NUMBERED.fullmatch(said[-1]):
        said.append(numbered[1])
    return said


# ── What the source calls them ───────────────────────────────────────────


def told_by(con: Any, kind: str, select_sql: str) -> Told:
    """What tells the names of the source that ``select_sql`` reads with the options of the contract
    and nothing else: ``csv``, ``json`` and ``parquet`` files, or a table of a database."""

    def told(names: Sequence[str], asked: Sequence[str]) -> Mapping[str, AbstractSet[str]]:
        for _ in range(2):  # an address can fail once
            try:
                return _told(con, kind, select_sql, names, asked)
            except Exception:  # noqa: BLE001, S112 - its text can hold a value
                continue
        return {}

    return told


def _told(
    con: Any, kind: str, select_sql: str, names: Sequence[str], asked: Sequence[str]
) -> Mapping[str, AbstractSet[str]]:
    if kind == "csv":
        return _by_place(headers(con, select_sql, {name.lower() for name in asked}), asked)
    if kind == "parquet":
        return _by_place(_schemas(con, select_sql), asked)
    if kind == "postgres":
        return _by_place([(names, _attributes(con, select_sql))], asked)
    if kind != "json":  # the other databases have no two names that differ only in case
        return {name: {name} for name in asked}
    keys = _keys(con, select_sql, asked)
    # A key that is the name of a column has that column, and so no other one.
    return {
        name: {
            said for said in names_of(name) if said in keys and (said == name or said not in names)
        }
        for name in asked
    }


def _by_place(files: Iterable[Called], asked: Sequence[str]) -> Dict[str, Set[str]]:
    """What ``files`` call the columns ``asked``. One that none of them has is named by a folder or
    by an option of the read."""
    found: Dict[str, Set[str]] = {name.lower(): set() for name in asked}
    unknown = set()
    for columns, texts in files:
        for column, text in zip(columns, texts, strict=False):
            if column.lower() not in found:
                continue
            found[column.lower()].add(text)
            if text not in names_of(column):
                unknown.add(column.lower())
    return {
        name: set() if name.lower() in unknown else found[name.lower()] or {name} for name in asked
    }


def _schemas(con: Any, select_sql: str) -> Iterator[Called]:
    """The columns of each Parquet file."""
    for file, found in groupby(parquet_columns(con, select_sql), key=lambda column: column[0]):
        names = [name for _, name, _ in found]
        columns = names
        if len({name.lower() for name in names}) < len(names):
            read = f"DESCRIBE SELECT * FROM read_parquet({as_a_file(file)})"
            columns = [str(row[0]) for row in con.execute(read).fetchall()]
        yield columns, names


def _keys(con: Any, select_sql: str, asked: Sequence[str]) -> Set[str]:
    """What ``asked`` can be called, as far as a record has it as a key."""
    said = sorted({text for name in asked for text in names_of(name)})
    keys = f"SELECT unnest(json_keys(json)) AS key FROM ({objects_of(select_sql)})"  # nosec B608
    found = con.execute(
        f"SELECT DISTINCT key FROM ({keys}) "  # nosec B608
        f"WHERE key IN ({_literals(said)})"
    )
    return {str(row[0]) for row in found.fetchall()}


def keys_of(con: Any, path: str) -> Set[str]:
    """The keys of the records of the JSON file ``path``."""
    records = f"read_json_objects({as_a_file(path)})"
    found = con.execute(f"SELECT DISTINCT unnest(json_keys(json)) FROM {records}")  # nosec B608
    return {str(row[0]) for row in found.fetchall()}


def _attributes(con: Any, select_sql: str) -> List[str]:
    """The columns of the Postgres table ``alias.schema.table``, which ``select_sql`` reads."""
    alias, schema, table = select_sql.rsplit(" ", 1)[1].split(".")
    asked = (
        "SELECT a.attname::text AS name FROM pg_catalog.pg_attribute a "  # nosec B608
        "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
        f"WHERE lower(n.nspname) = lower('{schema}') AND lower(c.relname) = lower('{table}') "
        "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum"
    )
    found = con.execute(f"FROM postgres_query({_literals((alias, asked))})").fetchall()
    return [str(row[0]) for row in found]
