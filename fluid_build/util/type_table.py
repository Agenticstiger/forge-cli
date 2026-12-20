# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""FLUID column type to SQL type, per dbt adapter: the type table.

Both halves of a generated project read this one table. The dbt engine
(``engines/dbt``) types a model's casts and its model contract with it, and the
Snowflake and Databricks IaC emitters type the tables those models build into with it
(``iac/providers/snowflake.py``, ``iac/providers/databricks.py``), so a model and its
table map a column type the same way. It began as ``models._sql_type`` in the dbt
engine and lives here so an emitter does not load the project generator to read it.
Besides :mod:`fluid_build.util.column_type` it imports only the BigQuery emitter, and
only when asked for a BigQuery type (:func:`bigquery_type`).

Two layers:

- :data:`_GENERIC`: the pre-existing platform-agnostic mapping, kept
  byte-for-byte identical to the old ``models._sql_type`` table. It is
  the default (``adapter=None``) so skeleton casts are unchanged.
- Per-adapter overrides for each profile adapter the dbt engine can emit
  (``engines/dbt/profiles.py``; :data:`ADAPTERS`). Generic types alone fail on
  some adapters (BigQuery has no ``varchar``), so contract ``data_type`` must be
  adapter-correct.

The per-adapter tables adapt the mapping shape of ``datacontract-cli``'s
``export/sql_type_converter.py`` (MIT), trimmed to the FLUID scalar
types the dbt engine emits. Reference the functions via module attribute
access from call sites (``from fluid_build.util import type_table;
type_table.sql_type(...)``) so test patches flow through, the repo's
extraction convention.

Dialect spellings the schema admits (``int64``, ``float64``, ``datetime2``,
``varchar2`` ...) resolve through :data:`_DIALECT_ALIASES`, chained after
:data:`_ALIASES`, on every table except BigQuery's (:func:`_chains`): BigQuery's
types come from its IaC emitter, and the few that emitter refuses keep one
:data:`_ALIASES` step. Snowflake's table follows the chain since its types were
checked against a Snowflake account. A spelling with no native type on an adapter
(``bit``, ``bignumeric`` off BigQuery, the geometry family on DuckDB and Databricks
...) stays unmapped: :func:`known_type` says so, and the dbt engine's
``unmapped_column_types`` is what ``fluid validate`` refuses a build with.

Beyond the canonical scalars the FLUID ``column.type`` schema explicitly
admits *SQL alias* spellings (``decimal``, ``bigint``, ``text``,
``variant`` ...) and *parameterized* forms ("a parameterized form such as
``decimal(18,4)``"). Both are handled here rather than by each caller:

- :data:`_ALIASES` folds an alias onto the canonical FLUID key *before*
  the adapter table is consulted, and each adapter table additionally
  carries the native spellings that only make sense on that platform
  (``variant`` / ``timestamp_ltz`` on Snowflake, ``super`` on Redshift).
- ``base(args)`` is split by :func:`split_parameterized`; the base is
  mapped as usual and the argument list is re-attached only when the
  *resolved* SQL type accepts parameters on that adapter
  (:data:`_PARAMETRIC`). Dropping the parameters silently is what made
  ``number(12,2)`` land as ``VARCHAR(16777216)`` in Snowflake.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Mapping, NamedTuple, Optional, Tuple

from fluid_build.util.column_type import param_number, split_param_list, split_type_params

# The pre-existing generic mapping: it must stay byte-for-byte identical to the
# historical ``models._sql_type`` table (skeleton-cast behavior is pinned).
_GENERIC: Dict[str, str] = {
    "string": "varchar",
    "STRING": "varchar",
    "integer": "integer",
    "INTEGER": "integer",
    "number": "numeric",
    "NUMBER": "numeric",
    "float": "numeric",
    "FLOAT": "numeric",
    "boolean": "boolean",
    "BOOLEAN": "boolean",
    "date": "date",
    "DATE": "date",
    "timestamp": "timestamp",
    "TIMESTAMP": "timestamp",
    "datetime": "timestamp",
    "array": "varchar",  # fallback
    "object": "varchar",  # fallback
}

# Per-adapter tables are keyed on the *lowercased* FLUID type. Values follow
# datacontract-cli's sql_type_converter per-adapter choices where FLUID has an
# equivalent type; semi-structured fallbacks use each platform's native
# JSON-ish type instead of the generic ``varchar``.
#
# BigQuery's types come from the BigQuery IaC emitter's table
# (``iac/providers/gcp.py::_bq_sql_type``, through :func:`bigquery_type`), so a dbt
# model and the table ``fluid apply`` creates agree. This table types only what that
# emitter refuses (a bare ``array`` or ``struct``). Snowflake and Databricks go the
# other way: their IaC emitters type through this module.
_BIGQUERY: Dict[str, str] = {
    "string": "string",  # BigQuery rejects varchar
    "integer": "int64",
    "number": "numeric",
    "float": "float64",
    "boolean": "bool",
    "date": "date",
    "timestamp": "timestamp",
    "datetime": "datetime",
    "array": "json",
    "object": "json",
    # Native spellings with no cross-platform alias.
    "bignumeric": "bignumeric",
    "bytes": "bytes",
    "json": "json",
    "time": "time",
    "geography": "geography",
}

_SNOWFLAKE: Dict[str, str] = {
    "string": "varchar",
    "integer": "number",
    "number": "number",
    "float": "float",
    "boolean": "boolean",
    "date": "date",
    # Snowflake's bare TIMESTAMP defaults to TIMESTAMP_NTZ; name it
    # explicitly so the contract does not depend on account settings.
    "timestamp": "timestamp_ntz",
    "datetime": "timestamp_ntz",
    "array": "array",
    "object": "object",
    # Native spellings with no cross-platform alias. ``decimal``/``numeric``
    # stay distinct from ``number`` so a declared ``decimal(18,4)`` round-trips
    # to the same word the author wrote (all three are NUMBER in Snowflake).
    "decimal": "decimal",
    "numeric": "numeric",
    "variant": "variant",
    "time": "time",
    "timestamp_ntz": "timestamp_ntz",
    "timestamp_tz": "timestamp_tz",
    "timestamp_ltz": "timestamp_ltz",
    "binary": "binary",
    "varbinary": "varbinary",
    "geography": "geography",
    "geometry": "geometry",
    # Spellings one alias step left to the varchar fallback, before this table followed
    # :data:`_DIALECT_ALIASES`; the Snowflake IaC emitter wrote the first three as these
    # types. ``bytes`` needs its entry still: the alias fold would make it text.
    "int64": "number",
    "float64": "float",
    "bytes": "binary",
    "int32": "number",
    "int16": "number",
    "float32": "float",
    # A zoned timestamp keeps its zone (the fold would make it TIMESTAMP_NTZ).
    "timestamptz": "timestamp_tz",
    "timestamp with time zone": "timestamp_tz",
    # A JSON value may be an array or a scalar: VARIANT holds any, OBJECT (where the fold
    # puts ``json``) only a key-value map.
    "json": "variant",
    "jsonb": "variant",
    # Snowflake has no MONEY, and a bare NUMBER is NUMBER(38,0), which drops the cents.
    # NUMBER(19,4) is SQL Server's MONEY.
    "money": "number(19,4)",
    # Dialect spellings whose Snowflake type is not the one their alias names. Redshift's
    # SUPER holds any JSON value, an array or a scalar too, so it is a VARIANT, as ``json``
    # is. A BLOB holds bytes (the alias fold puts it with text). A geometry by another
    # name, or one of its shapes, is a GEOMETRY.
    "super": "variant",
    "blob": "binary",
    "geom": "geometry",
    "point": "geometry",
}

_REDSHIFT: Dict[str, str] = {
    "string": "varchar",
    "integer": "integer",
    "number": "numeric",
    "float": "double precision",
    "boolean": "boolean",
    "date": "date",
    "timestamp": "timestamp",
    "datetime": "timestamp",
    "array": "super",  # Redshift's semi-structured type
    "object": "super",
    # Native spellings with no cross-platform alias.
    "decimal": "decimal",
    "numeric": "numeric",
    "bigint": "bigint",
    "time": "time",
    "timestamp_tz": "timestamptz",
    "super": "super",
    "geometry": "geometry",
    "geom": "geometry",
    "point": "geometry",
    "geography": "geography",
    "hll": "hllsketch",
    "bytea": "varbyte",
    "raw": "varbyte",
}

_DUCKDB: Dict[str, str] = {
    "string": "varchar",
    "integer": "integer",
    "number": "numeric",
    "float": "numeric",  # matches the generic skeleton cast for consistency
    "boolean": "boolean",
    "date": "date",
    "timestamp": "timestamp",
    "datetime": "timestamp",
    "array": "varchar",  # matches the generic fallback cast
    "object": "varchar",
    # Native spellings with no cross-platform alias.
    "decimal": "decimal",
    "numeric": "numeric",
    "bigint": "bigint",
    "time": "time",
    "timestamp_tz": "timestamptz",
    "json": "json",
    "blob": "blob",
    "uuid": "uuid",
    "float64": "double",
    "float32": "float",
    "interval": "interval",
    "bytea": "blob",
    "raw": "blob",
}

# Databricks SQL, for dbt-databricks and for the Unity Catalog table the IaC
# emitter creates (``iac/providers/databricks.py`` types its columns through
# this table, so the table and a dbt model contract agree). Follows
# datacontract-cli's ``convert_to_databricks`` except for ``float``: FLUID's
# float is the generic floating type, which every other table here resolves to
# 64 bits, so it is ``double`` rather than Databricks' 4-byte ``float``. The
# integer spellings are native keys so ``int8`` is not narrowed to ``int``.
_DATABRICKS: Dict[str, str] = {
    "string": "string",
    "integer": "int",
    "number": "decimal",
    "float": "double",
    "boolean": "boolean",
    "date": "date",
    "timestamp": "timestamp",
    "datetime": "timestamp_ntz",
    "array": "array<string>",
    "object": "variant",
    # Native spellings with no cross-platform alias.
    "int": "int",
    "int2": "smallint",
    "int4": "int",
    "int8": "bigint",
    "bigint": "bigint",
    "long": "bigint",
    "smallint": "smallint",
    "tinyint": "tinyint",
    "byteint": "tinyint",
    "double": "double",
    "decimal": "decimal",
    "numeric": "decimal",
    "timestamp_ntz": "timestamp_ntz",
    "binary": "binary",
    "bytes": "binary",
    "varbinary": "binary",
    "blob": "binary",
    "variant": "variant",
    "time": "string",  # Databricks has no TIME type
}

_ADAPTER_TABLES: Dict[str, Dict[str, str]] = {
    "bigquery": _BIGQUERY,
    "snowflake": _SNOWFLAKE,
    "redshift": _REDSHIFT,
    "duckdb": _DUCKDB,
    "databricks": _DATABRICKS,
}

# Fallback for FLUID types unknown to an adapter table (mirrors the generic
# table's ``varchar`` fallback, adjusted where the adapter rejects varchar).
_ADAPTER_FALLBACK: Dict[str, str] = {
    "bigquery": "string",
    "snowflake": "varchar",
    "redshift": "varchar",
    "duckdb": "varchar",
    "databricks": "string",
}

# SQL alias spellings folded onto a canonical FLUID scalar *before* the
# adapter table is consulted. A table's own key always wins, so an adapter
# that names the alias natively (Snowflake ``decimal``) keeps that spelling
# and only the platforms without it fall back to the canonical scalar.
# Keys are lowercase; the fold is applied to the parameterless base name.
_ALIASES: Dict[str, str] = {
    # integral
    "int": "integer",
    "int2": "integer",
    "int4": "integer",
    "int8": "integer",
    "bigint": "integer",
    "smallint": "integer",
    "tinyint": "integer",
    "byteint": "integer",
    "long": "integer",
    "serial": "integer",
    # fixed-point
    "decimal": "number",
    "dec": "number",
    "numeric": "number",
    "money": "number",
    # floating point
    "double": "float",
    "double precision": "float",
    "float4": "float",
    "float8": "float",
    "real": "float",
    # character
    "varchar": "string",
    "char": "string",
    "character": "string",
    "character varying": "string",
    "text": "string",
    "nvarchar": "string",
    "str": "string",
    "uuid": "string",
    # boolean
    "bool": "boolean",
    # temporal
    "timestamp_ntz": "timestamp",
    "timestamp_tz": "timestamp",
    "timestamp_ltz": "timestamp",
    "timestamptz": "timestamp",
    "timestamp without time zone": "timestamp",
    "timestamp with time zone": "timestamp",
    # semi-structured
    "variant": "object",
    "json": "object",
    "jsonb": "object",
    "struct": "object",
    "record": "object",
    "map": "object",
    "list": "array",
    # binary
    "binary": "string",
    "varbinary": "string",
    "bytes": "string",
    "blob": "string",
}

# Dialect spellings the schema admits, folded after :data:`_ALIASES` (the walk
# follows either table until a key of the adapter's table is reached). Each
# target is a spelling the adapter tables or :data:`_ALIASES` already end on,
# so a fold never narrows: ``int64`` goes to ``bigint``, ``float64`` to
# ``double``. BigQuery's lookups do not follow this table.
_DIALECT_ALIASES: Dict[str, str] = {
    "int16": "smallint",
    "int32": "int",
    "mediumint": "int",
    "int64": "bigint",
    "longint": "bigint",
    "bigserial": "bigint",
    "year": "smallint",
    "float32": "real",
    "float64": "double",
    "datetime2": "timestamp_ntz",
    "smalldatetime": "timestamp_ntz",
    "timestampntz": "timestamp_ntz",
    "varchar2": "varchar",
    "nchar": "char",
    "clob": "text",
    "uniqueidentifier": "uuid",
    "guid": "uuid",
    "enum": "string",
    "row": "struct",
    "super": "object",
    "bytea": "binary",
    "raw": "binary",
}

# Resolved SQL type names that accept a ``(...)`` argument list on each
# adapter. A declared ``number(12,2)`` keeps its precision/scale only when
# the type it maps to can carry them; otherwise the arguments are dropped
# (``bigint(20)`` → ``number``) rather than emitting SQL the warehouse
# rejects.
_PARAMETRIC: Dict[str, frozenset] = {
    "bigquery": frozenset({"numeric", "bignumeric", "string", "bytes"}),
    "snowflake": frozenset(
        {
            "number",
            "decimal",
            "numeric",
            "varchar",
            "char",
            "character",
            "string",
            "text",
            "binary",
            "varbinary",
            "time",
            "timestamp_ntz",
            "timestamp_tz",
            "timestamp_ltz",
        }
    ),
    "redshift": frozenset({"varchar", "char", "character", "decimal", "numeric"}),
    "duckdb": frozenset({"varchar", "decimal", "numeric"}),
    "databricks": frozenset({"decimal"}),
    # Generic (adapter-less) skeleton casts.
    "": frozenset({"varchar", "char", "decimal", "numeric", "timestamp"}),
}

# What a declaration's arguments mean, by the family of the type that declares them: a
# length, a precision and scale, or fractional-second digits. They carry over only to a
# type of the same family and only when well formed for it (:func:`_keeps_arguments`), so
# a ``bigint(20)`` display width is never a NUMBER precision and a ``bignumeric(40,20)``
# held as VARCHAR keeps none of its precision.
_LENGTH_TYPES = frozenset(
    {
        "string",
        "str",
        "text",
        "varchar",
        "varchar2",
        "nvarchar",
        "nvarchar2",
        "char",
        "nchar",
        "character",
        "character varying",
        "clob",
        "binary",
        "varbinary",
        "bytes",
        "blob",
        "bytea",
        "raw",
    }
)
_DECIMAL_TYPES = frozenset({"number", "decimal", "dec", "numeric", "bignumeric", "money"})
_TIME_TYPES = frozenset(
    {
        "time",
        "timestamp",
        "timestamp_ntz",
        "timestamp_tz",
        "timestamp_ltz",
        "timestamptz",
        "datetime",
        "datetime2",
        "smalldatetime",
        "timestampntz",
        "timestamp with time zone",
        "timestamp without time zone",
    }
)
_ARGUMENT_FAMILIES = (
    ("length", _LENGTH_TYPES),
    ("decimal", _DECIMAL_TYPES),
    ("time", _TIME_TYPES),
)
# Adapters whose character types take ``MAX`` for a length (Redshift's VARCHAR(MAX)).
# Elsewhere ``varchar(max)`` is the bare type, which already holds the longest value.
_MAX_LENGTH_ADAPTERS = frozenset({"redshift"})
_DIGITS_RE = re.compile(r"[0-9]+", re.ASCII)

# A decimal's arguments: a precision and an optional scale, in digits and nothing else,
# since they are written into DDL and SQL as declared (``NUMBER(18,4)``,
# ``cast(null as numeric(18,4))``).
_DECIMAL_ARGS_RE = re.compile(r"([0-9]+)(?:,([0-9]+))?", re.ASCII)
# What each adapter's decimal holds past the rule every engine shares (a precision of
# at least 1 and a scale no larger than it), from the vendors' data type pages:
# Snowflake's NUMBER and Redshift's DECIMAL take a precision to 38 and a scale to 37,
# Databricks' and DuckDB's DECIMAL a precision to 38. BigQuery's rule is its emitter's
# (``fluid_build.iac.providers.gcp._bq_outcome``); an adapter-less skeleton checks the
# shared rule alone.
_DECIMAL_LIMITS: Dict[str, Tuple[str, int, int]] = {
    "snowflake": ("Snowflake NUMBER", 38, 37),
    "redshift": ("Redshift DECIMAL", 38, 37),
    "databricks": ("Databricks DECIMAL", 38, 38),
    "duckdb": ("DuckDB DECIMAL", 38, 38),
}
_DECIMAL_DIGITS_FIX = "Declare decimal(p) or decimal(p,s) in digits, for example decimal(18,4)."


class _ArgumentLimits(NamedTuple):
    """What an adapter's length and time types take: a text length and a binary length from
    1 to the longest, and from 0 to ``fractional_digits`` fractional-second digits."""

    name: str
    longest_text: int
    longest_binary: int
    fractional_digits: int


# The adapters whose length and time limits are known, measured on an account: Snowflake's
# VARCHAR takes a length from 1 to 134217728, its BINARY from 1 to 67108864, and its TIME and
# TIMESTAMP types 0 to 9 fractional-second digits; outside those it refuses the DDL. On any
# other adapter a length or a time keeps the rule :func:`_keeps_arguments` has always had.
_ARGUMENT_LIMITS: Dict[str, _ArgumentLimits] = {
    "snowflake": _ArgumentLimits("Snowflake", 134217728, 67108864, 9),
}
# The resolved types whose length is the binary one.
_BINARY_TARGETS = frozenset({"binary", "varbinary"})


def _key(name: str) -> str:
    """The lookup key of a type name: lower case, its words single-spaced, as the schema's
    pattern admits a multi-word name with any whitespace between them (``double  precision``,
    ``timestamp\twith time zone``)."""
    return " ".join(name.lower().split())


def _argument_family(name: str) -> Optional[str]:
    key = _key(name)
    return next((family for family, names in _ARGUMENT_FAMILIES if key in names), None)


def decimal_argument_problem(
    fluid_type: Any, adapter: Optional[str] = None
) -> Optional[Tuple[str, str]]:
    """``(why, fix)`` when ``fluid_type`` is a decimal whose arguments ``adapter``'s
    decimal cannot take, else ``None`` (a decimal it holds as declared, a bare decimal,
    or another type).

    Only a declaration whose arguments the adapter's type would carry is judged: one
    that resolves to a type taking no precision (``bignumeric`` as text on Snowflake,
    ``money`` as NUMBER(19,4)) drops them, as any other type does. ``why`` completes a
    sentence such as "column 'amount' is declared 'decimal(40,20)', ...", as
    :func:`fluid_build.iac.column_types.column_type_findings` writes it. The dbt engine
    refuses these where it writes a column's type, the Snowflake and Databricks
    emitters at validate and emit, and :func:`sql_type` never writes their arguments.
    """
    if not isinstance(fluid_type, str):
        return None
    base, args = split_parameterized(fluid_type)
    if args is None or _key(base) not in _DECIMAL_TYPES:
        return None
    adapter_key = (adapter or "").lower()
    if adapter_key != "bigquery":  # the emitter's rule knows which of its types carry them
        resolved, adapter_key = _resolve(base, adapter_key)
        if not _carries_arguments(base, resolved, adapter_key):
            return None
    return _decimal_problem(base, args, adapter_key)


def _decimal_problem(base: str, args: str, adapter_key: str) -> Optional[Tuple[str, str]]:
    if adapter_key == "bigquery":
        # The emitter's rule, so a dbt model and the table it builds into agree; this
        # module's BigQuery types are the emitter's (:func:`bigquery_type`).
        from fluid_build.iac.providers.gcp import _bq_outcome

        outcome = _bq_outcome(f"{base}({args})")
        return None if outcome.target is not None else (outcome.why, outcome.fix)
    match = _DECIMAL_ARGS_RE.fullmatch(args)
    if match is None:
        return (
            "whose arguments are not a precision and an optional scale in digits",
            _DECIMAL_DIGITS_FIX,
        )
    precision = param_number(match.group(1))
    scale = param_number(match.group(2) or "0")
    if precision < 1 or scale > precision:
        return (
            "whose precision and scale are not a decimal's",
            "Declare decimal(p,s) with p of at least 1 and s no larger than p.",
        )
    limits = _DECIMAL_LIMITS.get(adapter_key)
    if limits is not None:
        name, max_precision, max_scale = limits
        if precision > max_precision or scale > max_scale:
            return (
                f"whose precision and scale a {name} cannot hold",
                f"Declare decimal(p,s) with p from 1 to {max_precision} and s from 0 to "
                f"{max_scale}, no larger than p.",
            )
    return None


def argument_problem(fluid_type: Any, adapter: Optional[str] = None) -> Optional[Tuple[str, str]]:
    """``(why, fix)`` when ``fluid_type`` declares arguments ``adapter``'s type cannot take,
    else ``None``.

    A decimal is judged on every adapter (:func:`decimal_argument_problem`). A length and a
    time's fractional-second digits are judged where the adapter's limits are known
    (:data:`_ARGUMENT_LIMITS`): the argument must be in digits and within them, except a
    length of ``max``. :func:`sql_type` drops such an argument or writes it as declared
    (``time(12)`` as TIME, ``varchar(0)`` as VARCHAR, a length past the longest into the
    DDL), so the dbt engine and the Snowflake emitter refuse it with this first. ``why``
    completes a sentence such as "column 'note' is declared 'varchar(0)', ...".
    """
    problem = decimal_argument_problem(fluid_type, adapter)
    if problem is not None or not isinstance(fluid_type, str):
        return problem
    limits = _ARGUMENT_LIMITS.get((adapter or "").lower())
    base, args = split_parameterized(fluid_type)
    if limits is None or args is None:
        return None
    resolved, adapter_key = _resolve(base, (adapter or "").lower())
    family = _argument_family(base)
    if family not in ("length", "time") or not _carries_arguments(base, resolved, adapter_key):
        return None
    if family == "length":
        return _length_problem(args, resolved, limits)
    return _time_problem(args, resolved, limits)


def _length_problem(args: str, resolved: str, limits: _ArgumentLimits) -> Optional[Tuple[str, str]]:
    """:func:`argument_problem` for a length: ``max``, or digits from 1 to the longest
    text or binary length of the adapter's ``resolved`` type."""
    if args.lower() == "max":
        return None
    binary = resolved in _BINARY_TARGETS
    longest = limits.longest_binary if binary else limits.longest_text
    fix = (
        f"Declare a length from 1 to {longest} in digits, for example "
        f"{'binary(16)' if binary else 'varchar(255)'}."
    )
    if not _DIGITS_RE.fullmatch(args):
        return "whose argument is not one length in digits", fix
    if not _within(args, 1, longest):
        return f"whose length a {limits.name} {resolved.upper()} cannot hold", fix
    return None


def _time_problem(args: str, resolved: str, limits: _ArgumentLimits) -> Optional[Tuple[str, str]]:
    """:func:`argument_problem` for a time or a timestamp: digits from 0 to the adapter's
    most fractional-second digits."""
    most = limits.fractional_digits
    fix = f"Declare from 0 to {most} fractional-second digits, for example timestamp(6)."
    if not _DIGITS_RE.fullmatch(args):
        return "whose argument is not one count of fractional-second digits", fix
    if not _within(args, 0, most):
        return f"whose fractional-second digits a {limits.name} {resolved.upper()} cannot hold", fix
    return None


def _within(digits: str, low: int, high: int) -> bool:
    """Whether the ASCII ``digits`` are a number from ``low`` to ``high``, read without
    turning a long run of digits into an integer."""
    significant = digits.lstrip("0") or "0"
    return len(significant) <= len(str(high)) and low <= int(significant) <= high


def _carries_arguments(base: str, resolved: str, adapter_key: str) -> bool:
    """Whether ``resolved`` takes the kind of arguments ``base`` declares on the adapter:
    both are of one family (a length, a precision and scale, fractional seconds), and
    ``resolved`` takes arguments there."""
    family = _argument_family(base)
    return (
        family is not None
        and family == _argument_family(resolved)
        and resolved in _PARAMETRIC[adapter_key]
    )


def _keeps_arguments(args: str, base: str, resolved: str, adapter_key: str) -> bool:
    """Whether ``base(args)`` keeps its arguments as ``resolved(args)`` on the adapter.

    Only within a family. A length keeps one integer of at least 1 (``MAX`` where the
    adapter has it) and a time at most 9 fractional-second digits; anything else gives
    the bare type, which holds the same values (``varchar(0)``, ``string(1,2)``,
    ``timestamp(12)``). A decimal keeps a precision and scale its adapter holds
    (:func:`decimal_argument_problem`), and nothing else reaches the SQL: the dbt engine
    and the emitters refuse the rest, so none is narrowed without a word.
    """
    if not _carries_arguments(base, resolved, adapter_key):
        return False
    family = _argument_family(base)
    if family == "decimal":
        return _decimal_problem(base, args, adapter_key) is None
    if not _DIGITS_RE.fullmatch(args):
        return family == "length" and args.lower() == "max" and adapter_key in _MAX_LENGTH_ADAPTERS
    digits = args.lstrip("0")
    return digits != "" if family == "length" else len(digits) <= 1


# ``base(args)``: one level of parentheses, no nesting (no FLUID scalar
# maps to a constructed type such as ``struct<...>``). The base is checked
# here; :func:`split_type_params` steps over quoted ``enum`` levels.
_BASE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_ \t]*")


def split_parameterized(fluid_type: str) -> Tuple[str, Optional[str]]:
    """Split ``"decimal(18,4)"`` into ``("decimal", "18,4")``.

    Returns ``(fluid_type, None)`` for an unparameterized type. Whitespace
    around each argument is normalised so ``number(12, 2)`` and
    ``number(12,2)`` emit the same SQL: generated artifacts must be
    byte-stable for the same contract intent. A quoted ``enum`` level keeps
    its text: ``enum('a, b')`` gives ``("enum", "'a, b'")``.
    """
    if not isinstance(fluid_type, str):
        return "", None
    base, args = split_type_params(fluid_type)
    if args is None or not _BASE_RE.fullmatch(base):
        return fluid_type.strip(), None
    if not args:
        return base, None
    return base, ",".join(split_param_list(args))


class TypeShape(NamedTuple):
    """What a column type states about itself: its family and its arguments.

    ``size`` is a decimal's precision or a string's length, and ``scale`` a decimal's scale.
    A type that states none has both as ``None``; a decimal that states only a precision has
    a scale of 0, as in every engine.
    """

    family: str
    size: Optional[int] = None
    scale: Optional[int] = None


# ``money`` takes no arguments, so it is left out of the names a decimal's arguments are read for.
_EXACT_DECIMAL_TYPES = _DECIMAL_TYPES - {"money"}
# The character types: the length types without the binary ones.
_STRING_TYPES = _LENGTH_TYPES - {"binary", "varbinary", "bytes", "blob", "bytea", "raw"}
# A string's length: digits and nothing else (``max`` is read as no length). A length is exact
# to this many significant digits; ``param_number``'s default caps a precision at four.
_LENGTH_ARGS_RE = re.compile(r"[0-9]+", re.ASCII)
_LENGTH_DIGITS = 12


def type_shape(fluid_type: Any) -> Optional[TypeShape]:
    """The :class:`TypeShape` of a decimal or a string type, whether a contract declares it
    (``numeric(12,2)``, ``varchar(255)``) or an engine reports it (``DECIMAL(12,2)``,
    ``VARCHAR``), else ``None``.

    ``None`` also stands for a decimal or a string whose arguments are not what its family
    takes (a precision and an optional scale in digits, a length in digits or ``max``): a
    comparison then leaves it to the provider's own type table, as before.

    Reading the arguments once, here, lets a comparison put a declaration and a report side
    by side by what each states. alembic's ``compare_type`` and datacontract-cli's physical
    type check compare arguments the same way: only where they are stated, a missing scale
    as 0, and the names ``numeric`` and ``decimal`` as one type.
    """
    # A type is plain printable ASCII. ``str.strip`` also drops control characters and other
    # Unicode whitespace (``\x1c``, ``\x85``), which would otherwise let text that is not a type
    # read as one, and carry that text into a message.
    if not isinstance(fluid_type, str) or not (fluid_type.isascii() and fluid_type.isprintable()):
        return None
    base, args = split_parameterized(fluid_type)
    name = _key(base)
    if name in _EXACT_DECIMAL_TYPES:
        if args is None:
            return TypeShape("decimal")
        match = _DECIMAL_ARGS_RE.fullmatch(args)
        if match is None:
            return None
        return TypeShape(
            "decimal", param_number(match.group(1)), param_number(match.group(2) or "0")
        )
    if name in _STRING_TYPES:
        if args is None or args.lower() == "max":
            return TypeShape("string")
        if _LENGTH_ARGS_RE.fullmatch(args) is None:
            return None
        return TypeShape("string", param_number(args, _LENGTH_DIGITS))
    return None


def _chains(table: Mapping[str, str]) -> bool:
    """Whether lookups in ``table`` follow :data:`_DIALECT_ALIASES`. BigQuery's do not:
    :func:`sql_type` asks its IaC emitter first, and what that emitter refuses keeps its
    old mapping."""
    return table is not _BIGQUERY


def _walk(table: Mapping[str, str], key: str, chained: bool) -> Optional[str]:
    """The table's type for the lowercase ``key``: its own entry, else the entry of the
    alias it folds to. ``chained`` follows :data:`_ALIASES` then :data:`_DIALECT_ALIASES`
    until a key of the table matches (a visited set ends a cycle); otherwise one
    :data:`_ALIASES` step, as BigQuery's lookups still do."""
    if key in table:
        return table[key]
    if not chained:
        alias = _ALIASES.get(key)
        return table.get(alias) if alias is not None else None
    seen = {key}
    current = key
    while True:
        nxt = _ALIASES.get(current) or _DIALECT_ALIASES.get(current)
        if nxt is None or nxt in seen:
            return None
        if nxt in table:
            return table[nxt]
        seen.add(nxt)
        current = nxt


def _lookup(table: Mapping[str, str], base: str, fallback: str) -> str:
    """Resolve one base type against a table, then the alias fold."""
    found = _walk(table, _key(base), _chains(table))
    return fallback if found is None else found


def _resolve(base: str, adapter_key: str) -> Tuple[str, str]:
    """``(resolved, adapter key)``: the type ``base`` (without arguments) resolves to in
    the adapter's table, or in the generic table, keyed ``""``, for an unknown adapter."""
    table = _ADAPTER_TABLES.get(adapter_key)
    if table is None:
        # Exact-match first so the historical case-sensitive keys
        # (``STRING`` as well as ``string``) resolve byte-identically.
        resolved = _GENERIC.get(base)
        return (resolved if resolved is not None else _lookup(_GENERIC, base, "varchar")), ""
    return _lookup(table, base, _ADAPTER_FALLBACK[adapter_key]), adapter_key


def sql_type(fluid_type: str, adapter: Optional[str] = None) -> str:
    """Map a FLUID column type to a SQL type string.

    ``adapter=None`` uses the platform-agnostic table, the historical
    generic mapping, extended with the alias/parameterized handling
    below. A known adapter name selects the adapter-correct table used
    for model-contract ``data_type`` emission and (since the two halves
    of one generated project must agree) for the skeleton casts in
    ``models.py``; unknown adapters fall back to generic.

    Parameterized declarations keep their arguments when the resolved type
    is of the same family and can carry them: ``number(12,2)`` →
    ``number(12,2)`` on Snowflake, ``varchar(25)`` → ``varchar(25)``. Otherwise
    the declaration degrades to the bare type rather than emitting SQL the
    warehouse rejects: ``array(4)`` → ``array``, ``bigint(20)`` → ``number``
    (:func:`_keeps_arguments`).
    """
    if not isinstance(fluid_type, str):
        return "varchar"

    base, args = split_parameterized(fluid_type)

    adapter_key = adapter.lower() if adapter else ""
    if adapter_key == "bigquery":
        emitted = bigquery_type(fluid_type)
        if emitted is not None:
            return emitted
    resolved, adapter_key = _resolve(base, adapter_key)

    # An enum's parameters are its levels, never a length or a precision, and a type
    # the table does not know keeps none of its arguments: neither is in a family.
    if args and _keeps_arguments(args, base, resolved, adapter_key):
        return f"{resolved}({args})"
    return resolved


def bigquery_type(fluid_type: str) -> Optional[str]:
    """The type the BigQuery IaC emitter writes for ``fluid_type``, spelled for SQL
    (``int64``, ``numeric(18,4)``); ``None`` for a type that emitter refuses. Imported
    here, not at module scope: the IaC package is the emitter's, and reading this
    table must not load it."""
    from fluid_build.iac.providers.gcp import _bq_sql_type

    return _bq_sql_type(fluid_type)


def known_type(fluid_type: str, adapter: str) -> bool:
    """Whether ``adapter``'s table maps ``fluid_type``, rather than :func:`sql_type`
    falling back to the adapter's catch-all (``array<int>`` becomes ``string``)."""
    table = _ADAPTER_TABLES.get(adapter.lower())
    key = _key(split_parameterized(fluid_type)[0])
    return table is not None and _walk(table, key, _chains(table)) is not None


#: What holds the values of a spelling an adapter has no type for, named where it is refused,
#: per adapter: on Snowflake a bit is a boolean in some engines and a string of bits in others,
#: an interval has no column type, a decimal past 38 digits fits a NUMBER only when its values
#: do, and a sketch is its bytes.
_UNMAPPED_HINTS: Dict[str, Dict[str, str]] = {
    "snowflake": {
        "bit": "boolean for a true or false value, or binary for a string of bits",
        "interval": "two columns that hold its start and end, or a number of seconds",
        "bignumeric": "decimal(38,s) when every value fits in 38 digits, or string",
        "hll": "binary, which holds a sketch's bytes",
    },
}


def unmapped_hint(fluid_type: Any, adapter: Optional[str]) -> Optional[str]:
    """A type to declare instead of ``fluid_type`` where ``adapter``'s table does not map it,
    naming one that holds its values (``bit`` on Snowflake: boolean or binary), or ``None``
    when no hint is known for the spelling on that adapter."""
    if not isinstance(fluid_type, str):
        return None
    hints = _UNMAPPED_HINTS.get((adapter or "").lower(), {})
    return hints.get(_key(split_parameterized(fluid_type)[0]))


#: The adapters with a table of their own. :func:`sql_type` maps a type for any other
#: adapter, or for none, with the generic table.
ADAPTERS = frozenset(_ADAPTER_TABLES)


def fallback_type(adapter: str) -> str:
    """The catch-all type :func:`sql_type` writes on ``adapter``, one of :data:`ADAPTERS`,
    for a type its table does not map (``string`` on Databricks)."""
    return _ADAPTER_FALLBACK[adapter.lower()]


#: Every spelling of an integer, which legitimately has scale 0 (the dbt engine's
#: ``precision_warnings``).
INTEGER_SPELLINGS = frozenset(
    {"integer", "int16", "int32", "int64", "mediumint", "longint", "bigserial", "year"}
    | {name for name, canonical in _ALIASES.items() if canonical == "integer"}
)
