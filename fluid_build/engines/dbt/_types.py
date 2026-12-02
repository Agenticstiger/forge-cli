# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""FLUID type → SQL type mapping for dbt artifacts, adapter-aware.

Extracted from :func:`fluid_build.engines.dbt.models._sql_type` so the
mapping has one home shared by the SQL skeleton casts (``models.py``)
and the model-contract ``data_type`` emission (``schema_yml.py``).

Two layers:

- :data:`_GENERIC` — the pre-existing platform-agnostic mapping, kept
  byte-for-byte identical to the old ``models._sql_type`` table. It is
  the default (``adapter=None``) so skeleton casts are unchanged.
- Per-adapter overrides for each profile adapter this engine can emit
  (``profiles.py``; the keys of :data:`_ADAPTER_TABLES`). Generic types
  alone fail on some adapters — BigQuery has no ``varchar`` — so
  contract ``data_type`` must be adapter-correct.

The per-adapter tables adapt the mapping shape of ``datacontract-cli``'s
``export/sql_type_converter.py`` (MIT), trimmed to the FLUID scalar
types this engine emits. Reference the functions via module attribute
access from call sites (``from . import _types as _types;
_types.sql_type(...)``) so test patches flow through — the repo's
extraction convention.

Dialect spellings the schema admits (``int64``, ``float64``, ``datetime2``,
``varchar2`` ...) resolve through :data:`_DIALECT_ALIASES`, chained after
:data:`_ALIASES`, on every table except Snowflake's and BigQuery's
(:func:`_chains`). Snowflake keeps its mapping exactly as it was (one
:data:`_ALIASES` step) until it has been checked against a real account;
BigQuery's types come from its IaC emitter, and the few that emitter refuses
keep the one step too. A spelling with no native type on an adapter (``bit``,
``bignumeric`` off BigQuery, the geometry family on DuckDB and Databricks ...)
stays unmapped: :func:`known_type` says so and :func:`unmapped_column_types`
is what ``fluid validate`` refuses a build with.

Beyond the canonical scalars the FLUID ``column.type`` schema explicitly
admits *SQL alias* spellings (``decimal``, ``bigint``, ``text``,
``variant`` …) and *parameterized* forms ("a parameterized form such as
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
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from fluid_build.util.column_type import param_number, split_param_list, split_type_params
from fluid_build.util.dbt_engine import dbt_engine_adapter

# The pre-existing generic mapping — must stay byte-for-byte identical to the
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
# (``iac/providers/gcp.py::_bq_sql_type``, through :func:`_bigquery_type`), so a dbt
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
    # Spellings the alias fold leaves to the varchar fallback. The Snowflake IaC
    # emitter, which types through this table, wrote the first three as these types.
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
# ``double``. Snowflake's lookups do not follow this table.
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


def _argument_family(name: str) -> Optional[str]:
    key = name.lower()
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
    if args is None or base.lower() not in _DECIMAL_TYPES:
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
        # module's BigQuery types are the emitter's (:func:`_bigquery_type`).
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


# ``base(args)`` — one level of parentheses, no nesting (no FLUID scalar
# maps to a constructed type such as ``struct<...>``). The base is checked
# here; :func:`split_type_params` steps over quoted ``enum`` levels.
_BASE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_ ]*")


def split_parameterized(fluid_type: str) -> Tuple[str, Optional[str]]:
    """Split ``"decimal(18,4)"`` into ``("decimal", "18,4")``.

    Returns ``(fluid_type, None)`` for an unparameterized type. Whitespace
    around each argument is normalised so ``number(12, 2)`` and
    ``number(12,2)`` emit the same SQL — generated artifacts must be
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


def _chains(table: Mapping[str, str]) -> bool:
    """Whether lookups in ``table`` follow :data:`_DIALECT_ALIASES`. Snowflake's do not
    (held until it is checked against a real account), nor BigQuery's: :func:`sql_type`
    asks its IaC emitter first, and what that emitter refuses keeps its old mapping."""
    return table is not _SNOWFLAKE and table is not _BIGQUERY


def _walk(table: Mapping[str, str], key: str, chained: bool) -> Optional[str]:
    """The table's type for the lowercase ``key``: its own entry, else the entry of the
    alias it folds to. ``chained`` follows :data:`_ALIASES` then :data:`_DIALECT_ALIASES`
    until a key of the table matches (a visited set ends a cycle); otherwise one
    :data:`_ALIASES` step, as Snowflake's and BigQuery's lookups still do."""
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
    found = _walk(table, base.lower(), _chains(table))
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

    ``adapter=None`` uses the platform-agnostic table — the historical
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
        emitted = _bigquery_type(fluid_type)
        if emitted is not None:
            return emitted
    resolved, adapter_key = _resolve(base, adapter_key)

    # An enum's parameters are its levels, never a length or a precision, and a type
    # the table does not know keeps none of its arguments: neither is in a family.
    if args and _keeps_arguments(args, base, resolved, adapter_key):
        return f"{resolved}({args})"
    return resolved


def _bigquery_type(fluid_type: str) -> Optional[str]:
    """The type the BigQuery IaC emitter writes for ``fluid_type``, spelled for SQL
    (``int64``, ``numeric(18,4)``); ``None`` for a type that emitter refuses. Imported
    here, not at module scope: the IaC package is the emitter's, and loading the dbt
    engine must not load it."""
    from fluid_build.iac.providers.gcp import _bq_sql_type

    return _bq_sql_type(fluid_type)


def known_type(fluid_type: str, adapter: str) -> bool:
    """Whether ``adapter``'s table maps ``fluid_type``, rather than :func:`sql_type`
    falling back to the adapter's catch-all (``array<int>`` becomes ``string``)."""
    table = _ADAPTER_TABLES.get(adapter.lower())
    key = split_parameterized(fluid_type)[0].lower()
    return table is not None and _walk(table, key, _chains(table)) is not None


# Every spelling of an integer, which legitimately has scale 0 (:func:`precision_warnings`).
_INTEGER_SPELLINGS = frozenset(
    {"integer", "int16", "int32", "int64", "mediumint", "longint", "bigserial"}
    | {name for name, canonical in _ALIASES.items() if canonical == "integer"}
)

# Types whose *unparameterized* spelling silently defaults to scale 0 on an
# adapter, so a monetary value declared with them loses its cents. Keyed by
# adapter → {resolved SQL type: the default the warehouse applies}.
_SCALE_ZERO_DEFAULTS: Dict[str, Dict[str, str]] = {
    # Snowflake: "If a precision is not specified, ... the default is 38.
    # If a scale is not specified, the default is 0." (NUMBER data type docs)
    "snowflake": {
        "number": "NUMBER(38,0)",
        "decimal": "NUMBER(38,0)",
        "numeric": "NUMBER(38,0)",
    },
    # Databricks: DECIMAL with no precision and scale is DECIMAL(10,0) (the
    # Databricks SQL DECIMAL docs; the Terraform provider normalises the same way).
    "databricks": {"decimal": "DECIMAL(10,0)"},
}


def precision_warnings(contract: Mapping[str, Any], build: Mapping[str, Any]) -> list:
    """Report contract columns whose declared type silently truncates decimals.

    FLUID's ``number`` (and its ``decimal``/``numeric`` aliases) carries no
    precision or scale. On Snowflake that resolves to ``NUMBER(38,0)``, so a
    monetary column declared ``number`` stores ``528803.85`` as ``528804`` —
    dbt raises its own "unspecified precision/scale ... unintended rounding"
    warning at run time, but by then the artifact is already generated.

    Surfaced at generation time (the CLI prints these) because the fix is a
    contract edit: ``type: number(12,2)``, which :func:`sql_type` now honours.
    Returns a list of human-readable strings, empty when nothing is at risk.
    """
    adapter = adapter_for_build(build, contract)
    at_risk = _SCALE_ZERO_DEFAULTS.get(adapter)
    if not at_risk:
        return []

    out: list = []
    for expose in contract.get("exposes", []) or []:
        if not isinstance(expose, Mapping):
            continue
        expose_id = expose.get("exposeId") or expose.get("id") or "?"
        contract_section = expose.get("contract")
        if not isinstance(contract_section, Mapping):
            continue
        for col in contract_section.get("schema", []) or []:
            if not isinstance(col, Mapping) or not col.get("name"):
                continue
            declared = str(col.get("type", "string"))
            base, args = split_parameterized(declared)
            if args is not None:
                continue  # author was explicit — nothing to warn about
            key = base.lower()
            # An integer type legitimately means scale 0; only the
            # decimal-capable spellings lose information.
            if key in _INTEGER_SPELLINGS:
                continue
            default = at_risk.get(sql_type(declared, adapter))
            if default is None:
                continue
            out.append(
                f"{expose_id}.{col['name']}: type '{declared}' → {default} on {adapter} "
                f"(scale 0 — decimals are truncated). Declare a scale, "
                f"e.g. type: {base.lower()}(12,2)."
            )
    return out


def refuse_decimal_arguments(
    expose_id: Any, columns: Iterable[Any], adapter: Optional[str]
) -> None:
    """Raise ``ValueError`` naming each of an expose's columns that is a decimal whose
    arguments ``adapter`` cannot take (:func:`decimal_argument_problem`). The dbt engine
    calls this where it writes the columns' types into the SQL (a skeleton model's
    casts, a model contract's ``data_type``), so a build that writes none is not held
    to it."""
    problems: List[str] = []
    for col in columns:
        if not isinstance(col, Mapping) or not col.get("name"):
            continue
        declared = str(col.get("type", "string"))
        problem = decimal_argument_problem(declared, adapter)
        if problem is not None:
            problems.append(
                f"column {col['name']!r} is declared {declared!r}, {problem[0]}. {problem[1]}"
            )
    if problems:
        count = f"{len(problems)} column{'' if len(problems) == 1 else 's'}"
        target = f" on {adapter}" if adapter else ""
        raise ValueError(
            f"dbt cannot type {count} of expose '{expose_id}'{target} as declared:\n  "
            + "\n  ".join(problems)
        )


def build_platform(build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None) -> str:
    """The platform a build runs on, lower-cased.

    ``builds[].execution.runtime.platform`` when the build declares it, else the
    platform of the contract's first ``exposes[].binding`` (where the build's
    output lands), else ``local``. Without the binding fallback a contract that
    names its platform only on the binding got a DuckDB profile and DuckDB
    column types, whatever the binding said.
    """
    execution = build.get("execution", {}) if isinstance(build, Mapping) else {}
    runtime = execution.get("runtime", {}) if isinstance(execution, Mapping) else {}
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    if not platform and isinstance(contract, Mapping):
        for expose in contract.get("exposes", []) or []:
            binding = expose.get("binding") if isinstance(expose, Mapping) else None
            if isinstance(binding, Mapping) and binding.get("platform"):
                platform = binding["platform"]
                break
    return str(platform or "local").lower()


#: The adapter each platform gets a ``profiles.yml`` target for from ``fluid generate``,
#: the same dispatch as ``profiles.py::_profile_for_platform``. Any other platform gets
#: DuckDB. Not the dbt runner's ``build_runners/dbt/runner.py::_PLATFORM_ADAPTERS``, which
#: also names the adapters of platforms the runner builds a profile for and this
#: generator does not (postgres, spark, athena, glue).
_PROFILE_TARGET_ADAPTERS: Dict[str, str] = {
    "gcp": "bigquery",
    "bigquery": "bigquery",
    "snowflake": "snowflake",
    "aws": "redshift",
    "redshift": "redshift",
    "databricks": "databricks",
    "local": "duckdb",
    "duckdb": "duckdb",
}

#: The adapters ``profiles.py`` writes a target for.
PROFILE_TARGET_ADAPTERS = frozenset(_PROFILE_TARGET_ADAPTERS.values())


#: The binding platforms that are one warehouse, so that a dbt adapter writes there or
#: does not. ``aws``, ``gcp`` and ``local`` hold files any engine can write (S3, GCS,
#: disk), so they say nothing about the adapter.
_WAREHOUSE_PLATFORMS = frozenset({"bigquery", "databricks", "redshift", "snowflake"})


def _binding_platforms(contract: Optional[Mapping[str, Any]]) -> List[str]:
    """The platform of every ``exposes[].binding`` that names one, lower-cased: where the
    build's outputs land. ``execution.runtime.platform`` is not one: it names where the
    build runs (``local`` for a dbt run against a cloud warehouse)."""
    platforms: List[str] = []
    for expose in (contract or {}).get("exposes", []) or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        if isinstance(binding, Mapping) and binding.get("platform"):
            platforms.append(str(binding["platform"]).strip().lower())
    return platforms


def engine_platform_conflict(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> Optional[str]:
    """Why a build's ``dbt-<adapter>`` engine looks like it writes somewhere none of the
    contract's bindings land, or ``None``.

    Judged only for a warehouse adapter forge writes a profile for, against bindings on
    warehouse platforms, and only when none of them is the adapter's own: a contract
    with an output on another platform, or files on S3, GCS or disk, can be deliberate.
    """
    adapter = dbt_engine_adapter(build.get("engine") if isinstance(build, Mapping) else None)
    if adapter not in _WAREHOUSE_PLATFORMS:
        return None
    warehouses = sorted({p for p in _binding_platforms(contract) if p in _WAREHOUSE_PLATFORMS})
    if not warehouses or adapter in warehouses:
        return None
    return (
        f"Engine 'dbt-{adapter}' runs dbt on {adapter}, but the contract's outputs land on "
        f"{', '.join(warehouses)} (exposes[].binding.platform), and the generated "
        f"profiles.yml targets {adapter}. Check builds[].engine: 'dbt-{warehouses[0]}' "
        "writes where the binding says."
    )


def engine_issues(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> List[Tuple[bool, str]]:
    """What the dbt engine says about a ``dbt-<adapter>`` engine, as ``(is_error, message)``:
    an engine that seems to disagree with its bindings (:func:`engine_platform_conflict`),
    and an adapter ``fluid generate`` writes no profile target for. Both are warnings:
    the project still generates. For dbt-glue, each contract text it cannot send is an
    error (:mod:`._glue_text`). Each column the project would type with its adapter's
    catch-all is an error too (:func:`unmapped_column_types`)."""
    issues: List[Tuple[bool, str]] = []
    conflict = engine_platform_conflict(build, contract)
    if conflict:
        issues.append((False, conflict))
    engine = build.get("engine") if isinstance(build, Mapping) else None
    named = dbt_engine_adapter(engine)
    if named and named not in PROFILE_TARGET_ADAPTERS:
        target = adapter_for_build(build, contract)
        issues.append(
            (
                False,
                f"forge writes no profiles.yml target for '{engine}': the generated "
                f"profiles.yml targets {target}. Replace its outputs with a '{named}' target "
                "before dbt runs.",
            )
        )
    from ._glue_text import glue_text_refusals, targets_glue

    if targets_glue(build):
        issues.extend((True, message) for message in glue_text_refusals(build, contract))
    issues.extend((True, message) for message in unmapped_column_types(build, contract))
    unset = runtime_platform_unset_for_databricks(build, contract)
    if unset:
        issues.append((True, unset))
    return issues


def writes_column_types(build: Mapping[str, Any], *, model_contracts: bool = False) -> bool:
    """Whether the dbt project ``fluid generate`` writes for ``build`` types its columns:
    the hybrid-reference skeleton casts each one (``cast(null as <type>)``), and
    ``--model-contracts`` writes each one's ``data_type``. An embedded-logic or
    multi-stage model is the build's own SQL (``models.generate_models``)."""
    pattern = build.get("pattern", "hybrid-reference")
    return model_contracts or pattern not in ("embedded-logic", "multi-stage")


#: Binding formats that are one warehouse's table on a platform that also holds files.
_WAREHOUSE_FORMATS: Dict[str, str] = {
    "bigquery_table": "bigquery",
    "redshift_table": "redshift",
    "redshift_serverless": "redshift",
}


def _binding_warehouse(expose: Mapping[str, Any]) -> Optional[str]:
    """The warehouse an expose's binding is a table of (``snowflake``, ``databricks``, a
    ``bigquery_table`` on ``gcp``, a ``redshift_table`` on ``aws``), or ``None`` for files
    on S3, GCS or disk and anything else any adapter may write."""
    binding = expose.get("binding")
    if not isinstance(binding, Mapping):
        return None
    platform = str(binding.get("platform") or "").strip().lower()
    if platform in _WAREHOUSE_PLATFORMS:
        return platform
    return _WAREHOUSE_FORMATS.get(str(binding.get("format") or "").strip().lower())


def _written_exposes(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> List[Mapping[str, Any]]:
    """The exposes ``build`` writes: those its ``outputs`` name, or every expose when it
    declares no ``outputs`` (``util.contract.builds_writing_expose``'s rule)."""
    exposes = [e for e in (contract or {}).get("exposes", []) or [] if isinstance(e, Mapping)]
    outputs = build.get("outputs")
    if not isinstance(outputs, list):
        return exposes
    from fluid_build.util.contract import get_expose_id

    named = {name for name in outputs if isinstance(name, str)}
    written: List[Mapping[str, Any]] = []
    for expose in exposes:
        expose_id = get_expose_id(expose)
        if isinstance(expose_id, str) and expose_id in named:
            written.append(expose)
    return written


def unmapped_column_types(
    build: Mapping[str, Any],
    contract: Optional[Mapping[str, Any]] = None,
    *,
    model_contracts: bool = False,
) -> List[str]:
    """One message per column the build's generated dbt project would type with its
    adapter's catch-all (``varchar``, ``string``), because the adapter does not map the
    declared type.

    Judged only where the project types columns (:func:`writes_column_types`), and only
    for the exposes the build writes (:func:`_written_exposes`), less those bound to a
    warehouse other than the adapter's. Not judged: Snowflake (its mapping is held as it
    is), and an engine naming an adapter forge writes no profile for (``dbt-postgres``,
    ``dbt-glue``): its project is typed with the platform's table, and :func:`engine_issues`
    warns about that instead. BigQuery's types come from its IaC emitter, so only a spelling that emitter
    refuses and its table lacks counts. The messages name the expose, the column, the
    declared type and the adapter, and nothing else of the contract.
    """
    named = dbt_engine_adapter(build.get("engine"))
    if named and named not in PROFILE_TARGET_ADAPTERS:
        return []
    adapter = adapter_for_build(build, contract)
    if adapter == "snowflake" or adapter not in _ADAPTER_TABLES:
        return []
    if not writes_column_types(build, model_contracts=model_contracts):
        return []
    messages: List[str] = []
    for expose in _written_exposes(build, contract):
        if _binding_warehouse(expose) in (None, adapter):
            messages.extend(_unmapped_columns(expose, adapter))
    return messages


def _unmapped_columns(expose: Mapping[str, Any], adapter: str) -> List[str]:
    """One message per column of ``expose`` whose declared type ``adapter`` does not map
    (:func:`unmapped_column_types`)."""
    from fluid_build.util.contract import get_expose_contract, get_expose_id

    section = get_expose_contract(expose) or {}
    schema = section.get("schema") if isinstance(section, Mapping) else None
    if not isinstance(schema, list):
        return []
    expose_id = get_expose_id(expose)
    messages: List[str] = []
    for col in schema:
        if not isinstance(col, Mapping) or not col.get("name"):
            continue
        declared = str(col.get("type", "string"))
        if known_type(declared, adapter):
            continue
        if adapter == "bigquery" and _bigquery_type(declared) is not None:
            continue
        messages.append(
            f"exposes[{expose_id}] column {str(col['name'])!r} has type {declared!r}, "
            f"which dbt on {adapter} does not map: it would become "
            f"{_ADAPTER_FALLBACK[adapter]!r}. Declare a FLUID type with the same meaning "
            "(string, integer, float, decimal(p,s), boolean, date, timestamp) instead."
        )
    return messages


def _build_position(build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]) -> int:
    """The index of ``build`` in ``contract['builds']``: by identity, else by ``id``, else 0."""
    builds = (contract or {}).get("builds") if isinstance(contract, Mapping) else None
    if not isinstance(builds, list):
        return 0
    for i, candidate in enumerate(builds):
        if candidate is build:
            return i
    build_id = build.get("id")
    if build_id is not None:
        for i, candidate in enumerate(builds):
            if isinstance(candidate, Mapping) and candidate.get("id") == build_id:
                return i
    return 0


def _written_platforms(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]]
) -> List[str]:
    """The binding platforms of the exposes ``build`` writes (:func:`_written_exposes`)."""
    return _binding_platforms({"exposes": _written_exposes(build, contract)})


def runtime_platform_unset_for_databricks(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> Optional[str]:
    """The refusal for a dbt build with no ``execution.runtime.platform`` in a contract
    with a Databricks expose, or ``None``.

    Without the platform the build is not a Databricks job build
    (``util.contract.is_databricks_job_build``), so the local dbt runner runs it (on DuckDB
    unless the project's own ``profiles.yml`` names another target) while
    :func:`build_platform` types its models for Databricks. Names only the build's id.
    """
    if not isinstance(build, Mapping):
        return None
    engine = build.get("engine")
    if not isinstance(engine, str):
        return None
    name = engine.strip().lower()
    if name != "dbt" and not name.startswith("dbt-"):
        return None
    execution = build.get("execution")
    runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
    platform = runtime.get("platform") if isinstance(runtime, Mapping) else None
    if platform is not None and str(platform).strip():
        return None
    if "databricks" not in _written_platforms(build, contract):
        return None
    index = _build_position(build, contract)
    build_id = build.get("id")
    label = f"build '{build_id}'" if build_id not in (None, "") else f"builds[{index}]"
    return (
        f"{label} is a dbt build for a Databricks expose with no execution.runtime.platform, "
        "so it runs on this machine: on DuckDB unless the dbt project's own profiles.yml "
        f"names another target. Set builds[{index}].execution.runtime.platform to databricks "
        "to run it as a Databricks job, or to local to keep running it on this machine."
    )


def adapter_for_build(
    build: Mapping[str, Any], contract: Optional[Mapping[str, Any]] = None
) -> str:
    """Resolve the dbt profile adapter for a contract build.

    The adapter a ``dbt-<adapter>`` engine names when ``profiles.py`` writes a target
    for it, else the platform read with :func:`build_platform` through the same
    dispatch as ``profiles.py::_profile_for_platform``, so the contract ``data_type``
    always matches the adapter the generated ``profiles.yml`` targets.
    """
    named = dbt_engine_adapter(build.get("engine") if isinstance(build, Mapping) else None)
    if named in PROFILE_TARGET_ADAPTERS:
        return named
    return _PROFILE_TARGET_ADAPTERS.get(build_platform(build, contract), "duckdb")
