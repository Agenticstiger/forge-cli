# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Data quality check engine for live data validation.

Executes DQ rules declared in ``contract.dq.rules`` against actual data
via provider-specific SQL engines.  Supports five rule types:

- **completeness** — fraction of non-null values for a column
- **uniqueness**   — fraction of distinct values for a column
- **accuracy**     — comparison of column values against a threshold
- **validity**     — column values must be within an allowed set
- **freshness**    — maximum age of the most recent timestamp in a column
"""

from __future__ import annotations

import datetime
import logging
import numbers
import re
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple

from fluid_build.providers._sql_safety import quote_string_literal_for
from fluid_build.providers.validation_provider import ValidationIssue
from fluid_build.util.column_reference import split_reference
from fluid_build.util.column_type import read_enum_list, read_type_enum_levels, split_type_params
from fluid_build.util.dq_checks import Reading, reading_of, reads_as_0_8, unsaid
from fluid_build.util.dq_rule_kind import is_condition

# Re-exported (``as`` names them for the type checker): the engine's own callers, the exporters
# and the profiler import these from here.
from fluid_build.util.quality_rule_readers import Allowed, allowed_by_column
from fluid_build.util.quality_rule_readers import column_constraint as column_constraint
from fluid_build.util.quality_rule_readers import extract_valid_values as extract_valid_values
from fluid_build.util.quality_rule_readers import parse_range as parse_range
from fluid_build.util.quality_rule_readers import parse_range_exact as parse_range_exact
from fluid_build.util.quality_rule_readers import valid_values_share as valid_values_share

LOG = logging.getLogger("fluid.providers.quality_engine")

# Safe SQL identifier regex (letters, digits, underscores only)
_SAFE_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")


def _validate_ident(name: str) -> str:
    if not _SAFE_IDENT.match(name):
        raise RuleNotRunnable(f"Invalid SQL identifier: {name!r}")
    return name


# Dialects that read ``"x"`` as a string literal, not as a column: an
# identifier there needs backticks. ``COUNT(DISTINCT "col")`` on Databricks
# or BigQuery counts one constant, so a uniqueness or completeness rule
# quoted the ANSI way passes whatever the data holds.
_BACKTICK_DIALECTS = frozenset({"bigquery", "databricks"})

# The floating-point type the ratio casts use. ``DOUBLE PRECISION`` is ANSI,
# DuckDB and Snowflake; Spark SQL and BigQuery do not accept it.
_DOUBLE_TYPES = {"bigquery": "FLOAT64", "databricks": "DOUBLE"}


def _dialect(dialect: Optional[str]) -> str:
    return (dialect or "ansi").strip().lower()


def _qi(column: str, dialect: Optional[str] = "ansi") -> str:
    """``column`` validated and quoted as an identifier of ``dialect``."""
    col = _validate_ident(column)
    return f"`{col}`" if _dialect(dialect) in _BACKTICK_DIALECTS else f'"{col}"'


def _double(dialect: Optional[str]) -> str:
    return _DOUBLE_TYPES.get(_dialect(dialect), "DOUBLE PRECISION")


def rule_columns(selector: Any) -> List[str]:
    """The columns a rule's ``selector`` names, in order.

    ``dqRule.selector`` is one column, ``"*"``, or a comma-separated list of
    columns (the industry packs write ``site_id,meter_id,reading_ts`` for
    "all mandatory attributes"). Completeness and accuracy rules hold for
    every listed column; the other column rules take exactly one.
    """
    if not isinstance(selector, str):
        return []
    return [part.strip() for part in selector.split(",") if part.strip()]


def is_column_list(selector: Any) -> bool:
    """Whether ``selector`` is written as a list (it holds a comma), empty elements and all.

    The gate for a uniqueness key: ``"site_id,"`` is a list with a column missing, not the one
    column :func:`rule_columns` reads from it, so every surface refuses it the same way.
    """
    return isinstance(selector, str) and "," in selector


class UniquenessKeyError(ValueError):
    """A uniqueness rule's column list that cannot be a key: ``problem`` says what is wrong
    and ``fix`` what to change; the message holds both."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(f"{problem}. {fix}")
        self.problem = problem
        self.fix = fix


def uniqueness_key(selector: Any, columns: Any = None) -> Tuple[str, ...]:
    """The columns whose combination a ``uniqueness`` rule's ``selector`` makes the key.

    ``"site_id,changed_at"`` is one key of two columns: a row counts when none of them is
    NULL, and the rule holds when no combination repeats. A selector of one column (or none)
    gives that column (or ``()``), as :func:`rule_columns` does. For a list of two or more
    this raises :class:`UniquenessKeyError` (a ``ValueError``) for an empty element, a name
    that is not a plain identifier (the key reaches SQL on every surface), a column named twice
    (case-insensitive) and, when ``columns`` (the expose's
    ``contract.schema``, a list of dicts with ``name``) is given, a column it does not
    declare. The key comes back as written, stripped.
    """
    if not isinstance(selector, str):
        return ()
    parts = [part.strip() for part in selector.split(",")]
    if len(parts) < 2:
        return tuple(rule_columns(selector))
    if any(not part for part in parts):
        raise UniquenessKeyError(
            "has an empty column name in its key",
            "Write each column once, comma-separated, with none missing: 'site_id,changed_at'",
        )
    for part in parts:
        if not _SAFE_IDENT.match(part):
            raise UniquenessKeyError(
                f"lists {part!r} in its key, which is not a plain column name",
                "Use column names of letters, digits and underscores that start with a letter "
                "or an underscore",
            )
    seen: Dict[str, str] = {}
    for part in parts:
        if part.lower() in seen:
            raise UniquenessKeyError(
                f"lists column {part!r} twice in its key",
                "List each column of the key once",
            )
        seen[part.lower()] = part
    declared = {
        str(c.get("name", "")).lower()
        for c in (columns if isinstance(columns, (list, tuple)) else [])
        if isinstance(c, dict)
    }
    if declared:
        for part in parts:
            if part.lower() not in declared:
                raise UniquenessKeyError(
                    f"lists {part!r} in its key, which the expose's schema does not declare",
                    "Name columns of exposes[].contract.schema, or declare the column there",
                )
    return tuple(parts)


#: The rule types read as a numeric bound: the column's ``MIN`` or ``MAX`` (a violating-row count
#: for ``==`` and ``!=``) against ``threshold``. A column ``anomaly_detection`` rule delegates to it.
BOUND_RULE_TYPES = frozenset({"accuracy", "anomaly_detection"})


# A declared base type is a number, one of the families below, or unknown (a missing type,
# ``variant``, ``interval``, ``year``, ``bit``, a struct): unknown lowers as written and the
# run-time check reads the column's own MIN or MAX. The fixed lowercase lists follow Soda Core v3
# (``NUMERIC_TYPES_FOR_PROFILING``, ``TEXT_TYPES_FOR_PROFILING``); the refusal of a non-numeric
# column follows Deequ's ``isNumeric`` precondition on ``Minimum``.
def _type_kinds() -> Dict[str, str]:
    """Each declared base type (lower case) and its family; ``|`` separates a type of several
    words from the single-word ones before it."""
    out: Dict[str, str] = {}
    for kind, names in (
        (
            "numeric",
            "int integer int2 int4 int8 int16 int32 int64 tinyint smallint mediumint bigint long "
            "longint serial bigserial float float4 float8 float32 float64 double real decimal dec "
            "numeric number bignumeric money|double precision",
        ),
        (
            "text",
            "string text varchar varchar2 nvarchar char nchar character clob uuid "
            "uniqueidentifier guid enum",
        ),
        ("boolean", "bool boolean"),
        ("date", "date"),
        ("time", "time"),
        (
            "timestamp",
            "datetime datetime2 smalldatetime timestamp timestamptz timestamp_tz timestamp_ntz "
            "timestamp_ltz timestampntz|timestamp with time zone|timestamp without time zone",
        ),
        ("binary", "binary varbinary bytes blob bytea raw"),
    ):
        singles, *phrases = names.split("|")
        for name in [*singles.split(), *phrases]:
            out[name] = kind
    return out


_TYPE_KIND = _type_kinds()


def declared_type_kind(type_text: Any) -> Optional[str]:
    """What a contract column's declared ``type`` is: ``"numeric"``, one of the non-numeric
    families (``"text"``, ``"boolean"``, ``"date"``, ``"time"``, ``"timestamp"``, ``"binary"``), or
    ``None`` for a missing, empty or unknown type. ``DECIMAL``, ``decimal(12,2)`` and ``INTEGER``
    are numeric; ``None`` is not a refusal, it leaves the decision to the data."""
    if not isinstance(type_text, str):
        return None
    base = " ".join(split_type_params(type_text)[0].lower().split())
    return _TYPE_KIND.get(base)


class BoundRuleError(ValueError):
    """An ``accuracy`` or ``anomaly_detection`` rule that cannot be read as a numeric bound:
    ``problem`` says what is wrong and ``fix`` what to change; the message holds both."""

    def __init__(self, problem: str, fix: str) -> None:
        super().__init__(f"{problem}. {fix}")
        self.problem = problem
        self.fix = fix


def _declared_type(columns: Any, name: str) -> Any:
    """The ``type`` of the contract column called ``name`` (case-insensitive), if declared."""
    for col in columns if isinstance(columns, (list, tuple)) else []:
        if isinstance(col, dict) and str(col.get("name", "")).lower() == name.lower():
            return col.get("type")
    return None


def _non_numeric_problem(offenders: List[Tuple[str, str]]) -> str:
    """What is wrong with ``(column, family)`` pairs a bound was asked to read: names and
    families, never a value of the data."""
    verb = "is" if len(offenders) == 1 else "are"
    return f"bounds {_listed(offenders, str)}, which {verb} not numeric (a bound compares numbers)"


_NUMERIC_FIX = "Select numeric columns only"


def bound_rule_columns(
    rule_type: Any, selector: Any, columns: Any = None, *, plain_names: bool = True
) -> Tuple[str, ...]:
    """The columns an ``accuracy`` or ``anomaly_detection`` rule's ``selector`` bounds, or raise.

    ``()`` for a selector that names no column (``"*"`` or none: an anomaly rule's row count). One
    reading for every surface (the engine, validate, SodaCL, the dbt tests, the Databricks checks),
    as :func:`uniqueness_key` is for a key. Raises :class:`BoundRuleError` (a ``ValueError``)
    for an ``anomaly_detection`` selector that is a column list (``"a,"`` too: a sequence per key
    needs an order column the contract cannot declare, so a list is refused even when every
    column is numeric), for an empty element of an accuracy list (``"a,"``, as
    :func:`uniqueness_key` refuses it), for a part of an accuracy list that is not a plain
    identifier (the part reaches SQL and a dbt ``column_name``), and for any selected column whose declared type (in
    ``columns``, the expose's ``contract.schema``) is a known non-numeric family: the whole rule,
    naming each column with its family. An undeclared or unknown type passes, and the run-time
    check decides. Any other rule type gives :func:`rule_columns`. ``plain_names=False`` skips
    the identifier check, for a surface that quotes every name it emits and reads only columns the
    schema declares (the Databricks checks), so a declared name such as ``Order Total`` keeps
    working there.
    """
    kind = str(rule_type or "").strip().lower()
    if kind not in BOUND_RULE_TYPES:
        return tuple(rule_columns(selector))
    text = selector.strip() if isinstance(selector, str) else ""
    if not text or text == "*":
        return ()
    if kind == "anomaly_detection" and is_column_list(text):
        raise BoundRuleError(
            "is an anomaly_detection rule over a column list, and a column list has no meaning "
            "for it: a sequence check per key needs an order column the contract cannot declare",
            "Use selector '*' for a row count or one numeric column for a bound, with a "
            "threshold and an operator, and check a sequence in your own engine",
        )
    names = rule_columns(text)
    if is_column_list(text):
        if any(not part.strip() for part in text.split(",")):
            raise BoundRuleError(
                "has an empty column name in its selector",
                "Write each column once, comma-separated, with none missing: 'a,b'",
            )
    if plain_names and is_column_list(text):
        for part in names:
            if not _SAFE_IDENT.match(part):
                raise BoundRuleError(
                    f"lists {part!r} in its selector, which is not a plain column name",
                    "Use column names of letters, digits and underscores that start with a "
                    "letter or an underscore",
                )
    offenders: List[Tuple[str, str]] = []
    for name in names:
        family = declared_type_kind(_declared_type(columns, name))
        if family is not None and family != "numeric":
            offenders.append((name, family))
    if offenders:
        raise BoundRuleError(_non_numeric_problem(offenders), _NUMERIC_FIX)
    return tuple(names)


def _is_number(value: Any) -> bool:
    """Whether a column's ``MIN`` or ``MAX`` is a number (int, float, Decimal), as the warehouse
    drivers return one. Text is not, even ``'12'`` (its minimum is the lexicographic one), nor are
    dates and timestamps, and a ``bool`` is an ``int`` in Python but not a number here."""
    return isinstance(value, (numbers.Real, Decimal)) and not isinstance(value, bool)


def _value_kind(value: Any) -> str:
    """The family of a non-numeric ``MIN`` or ``MAX``, for a message that never holds the value."""
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "text"
    if isinstance(value, datetime.datetime):
        return "timestamp"
    if isinstance(value, datetime.date):
        return "date"
    if isinstance(value, datetime.time):
        return "time"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "binary"
    return type(value).__name__.lower()


def expose_columns(expose: Any) -> List[Dict[str, Any]]:
    """The expose's declared columns (``contract.schema``, else ``schema``)."""
    if not isinstance(expose, dict):
        return []
    contract = expose.get("contract")
    columns = contract.get("schema") if isinstance(contract, dict) else None
    if not columns:
        columns = expose.get("schema")
    return [c for c in columns if isinstance(c, dict)] if isinstance(columns, list) else []


def extract_reference(rule: Dict[str, Any], columns: Any = None) -> Optional[Tuple[str, str]]:
    """``(head, column)`` that a ``valid_values`` rule's column references: the head is the
    product id, or the product id and an expose id (``util/column_reference.py``).

    Used when the rule names no values and its column declares no ``enum`` or
    ``regex``: the column's ``labels.references: <product id>[.<expose id>].<column>``
    (the foreign-key convention the Unity Catalog keys read too) makes a valid value
    one that the referenced product's column holds.
    """
    name = rule.get("selector") or ""
    if not isinstance(columns, (list, tuple)) or not isinstance(name, str):
        return None
    for col in columns:
        if not isinstance(col, dict) or str(col.get("name", "")).lower() != name.lower():
            continue
        labels = col.get("labels")
        target = labels.get("references") if isinstance(labels, dict) else None
        parsed = split_reference(target)
        if parsed is not None:
            return parsed
    return None


@dataclass(frozen=True)
class ValueDomain:
    """What a valid value of one column is: the rule's own value list, or else
    every declaration the column makes (its ``enum``, ``regex`` and ``range``
    validationRules and its ``labels.references``), all of which must hold. A
    column that declares none of these lists the values in its ``enum(...)``
    type; beside another declaration the type is left alone, because a rule
    that passes on that declaration today would otherwise start to fail."""

    values: Tuple[str, ...] = ()
    pattern: Optional[str] = None
    bounds: Tuple[Tuple[str, float], ...] = ()
    reference: Optional[Tuple[str, str]] = None


def value_domain(rule: Dict[str, Any], columns: Any = None, column: Optional[str] = None):
    """The :class:`ValueDomain` of ``column`` (default: the rule's selector)."""
    sub = rule if column is None else {**rule, "selector": column}
    listed = extract_valid_values(sub)
    if listed:
        return ValueDomain(values=tuple(listed))
    name = str(sub.get("selector") or "")
    enum = column_constraint(columns, name, "enum")
    pattern = extract_value_pattern(sub, columns)
    bounds = column_constraint(columns, name, "range")
    values: Tuple[str, ...] = tuple(read_enum_list(enum, "|,")) if enum else ()
    if not (enum or pattern or bounds or _labels_a_reference(columns, name)):
        values = read_type_enum_levels(_declared_type(columns, name))
    return ValueDomain(
        values=values,
        pattern=pattern,
        bounds=tuple(parse_range(bounds)),
        reference=extract_reference(sub, columns),
    )


def _labels_a_reference(columns: Any, name: str) -> bool:
    """Whether the column called ``name`` has a ``labels.references``, readable or not."""
    for col in columns if isinstance(columns, (list, tuple)) else []:
        if isinstance(col, dict) and str(col.get("name", "")).lower() == name.lower():
            labels = col.get("labels")
            if isinstance(labels, dict) and labels.get("references"):
                return True
    return False


def whole_domain(columns: Any, name: str) -> Optional[ValueDomain]:
    """All that column ``name`` of a 0.8.0 contract allows, for a writer that says it as one
    list, one pattern, one lower and one upper bound and one reference; ``None`` when those
    cannot say all of it."""
    allowed = allowed_by_column(columns, name)
    sides = [operator[0] for operator, _ in allowed.bounds]
    if (
        unsaid(allowed, name)
        or (allowed.lists and allowed.one_list is None)
        or len(allowed.patterns) > 1
        or len(sides) != len(set(sides))
    ):
        return None
    return ValueDomain(
        values=allowed.one_list or (),
        pattern=next(iter(allowed.patterns), None),
        bounds=allowed.bounds,
        reference=allowed.reference,
    )


def rule_references(
    rules: List[Dict[str, Any]], columns: Any = None, fluid_version: Any = None
) -> List[Tuple[str, str]]:
    """Each ``(product id, column)`` that ``rules`` would check against another product.

    The engine asks its ``resolve_reference`` for these while it runs (a
    ``valid_values`` rule's column whose values the rule does not list and that
    declares ``labels.references``), and a runner that must open the referenced
    file before its connection is locked needs them first. In order of first use,
    each once; the dispatch is :func:`execute_quality_checks`'s own: a rule over
    several columns reads each column's domain by itself.
    """
    found: List[Tuple[str, str]] = []
    for rule in rules:
        if not isinstance(rule, dict) or str(rule.get("type") or "").lower() not in _VALIDITY_TYPES:
            continue
        for name in rule_columns(rule.get("selector", "")):
            try:
                reference = (
                    allowed_by_column(columns, name)
                    if reads_as_0_8(fluid_version)
                    else value_domain(rule, columns, name)
                ).reference
            except Exception:  # noqa: BLE001 - the rule's own run reports it, rule by rule
                continue
            if reference is not None and reference not in found:
                found.append(reference)
    return found


#: ``resolve_reference(product id, column) -> table reference for SQL``; raises
#: ``LookupError`` (with a message that says why) when the table cannot be found.
ReferenceResolver = Callable[[str, str], str]


def extract_value_pattern(rule: Dict[str, Any], columns: Any = None) -> Optional[str]:
    """The regular expression a ``valid_values`` rule's column must match.

    Used only when the rule names no allowed values (see
    :func:`extract_valid_values`): the selected column's own ``regex``
    validationRule is then what "a valid value" means
    (``country_code: ^[A-Z]{2}$``).
    """
    return column_constraint(columns, rule.get("selector") or "", "regex")


@dataclass
class QualityCheckResult:
    """Result of a single data quality check."""

    rule_id: str
    rule_type: str
    selector: str
    passed: bool
    severity: str  # error | warning | info
    message: str
    expected: Optional[Any] = None
    actual: Optional[Any] = None
    #: The third result (:func:`rule_not_checked`): ``passed`` is then False, and no issue is
    #: raised for it.
    not_checked: bool = False
    #: Its sibling, of a 0.8.0 contract only: the data holds nothing the rule could measure.
    nothing_to_measure: bool = False


# ------------------------------------------------------------------
# SQL generators per rule type
# ------------------------------------------------------------------


def _completeness_expr(column: str, dialect: str) -> str:
    return (
        f"CAST(SUM(CASE WHEN {_qi(column, dialect)} IS NOT NULL THEN 1 ELSE 0 END) "
        f"AS {_double(dialect)}) / NULLIF(COUNT(*), 0)"
    )


def _completeness_sql(table_ref: str, column: str, dialect: str = "ansi") -> str:
    """Generate SQL to compute non-null fraction for a column."""
    return f"SELECT {_completeness_expr(column, dialect)} AS completeness_ratio FROM {table_ref}"


def _completeness_columns_sql(table_ref: str, columns: List[str], dialect: str) -> str:
    """One statement: the non-null fraction of each of ``columns``, in order."""
    ratios = ", ".join(_completeness_expr(c, dialect) for c in columns)
    return f"SELECT {ratios} FROM {table_ref}"


def _uniqueness_sql(table_ref: str, column: Any, dialect: str = "ansi") -> str:
    """Generate SQL to compute distinct-value fraction for a column, or, for a key of two or
    more columns, the share of key combinations among the rows that have none of them NULL."""
    if not isinstance(column, str):
        key = list(column)
        if len(key) > 1:
            cols = [_qi(c, dialect) for c in key]
            present = " AND ".join(f"{c} IS NOT NULL" for c in cols)
            return (
                f"SELECT CAST(COUNT(*) AS {_double(dialect)}) / NULLIF(SUM(n), 0) "
                f"AS uniqueness_ratio FROM (SELECT COUNT(*) AS n FROM {table_ref} "
                f"WHERE {present} GROUP BY {', '.join(cols)}) AS k"
            )
        column = key[0]
    col = _qi(column, dialect)
    return (
        "SELECT "
        f"CAST(COUNT(DISTINCT {col}) AS {_double(dialect)}) "
        f"/ NULLIF(COUNT({col}), 0) AS uniqueness_ratio "
        f"FROM {table_ref}"
    )


def _accuracy_min_sql(table_ref: str, column: str, dialect: str = "ansi") -> str:
    """Generate SQL to get the minimum value of a numeric column."""
    return f"SELECT MIN({_qi(column, dialect)}) AS min_val FROM {table_ref}"


def _accuracy_max_sql(table_ref: str, column: str, dialect: str = "ansi") -> str:
    """Generate SQL to get the maximum value of a numeric column."""
    return f"SELECT MAX({_qi(column, dialect)}) AS max_val FROM {table_ref}"


def _accuracy_bound_columns_sql(
    table_ref: str, columns: List[str], aggregate: str, dialect: str
) -> str:
    """One statement: ``MIN`` (or ``MAX``) of each of ``columns``, in order."""
    func = "MAX" if aggregate == "max" else "MIN"
    bounds = ", ".join(f"{func}({_qi(c, dialect)})" for c in columns)
    return f"SELECT {bounds} FROM {table_ref}"


def _violation_predicate(column: str, operator: str, threshold, dialect: str) -> str:
    col = _qi(column, dialect)
    negated = _NEGATED_OPERATORS[operator]
    # ``threshold`` is schema-typed ``number``; coerce so nothing but a
    # numeric literal can reach the SQL text.
    literal = float(threshold)
    return f"{col} IS NOT NULL AND {col} {negated} {literal}"


def _accuracy_violations_sql(
    table_ref: str, column: str, operator: str, threshold, dialect: str = "ansi"
) -> str:
    """Count rows whose value does NOT satisfy ``value <operator> threshold``.

    Used for equality/inequality bounds, where no single aggregate can
    decide the rule: ``MIN(col) == t`` says nothing about the rest of
    the column.
    """
    return (
        f"SELECT COUNT(*) AS violation_count FROM {table_ref} "
        f"WHERE {_violation_predicate(column, operator, threshold, dialect)}"
    )


def _accuracy_violations_columns_sql(
    table_ref: str, columns: List[str], operator: str, threshold, dialect: str
) -> str:
    """One statement: the violating-row count of each of ``columns``, in order."""
    counts = ", ".join(
        f"SUM(CASE WHEN {_violation_predicate(c, operator, threshold, dialect)} "
        "THEN 1 ELSE 0 END)"
        for c in columns
    )
    return f"SELECT {counts} FROM {table_ref}"


def _validity_pattern_sql(table_ref: str, column: str, pattern: str, dialect: str) -> str:
    """Count non-null values of ``column`` that do not match ``pattern`` anywhere.

    Each dialect's search-anywhere regex test (Snowflake's ``REGEXP_LIKE``
    matches the whole value, so ``REGEXP_INSTR`` stands in for it); an
    anchored pattern (``^[A-Z]{2}$``) means the same on all of them.
    """
    col = _qi(column, dialect)
    return (
        f"SELECT COUNT(*) AS invalid_count FROM {table_ref} "
        f"WHERE {col} IS NOT NULL AND {_pattern_mismatch(col, pattern, dialect)}"
    )


def _pattern_mismatch(col: str, pattern: str, dialect: str) -> str:
    """The predicate "the (quoted) column ``col`` does not match ``pattern``"."""
    literal = quote_string_literal_for(dialect, pattern)
    name = _dialect(dialect)
    if name == "databricks":
        return f"NOT ({col} RLIKE {literal})"
    if name == "bigquery":
        return f"NOT REGEXP_CONTAINS({col}, {literal})"
    if name == "snowflake":
        return f"REGEXP_INSTR({col}, {literal}) = 0"
    if name in ("ansi", "duckdb"):
        return f"NOT regexp_matches({col}, {literal})"
    raise RuleNotRunnable(f"no regular-expression test for SQL dialect {dialect!r}")


def _range_violation(col: str, bounds: Tuple[Tuple[str, float], ...]) -> str:
    """The predicate "the (quoted) column ``col`` is outside ``bounds``"."""
    inside = " AND ".join(f"{col} {op} {float(n)!r}" for op, n in bounds if op in _OPERATORS)
    return f"NOT ({inside})"


def _validity_range_sql(
    table_ref: str, column: str, bounds: Tuple[Tuple[str, float], ...], dialect: str
) -> str:
    """Count non-null values of ``column`` outside the declared bounds."""
    col = _qi(column, dialect)
    return (
        f"SELECT COUNT(*) AS invalid_count FROM {table_ref} "
        f"WHERE {col} IS NOT NULL AND {_range_violation(col, bounds)}"
    )


def _freshness_sql(table_ref: str, column: str, dialect: str = "ansi") -> str:
    """Generate SQL to get age of most-recent timestamp value (in seconds)."""
    col = _validate_ident(column)
    if dialect == "databricks":
        return (
            f"SELECT timestampdiff(SECOND, MAX(`{col}`), current_timestamp()) AS age_seconds "
            f"FROM {table_ref}"
        )
    if dialect == "snowflake":
        return (
            f"SELECT DATEDIFF('second', MAX(\"{col}\"), CURRENT_TIMESTAMP()) AS age_seconds "
            f"FROM {table_ref}"
        )
    elif dialect == "bigquery":
        return (
            f"SELECT TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), MAX(`{col}`), SECOND) AS age_seconds "
            f"FROM {table_ref}"
        )
    else:
        # ANSI / DuckDB / Athena (Presto)
        return (
            f'SELECT EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - MAX("{col}"))) AS age_seconds '
            f"FROM {table_ref}"
        )


# ------------------------------------------------------------------
# Comparator
# ------------------------------------------------------------------

_OPERATORS = {
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
    "=": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}

# Which aggregate decides a bound rule for the whole column.
#
# ``value >= t`` holds for every row iff ``MIN(value) >= t``; ``value <= t``
# holds for every row iff ``MAX(value) <= t``. Issuing MIN for *every*
# operator meant an upper bound was decided by the smallest value in the
# column, so ``ACCOUNT_BALANCE <= 5000`` passed against a column whose
# minimum is -998.97 and whose maximum is 9999.99.
_LOWER_BOUND_OPERATORS = frozenset({">=", ">"})
_UPPER_BOUND_OPERATORS = frozenset({"<=", "<"})

# Equality / inequality bounds are not decidable from a single aggregate —
# they are evaluated by counting violating rows instead.
_NEGATED_OPERATORS = {
    "==": "<>",
    "=": "<>",
    "!=": "=",
}


def _compare(actual, threshold, operator: str) -> bool:
    fn = _OPERATORS.get(operator)
    if fn is None:
        raise RuleNotRunnable(f"Unsupported operator: {operator!r}")
    try:
        return fn(float(actual), float(threshold))
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------------
# Freshness duration parser  (e.g. "1h", "30m", "7d", "3600s", "PT6H")
# ------------------------------------------------------------------

_DURATION_RE = re.compile(r"^(\d+)\s*([smhd])$", re.IGNORECASE)

_DURATION_MULTIPLIERS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

# Pure-weeks ISO shape (P2W). Schema-valid per $defs/isoDuration, but the
# shared parser below rejects weeks for streaming-runner reasons that
# don't apply here — a week is always exactly 7 days.
_ISO_WEEKS_RE = re.compile(r"^P(\d+)W$")


def _parse_duration_seconds(value: str) -> Optional[int]:
    """Parse a duration string into seconds.

    Accepts both the legacy human shorthand ('1h', '30m', '7d',
    '3600s') and the ISO-8601 durations the contract schema requires
    for ``dqRule.window`` ('PT6H', 'PT90M', 'P2D', 'P1W'). Returns
    ``None`` for anything without a fixed length in seconds —
    calendar-dependent shapes (months/years) and degenerate or
    non-positive ISO values ('P', 'PT0S').
    """
    text = value.strip()
    m = _DURATION_RE.match(text)
    if m:
        return int(m.group(1)) * _DURATION_MULTIPLIERS[m.group(2).lower()]
    m = _ISO_WEEKS_RE.match(text)
    if m:
        return int(m.group(1)) * 7 * 86400
    # Deferred so providers don't hard-depend on build_runners at
    # import time (the edge stays confined to this call path).
    from fluid_build.build_runners._late_arrival import parse_iso_duration

    td = parse_iso_duration(text)
    if td is None:
        return None
    seconds = int(td.total_seconds())
    return seconds if seconds > 0 else None


#: Public alias. The SodaCL exporter normalises ``dqRule.window`` through the
#: *same* parser the native engine uses, so a window the native engine accepts
#: can never be silently reinterpreted (or dropped) by the Soda engine.
parse_duration_seconds = _parse_duration_seconds


def _judged(selector: Any) -> str:
    """What an anomaly rule over ``selector`` judges: the row count over ``*`` (or no selector,
    as the Soda export and the dbt mapping read one), else values."""
    text = selector.strip() if isinstance(selector, str) else ""
    return "row count" if text in ("*", "") else "values"


def window_not_applied(rule_type: Any, selector: Any, window: Any) -> Optional[Tuple[str, str]]:
    """``(problem, fix)`` for an ``anomaly_detection`` rule that names a ``window``, else ``None``.

    A window judges this load against the loads within it (a volume check: the row count against
    its 30-day average), and forge keeps no record of earlier loads, so no engine applies one. The
    rule used to run as if it named none (``COUNT(*) > 0`` over ``*``, a bound over a column),
    which read green on any non-empty table. ``fluid test`` reports it as not executed, at its
    severity, ``fluid validate`` says so (:func:`rule_not_executed`), the Soda export lists it as
    unmapped, and the dbt tests forge writes carry a sentinel that fails. An empty or blank window
    is no window. Elementary's volume_anomalies ("not enough data to calculate anomaly") and Soda's
    anomaly detection (``NOT EVALUATED``) do not pass a check they have no history for either.
    """
    if str(rule_type or "").lower() != "anomaly_detection" or window is None:
        return None
    if isinstance(window, str) and not window.strip():
        return None
    if _judged(selector) == "row count":
        fix = (
            "Remove window to check the row count against threshold and operator alone (a rule "
            'without a threshold needs one: threshold: 0 with operator ">" asks for rows)'
        )
    else:
        fix = "Remove window, and state threshold and operator, to check each value as a bound"
    return (
        f"names a window ({window!r}), but forge keeps no record of earlier loads to judge "
        f"this load's {_judged(selector)} against",
        fix,
    )


def _window_not_executed(
    rule_id: str, rule_type: str, selector: str, severity: str, window: Any
) -> Optional[QualityCheckResult]:
    """The not-executed result of a rule that names a window (:func:`window_not_applied`), else
    ``None``."""
    unapplied = window_not_applied(rule_type, selector, window)
    if unapplied is None:
        return None
    problem, fix = unapplied
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=False,
        severity=severity,
        message=(
            f"Rule '{rule_id}' ({rule_type} over {selector!r}) {problem}, so nothing was "
            f"checked. {fix}."
        ),
        expected=f"the {_judged(selector)} against the loads within {window}",
        actual="not executed",
    )


def rule_not_executed(rule: Any, columns: Any = None) -> Optional[Tuple[str, str]]:
    """``(reason, fix)`` when the native engine reports ``rule`` as not executed whatever the
    data holds, else ``None``.

    Only structural cases, read from the rule and the expose's ``contract.schema``: a uniqueness
    key that cannot be one (an empty or repeated column, a name that is not a plain identifier,
    a column the schema does not declare), a column list on a rule that takes one column
    (freshness), a bound that cannot be one (:func:`bound_rule_columns`: an anomaly_detection
    column list, an accuracy or anomaly rule over a column declared with a non-numeric type), and
    an anomaly_detection rule that names a window (:func:`window_not_applied`).
    What depends on the environment (a reference's file, an upstream, the values a column
    holds) is not judged here, and neither is a rule that declares too little to check (no
    selector, a valid_values column with no allowed values): ``fluid test`` fails those.
    """
    if not isinstance(rule, dict):
        return None
    selector = rule.get("selector")
    if not selector or not isinstance(selector, str):
        return None
    rule_type = str(rule.get("type") or "").lower()
    # The window as the engine reads it (``execute_quality_checks``).
    unapplied = window_not_applied(rule_type, selector, rule.get("window", rule.get("freshness")))
    if unapplied is not None:
        return unapplied
    names = rule_columns(selector)
    if rule_type == "uniqueness" and is_column_list(selector):
        try:
            uniqueness_key(selector, columns)
        except UniquenessKeyError as exc:
            return exc.problem, exc.fix
    elif rule_type in BOUND_RULE_TYPES:
        try:
            bound_rule_columns(rule_type, selector, columns)
        except BoundRuleError as exc:
            return exc.problem, exc.fix
    elif (
        len(names) > 1
        and rule_type in _IMPLEMENTED_RULE_TYPES
        and rule_type not in _MULTI_COLUMN_RULE_TYPES
    ):
        return (
            f"is a {rule_type} rule over {len(names)} columns, and takes one",
            f"Write one {rule_type} rule per column",
        )
    return None


def rule_not_checked(
    rule: Any, columns: Any = None, fluid_version: Any = None
) -> Optional[Tuple[str, str]]:
    """``(reason, fix)`` when ``rule`` states nothing to compare the data with, else ``None``.

    Such a rule is reported as not checked: never as passed, and never as a failure of its own.
    The data can still fail it (a freshness rule over no values, a row-count rule on an empty
    table). ``columns`` is the expose's ``contract.schema``, read for a ``schema`` rule.
    ``fluid_version`` is the contract's: FLUID 0.8.0 names more such rules
    (``util/dq_checks.py::reading_of``).
    """
    if not isinstance(rule, dict):
        return None
    reading = reading_of(rule, columns, fluid_version)
    if reading is not None and reading.not_checked is not None:
        return reading.not_checked
    rule_type = str(rule.get("type") or "").lower()
    selector = rule.get("selector")
    window = rule.get("window", rule.get("freshness"))
    if reading is not None and rule_type in _VALIDITY_TYPES:
        for name in rule_columns(selector):
            left = unsaid(allowed_by_column(columns, name), name)
            if left:
                return left
    if rule_type == "schema" and not columns:
        return (
            "has no contract column to compare the table with",
            "Declare the columns in the expose's contract.schema",
        )
    if rule_type == "freshness" and selector and not window:
        return (
            "names no window, which leaves the age of the data without a limit",
            "State a window, such as PT24H",
        )
    if (
        rule_type == "anomaly_detection"
        and selector == "*"
        and rule.get("threshold") is None
        and window_not_applied(rule_type, selector, window) is None
    ):
        return (
            "states no threshold, which asks nothing of a table that has rows "
            "(an empty table still fails)",
            "State a threshold and an operator",
        )
    return None


def not_checked_message(rule_id: Any, reason: str, fix: str) -> str:
    """What a report says about a rule :func:`rule_not_checked` names."""
    return f"Rule '{rule_id}' was not checked: it {reason}. {fix}."


def nothing_to_measure_message(rule_id: Any, why: str) -> str:
    """What a report says about a rule whose data holds nothing to measure."""
    return f"Rule '{rule_id}' has nothing to measure: {why}. That is no pass, and it stops no run."


#: The engine's name in a message.
ENGINE_NAMES: Dict[str, str] = {
    "ansi": "duckdb",
    "duckdb": "duckdb",
    "bigquery": "bigquery",
    "databricks": "databricks",
    "snowflake": "snowflake",
}


class QueryTimeout(Exception):
    """A statement that ran past its deadline (``seconds``) and was stopped."""

    def __init__(self, seconds: float = 0.0) -> None:
        super().__init__(f"stopped after {seconds:g} seconds")
        self.seconds = seconds


def engine_failure(rule_id: str, engine: str, exc: BaseException, hint: str = "") -> str:
    """The message for a rule whose query the engine refused or failed.

    It names the rule, the engine and the error's class, and a ``hint`` made from the parsed rule
    (functions and columns it uses). It never repeats the engine's own text: a warehouse error
    quotes the value it choked on, and a data value must not reach a report or a log.
    """
    tail = f" {hint}" if hint else ""
    if isinstance(exc, QueryTimeout):
        tail = f" It was stopped after {exc.seconds:g} seconds.{tail}"
    return (
        f"Rule '{rule_id}' was not executed: the {engine} engine failed ({type(exc).__name__})."
        f"{tail} The engine's own error text is not shown because it can quote data values; "
        "run the rule's condition by hand to read it."
    )


class RuleNotRunnable(ValueError):
    """A rule forge itself cannot write SQL for. Its text is forge's own (it may name contract
    text, never a data value), so a report may show it."""


class _EngineError(Exception):
    """An exception the engine (``execute_fn``) raised, kept apart from forge's own so a report
    can name its class and never its text."""

    def __init__(self, original: BaseException) -> None:
        super().__init__(type(original).__name__)
        self.original = original


def _engine_call(execute_fn):
    """``execute_fn`` with its exceptions wrapped as :class:`_EngineError`."""

    def call(sql):
        try:
            return execute_fn(sql)
        except Exception as exc:  # noqa: BLE001 - re-raised wrapped, classified by its caller
            raise _EngineError(exc) from None

    return call


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------


def _failure_message(error: Exception, rule_id: Any, dialect: str) -> str:
    """The message for a rule that raised: an engine error is named by class, forge's own refusal
    keeps its text (it names contract text only), and any other failure over the rows read names
    its class alone, because its text can quote a data value."""
    if isinstance(error, _EngineError):
        return engine_failure(rule_id, ENGINE_NAMES.get(dialect, dialect), error.original)
    if isinstance(error, RuleNotRunnable):
        return f"Error executing rule '{rule_id}': {error}"
    return (
        f"Error executing rule '{rule_id}' ({type(error).__name__}): the rule could not be "
        "evaluated, and the exception text is not shown because it can quote data values."
    )


def execute_quality_checks(
    rules: List[Dict[str, Any]],
    table_ref: str,
    execute_fn,
    dialect: str = "ansi",
    columns: Any = None,
    resolve_reference: Optional[ReferenceResolver] = None,
    expression_execute_fn=None,
    fluid_version: Any = None,
) -> List[QualityCheckResult]:
    """
    Execute a list of DQ rules against a live table.

    Parameters
    ----------
    rules : list[dict]
        DQ rules from ``contract.dq.rules``.
    table_ref : str
        Fully-qualified (and quoted if needed) table reference for SQL.
    execute_fn : callable
        ``execute_fn(sql) -> list[tuple]`` — runs a SQL statement and
        returns the result rows.
    dialect : str
        SQL dialect hint: ``"ansi"``, ``"snowflake"``, ``"bigquery"``,
        ``"databricks"``.
    columns : list[dict], optional
        The expose's ``contract.schema``. A ``valid_values`` rule that names
        no values reads its column's ``enum`` (or ``regex``) validationRule, or
        its ``labels.references``.
    resolve_reference : callable, optional
        ``(product id, column) -> table reference`` of a referenced product;
        without it a reference rule is reported as not executed.
    expression_execute_fn : callable, optional
        ``execute_fn`` for the rules of ``type: expression`` (``contract.quality[]``), which are
        contract-supplied SQL and run behind the guard of
        :mod:`fluid_build.providers.quality_expressions`; a provider passes one that carries its
        statement timeout and cost cap. Defaults to ``execute_fn``.
    fluid_version : str, optional
        The contract's ``fluidVersion``. From 0.8.0 a rule is read as that version defines it
        (``util/dq_checks.py::reading_of``); before, and without one, as it always was.

    Returns
    -------
    list[QualityCheckResult]
    """
    results: List[QualityCheckResult] = []
    plain_execute_fn = execute_fn
    execute_fn = _engine_call(plain_execute_fn)

    for rule in rules:
        rule_id = rule.get("id", "unnamed")
        rule_type = rule.get("type", "").lower()
        selector = rule.get("selector", "")
        severity = rule.get("severity", "warning")
        description = rule.get("description", "")
        threshold = rule.get("threshold")
        operator = rule.get("operator", ">=")

        if is_condition(rule):
            # Judged with the declared rules about valid data (``quality_invariants``), which
            # report it under its own id: reported here too it would read twice, or as unknown.
            continue

        if rule_type == "expression":
            from .quality_expressions import check_expression

            results.append(
                check_expression(
                    rule, table_ref, expression_execute_fn or plain_execute_fn, dialect, columns
                )
            )
            continue

        try:
            reading = reading_of(rule, columns, fluid_version)
            if reading is not None:
                measured = _execute_read_rule(
                    rule, reading, columns, table_ref, execute_fn, dialect, resolve_reference
                )
                if measured is not None:
                    results.append(measured)
                    continue
        except Exception as e:  # noqa: BLE001 - reported by class, never by the engine's text
            results.append(_not_executed(rule_id, rule_type, selector, severity, e, dialect))
            continue

        if not selector:
            results.append(
                QualityCheckResult(
                    rule_id=rule_id,
                    rule_type=rule_type,
                    selector="",
                    passed=False,
                    severity=severity,
                    message=f"Rule '{rule_id}' missing 'selector' (column name)",
                )
            )
            continue

        try:
            # Support validValues from explicit key OR parsed from description
            # Description format: "column valid values: val1, val2, val3."
            # Shared with the SodaCL exporter so both engines read the same list.
            if rule_type in _VALIDITY_TYPES and len(rule_columns(selector)) > 1:
                result = _check_validity_columns(
                    rule, columns, table_ref, execute_fn, dialect, resolve_reference
                )
            else:
                result = _execute_single_rule(
                    rule_id=rule_id,
                    rule_type=rule_type,
                    selector=selector,
                    severity=severity,
                    description=description,
                    threshold=threshold,
                    operator=operator,
                    domain=value_domain(rule, columns),
                    share=valid_values_share(rule),
                    resolve_reference=resolve_reference,
                    schema_columns=columns,
                    window=rule.get("window", rule.get("freshness")),
                    table_ref=table_ref,
                    execute_fn=execute_fn,
                    dialect=dialect,
                )
            # Only a pass can turn into "not checked": what failed stays failed.
            skipped = rule_not_checked(rule, columns, fluid_version) if result.passed else None
            if skipped is not None:
                result = replace(
                    result,
                    passed=False,
                    not_checked=True,
                    message=not_checked_message(rule_id, *skipped),
                )
            results.append(result)
        except Exception as e:  # noqa: BLE001 - reported by class, never by the engine's text
            results.append(_not_executed(rule_id, rule_type, selector, severity, e, dialect))

    return results


def _not_executed(
    rule_id: Any, rule_type: str, selector: Any, severity: Any, error: Exception, dialect: str
) -> QualityCheckResult:
    """The result of a rule that raised: failed at its severity, as not executed."""
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=False,
        severity=severity,
        message=_failure_message(error, rule_id, dialect),
        expected="a rule the engine can evaluate",
        actual="not executed",
    )


def quality_results_to_issues(
    results: List[QualityCheckResult],
    path_prefix: str = "contract.dq.rules",
) -> List[ValidationIssue]:
    """Convert QualityCheckResults into ValidationIssues for the report."""
    issues: List[ValidationIssue] = []
    for r in results:
        if not r.passed and not r.not_checked and not r.nothing_to_measure:
            issues.append(
                ValidationIssue(
                    severity=r.severity,
                    category="quality",
                    message=r.message,
                    path=f"{'contract.quality' if r.rule_type == 'expression' else path_prefix}"
                    f".{r.rule_id}",
                    expected=r.expected,
                    actual=r.actual,
                )
            )
    return issues


# ------------------------------------------------------------------
# Internal dispatch
# ------------------------------------------------------------------

# Rule types this engine can actually execute.
_IMPLEMENTED_RULE_TYPES = frozenset(
    {
        "completeness",
        "uniqueness",
        "accuracy",
        "validity",
        "valid_values",
        "freshness",
        "anomaly_detection",
    }
)

# Rule types whose comma-separated selector means "every listed column" (a
# valid_values rule checks each listed column against its own declaration).
_MULTI_COLUMN_RULE_TYPES = frozenset(
    {"completeness", "accuracy", "anomaly_detection", "validity", "valid_values"}
)
_VALIDITY_TYPES = frozenset({"validity", "valid_values"})

# Rule types ``$defs.dqRule.type`` accepts but this engine cannot run.
# They are reported as failures at the rule's declared severity so a gate
# nobody is enforcing can never read as green.
_UNIMPLEMENTED_RULE_TYPES = frozenset({"schema", "drift_detection"})


def _execute_single_rule(
    *,
    rule_id: str,
    rule_type: str,
    selector: str,
    severity: str,
    description: str,
    threshold,
    operator: str,
    domain: ValueDomain,
    window: Optional[str],
    table_ref: str,
    execute_fn,
    dialect: str,
    resolve_reference: Optional[ReferenceResolver] = None,
    schema_columns: Any = None,
    share: Optional[Tuple[str, float]] = None,
) -> QualityCheckResult:

    # First, so a rule with a window and a bound that cannot be one reads as ``fluid validate``
    # reads it (:func:`rule_not_executed`).
    unapplied = _window_not_executed(rule_id, rule_type, selector, severity, window)
    if unapplied is not None:
        return unapplied

    columns = rule_columns(selector)
    key: Tuple[str, ...] = ()
    if rule_type == "uniqueness" and is_column_list(selector):
        # A list is one key: the combination must be unique (NULL rows are left out).
        try:
            key = uniqueness_key(selector, schema_columns)
        except UniquenessKeyError as exc:
            return QualityCheckResult(
                rule_id=rule_id,
                rule_type=rule_type,
                selector=selector,
                passed=False,
                severity=severity,
                message=(
                    f"Rule '{rule_id}' (uniqueness over {selector!r}) {exc.problem}, so "
                    f"nothing was checked. {exc.fix}."
                ),
                expected="a key of distinct, declared columns",
                actual="not executed",
            )
    elif len(columns) > 1 and rule_type not in _MULTI_COLUMN_RULE_TYPES:
        # ``freshness`` measures one clock; guessing which column of a list
        # would check something the author did not write.
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=(
                f"Rule '{rule_id}' is a {rule_type} rule over {len(columns)} columns; "
                f"a {rule_type} rule takes one column, so nothing was checked. "
                "Write one rule per column."
            ),
            expected="one column",
            actual="not executed",
        )
    elif rule_type in BOUND_RULE_TYPES:
        try:
            bound_rule_columns(rule_type, selector, schema_columns)
        except BoundRuleError as exc:
            return _bound_not_executed(rule_id, rule_type, selector, severity, exc.problem, exc.fix)

    if rule_type == "completeness":
        return _check_completeness(
            rule_id,
            selector,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
        )
    elif rule_type == "uniqueness":
        return _check_uniqueness(
            rule_id,
            selector,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
            key=key,
        )
    elif rule_type == "accuracy":
        return _check_accuracy(
            rule_id,
            selector,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
            rule_type=rule_type,
        )
    elif rule_type in _VALIDITY_TYPES:
        # ``valid_values`` is the schema's name; ``validity`` the older alias.
        return _check_validity(
            rule_id,
            selector,
            severity,
            description,
            domain,
            table_ref,
            execute_fn,
            dialect,
            rule_type=rule_type,
            resolve_reference=resolve_reference,
            share=share,
        )
    elif rule_type == "freshness":
        return _check_freshness(
            rule_id,
            selector,
            severity,
            description,
            window,
            table_ref,
            execute_fn,
            dialect,
        )
    elif rule_type == "anomaly_detection":
        # Row-count anomaly detection: selector '*' means COUNT(*) >= threshold
        return _check_anomaly_detection(
            rule_id,
            selector,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
        )
    elif rule_type in _UNIMPLEMENTED_RULE_TYPES:
        # Schema-legal but not executable by the native engine. Reporting
        # this at a hardcoded 'warning' meant a governance gate the author
        # declared `severity: error` silently exited 0 — the author
        # believes the gate is enforced and nothing is enforcing it.
        #
        # The remedy deliberately does NOT offer `--engine soda`: the Soda
        # engine has no faithful SodaCL rendering for these two types either
        # (see exporters/sodacl._NO_SODACL_EQUIVALENT), so routing the author
        # there would just move the unenforced gate to a different command.
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=(
                f"Rule '{rule_id}' has type '{rule_type}', which the native "
                "quality engine does not implement — this gate is NOT being "
                "enforced. No fluid engine implements it (`--engine soda` "
                "reports it as unmapped too); express the check as one of: "
                f"{', '.join(sorted(_IMPLEMENTED_RULE_TYPES))}."
            ),
            expected=f"an implemented rule type ({rule_type} is not)",
            actual="not executed",
        )
    else:
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=(
                f"Unknown DQ rule type '{rule_type}' for rule '{rule_id}' — "
                f"expected one of: {', '.join(sorted(_IMPLEMENTED_RULE_TYPES))}"
            ),
        )


# ------------------------------------------------------------------
# A rule of a 0.8.0 contract (util/dq_checks.py::reading_of)
# ------------------------------------------------------------------


def _execute_read_rule(
    rule: Dict[str, Any],
    reading: Reading,
    columns: Any,
    table_ref: str,
    execute_fn: Callable[[str], Any],
    dialect: str,
    resolve_reference: Optional[ReferenceResolver],
) -> Optional[QualityCheckResult]:
    """Measure ``rule`` as ``reading`` says. ``None`` for a rule that is measured as it always
    was (the number of rows) or that has no measure here either way (an unknown type)."""
    rule_id = rule.get("id", "unnamed")
    rule_type = str(rule.get("type") or "").lower()
    selector = str(rule.get("selector") or "")
    severity = rule.get("severity", "warning")

    def result(
        passed: bool, message: str, expected: Any = None, actual: Any = None, **flags: Any
    ) -> QualityCheckResult:
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=passed,
            severity=severity,
            message=message,
            expected=expected,
            actual=actual,
            **flags,
        )

    def not_checked(reason: str, fix: str) -> QualityCheckResult:
        return result(False, not_checked_message(rule_id, reason, fix), not_checked=True)

    def nothing(why: str) -> QualityCheckResult:
        return result(False, nothing_to_measure_message(rule_id, why), nothing_to_measure=True)

    if reading.not_checked is not None:
        return not_checked(*reading.not_checked)
    if rule_type == "schema":
        return not_checked(
            "is a schema rule, which this check does not compare with the table's columns",
            "Check it with fluid test",
        )

    names = rule_columns(selector)
    named = ", ".join(f"'{name}'" for name in names[:5])
    label = str(rule.get("description") or rule_id)

    def holds(measured: float) -> bool:
        share = reading.share
        return measured == 1.0 if share is None else _compare(measured, share[1], share[0])

    share_asked = "1.0" if reading.share is None else "{} {}".format(*reading.share)

    if rule_type == "completeness":
        rows = execute_fn(_completeness_columns_sql(table_ref, names, dialect))
        if not rows:
            raise RuleNotRunnable("the query returned no row")
        ratios = _row_values(rows, len(names))
        if any(value is None for value in ratios):
            return nothing("the output has no rows")
        low = [(c, float(v)) for c, v in zip(names, ratios, strict=True) if not holds(float(v))]
        return result(
            not low,
            (
                f"{label}: completeness is below the bound for "
                f"{_listed(low, lambda r: f'{r:.2%}')}"
                if low
                else f"Completeness OK for {named}"
            ),
            share_asked,
            f"{min(float(v) for v in ratios):.4f}",
        )

    if rule_type == "uniqueness":
        key = uniqueness_key(selector, columns) if is_column_list(selector) else ()
        rows = execute_fn(_uniqueness_sql(table_ref, key if len(key) > 1 else names[0], dialect))
        if not rows:
            raise RuleNotRunnable("the query returned no row")
        if rows[0][0] is None:
            of = f"every column of the key ({named})" if len(key) > 1 else named
            return nothing(f"no row has a value in {of}")
        ratio = float(rows[0][0])
        passed = holds(ratio)
        return result(
            passed,
            f"Uniqueness OK for {named}" if passed else f"{label}: uniqueness is {ratio:.2%}",
            share_asked,
            f"{ratio:.4f}",
        )

    if rule_type in _VALIDITY_TYPES:
        parts: List[QualityCheckResult] = []
        for name in names:
            allowed = allowed_by_column(columns, name)
            left = unsaid(allowed, name)
            if left and not allowed.readable:
                parts.append(not_checked(*left))
                continue
            parts.append(
                _check_allowed(
                    rule_id,
                    name,
                    severity,
                    rule.get("description", ""),
                    allowed,
                    reading.share or ("==", 1.0),
                    table_ref,
                    execute_fn,
                    dialect,
                    rule_type,
                    resolve_reference,
                )
            )
        # One rule, one result: what failed, else what was not checked, else what had nothing
        # to measure. A pass says that every column was measured.
        for bad in (
            lambda r: not r.passed and not r.not_checked and not r.nothing_to_measure,
            lambda r: r.not_checked,
            lambda r: r.nothing_to_measure,
        ):
            found = [r for r in parts if bad(r)]
            if found:
                return replace(
                    found[0],
                    selector=selector,
                    message="; ".join(dict.fromkeys(r.message for r in found)),
                )
        if len(parts) == 1:
            return parts[0]
        return result(
            True,
            f"Validity OK for all {len(parts)} columns",
            f"share of allowed values {share_asked} in every column",
            "; ".join(str(r.actual) for r in parts),
        )

    if rule_type == "freshness":
        rows = execute_fn(_freshness_sql(table_ref, names[0], dialect))
        if not rows:
            raise RuleNotRunnable("the query returned no row")
        if rows[0][0] is None:
            return nothing(f"no row has a value in {named}")
        age = float(rows[0][0])
        passed = _compare(age, reading.limit, reading.operator)
        asked = f"{reading.operator} {reading.limit:.0f}s"
        return result(
            passed,
            (
                f"Freshness OK for {named} ({age:.0f}s old)"
                if passed
                else f"{label}: the newest value is {age:.0f}s old, and the rule asks {asked}"
            ),
            asked,
            f"{age:.0f}s",
        )

    if rule_type == "anomaly_detection" and selector.strip() != "*":
        rows = execute_fn(f"SELECT COUNT({_qi(names[0], dialect)}) FROM {table_ref}")
        if not rows or rows[0][0] is None:
            raise RuleNotRunnable("the query returned no row")
        if int(rows[0][0]) == 0:
            return nothing(f"no row has a value in {named}")
        return _check_accuracy(
            rule_id,
            names[0],
            severity,
            rule.get("description", ""),
            reading.limit,
            reading.operator,
            table_ref,
            execute_fn,
            dialect,
            rule_type="anomaly_detection",
        )
    return None


def _check_allowed(
    rule_id: Any,
    name: str,
    severity: Any,
    description: Any,
    allowed: Allowed,
    share: Tuple[str, float],
    table_ref: str,
    execute_fn: Callable[[str], Any],
    dialect: str,
    rule_type: str,
    resolve_reference: Optional[ReferenceResolver],
) -> QualityCheckResult:
    """A column of a 0.8.0 contract against all it says. What cannot be checked here turns a
    pass into "not checked"; a failure over the rest stays a failure."""
    said = unsaid(allowed, name)  # only what cannot be read: the column is readable
    left = [said] if said else []
    parent, why = None, "this platform cannot look up another product's table"
    if allowed.reference is not None:
        if resolve_reference is not None:
            try:
                parent = resolve_reference(*allowed.reference)
            except LookupError as exc:
                why = str(exc)
        if parent is None:
            target = "{}.{}".format(*allowed.reference)
            left.append(
                (
                    f"checks '{name}' against {target}, but {why}",
                    "Run it where that table can be read",
                )
            )
    col = _qi(name, dialect)
    tests = [
        f"{col} NOT IN ({', '.join(quote_string_literal_for(dialect, v) for v in values)})"
        for values in allowed.lists
    ]
    if allowed.bounds:
        tests.append(_range_violation(col, allowed.bounds))

    def measure(patterns: Tuple[str, ...]) -> QualityCheckResult:
        violations = tests + [_pattern_mismatch(col, p, dialect) for p in patterns]
        return _check_validity_share(
            rule_id,
            name,
            severity,
            description,
            share,
            # With nothing else to compare with, the rows with a value are still counted.
            violations or ([] if parent is not None else ["1 = 0"]),
            allowed.reference if parent is not None else None,
            lambda *_: str(parent),
            table_ref,
            execute_fn,
            dialect,
            rule_type,
            empty_is_nothing=True,
        )

    try:
        found = measure(allowed.patterns)
    except Exception:
        # A regex the database cannot run is one forge-cli cannot read; any other error stands.
        refused = [p for p in allowed.patterns if not _runs_pattern(p, execute_fn, dialect)]
        if not refused:
            raise
        left.append(
            (
                f"reads column '{name}', whose regex {' and '.join(map(repr, refused))} the "
                "database cannot run",
                "Write it in the syntax of the database",
            )
        )
        found = measure(tuple(p for p in allowed.patterns if p not in refused))
    if not left or not found.passed:
        return found
    reason = " and ".join(reason for reason, _ in left)
    return replace(
        found,
        passed=False,
        not_checked=True,
        message=not_checked_message(rule_id, reason, left[0][1]),
    )


def _runs_pattern(pattern: str, execute_fn: Callable[[str], Any], dialect: str) -> bool:
    """Whether the database can run ``pattern``, asked about an empty text and no table."""
    mismatch = _pattern_mismatch(quote_string_literal_for(dialect, ""), pattern, dialect)
    try:
        execute_fn(f"SELECT CASE WHEN {mismatch} THEN 1 ELSE 0 END")
    except Exception:  # noqa: BLE001 - any refusal of the pattern alone
        return False
    return True


# ------------------------------------------------------------------
# Individual check implementations
# ------------------------------------------------------------------


def _check_completeness(
    rule_id,
    selector,
    severity,
    description,
    threshold,
    operator,
    table_ref,
    execute_fn,
    dialect: str = "ansi",
) -> QualityCheckResult:
    columns = rule_columns(selector)
    if len(columns) > 1:
        return _check_completeness_columns(
            rule_id,
            selector,
            columns,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
        )
    sql = _completeness_sql(table_ref, selector, dialect)
    rows = execute_fn(sql)
    ratio = rows[0][0] if rows and rows[0][0] is not None else 0.0
    passed = _compare(ratio, threshold, operator) if threshold is not None else ratio == 1.0
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type="completeness",
        selector=selector,
        passed=passed,
        severity=severity,
        message=(
            f"{description or rule_id} — completeness for '{selector}' is {float(ratio):.2%}"
            if not passed
            else f"Completeness OK for '{selector}'"
        ),
        expected=f"{operator} {threshold}" if threshold is not None else "1.0",
        actual=f"{float(ratio):.4f}",
    )


def _row_values(rows, width: int) -> List[Any]:
    """The first result row padded to ``width`` (an empty result reads as NULLs)."""
    first = list(rows[0]) if rows else []
    return [first[i] if i < len(first) else None for i in range(width)]


def _listed(pairs: List[tuple], fmt) -> str:
    """``'a' (x), 'b' (y)`` for at most five pairs, then how many more."""
    shown = ", ".join(f"'{name}' ({fmt(value)})" for name, value in pairs[:5])
    return shown + (f" and {len(pairs) - 5} more" if len(pairs) > 5 else "")


def _check_completeness_columns(
    rule_id,
    selector,
    columns: List[str],
    severity,
    description,
    threshold,
    operator,
    table_ref,
    execute_fn,
    dialect: str,
) -> QualityCheckResult:
    """A completeness rule over several columns: each must meet the bound.

    One statement measures every column. The observed value is the lowest
    ratio, and the message names each column below the bound.
    """
    rows = execute_fn(_completeness_columns_sql(table_ref, columns, dialect))
    ratios = [float(v) if v is not None else 0.0 for v in _row_values(rows, len(columns))]

    def meets(ratio: float) -> bool:
        return _compare(ratio, threshold, operator) if threshold is not None else ratio == 1.0

    failing = [(c, r) for c, r in zip(columns, ratios, strict=True) if not meets(r)]
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type="completeness",
        selector=selector,
        passed=not failing,
        severity=severity,
        message=(
            f"{description or rule_id} — completeness is below the bound for "
            f"{_listed(failing, lambda r: f'{r:.2%}')}"
            if failing
            else f"Completeness OK for all {len(columns)} columns"
        ),
        expected=f"{operator} {threshold}" if threshold is not None else "1.0",
        actual=f"{min(ratios):.4f}",
    )


def _check_uniqueness(
    rule_id,
    selector,
    severity,
    description,
    threshold,
    operator,
    table_ref,
    execute_fn,
    dialect: str = "ansi",
    key: Tuple[str, ...] = (),
) -> QualityCheckResult:
    sql = _uniqueness_sql(table_ref, key if len(key) > 1 else selector, dialect)
    rows = execute_fn(sql)
    measured = bool(rows) and rows[0][0] is not None
    # Only the query's one row with a NULL ratio means "nothing to measure". No
    # row at all (a connection that read no result) is not that answer, and it
    # fails as it did before.
    unmeasured = bool(rows) and rows[0][0] is None
    ratio = rows[0][0] if measured else 0.0
    passed = _compare(ratio, threshold, operator) if threshold is not None else ratio == 1.0
    composite = len(key) > 1
    label = f"'{', '.join(key)}' (the combination)" if composite else f"'{selector}'"
    expected = f"{operator} {threshold}" if threshold is not None else "1.0"
    if unmeasured:
        # The ratio is NULL only when its denominator is 0: no row has a value
        # for every column of the key, so no key can repeat (a NULL member
        # leaves both counts, as Soda and datacontract-cli do). Reading that as
        # 0.00 % reported a failure for data no key can violate (#1277).
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type="uniqueness",
            selector=selector,
            passed=True,
            severity=severity,
            message=(
                f"{description or rule_id}: uniqueness for {label} was not measured: "
                + (
                    "no row has a value for every column of the key, so no key can repeat"
                    if composite
                    else f"no row has a value for '{selector}'"
                )
            ),
            expected=expected,
            actual="not measured",
        )
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type="uniqueness",
        selector=selector,
        passed=passed,
        severity=severity,
        message=(
            f"{description or rule_id}: uniqueness for {label} is {float(ratio):.2%}"
            if not passed
            else f"Uniqueness OK for {label}"
        ),
        expected=expected,
        actual=f"{float(ratio):.4f}",
    )


def _bound_not_executed(
    rule_id, rule_type, selector, severity, problem: str, fix: str
) -> QualityCheckResult:
    """A bound rule nothing was checked for: ``passed=False`` at the rule's severity and
    ``actual="not executed"`` (a rule nobody enforces never reads green), naming columns and
    families, never a value of the data."""
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=False,
        severity=severity,
        message=(
            f"Rule '{rule_id}' ({rule_type} over {selector!r}) {problem}, so nothing was "
            f"checked. {fix}."
        ),
        expected="a bound over numeric columns",
        actual="not executed",
    )


def _non_numeric_columns(
    table_ref: str, columns: List[str], execute_fn, dialect: str
) -> List[Tuple[str, str]]:
    """After an ``==`` or ``!=`` violation count raised: ``(column, family)`` for each column
    whose ``MIN`` is not a number (the count has no ``MIN`` to inspect, and a warehouse says
    which value it could not convert). Empty when the ``MIN`` cannot be read or holds only
    numbers, so any other cause keeps its own error."""
    try:
        rows = execute_fn(_accuracy_bound_columns_sql(table_ref, columns, "min", dialect))
    except Exception:
        return []  # the same statement failed again: not a type problem, let the first error out
    values = _row_values(rows, len(columns))
    return [
        (c, _value_kind(v))
        for c, v in zip(columns, values, strict=True)
        if v is not None and not _is_number(v)
    ]


def _check_accuracy(
    rule_id,
    selector,
    severity,
    description,
    threshold,
    operator,
    table_ref,
    execute_fn,
    dialect: str = "ansi",
    rule_type: str = "accuracy",
) -> QualityCheckResult:
    if threshold is None:
        # A bound with nothing to compare against checks nothing; reading it as
        # passed whenever the column holds a value made a gate read green.
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=(
                f"Rule '{rule_id}' is an accuracy rule with no threshold, so nothing was "
                "checked. Declare a threshold and an operator (>=, >, <=, <, == or !=)."
            ),
            expected="a threshold to compare with",
            actual="not executed",
        )
    columns = rule_columns(selector)
    if len(columns) > 1:
        return _check_accuracy_columns(
            rule_id,
            selector,
            columns,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
            rule_type=rule_type,
        )
    # A bound rule asserts something about EVERY row, so the aggregate
    # that decides it depends on the direction of the bound. Always
    # asking for MIN() made every upper bound ('<=', '<') trivially true
    # and every equality bound undecidable.
    if threshold is not None and operator in _NEGATED_OPERATORS:
        sql = _accuracy_violations_sql(table_ref, selector, operator, threshold, dialect)
        try:
            rows = execute_fn(sql)
        except Exception:
            offenders = _non_numeric_columns(table_ref, [selector], execute_fn, dialect)
            if not offenders:
                raise
            return _bound_not_executed(
                rule_id,
                rule_type,
                selector,
                severity,
                _non_numeric_problem(offenders),
                _NUMERIC_FIX,
            )
        violations = rows[0][0] if rows and rows[0][0] is not None else 0
        passed = int(violations) == 0
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=passed,
            severity=severity,
            message=(
                f"{description or rule_id} — {violations} row(s) in '{selector}' "
                f"do not satisfy {operator} {threshold}"
                if not passed
                else f"Accuracy OK for '{selector}'"
            ),
            expected=f"0 rows violating {operator} {threshold}",
            actual=f"{violations} violating row(s)",
        )

    use_max = operator in _UPPER_BOUND_OPERATORS
    aggregate = "max" if use_max else "min"
    sql = (
        _accuracy_max_sql(table_ref, selector, dialect)
        if use_max
        else _accuracy_min_sql(table_ref, selector, dialect)
    )
    rows = execute_fn(sql)
    bound_val = rows[0][0] if rows and rows[0][0] is not None else None
    if bound_val is None:
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=f"No data to check accuracy for '{selector}'",
        )
    if not _is_number(bound_val):
        return _bound_not_executed(
            rule_id,
            rule_type,
            selector,
            severity,
            _non_numeric_problem([(selector, _value_kind(bound_val))]),
            _NUMERIC_FIX,
        )
    passed = _compare(bound_val, threshold, operator) if threshold is not None else True
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=passed,
        severity=severity,
        message=(
            f"{description or rule_id} — {aggregate} value of '{selector}' is {bound_val}"
            if not passed
            else f"Accuracy OK for '{selector}'"
        ),
        expected=f"{operator} {threshold}" if threshold is not None else "pass",
        actual=str(bound_val),
    )


def _check_accuracy_columns(
    rule_id,
    selector,
    columns: List[str],
    severity,
    description,
    threshold,
    operator,
    table_ref,
    execute_fn,
    dialect: str,
    rule_type: str = "accuracy",
) -> QualityCheckResult:
    """An accuracy rule over several columns: every column must hold the bound.

    One statement measures every column, with the same aggregate the
    single-column rule uses (``MIN`` for a lower bound, ``MAX`` for an upper
    one, a violating-row count for ``==`` / ``!=``). A column with no values
    fails as "no data", as it does on its own.
    """
    if threshold is not None and operator in _NEGATED_OPERATORS:
        try:
            rows = execute_fn(
                _accuracy_violations_columns_sql(table_ref, columns, operator, threshold, dialect)
            )
        except Exception:
            offenders = _non_numeric_columns(table_ref, columns, execute_fn, dialect)
            if not offenders:
                raise
            return _bound_not_executed(
                rule_id,
                rule_type,
                selector,
                severity,
                _non_numeric_problem(offenders),
                _NUMERIC_FIX,
            )
        counts = [int(v) if v is not None else 0 for v in _row_values(rows, len(columns))]
        failing = [(c, n) for c, n in zip(columns, counts, strict=True) if n]
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=not failing,
            severity=severity,
            message=(
                f"{description or rule_id} — rows that do not satisfy {operator} {threshold} "
                f"in {_listed(failing, str)}"
                if failing
                else f"Accuracy OK for all {len(columns)} columns"
            ),
            expected=f"0 rows violating {operator} {threshold}",
            actual=f"{sum(counts)} violating row(s)",
        )

    aggregate = "max" if operator in _UPPER_BOUND_OPERATORS else "min"
    rows = execute_fn(_accuracy_bound_columns_sql(table_ref, columns, aggregate, dialect))
    bounds = _row_values(rows, len(columns))
    # One non-numeric column makes the whole rule "not executed": the numeric ones passing
    # while the other is skipped would read green.
    offenders = [
        (c, _value_kind(v))
        for c, v in zip(columns, bounds, strict=True)
        if v is not None and not _is_number(v)
    ]
    if offenders:
        return _bound_not_executed(
            rule_id, rule_type, selector, severity, _non_numeric_problem(offenders), _NUMERIC_FIX
        )
    empty = [c for c, v in zip(columns, bounds, strict=True) if v is None]
    failing = [
        (c, v)
        for c, v in zip(columns, bounds, strict=True)
        if v is not None and threshold is not None and not _compare(v, threshold, operator)
    ]
    problems = []
    if failing:
        problems.append(f"{aggregate} value is outside the bound for {_listed(failing, str)}")
    if empty:
        problems.append("no data in " + ", ".join(f"'{c}'" for c in empty[:5]))
    present = [v for v in bounds if v is not None]
    worst = None
    if present:
        try:
            worst = (max if aggregate == "max" else min)(float(v) for v in present)
        except (TypeError, ValueError):
            worst = None
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=not problems,
        severity=severity,
        message=(
            f"{description or rule_id} — " + "; ".join(problems)
            if problems
            else f"Accuracy OK for all {len(columns)} columns"
        ),
        expected=f"{operator} {threshold}" if threshold is not None else "pass",
        actual=None if worst is None else f"{worst:g}",
    )


def _check_validity(
    rule_id,
    selector,
    severity,
    description,
    domain: ValueDomain,
    table_ref,
    execute_fn,
    dialect: str = "ansi",
    *,
    rule_type: str = "validity",
    resolve_reference: Optional[ReferenceResolver] = None,
    share: Optional[Tuple[str, float]] = None,
) -> QualityCheckResult:
    col = _qi(selector, dialect)
    violations: List[str] = []
    kinds: List[str] = []
    if domain.values:
        # The literals are contract-supplied, so the quoting must hold on the
        # *target* dialect (a value ending in a backslash must not end the
        # literal early and append live SQL to this predicate).
        escaped = ", ".join(quote_string_literal_for(dialect, str(v)) for v in domain.values)
        violations.append(f"{col} NOT IN ({escaped})")
        kinds.append("invalid values")
    if domain.pattern:
        violations.append(_pattern_mismatch(col, domain.pattern, dialect))
        kinds.append(f"values not matching {domain.pattern}")
    if domain.bounds:
        violations.append(_range_violation(col, domain.bounds))
        kinds.append("values outside " + " and ".join(f"{op} {n:g}" for op, n in domain.bounds))
    if share is not None and (violations or domain.reference is not None):
        return _check_validity_share(
            rule_id,
            selector,
            severity,
            description,
            share,
            violations,
            domain.reference,
            resolve_reference,
            table_ref,
            execute_fn,
            dialect,
            rule_type,
        )
    if not violations and domain.reference is not None:
        return _check_reference(
            rule_id,
            selector,
            severity,
            description,
            domain.reference,
            resolve_reference,
            table_ref,
            execute_fn,
            dialect,
            rule_type,
        )
    if violations:
        invalid = violations[0] if len(violations) == 1 else f"({' OR '.join(violations)})"
        sql = (
            f"SELECT COUNT(*) AS invalid_count FROM {table_ref} "
            f"WHERE {col} IS NOT NULL AND {invalid}"
        )
        expected = "0 " + kinds[0] if len(kinds) == 1 else "0 " + "; 0 ".join(kinds)
    else:
        # A misconfigured gate is a failed gate. Forcing 'warning' here
        # overrode the author's declared severity, so a rule declared
        # `severity: error` that checks nothing at all exited 0.
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=(
                f"Rule '{rule_id}' is a valid_values rule but declares no allowed "
                "values, so nothing was checked. Declare them in the description "
                f"(\"{selector or 'COLUMN'} valid values: A, B, C.\"), as an enum, regex "
                "or range validationRule on the column, as the column's "
                "labels.references, or as a 'validValues' list."
            ),
            expected="a non-empty list of allowed values",
            actual="no allowed values declared",
        )
    rows = execute_fn(sql)
    invalid_count = rows[0][0] if rows and rows[0][0] is not None else 0
    passed = int(invalid_count) == 0
    result = QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=passed,
        severity=severity,
        message=(
            f"{description or rule_id} — {invalid_count} invalid value(s) in '{selector}'"
            if not passed
            else f"Validity OK for '{selector}'"
        ),
        expected=expected,
        actual=f"{invalid_count} invalid value(s)",
    )
    if domain.reference is None:
        return result
    # The column also references another product: that must hold too.
    reference = _check_reference(
        rule_id,
        selector,
        severity,
        description,
        domain.reference,
        resolve_reference,
        table_ref,
        execute_fn,
        dialect,
        rule_type,
    )
    failed = [r.message for r in (result, reference) if not r.passed]
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=not failed,
        severity=severity,
        message="; ".join(failed) if failed else result.message,
        expected=f"{result.expected}; {reference.expected}",
        actual=(
            "not executed"
            if reference.actual == "not executed"
            else f"{result.actual}; {reference.actual}"
        ),
    )


def _share_label(description, rule_id) -> str:
    """What a share's message starts with: the description without its full stop, else the id."""
    return str(description or rule_id).rstrip(". ")


def _percent(part: int, whole: int) -> str:
    """``part`` of ``whole`` in percent, cut (never rounded up) after two decimals."""
    return f"{part * 10000 // whole / 100:g}%"


#: How a failed share says which operator it asked for.
_IN_WORDS = {
    ">=": "at least",
    ">": "more than",
    "<=": "at most",
    "<": "less than",
    "==": "exactly",
    "!=": "other than",
}


def _check_validity_share(
    rule_id,
    selector,
    severity,
    description,
    share: Tuple[str, float],
    violations: List[str],
    reference: Optional[Tuple[str, str]],
    resolve_reference: Optional[ReferenceResolver],
    table_ref,
    execute_fn,
    dialect: str,
    rule_type: str,
    empty_is_nothing: bool = False,
) -> QualityCheckResult:
    """The share of the rows with a value whose value is allowed (:func:`valid_values_share`).

    One statement gives the rows that are not allowed and the rows with a value. A value that
    must also exist in another product's column is looked up with a join, which every dialect
    takes beside an aggregate, so every declaration counts towards the one share.
    """
    col = _qi(selector, dialect)
    conditions = list(violations)
    source = table_ref
    if reference is not None:
        product, column = reference
        target = f"{product}.{column}"
        why = "this platform cannot look up another product's table"
        parent = None
        if resolve_reference is not None:
            try:
                parent = resolve_reference(product, column)
            except LookupError as exc:
                why = str(exc)
        if parent is None:
            return _reference_not_run(rule_id, rule_type, selector, severity, target, why)
        source = (
            f"{table_ref} LEFT JOIN (SELECT DISTINCT {_qi(column, dialect)} AS fluid_known_value "
            f"FROM {parent}) AS fluid_known ON fluid_known.fluid_known_value = {col}"
        )
        # Names no table has: a column of the same name would make the join ambiguous.
        conditions.append("fluid_known.fluid_known_value IS NULL")
    invalid = " OR ".join(conditions)
    sql = (
        f"SELECT SUM(CASE WHEN {col} IS NOT NULL AND ({invalid}) THEN 1 ELSE 0 END) "
        f"AS invalid_count, COUNT({col}) AS value_count FROM {source}"
    )
    counts = [int(v) if v is not None else 0 for v in _row_values(execute_fn(sql), 2)]
    invalid_count, total = counts
    operator, threshold = share
    if total == 0 and empty_is_nothing:
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type=rule_type,
            selector=selector,
            passed=False,
            severity=severity,
            message=nothing_to_measure_message(rule_id, f"no row has a value in '{selector}'"),
            nothing_to_measure=True,
        )
    passed = total == 0 or _compare((total - invalid_count) / total, threshold, operator)
    asked = f"{_IN_WORDS[operator]} {threshold * 100:.10g}%"
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=passed,
        severity=severity,
        message=(
            f"Validity OK for '{selector}'"
            if passed
            else f"{_share_label(description, rule_id)}: {invalid_count} of {total} values in "
            f"'{selector}' "
            f"are not allowed ({_percent(total - invalid_count, total)} allowed, {asked} asked)"
        ),
        expected=f"share of allowed values {operator} {threshold}",
        actual=f"{invalid_count} invalid value(s) of {total}",
    )


_NOT_RUN = ("not executed", "no allowed values declared")


def _check_validity_columns(
    rule: Dict[str, Any],
    columns: Any,
    table_ref,
    execute_fn,
    dialect: str,
    resolve_reference: Optional[ReferenceResolver],
) -> QualityCheckResult:
    """A valid_values rule over several columns: each column against its own
    declared values (the rule's list, else each column's validationRule or
    reference). Passes when every column was checked and holds no invalid value."""
    rule_id = rule.get("id", "unnamed")
    rule_type = rule.get("type", "").lower()
    selector = rule.get("selector", "")
    severity = rule.get("severity", "warning")
    names = rule_columns(selector)
    share = valid_values_share(rule)
    parts = [
        _check_validity(
            rule_id,
            name,
            severity,
            rule.get("description", ""),
            value_domain(rule, columns, name),
            table_ref,
            execute_fn,
            dialect,
            rule_type=rule_type,
            resolve_reference=resolve_reference,
            share=share,
        )
        for name in names
    ]
    skipped = [n for n, r in zip(names, parts, strict=True) if r.actual in _NOT_RUN]
    failing = [
        (n, r.actual)
        for n, r in zip(names, parts, strict=True)
        if not r.passed and n not in skipped
    ]
    problems = []
    if failing:
        problems.append("invalid values in " + _listed(failing, str))
    if skipped:
        problems.append("nothing checked for " + ", ".join(f"'{n}'" for n in skipped[:5]))
    total = 0
    for result in parts:
        head = str(result.actual or "").split(" ", 1)[0]
        total += int(head) if head.isdigit() else 0
    message = f"{rule.get('description') or rule_id} — " + "; ".join(problems)
    if share is not None:
        # Each column's own message names its two numbers; the rule is named once.
        label = _share_label(rule.get("description"), rule_id)
        shortfalls = [
            r.message.removeprefix(f"{label}: ")
            for n, r in zip(names, parts, strict=True)
            if not r.passed and n not in skipped
        ]
        message = f"{label}: " + "; ".join(shortfalls + problems[bool(failing) :])
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=not problems,
        severity=severity,
        message=message if problems else f"Validity OK for all {len(names)} columns",
        expected=(
            "0 invalid values in every column"
            if share is None
            else f"share of allowed values {share[0]} {share[1]} in every column"
        ),
        actual="not executed" if skipped else f"{total} invalid value(s)",
    )


def _reference_not_run(
    rule_id, rule_type: str, selector, severity, target: str, why: str
) -> QualityCheckResult:
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=False,
        severity=severity,
        message=f"Rule '{rule_id}' checks '{selector}' against {target}, but {why}, "
        "so nothing was checked",
        expected=f"every value in {target}",
        actual="not executed",
    )


def _check_reference(
    rule_id,
    selector,
    severity,
    description,
    reference: Tuple[str, str],
    resolve_reference: Optional[ReferenceResolver],
    table_ref,
    execute_fn,
    dialect: str,
    rule_type: str,
) -> QualityCheckResult:
    """Every non-null value of ``selector`` exists in the referenced column."""
    product, column = reference
    target = f"{product}.{column}"
    expected = f"every value in {target}"

    def not_run(why: str) -> QualityCheckResult:
        return _reference_not_run(rule_id, rule_type, selector, severity, target, why)

    if resolve_reference is None:
        return not_run("this platform cannot look up another product's table")
    try:
        parent = resolve_reference(product, column)
    except LookupError as exc:
        return not_run(str(exc))
    col, pcol = _qi(selector, dialect), _qi(column, dialect)
    sql = (
        f"SELECT COUNT(*) AS missing_count FROM {table_ref} AS c "
        f"WHERE c.{col} IS NOT NULL AND NOT EXISTS "
        f"(SELECT 1 FROM {parent} AS p WHERE p.{pcol} = c.{col})"
    )
    rows = execute_fn(sql)
    missing = int(rows[0][0]) if rows and rows[0][0] is not None else 0
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type=rule_type,
        selector=selector,
        passed=missing == 0,
        severity=severity,
        message=(
            f"{description or rule_id} — {missing} value(s) of '{selector}' are not in {target}"
            if missing
            else f"Every '{selector}' value is in {target}"
        ),
        expected=f"0 values missing from {target}",
        actual=f"{missing} value(s) missing",
    )


def _check_freshness(
    rule_id,
    selector,
    severity,
    description,
    window,
    table_ref,
    execute_fn,
    dialect,
) -> QualityCheckResult:
    sql = _freshness_sql(table_ref, selector, dialect)
    rows = execute_fn(sql)
    age_seconds = rows[0][0] if rows and rows[0][0] is not None else None

    if age_seconds is None:
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type="freshness",
            selector=selector,
            passed=False,
            severity=severity,
            message=f"No data to check freshness for '{selector}'",
        )

    if window:
        max_age_seconds = _parse_duration_seconds(str(window))
        if max_age_seconds is None:
            # A window was declared but can't be turned into a bound.
            # Failing loudly beats silently running an unbounded check —
            # a typo'd window must not disable a quality gate.
            return QualityCheckResult(
                rule_id=rule_id,
                rule_type="freshness",
                selector=selector,
                passed=False,
                severity=severity,
                message=(
                    f"Unparseable freshness window '{window}' for '{selector}' — "
                    "use ISO-8601 ('PT6H', 'P2D') or shorthand ('6h', '2d')"
                ),
            )
    else:
        # No threshold specified — just report the age
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type="freshness",
            selector=selector,
            passed=True,
            severity="info",
            message=f"Freshness for '{selector}': data is {float(age_seconds):.0f}s old (no threshold set)",
            actual=f"{float(age_seconds):.0f}s",
        )

    passed = float(age_seconds) <= float(max_age_seconds)
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type="freshness",
        selector=selector,
        passed=passed,
        severity=severity,
        message=(
            f"{description or rule_id} — data is {float(age_seconds):.0f}s old, max allowed is {max_age_seconds}s"
            if not passed
            else f"Freshness OK for '{selector}' ({float(age_seconds):.0f}s old)"
        ),
        expected=f"<= {max_age_seconds}s",
        actual=f"{float(age_seconds):.0f}s",
    )


def _check_anomaly_detection(
    rule_id,
    selector,
    severity,
    description,
    threshold,
    operator,
    table_ref,
    execute_fn,
    dialect: str = "ansi",
) -> QualityCheckResult:
    """Anomaly detection via row-count check (selector '*') or MIN/MAX check for a column.

    A rule that names a ``window`` never gets here: :func:`_execute_single_rule` reports it as not
    executed (:func:`window_not_applied`)."""
    if selector == "*" or selector == "":
        sql = f"SELECT COUNT(*) AS row_count FROM {table_ref}"
        rows = execute_fn(sql)
        row_count = rows[0][0] if rows and rows[0][0] is not None else 0
        passed = (
            _compare(row_count, threshold, operator) if threshold is not None else row_count > 0
        )
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type="anomaly_detection",
            selector=selector,
            passed=passed,
            severity=severity,
            message=(
                f"{description or rule_id} — row count {row_count} does not satisfy {operator} {threshold}"
                if not passed
                else f"Anomaly detection OK: row count = {row_count}"
            ),
            expected=f"{operator} {threshold}" if threshold is not None else "> 0",
            actual=str(row_count),
        )
    else:
        # Column-level anomaly: delegate to the bound check, which picks
        # MIN or MAX (or a violating-row count) from the operator.
        return _check_accuracy(
            rule_id,
            selector,
            severity,
            description,
            threshold,
            operator,
            table_ref,
            execute_fn,
            dialect,
            rule_type="anomaly_detection",
        )
