# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""FLUID SQL/1's six types, the FLUID column types they come from, and the model a
text is checked against (``RFC-data-rules.md`` §2.2 and §2.3).

A :class:`Model` is one expose as an expression sees it: its columns, each with
its FLUID SQL/1 type (or none), and its relationships, each to another model.
The contract lint builds one per expose; the vectors file describes its own.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from functools import cached_property
from typing import Dict, FrozenSet, Optional, Tuple

from fluid_build.util.column_type import read_type_enum_levels, split_type_params

BOOL, NUMBER, STRING, DATE, TIMESTAMP, TIMESTAMPTZ = (
    "bool",
    "number",
    "string",
    "date",
    "timestamp",
    "timestamptz",
)
KINDS = (BOOL, NUMBER, STRING, DATE, TIMESTAMP, TIMESTAMPTZ)
#: The types ``<``, ``<=``, ``>``, ``>=`` and ``BETWEEN`` take.
ORDERABLE = frozenset({NUMBER, STRING, DATE, TIMESTAMP, TIMESTAMPTZ})

_BOOL_TYPES = frozenset({"boolean", "bool"})
_INT_TYPES = frozenset(
    {"int", "integer", "int2", "int4", "int8", "int16", "int32", "int64", "tinyint"}
    | {"smallint", "mediumint", "bigint", "long", "longint", "serial", "bigserial"}
)
_DECIMAL_TYPES = frozenset({"decimal", "dec", "numeric", "number", "bignumeric"})
_FLOAT_TYPES = frozenset(
    {"float", "float4", "float8", "float32", "float64", "double", "double precision", "real"}
)
_STRING_TYPES = frozenset(
    {"string", "text", "varchar", "varchar2", "nvarchar", "char", "nchar", "character"}
    | {"clob", "uuid", "uniqueidentifier", "guid", "enum"}
)
_TIMESTAMP_TYPES = frozenset(
    {"datetime", "datetime2", "smalldatetime", "timestamp", "timestamp_ntz", "timestampntz"}
    | {"timestamp without time zone"}
)
_TIMESTAMPTZ_TYPES = frozenset(
    {"timestamptz", "timestamp_tz", "timestamp_ltz", "timestamp with time zone"}
)
#: The widest DECIMAL precision read (PostgreSQL's limit): a wider declaration has no FLUID
#: SQL/1 type, so no contract can make a value of unbounded width (flux-expr/2 reads it so too).
#: A precision below 1, or a scale above the precision, has none either (RFC 2.3).
MAX_DECIMAL_PRECISION = 1000
#: A type's base name. ``split_type_params`` finds where its parameter list ends, stepping
#: over quoted text, so an enum level may hold a parenthesis: ``enum('a (b)')`` is a string.
_BASE = re.compile(r"[a-z0-9_ ]+")
_PRECISION_SCALE = re.compile(r"(?P<p>[0-9]+)(?:\s*,\s*(?P<s>[0-9]+))?\Z")


@dataclass(frozen=True)
class SqlType:
    """A FLUID SQL/1 type. ``scale`` is a number's static scale: an integer, or
    ``None`` when it is unbounded (a float, a decimal without ``(p,s)``, a quotient)."""

    kind: str
    scale: Optional[int] = None

    def describe(self) -> str:
        if self.kind != NUMBER:
            return self.kind
        return (
            "number of unbounded scale" if self.scale is None else f"number of scale {self.scale}"
        )


def _type_levels(declared: str) -> Tuple[str, ...]:
    """The levels an ``enum(...)`` declared type lists, NFC as the contract's own texts are
    (RFC 2.3), so a text's literal, which is NFC too, compares with them as written."""
    return tuple(unicodedata.normalize("NFC", level) for level in read_type_enum_levels(declared))


@dataclass(frozen=True)
class ColumnType:
    """What a FLUID column type is to FLUID SQL/1."""

    type: SqlType
    is_float: bool = False
    #: A number column whose scale the contract declares: an integer type, or a
    #: decimal with ``(p)`` or ``(p,s)``. A derive target that is a number needs it.
    declared_scale: bool = False
    precision: Optional[int] = None


def column_type(declared: object) -> Optional[ColumnType]:
    """The FLUID SQL/1 type of a column declared as ``declared``, or ``None`` when it
    has none (``time``, ``json``, ``array``, ``interval``, the binary types ...)."""
    if not isinstance(declared, str):
        return None
    text = " ".join(declared.strip().lower().split())
    base, params = split_type_params(text)
    if not _BASE.fullmatch(base):
        return None
    if base in _BOOL_TYPES and params is None:
        return ColumnType(SqlType(BOOL))
    if base == "bit" and (params is None or params.strip() == "1"):
        return ColumnType(SqlType(BOOL))
    if base in _INT_TYPES:
        return ColumnType(SqlType(NUMBER, 0), declared_scale=True)
    if base in _DECIMAL_TYPES:
        if params is None:
            return ColumnType(SqlType(NUMBER, None))
        sized = _PRECISION_SCALE.match(params.strip())
        if not sized:
            return None
        # Read the digits without leading zeros, and refuse more than four before int():
        # a longer text is wider than MAX_DECIMAL_PRECISION, and int() refuses 4,300 digits.
        digits = sized.group("p").lstrip("0") or "0"
        places = (sized.group("s") or "0").lstrip("0") or "0"
        if len(digits) > 4 or len(places) > 4:
            return None
        precision, scale = int(digits), int(places)
        # The SQL standard's rule, 1 <= p and 0 <= s <= p (DuckDB and SQL Server keep it;
        # PostgreSQL 15 dropped the scale's part). Anything else has no FLUID SQL/1 type.
        if not 1 <= precision <= MAX_DECIMAL_PRECISION or scale > precision:
            return None
        return ColumnType(SqlType(NUMBER, scale), declared_scale=True, precision=precision)
    if base in _FLOAT_TYPES:
        return ColumnType(SqlType(NUMBER, None), is_float=True)
    if base in _STRING_TYPES:
        return ColumnType(SqlType(STRING))
    if base == "date" and params is None:
        return ColumnType(SqlType(DATE))
    if base in _TIMESTAMP_TYPES:
        return ColumnType(SqlType(TIMESTAMP))
    if base in _TIMESTAMPTZ_TYPES:
        return ColumnType(SqlType(TIMESTAMPTZ))
    return None


def decimal_hint(declared: object) -> str:
    """Why a ``decimal(p,s)`` declaration has no FLUID SQL/1 type, as a parenthesis to end a
    message with, or ``""`` for any other declaration."""
    if not isinstance(declared, str) or column_type(declared) is not None:
        return ""
    base, params = split_type_params(" ".join(declared.strip().lower().split()))
    if base not in _DECIMAL_TYPES or params is None:
        return ""
    return (
        f" (a decimal is decimal(p) or decimal(p, s), with 1 <= p <= {MAX_DECIMAL_PRECISION}"
        " and 0 <= s <= p)"
    )


@dataclass(frozen=True)
class Column:
    """A column an expression can name: ``type`` is ``None`` when it has no FLUID
    SQL/1 type; ``enum`` and the placeholders come from the contract."""

    name: str
    declared: str = ""
    type: Optional[ColumnType] = None
    #: The values the contract's rules list for the column, besides the levels of its type.
    enum: Tuple[str, ...] = ()
    placeholder_values: Tuple[str, ...] = ()
    placeholder_prefixes: Tuple[str, ...] = ()
    #: The contract declares the column ``required``: a registry that carries the
    #: value as an Avro record never holds NULL in it (``render_cel`` skips its null test).
    required: bool = False

    @cached_property
    def levels(self) -> Tuple[str, ...]:
        """The values a string literal compared with the column must be one of (RFC 2.3), or
        ``()`` when nothing closes the column: ``enum``, then the levels its ``enum(...)`` type
        lists that ``enum`` does not, each once. A literal is refused only when neither lists it.
        Read once per column, however many literals are checked against it."""
        if self.type is None or self.type.type.kind != STRING:
            return self.enum
        return tuple(dict.fromkeys(self.enum + _type_levels(self.declared)))

    @cached_property
    def level_set(self) -> FrozenSet[str]:
        """:attr:`levels` as a set, for a membership test that costs the same at any size."""
        return frozenset(self.levels)

    def is_placeholder(self, value: str) -> bool:
        """Whether ``value`` is one of this column's placeholders (§4)."""
        return value in self.placeholder_values or any(
            value.startswith(prefix) for prefix in self.placeholder_prefixes
        )


#: How a path reads a target with a validity window (RFC-versioned-relationships §2):
#: by entity, a column every version of the entity agrees on, or as of the row's date.
BY_ENTITY, AS_OF = "entity", "as-of"


@dataclass
class Link:
    """A relationship of a model: ``target`` is ``None`` when its target is missing.

    ``to_columns`` are the target's key columns the relationship names and ``as_of`` the
    column of the declaring row whose date picks the target's version (``asOf``)."""

    name: str
    target: Optional["Model"]
    target_name: str = ""
    to_columns: Tuple[str, ...] = ()
    as_of: Optional[str] = None

    def reach(self) -> Optional[str]:
        """How the link reads a target that declares a validity window: :data:`AS_OF`,
        :data:`BY_ENTITY` (its ``to_columns`` are the target's natural key), or ``None`` when
        it reaches no entity (no path reads such a target through it)."""
        target = self.target
        if target is None or not target.validity_window or not target.natural_key:
            return None
        if self.to_columns != target.natural_key:
            return None
        return AS_OF if self.as_of else BY_ENTITY


@dataclass
class Model:
    """One expose as an expression sees it."""

    name: str
    columns: Dict[str, Column] = field(default_factory=dict)
    links: Dict[str, Link] = field(default_factory=dict)
    #: The expose declares a validity window (a slowly changing dimension): a path reaches
    #: it only through a link that reaches an entity (§2.2, RFC-versioned-relationships §2).
    validity_window: bool = False
    #: The natural key of a well-formed window, ``()`` without one.
    natural_key: Tuple[str, ...] = ()
    #: The columns every version of an entity agrees on: the ``to`` of a dependency whose
    #: ``from`` is the natural key. A link that reaches an entity reads them, and the key.
    stable_columns: FrozenSet[str] = frozenset()

    def reads_by_entity(self, column: str) -> bool:
        """Whether a path reads ``column`` of this versioned model by entity."""
        return column in self.natural_key or column in self.stable_columns
