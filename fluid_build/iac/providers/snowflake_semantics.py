# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake semantic views from ``exposes[].semantics``: compile, emit, grant, verify.

Each Snowflake expose that declares a ``semantics`` block gets one semantic view, so Cortex
Analyst, Snowsight and SQL (``SELECT * FROM SEMANTIC_VIEW(... DIMENSIONS ... METRICS ...)``) read
the contract's semantic model natively. The view is ``<TABLE>_SEMANTIC_MODEL`` beside its table,
in the product's own schema, and is named after its table, as the Databricks metric view is
(``databricks_metrics.py``): ``semantics.name`` is a human-readable name, which forge's own
emitters set to the table's name.

It is a ``snowflake_semantic_view`` (a preview resource of the ``snowflakedb/snowflake`` provider,
enabled in ``provider_block``). The mapping follows the Apache Ossie converters
(``apache/ossie-converters``, ``snowflake/`` and ``dbt/``, Apache-2.0) where FLUID and Ossie meet:

* The expose's table is the first logical table, aliased by its name in upper case. Its key is
  the column of its ``primary`` entity, its unique keys those of its ``unique`` entities.
  ``dimensions`` and ``entities`` are its dimensions; an entity over a bare column is that column
  under the column's own name. A time dimension's ``timeGranularity`` is applied as MetricFlow
  presents a dimension at its grain: a ``DATE`` column at ``day`` as it is, anything else
  ``DATE_TRUNC('<GRAIN>', ...)``. A grain is written only over what is known to be a date,
  timestamp or time value that takes it (:func:`_kind`), and ``sum``, ``avg``, ``median`` and
  ``percentile`` only over what is known to be a number; otherwise the table gets no view (measured: Snowflake
  refuses such a view, or creates one whose query fails).
* Each measure is a metric, its aggregate over its ``expr`` (the shared rendering of
  ``forge_datamodel/semantics_builder.py::aggregate_call``). A ``simple`` metric is its measure's
  aggregate under the metric's name, its ``filter`` written inside the aggregate as ``CASE WHEN
  <filter> THEN <expr> END`` (Snowflake has no ``FILTER (WHERE ...)`` there, measured; the Ossie
  dbt converter writes filters this way). A ``ratio`` metric is ``numerator / NULLIF(denominator,
  0)`` over metrics of the same table, NULL rather than a division-by-zero error, and a
  ``derived`` metric is its ``expr`` over metrics of the same table.
* A relationship whose target is another Snowflake table of the product joins it: the target is a
  logical table with its own dimensions (not its metrics, which its own view holds), keyed by the
  relationship's ``toColumns`` (the key lives in the semantic view only; the table is not
  altered, measured). Snowflake joins from the many side, as a left join (measured).
* Text: the view's comment is ``semantics.description`` (else the expose's), then the model's
  ``ai-instructions`` label as ``Instructions: ...``; the model's ``ai-synonyms`` label are the
  table's synonyms. A dimension's comment is its description, else its column's, and its synonyms
  its column's ``labels.synonyms`` (``;``-separated).

Every name is written in upper case and quoted: a lower-case quoted name is case-sensitive, and
``SEMANTIC_VIEW(... DIMENSIONS sites.country ...)`` reads ``SITES.COUNTRY`` (measured). Inside a
semantic view a dimension's or a metric's name hides the column of the same name from every other
expression (measured: another metric then aggregates the metric and Snowflake rejects it, and a
filter reads the dimension and answers NULL with no error), so one named like a column that
anything else in the view reads keeps the table from getting a view, unless it is a dimension that
is exactly that column.

**Expressions are contract text written into DDL**, so none is written as it stands. Each one is
parsed with sqlglot in Snowflake's own dialect and every node of the tree is held to a closed list
of node types (names, literals, operators, ``CASE``, ``CAST`` to a plain type, and pure built-in
scalar functions): no aggregate where none belongs, no window, no subquery, no qualified or
undeclared name, no bind variable or session variable, no comment, no format string (sqlglot reads
one into its own notation), and no function that asks who is querying or reaches anything outside
the row (``CURRENT_ROLE()``, ``SYSTEM$...``, a user or external function); ``CURRENT_DATE`` and
``CURRENT_TIMESTAMP`` are allowed (they follow the session's time zone, not its identity). Text the
parser reads otherwise than it is written is not written either: a declared name read as a unit, a
keyword or a function, ``IS TRUE``, two string literals side by side. Every column is rewritten
``"<ALIAS>"."<COLUMN>"`` and the SQL that is written is **printed from the tree**, then read again
and checked once more, so what the guard saw is what Snowflake reads (the pattern of
``providers/quality_expressions.py``).

What would make the view answer otherwise than the contract says keeps the table from getting a
view at all (:attr:`SemanticPlan.unwritten`), never a view with a part left out: validate notes
it and the plan says it, naming the table, the reason and what to change. A view that joins such
a table is not written either, and an apply stops only when it would drop a view the state holds
for such a reason (:func:`removal_refusal`). The reasons
(a view with a part left out would answer as if it were whole): a measure with a ``nonAdditiveDimension``
(provider 2.25.0 has no field for ``NON ADDITIVE BY``), a ratio or derived metric with a
``filter``, a relationship with ``joinType: inner``, ``asOf``, ``sharedColumns`` or
``minChildren``, to a table with a validity window or to anything but another Snowflake table of
the product, semantics on an expose that is an Iceberg table or a view (no view is built over
those in this release), semantics on a table with column restrictions or row filters, or one
that joins such a table (not supported yet), semantics on a table that another expose with
semantics is bound to as well, a grain or a number aggregate over a value that does not take it,
and an expression that looks as if it holds a secret. What no answer depends on is **not carried, with a
plan notice** (and no validate warning, which would fail a strict validate): ``semantics.name``
(the view is named after its table), ``defaultAggTimeDimension`` and ``aggTimeDimension``
(MetricFlow's ``metric_time``; a semantic view groups by a named time dimension),
``createMetric: false`` (every measure is queryable), a metric's ``owner``, an entity's
``lifecycle``, a dimension's ``validityParams``, the model's ``tags`` and its labels other than
``ai-synonyms`` and ``ai-instructions``.

Who reads it (measured live): a semantic view reads its tables with its owner's rights, and
``SELECT`` on the view is what a query needs (``REFERENCES`` only describes it). So ``SELECT``
goes to exactly the roles that hold ``SELECT`` on every table the view names, from
``accessPolicy``, the expose's readers and the legacy ``security.access_control.grants``, and
waits for each of those table grants.

Changes: the provider applies only a rename and the view's comment in place; a change inside its
tables, relationships, dimensions or metrics plans as an update and is never sent (measured: the
old expression stays, and the next plan is clean). So a ``terraform_data`` holds a digest of the
definition (everything but the comment), and the view and its grants are replaced when it changes.
A view dropped by hand is created again by the next apply.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..._errors import spell
from ...forge_datamodel import semantics_builder as _semantics
from ...forge_datamodel.time_grains import normalize_time_grain
from ...observability.secret_redactor import (
    collect_secret_values,
    redact_held_secrets,
    redact_secret_text,
)
from ..base import UnsupportedBindingError
from ..naming import safe_ident, tofu_ref
from ..provider_match import is_cloud
from .snowflake_bindings import snowflake_column_name
from .snowflake_platform import is_snowflake_iceberg

#: The view's name: its table's, then this.
SUFFIX = "_SEMANTIC_MODEL"
#: The provider's preview flag for the resource.
PREVIEW_FEATURE = "snowflake_semantic_view_resource"
#: Every address this module writes ends its resource name with this mark (then ``_definition``
#: for the digest, ``_read_...`` for a grant), for the data-loss gate.
ADDRESS_MARK = "__semantic_view"

_VIEW = "snowflake_semantic_view"
_TRIGGER = "terraform_data"
_GRANT = "snowflake_grant_privileges_to_account_role"

#: Longest expression written. A dimension or a measure over one row is short; a very long text
#: is a sign of generated or hostile input, and parsing it costs time.
MAX_EXPRESSION_CHARS = 2000

#: A name the view holds: a plain identifier, written in upper case.
_PLAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
#: What a comment or a synonym may not hold: control characters other than tab and new line.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

#: A dotted object name that parses cleanly: each part is a whole double-quoted identifier
#: (``""`` inside it is a quote) or a run of characters with no quote and no dot.
_DOTTED_NAME = re.compile(r'(?:"(?:[^"]|"")+"|[^".]+)(?:\.(?:"(?:[^"]|"")+"|[^".]+))*')

#: Legacy grant privileges that read a table but are not read as SELECT for the view: named in
#: the plan, never counted (fail closed).
_READS_TOO = ("ALL", "ALL PRIVILEGES", "OWNERSHIP")

#: The kind of a declared column type, as the table gets it, and of a CAST target. Closed: a
#: type not named here has no kind.
_KINDS = {
    **dict.fromkeys(
        ("NUMBER", "DECIMAL", "TINYINT", "SMALLINT", "INT", "BIGINT", "FLOAT", "DOUBLE"), "number"
    ),
    **dict.fromkeys(("VARCHAR", "CHAR", "TEXT", "STRING"), "text"),
    "BOOLEAN": "boolean",
    "DATE": "date",
    "TIME": "time",
    **dict.fromkeys(
        (
            "TIMESTAMP",
            "TIMESTAMP_NTZ",
            "TIMESTAMP_LTZ",
            "TIMESTAMP_TZ",
            "TIMESTAMPNTZ",
            "TIMESTAMPLTZ",
            "TIMESTAMPTZ",
            "DATETIME",
        ),
        "timestamp",
    ),
}

#: Grains a ``DATE`` column does not have, and the only ones a ``TIME`` has.
_SUB_DAY = frozenset({"hour", "minute"})

#: The aggregates that add up or order numbers.
_NUMERIC_AGGS = ("sum", "avg", "median", "percentile")

#: The DATEADD units that move a date by whole days, so it stays a date.
_DATE_UNITS = frozenset({"YEAR", "QUARTER", "MONTH", "WEEK", "DAY"})

#: Node types of the closed scalar list, by sqlglot class name, whatever their operands: those
#: that answer a number, and those that answer a boolean.
_NUMBER_ALWAYS = (
    "Length", "StrPosition", "Extract", "Year", "Month", "Day", "Quarter", "Week", "Hour",
    "Minute", "Second", "DayOfWeek", "DayOfYear", "DateDiff", "TimestampDiff",
)  # fmt: skip
_BOOLEAN_ALWAYS = (
    "Boolean", "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "And", "Or", "Not", "Is", "In", "Between",
    "Like", "ILike", "StartsWith", "EndsWith", "Contains", "EqualNull",
)  # fmt: skip
#: Those that answer a number only over numbers: over text Snowflake makes the view, and its
#: query fails (measured).
_NUMBER_OVER_NUMBERS = (
    "Add", "Sub", "Mul", "Div", "Mod", "Neg", "Abs", "Round", "Floor", "Ceil", "Sqrt", "Pow",
    "Exp", "Ln", "Log", "Sign",
)  # fmt: skip


def _refusal(kind: str, message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError(f"snowflake-semantic-view-{kind}", message, tuple(remediation))


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# ── the expression guard ───────────────────────────────────────────────


class ExpressionRefused(ValueError):
    """An expression the guard will not write: ``reason`` says why, ``fix`` what to write."""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix = fix


_FIX_SCALAR = (
    "Write it over this expose's columns with names, literals, operators, CASE and built-in "
    "scalar functions of its closed list only"
)


#: The node types a dimension, a measure's ``expr`` or a filter may hold, by sqlglot class name:
#: names, literals, operators, CASE, a cast, a time unit, and pure scalar built-ins. Closed.
_SCALAR_NODES = (
    "Column", "Identifier", "Literal", "Boolean", "Null", "Paren", "Neg", "Not",
    "Add", "Sub", "Mul", "Div", "Mod", "DPipe",
    "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "And", "Or", "Is", "In", "Between", "Like", "ILike",
    "Case", "If", "Cast", "TryCast", "DataType", "DataTypeParam", "Var",
    "Coalesce", "Nullif", "Nvl2", "EqualNull", "Greatest", "Least", "DecodeCase",
    "Abs", "Round", "Floor", "Ceil", "Sqrt", "Pow", "Exp", "Ln", "Log", "Sign",
    "Length", "Lower", "Upper", "Trim", "Substring", "Concat", "ConcatWs", "Replace", "Left",
    "Right", "StrPosition", "Initcap", "StartsWith", "EndsWith", "Contains", "SplitPart",
    "Extract", "CurrentDate", "CurrentTimestamp", "Year", "Month", "Day", "Quarter", "Week",
    "Hour", "Minute", "Second", "DayOfWeek", "DayOfYear", "DateAdd", "DateSub", "DateDiff",
    "DateTrunc", "TimestampTrunc", "TimestampAdd", "TimestampDiff", "TsOrDsToDate", "LastDay",
)  # fmt: skip

#: The node types a derived metric's ``expr`` may hold: arithmetic over metrics.
_METRIC_NODES = (
    "Column", "Identifier", "Literal", "Paren", "Neg", "Add", "Sub", "Mul", "Div",
    "Coalesce", "Nullif",
)  # fmt: skip


def _classes(names: Sequence[str]) -> Tuple[type, ...]:
    """The sqlglot classes of ``names`` that this sqlglot defines (an older one lacks a few;
    a node it parses into another class is then refused, closed)."""
    from sqlglot import exp

    return tuple(c for c in (getattr(exp, n, None) for n in names) if isinstance(c, type))


#: The type names a CAST may name, as sqlglot prints them for Snowflake. Closed: a quoted or
#: user-defined type name prints without its quotes.
_CAST_TYPES = frozenset(
    {
        "BOOLEAN", "TINYINT", "SMALLINT", "INT", "BIGINT", "FLOAT", "DOUBLE", "DECIMAL",
        "CHAR", "VARCHAR", "TEXT", "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMPLTZ",
        "TIMESTAMPNTZ", "DATETIME",
    }
)  # fmt: skip

#: The units a date function or EXTRACT may name. Closed, since a unit is printed as bare text.
_UNITS = frozenset(
    {
        "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND", "MILLISECOND",
        "MICROSECOND", "NANOSECOND", "DOW", "DOY", "DAYOFWEEK", "DAYOFYEAR", "WEEKISO",
        "YEAROFWEEK", "YEAROFWEEKISO", "EPOCH_SECOND",
    }
)  # fmt: skip


def _shown(text: Any) -> str:
    """Contract text quoted for a message, every character that is not printable spelled
    (``_errors.spell``): no contract text reaches a terminal as written."""
    return "'" + spell(str(text)) + "'"


def _parse(text: str, what: str) -> Any:
    """``text`` as the one projection of ``SELECT <text> FROM t``, in Snowflake's reading."""
    from sqlglot import exp, parse_one
    from sqlglot.dialects.dialect import Dialect

    if ";" in text:
        raise ExpressionRefused(f"{what} holds ';'", _FIX_SCALAR)
    try:
        tokens = Dialect.get_or_raise("snowflake").tokenize(text)
    except Exception:  # noqa: BLE001 - an older sqlglot raises other errors on some text
        raise ExpressionRefused(f"{what} does not parse as a SQL expression", _FIX_SCALAR) from None
    if any(token.comments for token in tokens):
        raise ExpressionRefused(f"{what} holds a comment", "Remove the comment")
    try:
        tree = parse_one(f"SELECT {text} FROM t", read="snowflake")
    except Exception:  # noqa: BLE001 - an older sqlglot raises other errors on some text
        raise ExpressionRefused(f"{what} does not parse as a SQL expression", _FIX_SCALAR) from None
    if (
        not isinstance(tree, exp.Select)
        or len(tree.expressions) != 1
        or any(
            value for key, value in tree.args.items() if key not in ("expressions", "from", "from_")
        )
        or sum(1 for _ in tree.find_all(exp.Select)) != 1
    ):
        raise ExpressionRefused(f"{what} is not one expression", _FIX_SCALAR)
    projection = tree.expressions[0]
    if isinstance(projection, exp.Alias):
        raise ExpressionRefused(f"{what} names its result (AS ...)", "Leave the AS out")
    return projection


def _check_reading(text: str, tree: Any, declared: Set[str], what: str, fix: str) -> None:
    """Refuse a text the parser reads otherwise than it is written: a declared name it reads as
    something else (a unit, a function such as ``CURRENT_DATE``), ``IS [NOT] TRUE`` (read as the
    value itself, which changes a NULL's answer), and two string literals side by side (read as
    one concatenation)."""
    from sqlglot import exp
    from sqlglot.dialects.dialect import Dialect

    tokens = Dialect.get_or_raise("snowflake").tokenize(text)
    kinds = [t.token_type.name for t in tokens]
    for position, kind in enumerate(kinds):
        after = kinds[position + 1 : position + 3]
        if kind == "IS" and (
            after[:1] in (["TRUE"], ["FALSE"]) or after in (["NOT", "TRUE"], ["NOT", "FALSE"])
        ):
            raise ExpressionRefused(
                f"{what} holds IS TRUE or IS FALSE, which the parser reads as the value itself",
                "Write it as a comparison, for example COALESCE(flag, FALSE) = TRUE",
            )
        if kind == "STRING" and after[:1] == ["STRING"]:
            raise ExpressionRefused(f"{what} holds two string literals side by side", fix)
    read = {c.name.casefold() for c in tree.find_all(exp.Column)}
    for position, token in enumerate(tokens):
        name = token.text.casefold()
        called = kinds[position + 1 : position + 2] == ["L_PAREN"]
        if kinds[position] != "STRING" and not called and name in declared and name not in read:
            raise ExpressionRefused(
                f"{what} names {_shown(token.text)}, which is a declared name, where Snowflake "
                "reads it as something else (a unit, a keyword or a function)",
                "Quote the name, or write the expression so it reads the column",
            )


def _check_nodes(node: Any, allowed: Tuple[type, ...], what: str, fix: str) -> None:
    from sqlglot import exp

    for child in node.walk():
        if child.comments:
            raise ExpressionRefused(f"{what} holds a comment", "Remove the comment")
        if isinstance(child, exp.Anonymous) or not isinstance(child, allowed):
            if isinstance(child, exp.Func):
                called = child.name if isinstance(child, exp.Anonymous) else child.sql_name()
                raise ExpressionRefused(
                    f"{what} calls {_shown(str(called))}, which is not on the closed list of "
                    "built-in scalar functions a semantic view expression may call (none that asks "
                    "who is querying or for the session, runs a user or system function, or "
                    "aggregates where none belongs, and not every other built-in one)",
                    fix,
                )
            raise ExpressionRefused(
                f"{what} holds {type(child).__name__.lower()}, which a semantic view expression "
                "written by forge does not hold",
                fix,
            )
    for cast in node.find_all(exp.Cast, exp.TryCast):
        target = cast.args.get("to")
        if (
            not isinstance(target, exp.DataType)
            or target.this.name not in _CAST_TYPES
            or target.args.get("nested")
            or target.args.get("kind")
        ):
            raise ExpressionRefused(f"{what} casts to a type that is not a plain type", fix)
        for param in target.expressions:
            number = param.this if isinstance(param, exp.DataTypeParam) else None
            if not (
                isinstance(number, exp.Literal)
                and not number.is_string
                and str(number.this).isdigit()
            ):
                raise ExpressionRefused(f"{what} casts to a type whose size is not a number", fix)
    for unit in node.find_all(exp.Var):
        if str(unit.this).upper() not in _UNITS:
            raise ExpressionRefused(
                f"{what} names {_shown(str(unit.this))} where a time unit is expected",
                "Use YEAR, QUARTER, MONTH, WEEK, DAY, HOUR, MINUTE or SECOND",
            )
    for converted in node.find_all(exp.TsOrDsToDate, exp.Cast, exp.TryCast):
        if converted.args.get("format") is not None:
            # sqlglot reads a format into its own notation and prints it back, which is not
            # always the text written (a quoted literal in it is lost).
            raise ExpressionRefused(f"{what} converts with a format string", fix)
    for found in node.find_all(exp.In):
        if found.args.get("query") is not None or found.args.get("unnest") is not None:
            raise ExpressionRefused(f"{what} holds IN over a query", fix)


def _carriers(node: Any) -> List[Tuple[str, str]]:
    """The text a tree carries: identifiers, literals, units. Two trees that carry the same text,
    in the same order, say the same things; a printer that adds, drops or re-quotes one changes it.
    """
    from sqlglot import exp

    out: List[Tuple[str, str]] = []
    for child in node.walk():
        if isinstance(child, (exp.Identifier, exp.Literal, exp.Var)) and (
            child.find_ancestor(exp.DataType) is None
        ):
            out.append((type(child).__name__, str(child.this)))
    return out


def _qualified(
    raw: Any,
    what: str,
    *,
    names: Mapping[str, str],
    alias: str,
    allowed: Tuple[type, ...],
    unknown: str,
    fix: str,
    exact: Mapping[str, str] = MappingProxyType({}),
) -> str:
    """``raw`` printed for Snowflake with each name in ``names`` (case-folded name -> the name to
    write) as ``"<alias>"."<name>"``; :class:`ExpressionRefused` for anything else."""
    from sqlglot import exp
    from sqlglot.errors import SqlglotError

    if not isinstance(raw, str) or not raw.strip():
        raise ExpressionRefused(f"{what} is empty", fix)
    text = raw.strip()
    if len(text) > MAX_EXPRESSION_CHARS:
        raise ExpressionRefused(
            f"{what} is {len(text)} characters long (the limit is {MAX_EXPRESSION_CHARS})",
            "Move the logic into a column of the table's build",
        )
    try:
        tree = _parse(text, what)
        _check_nodes(tree, allowed, what, fix)
        _check_reading(text, tree, {*names, *(k.casefold() for k in exact)}, what, fix)

        def swap(node: Any) -> Any:
            if not isinstance(node, exp.Column):
                return node
            if node.table or node.args.get("db") or node.args.get("catalog"):
                raise ExpressionRefused(
                    f"{what} names a qualified name ({_shown(node.sql(dialect='snowflake'))})",
                    "Name the column alone, as exposes[].contract.schema declares it",
                )
            identifier = node.args.get("this")
            quoted = isinstance(identifier, exp.Identifier) and bool(identifier.args.get("quoted"))
            # A quoted name is the declared column it spells (two that differ only by case stay
            # apart); a bare one is the column whose name it folds to, when only one does.
            target = (exact.get(node.name) if quoted else None) or names.get(node.name.casefold())
            if target is None:
                raise ExpressionRefused(f"{what} reads {_shown(node.name)}, {unknown}", fix)
            return exp.column(target, table=alias, quoted=True)

        tree = tree.transform(swap)
        printed = tree.sql(dialect="snowflake", identify=True)
        # Read again as Snowflake will, and checked again: the printed text must parse back to a
        # tree that passes the same checks, carries the same text and prints the same.
        again = _parse(printed, what)
        _check_nodes(again, allowed, what, fix)
        for column in again.find_all(exp.Column):
            if column.table != alias or column.name not in {*names.values(), *exact.values()}:
                raise ExpressionRefused(f"{what} does not read the same once printed", fix)
        if again.sql(dialect="snowflake", identify=True) != printed or _carriers(
            again
        ) != _carriers(tree):
            raise ExpressionRefused(f"{what} does not read the same once printed", fix)
    except ExpressionRefused:
        raise
    except (RecursionError, SqlglotError):
        raise ExpressionRefused(f"{what} nests too deeply to be checked", fix) from None
    except Exception:  # noqa: BLE001 - an older sqlglot raises other errors on some text
        raise ExpressionRefused(f"{what} does not parse as a SQL expression", fix) from None
    return str(printed)


def guard_scalar(
    raw: Any,
    what: str,
    *,
    columns: Mapping[str, str],
    alias: str,
    exact: Mapping[str, str] = MappingProxyType({}),
) -> str:
    """A dimension, a measure's ``expr`` or a filter over the table's columns, printed for the
    view; ``columns`` maps each declared column's case-folded name to the name Snowflake holds."""
    return _qualified(
        raw,
        what,
        names=columns,
        alias=alias,
        allowed=_classes(_SCALAR_NODES),
        unknown="which exposes[].contract.schema does not declare (or two of its columns differ "
        "from it only by case: quote the one meant)",
        fix=_FIX_SCALAR,
        exact=exact,
    )


def guard_over_metrics(raw: Any, what: str, *, metrics: Mapping[str, str], alias: str) -> str:
    """A derived metric's ``expr`` over metrics of the same table, printed for the view."""
    return _qualified(
        raw,
        what,
        names=metrics,
        alias=alias,
        allowed=_classes(_METRIC_NODES),
        unknown="which is no metric or measure of this model",
        fix="Write it as arithmetic over this model's metrics and measures",
    )


@functools.lru_cache(maxsize=4096)
def _named_in_text(raw: str) -> Tuple[str, ...]:
    return tuple(_named_in_parse(raw))


def _named_in(raw: Any) -> List[str]:
    """The names a derived metric's ``expr`` reads, best effort (the guard checks it after)."""
    return list(_named_in_text(raw)) if isinstance(raw, str) else []


def _named_in_parse(raw: Any) -> List[str]:
    from sqlglot import exp, parse_one

    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_EXPRESSION_CHARS:
        return []
    try:
        tree = parse_one(f"SELECT {raw} FROM t", read="snowflake")
    except Exception:  # noqa: BLE001 - best effort; the guard reports it
        return []
    return list(dict.fromkeys(c.name for c in tree.find_all(exp.Column)))


def _reads(sql: str, alias: str) -> Tuple[str, ...]:
    """The names ``"<alias>".<name>`` in ``sql``, which this module printed from a checked tree."""
    from sqlglot import exp, parse_one

    try:
        tree = parse_one(f"SELECT {sql} FROM t", read="snowflake")
    except (
        Exception
    ):  # noqa: BLE001 - best effort; the guard reports it  # pragma: no cover - printed by this module
        return ()
    return tuple(dict.fromkeys(c.name for c in tree.find_all(exp.Column) if c.table == alias))


def _mask(text: str, secrets: Tuple[str, ...]) -> str:
    """``text``, a line this module prints, masked with the contract's own secrets. A name is
    written in upper case, so a secret is looked for in that case too."""
    return redact_secret_text(text, extra_secrets=(*secrets, *(s.upper() for s in secrets)))


def _expression(sql: str) -> Any:
    """``sql``, which this module printed from a checked tree, as a tree, parentheses off."""
    from sqlglot import exp, parse_one

    node = parse_one(f"SELECT {sql} FROM t", read="snowflake").expressions[0]
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _operands(node: Any) -> List[Any]:
    from sqlglot import exp

    found: List[Any] = []
    for value in node.args.values():
        found.extend(value if isinstance(value, list) else [value])
    return [v for v in found if isinstance(v, exp.Expression)]


def _branches(node: Any) -> Optional[List[Any]]:
    """The values a choosing expression can answer with, or ``None`` when it is none."""
    from sqlglot import exp

    if isinstance(node, exp.Case):
        ifs: List[Any] = node.args.get("ifs") or []
        return [*(case.args.get("true") for case in ifs), node.args.get("default")]
    if isinstance(node, (exp.If, exp.Nvl2)):
        return [node.args.get("true"), node.args.get("false")]
    if isinstance(node, (exp.Coalesce, exp.Greatest, exp.Least)):
        return [node.this, *node.expressions]
    if type(node).__name__ == "DecodeCase":
        # DECODE(<value>, <search>, <result>, ..., [<default>])
        given: List[Any] = node.expressions
        return [*given[2::2], *(given[-1:] if len(given) % 2 == 0 else [])]
    return None


def _kind(node: Any, columns: Mapping[str, str]) -> Optional[str]:
    """``number``, ``boolean``, ``text``, ``date``, ``timestamp`` or ``time`` when the expression
    is known to be such a value, else ``None``. ``columns`` maps a column's stored name to its
    declared type's kind. Closed: what is not read here has no kind (measured live, the closed
    scalar list under SUM and DATE_TRUNC)."""
    from sqlglot import exp

    name = type(node).__name__
    if isinstance(node, (exp.Paren, exp.DateTrunc, exp.TimestampTrunc, exp.Nullif)):
        return _kind(node.this, columns)
    if isinstance(node, exp.Column):
        return columns.get(node.name)
    if isinstance(node, exp.Literal):
        return "text" if node.is_string else "number"
    if isinstance(node, (exp.Cast, exp.TryCast)):
        return _KINDS.get(node.args["to"].this.name)
    if isinstance(node, (exp.TsOrDsToDate, exp.LastDay, exp.CurrentDate)):
        return "date"
    if isinstance(node, exp.CurrentTimestamp):
        return "timestamp"
    if isinstance(node, (exp.DateAdd, exp.TimestampAdd)):
        kind = _kind(node.this, columns)
        unit = node.args.get("unit")
        by_days = unit is None or str(unit.this).upper() in _DATE_UNITS
        return "timestamp" if kind == "date" and not by_days else kind
    if name in _NUMBER_ALWAYS:
        return "number"
    if name in _BOOLEAN_ALWAYS:
        return "boolean"
    if name in _NUMBER_OVER_NUMBERS:
        kinds = [_kind(operand, columns) for operand in _operands(node)]
        if set(kinds) == {"number"}:
            return "number"
        if isinstance(node, exp.Sub) and kinds == ["date", "date"]:
            return "number"
        return "date" if isinstance(node, exp.Add) and set(kinds) == {"date", "number"} else None
    branches = _branches(node)
    if branches is None:
        return None
    found = {_kind(b, columns) for b in branches if b is not None and not isinstance(b, exp.Null)}
    return found.pop() if len(found) == 1 else None


# ── the compiled views ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Field:
    """A dimension or a metric: ``"<table>"."<name>" AS <sql>``."""

    table: str
    name: str
    sql: str
    comment: Optional[str] = None
    synonyms: Tuple[str, ...] = ()
    #: Where the contract declares it, and whether it is a dimension or a metric.
    what: str = ""
    kind: str = "dimension"
    #: The columns of its table it reads, when it reads columns (a ratio or a derived metric
    #: reads other metrics, by their names).
    reads: Tuple[str, ...] = ()

    @property
    def qualified(self) -> str:
        return f"{_quoted(self.table)}.{_quoted(self.name)}"

    def body(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "qualified_expression_name": self.qualified,
            "sql_expression": self.sql,
        }
        if self.comment:
            out["comment"] = self.comment
        if self.synonyms:
            out["synonym"] = list(self.synonyms)
        return out


@dataclass
class LogicalTable:
    """One table of the view: its alias and where it is."""

    alias: str
    expose_id: str
    database: str
    schema: str
    table: str
    #: The module's resource for the relation: ``(type, name)``.
    resource: Tuple[str, str]
    primary_key: Tuple[str, ...] = ()
    unique: List[Tuple[str, ...]] = field(default_factory=list)
    synonyms: Tuple[str, ...] = ()
    #: Roles that hold SELECT on it.
    readers: Set[str] = field(default_factory=set)
    #: Its key comes from the relationships that join it (it declares no primary entity).
    inferred_key: bool = False
    #: Roles a legacy grant gives it through another privilege that reads (ALL, OWNERSHIP), which
    #: is not read as SELECT (fail closed): role -> those privileges.
    all_only: Dict[str, Tuple[str, ...]] = field(default_factory=dict)

    def body(self) -> Dict[str, Any]:
        kind, key = self.resource
        out: Dict[str, Any] = {
            "table_alias": self.alias,
            "table_name": tofu_ref(f"{kind}.{key}.fully_qualified_name"),
        }
        if self.primary_key:
            out["primary_key"] = list(self.primary_key)
        uniques = [list(u) for u in self.unique if u and tuple(u) != self.primary_key]
        if uniques:
            out["unique"] = [{"values": u} for u in uniques]
        if self.synonyms:
            out["synonym"] = list(self.synonyms)
        return out


@dataclass(frozen=True)
class Relationship:
    name: Optional[str]
    table: str
    columns: Tuple[str, ...]
    target: str
    target_columns: Tuple[str, ...]

    def body(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "table_name_or_alias": [{"table_alias": self.table}],
            "relationship_columns": list(self.columns),
            "referenced_table_name_or_alias": [{"table_alias": self.target}],
            "referenced_relationship_columns": list(self.target_columns),
        }
        if self.name:
            out["relationship_identifier"] = self.name
        return out


@dataclass
class SemanticView:
    """One expose's semantic view, and what of its semantics it leaves out."""

    where: str
    expose_id: str
    database: str
    schema: str
    name: str
    tables: List[LogicalTable]
    relationships: List[Relationship] = field(default_factory=list)
    dimensions: List[Field] = field(default_factory=list)
    metrics: List[Field] = field(default_factory=list)
    comment: Optional[str] = None
    #: The descriptive parts of the semantics the view does not carry (no answer changes).
    descriptive: List[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        """The resource name: its table's, then :data:`ADDRESS_MARK`."""
        return f"{self.tables[0].resource[1]}{ADDRESS_MARK}"

    @property
    def readers(self) -> Tuple[str, ...]:
        """The roles that read every table it names."""
        held = set(self.tables[0].readers)
        for table in self.tables[1:]:
            held &= table.readers
        return tuple(sorted(held))

    def definition(self) -> Dict[str, Any]:
        """Everything the provider cannot change in place: all but the view's comment."""
        return {
            "name": self.name,
            "tables": [
                {
                    "alias": t.alias,
                    "relation": [t.database, t.schema, t.table],
                    "primary_key": list(t.primary_key),
                    "unique": sorted(list(u) for u in t.unique),
                    "synonyms": sorted(t.synonyms),
                }
                for t in [self.tables[0], *sorted(self.tables[1:], key=lambda t: t.alias)]
            ],
            # Snowflake reads neither its relationships, dimensions, metrics nor synonyms in an
            # order (a metric may read one declared after it, measured), so a reordered contract
            # replaces nothing.
            "relationships": sorted(
                [r.name or "", r.table, list(r.columns), r.target, list(r.target_columns)]
                for r in self.relationships
            ),
            "dimensions": sorted((_ordered(f.body()) for f in self.dimensions), key=json.dumps),
            "metrics": sorted((_ordered(f.body()) for f in self.metrics), key=json.dumps),
        }

    @property
    def digest(self) -> str:
        text = json.dumps(self.definition(), sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _ordered(body: Dict[str, Any]) -> Dict[str, Any]:
    """``body`` with its synonyms sorted: the provider holds them as a set."""
    if "synonym" in body:
        body = {**body, "synonym": sorted(body["synonym"])}
    return body


@dataclass(frozen=True)
class Unwritten:
    """An expose whose semantics do not fit a semantic view, so it gets none."""

    where: str
    expose_id: str
    #: The table as the binding names it, for the line the run prints.
    table: str
    #: The view's resource name in a module that wrote it (:attr:`SemanticView.key`), when the
    #: binding names a database, a schema and a table.
    key: Optional[str]
    #: The view's name as the notices spell it, under the same condition.
    view: Optional[str]
    reasons: Tuple[UnsupportedBindingError, ...]

    @property
    def why(self) -> str:
        first = self.reasons[0]
        more = len(self.reasons) - 1
        text = f"{first} {' '.join(first.remediation)}".strip()
        return text + (f" (and {more} more)" if more else "")


@dataclass
class SemanticPlan:
    """Every semantic view a contract declares, what it cannot write, and what it leaves out."""

    views: List[SemanticView] = field(default_factory=list)
    #: The exposes that get no view, each with why.
    unwritten: List[Unwritten] = field(default_factory=list)
    #: Every reason of :attr:`unwritten`, in one list.
    refusals: List[UnsupportedBindingError] = field(default_factory=list)
    #: Each expose whose semantics hold no dimension and no metric, so it gets no view.
    descriptive_only: List[str] = field(default_factory=list)
    #: The contract's own secrets, masked in every line printed from the plan.
    secrets: Tuple[str, ...] = field(default=(), repr=False)


# ── reading the contract ───────────────────────────────────────────────


def _expose_id(exposure: Mapping[str, Any], index: int) -> str:
    return str(exposure.get("exposeId") or exposure.get("id") or index)


def _where(exposure: Mapping[str, Any], index: int) -> str:
    """The expose's place in messages, its id spelled."""
    return f"exposes[{spell(_expose_id(exposure, index))}]"


def _columns(exposure: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    schema = (exposure.get("contract") or {}).get("schema") or []
    return [c for c in schema if isinstance(c, Mapping) and isinstance(c.get("name"), str)]


def _stored(exposure: Mapping[str, Any]) -> Dict[str, str]:
    """Each declared column's case-folded name -> the name the module writes for it, for the
    names no other declared column folds to (two that differ only by case are named exactly)."""
    folded: Dict[str, List[str]] = {}
    for column in _columns(exposure):
        name = str(column["name"])
        folded.setdefault(name.casefold(), []).append(snowflake_column_name(name))
    return {key: names[0] for key, names in folded.items() if len(names) == 1}


def _exact(exposure: Mapping[str, Any]) -> Dict[str, str]:
    """Each declared column's name, as declared -> the name the module writes for it."""
    return {str(c["name"]): snowflake_column_name(str(c["name"])) for c in _columns(exposure)}


def _alias_of(table: str) -> str:
    return safe_ident(table).upper()


def _view_name(table: str) -> str:
    return (table.upper() if _PLAIN.match(table) else table) + SUFFIX


@dataclass(frozen=True)
class _Relation:
    index: int
    exposure: Mapping[str, Any]
    database: str
    schema: str
    table: str
    kind: str


def _relation(
    contract: Mapping[str, Any], index: int, exposure: Mapping[str, Any]
) -> Tuple[Optional[_Relation], Optional[str]]:
    """Where an expose's relation is, as the module writes it, or why it gets no view."""
    binding = exposure.get("binding") or {}
    loc = binding.get("location") or {}
    if not isinstance(loc, Mapping):
        return None, "its binding names no location"
    database, schema = loc.get("database"), loc.get("schema")
    table = loc.get("table") or loc.get("view")
    if not (isinstance(database, str) and isinstance(schema, str) and isinstance(table, str)):
        return None, "its binding names no database, schema and table"
    if is_snowflake_iceberg(binding):
        return None, "it is an Iceberg table, which this release builds no semantic view over"
    if binding.get("format") == "snowflake_view":
        return None, "it is a view, which this release builds no semantic view over"
    return _Relation(index, exposure, database, schema, table, "snowflake_table"), None


def _legacy_role_name(role: Any) -> str:
    """A role as the provider reads its ``account_role_name`` (``snowflake._legacy_role``)."""
    from .snowflake import _legacy_role

    return _legacy_role(role) if role is not None else ""


def _governed(relation: _Relation) -> bool:
    """The relation's expose declares column restrictions (their ``tag:`` selectors included) or
    row filters (``policy.authz``), as the governance module reads them; a declaration it cannot
    read counts too (fail closed)."""
    from ..column_access import restrictions_for
    from ..row_access import row_filters_for

    try:
        return bool(
            restrictions_for(relation.exposure, relation.index, rule_per_principal=True)
            or row_filters_for(relation.exposure, relation.index, dialect="snowflake")
        )
    except Exception:  # noqa: BLE001 - a restriction that does not read is still a restriction
        return True


def _governed_refusal(what: str, relation: _Relation) -> UnsupportedBindingError:
    return _refusal(
        "unsupported",
        f"{what} would build a semantic view over {spell(relation.table)}, whose expose "
        f"({_where(relation.exposure, relation.index)}.policy.authz) declares column restrictions "
        "or row filters. A semantic view over a table with column restrictions or row filters, or "
        "one that joins such a table, is not supported yet.",
        "Declare the semantics on an expose whose table carries no column restrictions or row "
        "filters.",
    )


def _product_key(contract: Mapping[str, Any]) -> str:
    return safe_ident(contract.get("id") or contract.get("name") or "product")


def _readers(
    contract: Mapping[str, Any], relation: _Relation
) -> Tuple[Set[str], Dict[str, Tuple[str, ...]]]:
    """The roles that hold SELECT on the relation: from the governance the module grants, and the
    legacy ``security.access_control.grants`` on it.

    A legacy grant counts only when the module's own grant lands on this relation: its
    ``object_name`` is read as the emitter reads it for the grant (``snowflake._object_parts``:
    the provider quotes every part it is given, so ``lib.s1.loans`` is granted on
    ``"lib"."s1"."loans"``), and paired with the relation as the emitter pairs a legacy grant with
    a declared one (``snowflake._declared_key``), part for part, exactly. A name of another shape,
    or one that does not parse, never counts; nor does any privilege but ``SELECT``. Answers
    ``(readers, {role: other privileges that read})``, the second for the plan notice."""
    from . import snowflake_governance
    from .snowflake import _declared_key, _object_parts

    held: Set[str] = set()
    all_only: Dict[str, Set[str]] = {}
    try:
        grants = snowflake_governance.compile_grants(
            contract, relation.exposure, relation.index, is_table=relation.kind == "snowflake_table"
        )
    except UnsupportedBindingError:
        grants = ()  # refused by the governance compile, which runs first
    held.update(g.role for g in grants if "SELECT" in g.privileges)
    access = (contract.get("security") or {}).get("access_control") or {}
    wanted = ("RELATION", relation.database, relation.schema, relation.table)
    for grant in access.get("grants") or [] if isinstance(access, Mapping) else []:
        if not isinstance(grant, Mapping) or not isinstance(grant.get("role"), str):
            continue
        privilege = str(grant.get("privilege") or "").strip().upper()
        if privilege not in ("SELECT", *_READS_TOO):
            continue
        named = grant.get("object_name")
        if not isinstance(named, str) or not _DOTTED_NAME.fullmatch(named):
            continue  # a name that does not parse cleanly never counts
        object_type = str(grant.get("object_type") or "").strip().upper()
        if object_type != "TABLE" or _declared_key(object_type, _object_parts(named)) != wanted:
            continue
        role = _legacy_role_name(grant["role"])
        if privilege == "SELECT":
            held.add(role)
        else:
            all_only.setdefault(role, set()).add(privilege)
    return held, {role: tuple(sorted(p)) for role, p in all_only.items() if role not in held}


def _text(
    raw: Any, what: str, refusals: List[UnsupportedBindingError], secrets: Tuple[str, ...]
) -> Optional[str]:
    """``raw`` as a comment or a synonym holds it: a PUBLISHED text, so it is masked, with the
    contract's own secrets (``secrets``)."""
    if raw is None or isinstance(raw, (Mapping, list, bool)):
        return None
    text = redact_secret_text(str(raw).strip(), extra_secrets=secrets)
    if not text:
        return None
    if _CONTROL.search(text) or "\\" in text:
        refusals.append(
            _refusal(
                "invalid",
                f"{what} holds a control character or a backslash, which a semantic view's text "
                "does not hold (a backslash is an escape inside a Snowflake string, and the "
                "provider's quoting of one is not proven).",
                "Remove it.",
            )
        )
        return None
    return text


def _synonyms(
    raw: Any, what: str, refusals: List[UnsupportedBindingError], secrets: Tuple[str, ...]
) -> Tuple[str, ...]:
    if not isinstance(raw, str):
        return ()
    out: List[str] = []
    # Masked before it is split: a secret may hold a ';'.
    for part in redact_secret_text(raw, extra_secrets=secrets).split(";"):
        text = _text(part, what, refusals, secrets)
        if text is not None and text.casefold() not in {s.casefold() for s in out}:
            out.append(text)
    return tuple(out)


# ── compiling one table's semantics ────────────────────────────────────


class _TableCompiler:
    """One expose's ``semantics`` -> the fields of its logical table, refusals and left-outs."""

    def __init__(
        self,
        exposure: Mapping[str, Any],
        where: str,
        alias: str,
        refusals: List[UnsupportedBindingError],
        secrets: Tuple[str, ...] = (),
    ) -> None:
        self.exposure = exposure
        self.semantics: Mapping[str, Any] = exposure.get("semantics") or {}
        self.where = f"{where} semantics"
        self.alias = alias
        self.refusals = refusals
        self.secrets = secrets
        self.columns = _stored(exposure)
        self.exact = _exact(exposure)
        self.declared = {str(c["name"]).casefold(): c for c in _columns(exposure)}
        from .snowflake import _sf_type

        #: A column's stored name -> the type the table gets, without its size.
        self.types = {
            snowflake_column_name(str(c["name"])): _sf_type(c.get("type"))
            .split("(", 1)[0]
            .strip()
            .upper()
            for c in _columns(exposure)
        }
        self.kinds = {name: _KINDS[held] for name, held in self.types.items() if held in _KINDS}
        self.taken: Dict[str, str] = {}
        self.dimensions: List[Field] = []
        #: A dimension's case-folded name -> whether it is a time dimension.
        self.time_dims: Dict[str, bool] = {}
        self.metrics: List[Field] = []
        #: Case-folded metric name -> its upper-case name, for ratio and derived metrics.
        self.metric_names: Dict[str, str] = {}
        #: Base measures: case-folded name -> (entry, its guarded expr), and those left out.
        self.measures: Dict[str, Tuple[Mapping[str, Any], str]] = {}
        self.failed = False

    def refuse(self, kind: str, message: str, *remediation: str) -> None:
        self.failed = True
        message = _mask(message, self.secrets)
        self.refusals.append(_refusal(kind, message, *remediation))

    def name(self, raw: Any, what: str) -> Optional[str]:
        if not isinstance(raw, str) or not _PLAIN.match(raw.strip()):
            self.refuse(
                "invalid",
                f"{what} is {_shown(raw)}, which is not a plain identifier (letters, digits and "
                "underscores, not starting with a digit).",
                "Rename it: a semantic view's dimensions and metrics are queried by this name.",
            )
            return None
        return raw.strip().upper()

    def claim(self, name: str, what: str) -> bool:
        prior = self.taken.get(name.casefold())
        if prior is not None:
            self.refuse(
                "collision",
                f"{what} is named {_shown(name)}, as is {prior}: the dimensions and metrics of one "
                "table of a semantic view share one namespace, ignoring case.",
                "Rename one of them.",
            )
            return False
        self.taken[name.casefold()] = what
        return True

    def scalar(self, raw: Any, what: str) -> Optional[str]:
        try:
            sql = guard_scalar(raw, what, columns=self.columns, alias=self.alias, exact=self.exact)
        except ExpressionRefused as exc:
            self.refuse("invalid", f"{exc.reason}.", f"{exc.fix}.")
            return None
        return sql

    def check_published(self) -> None:
        """An expression is written into the view as it stands, and masking a part of it would
        change what it answers: one that the masking of a text would change, or with a literal
        that holds a held secret, keeps the table from getting a view. A literal is read by its
        value: SQL writes a quote, a backslash or a line break in it otherwise."""
        from sqlglot import exp

        for item in (*self.dimensions, *self.metrics):
            values = (str(lit.this) for lit in _expression(item.sql).find_all(exp.Literal))
            if redact_secret_text(item.sql, extra_secrets=self.secrets) != item.sql or any(
                value in self.secrets or redact_held_secrets(value, extra=self.secrets) != value
                for value in values
            ):
                self.refuse(
                    "invalid",
                    f"{item.what}: the expression holds what looks like a secret, or matches a "
                    "credential of the contract or of this environment, and every role that reads "
                    "the view would see it.",
                    "Write the expression without that value.",
                )

    # ── dimensions ──

    def compile_dimensions(self) -> None:
        for kind in ("entities", "dimensions"):
            for position, entry in enumerate(self.semantics.get(kind) or []):
                if isinstance(entry, Mapping):
                    self._dimension(kind, f"{self.where}.{kind}[{position}]", entry)

    def _dimension(self, kind: str, what: str, entry: Mapping[str, Any]) -> None:
        raw = entry.get("expr") or entry.get("name")
        bare = raw.strip() if isinstance(raw, str) else ""
        if kind == "entities" and bare.casefold() in self.columns:
            # An entity over a bare column is that column, under the column's own name.
            name = self.columns[bare.casefold()]
            if name.casefold() in self.taken:
                return  # the column is a dimension already
        else:
            found = self.name(entry.get("name"), f"{what}.name")
            if found is None:
                return
            name = found
        is_time = kind == "dimensions" and str(entry.get("type") or "") == "time"
        sql = self.scalar(raw, f"{what}.expr")
        if sql is not None and is_time:
            sql = self._grain(entry, bare, sql, what)
        if sql is None:
            return
        # An entity and a dimension that are one column under one name are one dimension.
        prior = next(
            (i for i, f in enumerate(self.dimensions) if f.name.casefold() == name.casefold()),
            None,
        )
        if prior is not None and self.dimensions[prior].sql == sql:
            same = self.dimensions[prior]
        elif not self.claim(name, f"{what} ({spell(name)})"):
            return
        else:
            same = None
        column = self.declared.get(bare.casefold())
        comment = _text(
            entry.get("description"), f"{what}.description", self.refusals, self.secrets
        )
        synonyms: Tuple[str, ...] = ()
        if column is not None:
            if comment is None:
                comment = _text(
                    column.get("description"),
                    f"{what} column description",
                    self.refusals,
                    self.secrets,
                )
            labels = column.get("labels")
            if isinstance(labels, Mapping):
                synonyms = _synonyms(
                    labels.get("synonyms"),
                    f"{what} column labels.synonyms",
                    self.refusals,
                    self.secrets,
                )
        field_ = Field(
            self.alias, name, sql, comment, synonyms, what, "dimension", _reads(sql, self.alias)
        )
        if same is not None:
            self.dimensions[prior] = replace(  # type: ignore[index]
                same, comment=comment or same.comment, synonyms=synonyms or same.synonyms
            )
            return
        self.dimensions.append(field_)
        self.time_dims[name.casefold()] = is_time

    def _grain(self, entry: Mapping[str, Any], bare: str, sql: str, what: str) -> Optional[str]:
        from sqlglot import exp

        params = entry.get("typeParams")
        declared = params.get("timeGranularity") if isinstance(params, Mapping) else None
        if declared is None:
            return sql
        grain = normalize_time_grain(str(declared))
        if grain is None:
            self.refuse(
                "invalid",
                f"{what}.typeParams.timeGranularity is {_shown(declared)}, which is no grain.",
                "Use day, week, month, quarter, year, hour or minute.",
            )
            return None
        node = _expression(sql)
        kind = _kind(node, self.kinds)
        if kind == "date" and grain in _SUB_DAY:
            self.refuse(
                "invalid",
                f"{what} is the date {_shown(bare)} with timeGranularity {_shown(grain)}, "
                "which a date does not have.",
                "Use a day or coarser grain, or a TIMESTAMP column.",
            )
            return None
        if kind == "date" and grain == "day" and isinstance(node, exp.Column):
            return sql
        if kind in ("date", "timestamp") or (kind == "time" and grain in _SUB_DAY):
            return f"DATE_TRUNC('{grain.upper()}', {sql})"
        self.refuse(
            "invalid",
            f"{what} has timeGranularity {_shown(grain)} over {_shown(bare)}, which is not known "
            "to be a date, timestamp or time value that takes that grain.",
            "Give the column a date or timestamp type, or CAST it, or remove the "
            "timeGranularity.",
        )
        return None

    # ── metrics ──

    def compile_metrics(self) -> None:
        for position, entry in enumerate(self.semantics.get("measures") or []):
            if isinstance(entry, Mapping):
                self._measure(f"{self.where}.measures[{position}]", entry)
        pending: List[Tuple[str, Mapping[str, Any]]] = []
        for position, entry in enumerate(self.semantics.get("metrics") or []):
            if not isinstance(entry, Mapping):
                continue
            what = f"{self.where}.metrics[{position}]"
            if str(entry.get("type") or "") == "simple":
                self._simple(what, entry)
            else:
                pending.append((what, entry))
        # Ratio and derived metrics read other metrics: placed after the ones they read.
        while pending:
            ready = [(w, e) for w, e in pending if self._inputs_ready(e)]
            if not ready:
                break
            for what, entry in ready:
                pending.remove((what, entry))
                self._compound(what, entry)
        for what, entry in pending:
            self._compound(what, entry)  # reports what it reads that is not there

    def _metric(
        self, name: str, sql: str, entry: Mapping[str, Any], what: str, columns: bool = True
    ) -> None:
        comment = _text(
            entry.get("description"), f"{what}.description", self.refusals, self.secrets
        )
        reads = _reads(sql, self.alias) if columns else ()
        self.metrics.append(Field(self.alias, name, sql, comment, (), what, "metric", reads))
        self.metric_names[name.casefold()] = name

    def _check_aggregated(self, entry: Mapping[str, Any], sql: str, what: str) -> None:
        """A sum, average, median or percentile takes numbers: over anything not known to be one
        (:func:`_kind`) the table gets no view. ``sql`` is the measure's expression, before a
        metric's filter goes around it."""
        from sqlglot import exp

        agg = entry.get("agg")
        if agg not in _NUMERIC_AGGS:
            return
        node = _expression(sql)
        kind = _kind(node, self.kinds)
        if kind == "number":
            return
        if isinstance(node, exp.Column):
            held = self.types.get(node.name, "")
            found = f"the column {_shown(node.name)}, which is {spell(held)}"
        elif kind is not None:
            found = f"a {kind} value"
        else:
            found = "an expression that is not known to be a number"
        self.refuse(
            "invalid",
            f"{what} takes {_shown(agg)} over {found}: it takes numbers only.",
            "Aggregate a number (a CAST to one counts), or use min, max, count or "
            "count_distinct.",
        )

    def _measure(self, what: str, entry: Mapping[str, Any]) -> None:
        name = self.name(entry.get("name"), f"{what}.name")
        if name is None:
            return
        raw = entry.get("expr") or entry.get("name")
        if entry.get("nonAdditiveDimension") is not None:
            self.refuse(
                "unsupported",
                f"{what} ({spell(name)}) has a nonAdditiveDimension, which the Snowflake semantic view "
                "this release writes cannot hold (provider 2.25.0 has no NON ADDITIVE BY): the "
                "view would add up what the contract says does not add up.",
                "Remove the nonAdditiveDimension, or the measure, from this Snowflake expose's "
                "semantics.",
            )
            return
        if not self.claim(name, f"{what} ({spell(name)})"):
            return
        if isinstance(raw, str) and raw.strip() == "*":
            if entry.get("agg") != "count":
                self.refuse(
                    "invalid",
                    f"{what} ({spell(name)}) takes {_shown(entry.get('agg'))} over '*', which "
                    "holds star: only count takes '*'.",
                    "Write the column the measure aggregates as its expr, or use agg count.",
                )
                return
            sql: Optional[str] = "1"  # the rows are counted, as COUNT(*) is read
        else:
            sql = self.scalar(raw, f"{what}.expr")
            if sql is not None:
                self._check_aggregated(entry, sql, f"{what} ({spell(name)})")
        if sql is None:
            return
        try:
            aggregate = _semantics.aggregate_call(name, entry, sql)
        except ValueError as exc:
            self.refuse("invalid", f"{what}: {exc}.", "Use an agg the contract schema lists.")
            return
        self.measures[name.casefold()] = (entry, sql)
        self._metric(name, aggregate, entry, what)

    def _simple(self, what: str, entry: Mapping[str, Any]) -> None:
        name = self.name(entry.get("name"), f"{what}.name")
        if name is None:
            return
        ref = entry.get("measure")
        key = ref.strip().casefold() if isinstance(ref, str) else ""
        base = self.measures.get(key)
        if base is None:
            if not self.failed:
                self.refuse(
                    "invalid",
                    f"{what} ({spell(name)}) is a simple metric over measure {_shown(ref)}, which this model "
                    "does not declare.",
                    "Name a measure declared in semantics.measures.",
                )
            return
        measure, expr = base
        condition = entry.get("filter")
        if condition is None and name.casefold() == key:
            return  # the metric is its measure, which the view holds already
        if condition is not None:
            guarded = self.scalar(condition, f"{what}.filter")
            if guarded is None:
                return
            expr = f"CASE WHEN {guarded} THEN {expr} END"
        if not self.claim(name, f"{what} ({spell(name)})"):
            return
        self._metric(name, _semantics.aggregate_call(str(ref).strip(), measure, expr), entry, what)

    def _inputs(self, entry: Mapping[str, Any]) -> List[str]:
        kind = str(entry.get("type") or "")
        if kind == "ratio":
            inputs = [m for m in entry.get("inputMetrics") or [] if isinstance(m, str)]
            return [
                str(entry.get("numerator") or (inputs[0] if inputs else "")),
                str(entry.get("denominator") or (inputs[1] if len(inputs) > 1 else "")),
            ]
        return [m for m in entry.get("inputMetrics") or [] if isinstance(m, str)]

    def _inputs_ready(self, entry: Mapping[str, Any]) -> bool:
        inputs = self._inputs(entry) + _named_in(entry.get("expr"))
        return bool(inputs) and all(m.strip().casefold() in self.metric_names for m in inputs)

    def _compound(self, what: str, entry: Mapping[str, Any]) -> None:
        name = self.name(entry.get("name"), f"{what}.name")
        if name is None:
            return
        kind = str(entry.get("type") or "")
        if kind not in ("ratio", "derived"):
            self.refuse(
                "invalid",
                f"{what} ({spell(name)}) has type {_shown(kind)}; a metric is simple, ratio or derived.",
                "Use type simple, ratio or derived.",
            )
            return
        if entry.get("filter") is not None:
            self.refuse(
                "unsupported",
                f"{what} ({spell(name)}) is a {kind} metric with a filter, which a Snowflake semantic "
                "view cannot apply to the metrics it reads: the view would answer it unfiltered.",
                "Put the filter on the simple metrics it reads.",
            )
            return
        if kind == "ratio":
            numerator, denominator = self._inputs(entry)
            missing = [
                m for m in (numerator, denominator) if m.strip().casefold() not in self.metric_names
            ]
            if missing:
                if not self.failed:
                    self.refuse(
                        "invalid",
                        f"{what} ({spell(name)}) divides {_shown(numerator)} by {_shown(denominator)}, but "
                        f"{', '.join(_shown(m) for m in missing)} is no metric or measure of this "
                        "model (or reads this one).",
                        "Name metrics or measures this model declares.",
                    )
                return
            if not self.claim(name, f"{what} ({spell(name)})"):
                return
            num = Field(self.alias, self.metric_names[numerator.strip().casefold()], "").qualified
            den = Field(self.alias, self.metric_names[denominator.strip().casefold()], "").qualified
            self._metric(name, f"{num} / NULLIF({den}, 0)", entry, what, columns=False)
            return
        try:
            sql = guard_over_metrics(
                entry.get("expr"), f"{what}.expr", metrics=self.metric_names, alias=self.alias
            )
        except ExpressionRefused as exc:
            self.refuse("invalid", f"{exc.reason}.", f"{exc.fix}.")
            return
        if self.claim(name, f"{what} ({spell(name)})"):
            self._metric(name, sql, entry, what, columns=False)

    # ── keys ──

    def key_of(self, kinds: Iterable[str]) -> List[str]:
        """The columns of the entities of these types that are bare columns."""
        out: List[str] = []
        for entry in self.semantics.get("entities") or []:
            if not isinstance(entry, Mapping) or str(entry.get("type") or "") not in kinds:
                continue
            column = _semantics.entity_column(entry)
            if isinstance(column, str) and column.strip().casefold() in self.columns:
                out.append(self.columns[column.strip().casefold()])
        return out


# ── the plan ───────────────────────────────────────────────────────────


def _eligible(contract: Mapping[str, Any]) -> Iterable[Tuple[int, Mapping[str, Any]]]:
    for index, exposure in enumerate(contract.get("exposes") or []):
        if isinstance(exposure, Mapping) and is_cloud(exposure.get("binding") or {}, "snowflake"):
            yield index, exposure


def plan_semantic_views(contract: Mapping[str, Any]) -> SemanticPlan:
    """The semantic view of each Snowflake expose that declares ``semantics``."""
    plan = SemanticPlan(secrets=collect_secret_values(contract))
    cid = _product_key(contract)
    relations: Dict[str, _Relation] = {}
    unplaced: Dict[str, str] = {}
    for index, exposure in _eligible(contract):
        relation, reason = _relation(contract, index, exposure)
        if relation is not None:
            relations[_expose_id(exposure, index)] = relation
        else:
            unplaced[_expose_id(exposure, index)] = str(reason)
    names: Dict[Tuple[str, str, str], str] = {
        _table_spot(r): _where(r.exposure, r.index) for r in relations.values()
    }
    #: The exposes that declare semantics on each table.
    declaring: Dict[Tuple[str, str, str], List[str]] = {}
    for index, exposure in _eligible(contract):
        relation = relations.get(_expose_id(exposure, index))
        if relation is not None and isinstance(exposure.get("semantics"), Mapping):
            declaring.setdefault(_table_spot(relation), []).append(_where(exposure, index))
    sources: Dict[int, Tuple[int, Mapping[str, Any]]] = {}
    for index, exposure in _eligible(contract):
        if not isinstance(exposure.get("semantics"), Mapping):
            continue
        where = _where(exposure, index)
        relation = relations.get(_expose_id(exposure, index))
        before = len(plan.refusals)
        if relation is None:
            reason = unplaced.get(_expose_id(exposure, index), "it has no table")
            plan.refusals.append(
                _refusal(
                    "unsupported",
                    f"{where} declares semantics, and {reason}: no Snowflake semantic view is "
                    "built over it, so its semantics would do nothing on Snowflake.",
                    "Bind the expose as a Snowflake table, or declare its semantics on an expose "
                    "that is one.",
                )
            )
            _unwrite(plan, cid, index, exposure, before)
            continue
        together = declaring.get(_table_spot(relation), [])
        if len(together) > 1:
            plan.refusals.append(
                _refusal(
                    "collision",
                    f"{where} declares semantics over {spell(relation.table)}, and one table "
                    f"takes one semantic view: {' and '.join(sorted(together))} declare "
                    "semantics over it.",
                    "Declare the semantics on one of these exposes only.",
                )
            )
            _unwrite(plan, cid, index, exposure, before)
            continue
        view = _compile_view(contract, cid, relation, relations, plan.refusals)
        if view is None:
            _unwrite(plan, cid, index, exposure, before)
            continue
        spot = (
            view.database.upper(),
            view.schema.upper(),
            view.name.upper() if _PLAIN.match(view.name) else view.name,
        )
        clash = names.get(spot)
        if clash is not None:
            plan.refusals.append(
                _refusal(
                    "collision",
                    f"{where} semantics would create the semantic view {view.name} in "
                    f"{view.database}.{view.schema}, a name {clash} already takes.",
                    "Rename one of the two tables: the view is named after its table.",
                )
            )
            _unwrite(plan, cid, index, exposure, before)
            continue
        shared = _shared_keys(view, relations, cid)
        if shared:
            plan.refusals.append(shared)
            _unwrite(plan, cid, index, exposure, before)
            continue
        names[spot] = where
        if not view.dimensions and not view.metrics:
            plan.descriptive_only.append(where)
            continue
        plan.views.append(view)
        sources[id(view)] = (index, exposure)
    _unwrite_joins(plan, sources, cid)
    return plan


def _table_spot(relation: _Relation) -> Tuple[str, str, str]:
    """The table as Snowflake would find it, for the names this module writes."""
    table = relation.table
    return (
        relation.database.upper(),
        relation.schema.upper(),
        table.upper() if _PLAIN.match(table) else table,
    )


def _table_name(exposure: Mapping[str, Any]) -> str:
    loc = (exposure.get("binding") or {}).get("location")
    named = (loc.get("table") or loc.get("view")) if isinstance(loc, Mapping) else None
    return spell(named) if isinstance(named, str) and named else ""


def _state_key(cid: str, exposure: Mapping[str, Any]) -> Optional[str]:
    """The resource name the expose's view has when a module writes it."""
    loc = (exposure.get("binding") or {}).get("location")
    if not isinstance(loc, Mapping):
        return None
    parts = (loc.get("database"), loc.get("schema"), loc.get("table") or loc.get("view"))
    if not all(isinstance(part, str) and part for part in parts):
        return None
    return safe_ident("_".join((cid, *map(str, parts)))) + ADDRESS_MARK


def _state_view(exposure: Mapping[str, Any]) -> Optional[str]:
    """The name the expose's view has when a module writes it, spelled for a message."""
    loc = (exposure.get("binding") or {}).get("location")
    if not isinstance(loc, Mapping):
        return None
    database, schema = loc.get("database"), loc.get("schema")
    table = loc.get("table") or loc.get("view")
    if not (isinstance(database, str) and isinstance(schema, str) and isinstance(table, str)):
        return None
    if not (database and schema and table):
        return None
    return ".".join(spell(part) for part in (database, schema, _view_name(table)))


def _unwrite(
    plan: SemanticPlan, cid: str, index: int, exposure: Mapping[str, Any], before: int
) -> None:
    """Record that the expose gets no view, for the reasons added since ``before``."""
    plan.unwritten.append(
        Unwritten(
            _where(exposure, index),
            _expose_id(exposure, index),
            _table_name(exposure),
            _state_key(cid, exposure),
            _state_view(exposure),
            tuple(plan.refusals[before:]),
        )
    )


def _unwrite_joins(
    plan: SemanticPlan, sources: Mapping[int, Tuple[int, Mapping[str, Any]]], cid: str
) -> None:
    """Drop, whole, every view that joins a table whose own semantics do not fit: a view is
    never written in part."""
    # Read from the declared relationships: a join onto such a table is not compiled.
    joiners: Dict[str, List[SemanticView]] = {}
    for view in plan.views:
        semantics = sources[id(view)][1].get("semantics")
        declared = semantics.get("relationships") if isinstance(semantics, Mapping) else None
        for rel in declared or []:
            if isinstance(rel, Mapping):
                joiners.setdefault(str(rel.get("to") or ""), []).append(view)
    pending = [u.expose_id for u in plan.unwritten]
    dropped: Set[int] = set()
    for joined in pending:  # grows as views are dropped
        for view in joiners.get(joined, []):
            if id(view) in dropped:
                continue
            dropped.add(id(view))
            before = len(plan.refusals)
            plan.refusals.append(
                _refusal(
                    "unsupported",
                    f"{view.where} semantics join {_shown(joined)}, whose own semantics do not "
                    "fit a semantic view.",
                    "Correct that table's semantics, or remove the relationship.",
                )
            )
            index, exposure = sources[id(view)]
            _unwrite(plan, cid, index, exposure, before)
            pending.append(view.expose_id)
    plan.views = [v for v in plan.views if id(v) not in dropped]


def _shared_keys(
    view: SemanticView, relations: Mapping[str, _Relation], cid: str
) -> Optional[UnsupportedBindingError]:
    """A refusal when a table of the view has a module name another table of the product folds to
    (``SITES-EU`` and ``SITES_EU``): the view would read whichever the module wrote there."""
    for table in view.tables:
        others = sorted(
            {
                ".".join((r.database, r.schema, r.table))
                for r in relations.values()
                if safe_ident(f"{cid}_{r.database}_{r.schema}_{r.table}") == table.resource[1]
                and (r.database, r.schema, r.table) != (table.database, table.schema, table.table)
            }
        )
        if others:
            return _refusal(
                "collision",
                f"{view.where} semantics would build a semantic view over "
                f"{spell('.'.join((table.database, table.schema, table.table)))}, whose name in "
                f"the module is also the name of {', '.join(spell(o) for o in others)}: the view "
                "could read the other table.",
                "Rename one of the tables so their names differ in more than punctuation.",
            )
    return None


def _compile_view(
    contract: Mapping[str, Any],
    cid: str,
    relation: _Relation,
    relations: Mapping[str, _Relation],
    refusals: List[UnsupportedBindingError],
) -> Optional[SemanticView]:
    exposure = relation.exposure
    where = _where(exposure, relation.index)
    semantics: Mapping[str, Any] = exposure.get("semantics") or {}
    before = len(refusals)
    if _governed(relation):
        refusals.append(_governed_refusal(f"{where} semantics", relation))
        return None
    alias = _alias_of(relation.table)
    secrets = collect_secret_values(contract)
    main = _TableCompiler(exposure, where, alias, refusals, secrets)
    main.compile_dimensions()
    main.compile_metrics()
    main.check_published()
    found_labels = semantics.get("labels")
    labels: Mapping[str, Any] = found_labels if isinstance(found_labels, Mapping) else {}
    primary = main.key_of(("primary",))
    readers, all_only = _readers(contract, relation)
    table = LogicalTable(
        alias=alias,
        expose_id=_expose_id(exposure, relation.index),
        database=relation.database,
        schema=relation.schema,
        table=relation.table,
        resource=(
            relation.kind,
            safe_ident(f"{cid}_{relation.database}_{relation.schema}_{relation.table}"),
        ),
        primary_key=tuple(primary[:1]),
        unique=[(c,) for c in dict.fromkeys(main.key_of(("unique",)))],
        synonyms=_synonyms(
            labels.get("ai-synonyms"), f"{where} semantics.labels.ai-synonyms", refusals, secrets
        ),
        readers=readers,
        all_only=all_only,
    )
    tables = [table]
    relationships: List[Relationship] = []
    dimensions = list(main.dimensions)
    for position, rel in enumerate(semantics.get("relationships") or []):
        if isinstance(rel, Mapping):
            _relate(
                contract, cid, f"{where} semantics.relationships[{position}]", rel, relation, main,
                relations, tables, relationships, dimensions, refusals,
            )  # fmt: skip
    for joined in tables[1:]:
        if joined.inferred_key:
            # Keys taken from the relationships: the smallest is the primary key, so the order
            # the relationships are declared in decides nothing.
            keys = sorted({joined.primary_key, *joined.unique})
            joined.primary_key, joined.unique = keys[0], keys[1:]
    _shadow_refusals(
        relation, relations, tables, relationships, dimensions + main.metrics, refusals
    )
    _key_column_refusals(where, tables, relationships, refusals)
    if len(refusals) > before:
        return None
    comment_parts = []
    description = _text(
        semantics.get("description"), f"{where} semantics.description", refusals, secrets
    )
    if description is None:
        description = _text(exposure.get("description"), f"{where} description", refusals, secrets)
    if description:
        comment_parts.append(description)
    instructions = _text(
        labels.get("ai-instructions"),
        f"{where} semantics.labels.ai-instructions",
        refusals,
        secrets,
    )
    if instructions:
        comment_parts.append(f"Instructions: {instructions}")
    if len(refusals) > before:
        return None
    return SemanticView(
        where=where,
        expose_id=table.expose_id,
        database=relation.database,
        schema=relation.schema,
        name=_view_name(relation.table),
        tables=tables,
        relationships=relationships,
        dimensions=dimensions,
        metrics=list(main.metrics),
        # Masked once more as one text.
        comment=redact_secret_text("\n\n".join(comment_parts), extra_secrets=secrets) or None,
        descriptive=_descriptive(semantics, relation.table),
    )


def _key_column_refusals(
    where: str,
    tables: Sequence[LogicalTable],
    relationships: Sequence[Relationship],
    refusals: List[UnsupportedBindingError],
) -> None:
    """Record a reason for a key or relationship column the provider could not take as a name: it writes
    these as they are, between double quotes, so a name holding a double quote, a control or a
    line-separator character is refused (``snowflake_identifiers.identifier_problem``)."""
    from .snowflake_identifiers import identifier_problem

    named = [c for t in tables for c in (*t.primary_key, *(c for u in t.unique for c in u))]
    named += [c for r in relationships for c in (*r.columns, *r.target_columns)]
    for column in dict.fromkeys(named):
        problem = identifier_problem(column)
        if problem is not None:
            refusals.append(
                _refusal(
                    "invalid",
                    f"{where} semantics key or relate on the column {_shown(column)}, which a "
                    f"semantic view cannot name: {problem}.",
                    "Rename the column.",
                )
            )


def _shadow_refusals(
    relation: _Relation,
    relations: Mapping[str, _Relation],
    tables: Sequence[LogicalTable],
    relationships: Sequence[Relationship],
    fields: Sequence[Field],
    refusals: List[UnsupportedBindingError],
) -> None:
    """Record a reason for a dimension or metric named like a column of its table that something
    else in the view reads. Inside a semantic view the name hides the column from every other expression,
    key and relationship (measured: another metric then aggregates the metric and Snowflake
    rejects it, and a filter reads the dimension and answers NULL with no error). A dimension that is exactly
    that column is the column's value, so nothing changes for whoever reads it."""
    exposes = {_expose_id(r.exposure, r.index): r.exposure for r in relations.values()}
    for table in tables:
        columns = set(_stored(exposes.get(table.expose_id) or relation.exposure).values())
        keyed = set(table.primary_key) | {c for u in table.unique for c in u}
        for rel in relationships:
            if rel.table == table.alias:
                keyed |= set(rel.columns)
            if rel.target == table.alias:
                keyed |= set(rel.target_columns)
        mine = [f for f in fields if f.table == table.alias]
        for item in mine:
            if item.name not in columns:
                continue
            if (
                item.kind == "dimension"
                and item.sql == f"{_quoted(table.alias)}.{_quoted(item.name)}"
            ):
                continue
            others = [f.what for f in mine if f is not item and item.name in f.reads]
            if item.name in keyed:
                others.append("a key or relationship of the view")
            if not others:
                continue
            refusals.append(
                _refusal(
                    "invalid",
                    f"{item.what} is named {_shown(item.name)}, a column of the table that "
                    f"{others[0]} reads: inside a Snowflake semantic view the {item.kind}'s name "
                    "hides the column from every other expression, which would read the "
                    f"{item.kind} instead.",
                    f"Rename the {item.kind} (for example {item.name}_{'TOTAL' if item.kind == 'metric' else 'VALUE'}), "
                    "or make a dimension the column it is named after.",
                )
            )


def _relate(
    contract: Mapping[str, Any],
    cid: str,
    what: str,
    rel: Mapping[str, Any],
    relation: _Relation,
    main: _TableCompiler,
    relations: Mapping[str, _Relation],
    tables: List[LogicalTable],
    relationships: List[Relationship],
    dimensions: List[Field],
    refusals: List[UnsupportedBindingError],
) -> None:
    """One relationship: the target joins the view as a logical table with its dimensions.
    One the view would answer otherwise than the contract says keeps the table from getting a
    view."""
    name = rel.get("name")
    shown = f"{what} ({spell(name)})" if isinstance(name, str) else what
    held = []
    if str(rel.get("joinType") or "left") != "left":
        held.append("an inner join (Snowflake joins from the many side as a left join)")
    for key, reason in (("asOf", "an asOf join"), ("sharedColumns", "shared columns")):
        if rel.get(key):
            held.append(reason)
    children = rel.get("minChildren")
    if isinstance(children, int) and not isinstance(children, bool) and children > 0:
        held.append("a minimum number of children")
    target = relations.get(str(rel.get("to") or ""))
    if target is None or target.index == relation.index:
        held.append("a target that is not another Snowflake table of this product")
    elif _semantics.validity_window(target.exposure.get("semantics") or {}) is not None:
        held.append("a target with a validity window, whose versions the join would multiply")
    elif _governed(target):
        refusals.append(_governed_refusal(shown, target))
        return
    if held:
        refusals.append(
            _refusal(
                "unsupported",
                f"{shown} has {' and '.join(held)}: a Snowflake semantic view joins two tables "
                "of the view on columns alone, from the many side as a left join, so it would "
                "answer the relationship otherwise than the contract says.",
                "Remove the relationship, or what it declares beyond its columns and "
                "cardinality, for this Snowflake expose.",
            )
        )
        return
    assert target is not None

    def column(declared: Any, exact: Mapping[str, str], folded: Mapping[str, str]) -> Optional[str]:
        text = str(declared).strip()
        return exact.get(text) or folded.get(text.casefold())

    from_cols = [column(c, main.exact, main.columns) for c in rel.get("fromColumns") or []]
    target_exact, target_folded = _exact(target.exposure), _stored(target.exposure)
    to_cols = [column(c, target_exact, target_folded) for c in rel.get("toColumns") or []]
    if (
        not from_cols
        or None in from_cols
        or not to_cols
        or None in to_cols
        or len(from_cols) != len(to_cols)
    ):
        refusals.append(
            _refusal(
                "invalid",
                f"{shown} joins on fromColumns and toColumns that are not columns its two "
                "exposes declare, paired one to one.",
                "Name in fromColumns and toColumns, in the same order, columns each expose's "
                "contract.schema declares.",
            )
        )
        return
    target_alias = next(
        (t.alias for t in tables if t.expose_id == _expose_id(target.exposure, target.index)), None
    )
    if target_alias is None:
        taken = {t.alias for t in tables}
        target_alias = _alias_of(target.table)
        suffix = 2
        while target_alias in taken:
            target_alias = f"{_alias_of(target.table)}_{suffix}"
            suffix += 1
        theirs: List[UnsupportedBindingError] = []
        sub = _TableCompiler(
            target.exposure,
            _where(target.exposure, target.index),
            target_alias,
            theirs,
            main.secrets,
        )
        sub.compile_dimensions()
        sub.check_published()
        if theirs:
            return  # the target's own view reports them, and this view is dropped with it
        primary = sub.key_of(("primary",))
        target_readers, target_all_only = _readers(contract, target)
        tables.append(
            LogicalTable(
                alias=target_alias,
                expose_id=_expose_id(target.exposure, target.index),
                database=target.database,
                schema=target.schema,
                table=target.table,
                resource=(
                    target.kind,
                    safe_ident(f"{cid}_{target.database}_{target.schema}_{target.table}"),
                ),
                primary_key=tuple(primary[:1]) or tuple(c for c in to_cols if c is not None),
                inferred_key=not primary,
                readers=target_readers,
                all_only=target_all_only,
            )
        )
        dimensions.extend(sub.dimensions)
    logical = next(t for t in tables if t.alias == target_alias)
    target_key = tuple(c for c in to_cols if c is not None)
    if target_key != logical.primary_key and target_key not in logical.unique:
        logical.unique.append(target_key)
    identifier = (
        name.strip().upper() if isinstance(name, str) and _PLAIN.match(name.strip()) else None
    )
    joined_from = tuple(c for c in from_cols if c is not None)
    relationships.append(
        Relationship(identifier, main.alias, joined_from, target_alias, target_key)
    )


#: The model labels the view carries: as its table's synonyms, and in its comment.
_CARRIED_LABELS = frozenset({"ai-synonyms", "ai-instructions"})

#: Per entry, the descriptive keys a view does not carry: no answer of the view depends on them.
_DESCRIPTIVE_KEYS = (
    ("measures", "aggTimeDimension"),
    ("metrics", "owner"),
    ("entities", "lifecycle"),
    ("dimensions", "typeParams.validityParams"),
)


def _descriptive(semantics: Mapping[str, Any], table: str) -> List[str]:
    """The descriptive parts of ``semantics`` the view does not carry, as contract paths."""
    out: List[str] = []
    name = semantics.get("name")
    if isinstance(name, str) and name.strip().upper() not in {
        "",
        table.upper(),
        _view_name(table).upper(),
    }:
        out.append("name (the view is named after its table)")
    for key in ("defaultAggTimeDimension", "tags"):
        if semantics.get(key):
            out.append(key)
    labels = semantics.get("labels")
    if isinstance(labels, Mapping):
        out.extend(f"labels.{key}" for key in labels if key not in _CARRIED_LABELS)
    for kind, key in _DESCRIPTIVE_KEYS:
        head, _, tail = key.partition(".")
        for position, entry in enumerate(semantics.get(kind) or []):
            value = entry.get(head) if isinstance(entry, Mapping) else None
            if tail:
                value = value.get(tail) if isinstance(value, Mapping) else None
            if value not in (None, "", [], {}):
                out.append(f"{kind}[{position}].{key}")
    for position, entry in enumerate(semantics.get("measures") or []):
        if isinstance(entry, Mapping) and entry.get("createMetric") is False:
            out.append(f"measures[{position}].createMetric (every measure is a metric of the view)")
    return out


# ── what fluid validate and fluid plan say ─────────────────────────────


def validate_findings(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """``(errors, warnings)`` that stop or fail ``fluid validate``: only semantics that cannot
    be read at all. Semantics that do not fit a view are a note (:func:`note_findings`),
    which fails nothing, strict or not."""
    try:
        plan_semantic_views(contract)
    except (AttributeError, TypeError, ValueError, RecursionError):
        refusal = _unreadable()
        return [f"{refusal} {' '.join(refusal.remediation)}"], []
    return [], []


def _unwritten_line(unwritten: Unwritten) -> str:
    table = f" (table {unwritten.table})" if unwritten.table else ""
    return (
        f"{unwritten.where}{table}: no semantic view is written for it, as its semantics do not "
        f"fit one; nothing else of the table changes. {unwritten.why}"
    )


def note_findings(contract: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """``(note, fix)`` for each expose that gets no view, for ``fluid validate``."""
    try:
        plan = plan_semantic_views(contract)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return []
    return [
        (
            _mask(_unwritten_line(u), plan.secrets),
            _mask(" ".join(u.reasons[0].remediation), plan.secrets),
        )
        for u in plan.unwritten
    ]


def removal_refusal(
    contract: Mapping[str, Any], removals: Sequence[Tuple[str, str]]
) -> Optional[UnsupportedBindingError]:
    """Why the apply stops: the plan would drop a view the state holds, of an expose that
    still declares semantics which no longer fit one, or whose table became governed."""
    dropped = {
        address.partition(".")[2]
        for address, kind in removals
        if kind == _VIEW and _own(address, kind)
    }
    if not dropped:
        return None
    plan = plan_semantic_views(contract)
    # A view the module writes again (a changed definition replaces it) is not dropped.
    dropped -= {view.key for view in plan.views}
    # Only the expose whose view it is: another one's semantics stop nothing.
    found = next((u for u in plan.unwritten if u.key in dropped), None)
    if found is None:
        return None
    first = found.reasons[0]
    return UnsupportedBindingError(
        first.kind,
        _mask(
            f"The apply would drop the semantic view {found.view}, which an earlier apply "
            f"created: the view and the grants on it would go. Nothing was changed. {first}",
            plan.secrets,
        ),
        tuple(
            _mask(line, plan.secrets)
            for line in (
                *first.remediation,
                f"Or take the semantics out of {found.where}, which drops the view.",
            )
        ),
    )


def _unreadable() -> UnsupportedBindingError:
    """Semantics of a shape the contract schema does not allow (a list that is a number)."""
    return _refusal(
        "invalid",
        "A Snowflake expose's semantics could not be read: a field of them has a type the "
        "contract schema does not allow.",
        "Run fluid validate, whose schema check names the field.",
    )


def _roles(roles: Iterable[str]) -> str:
    return ", ".join(spell(role) for role in sorted(roles))


def notices(contract: Mapping[str, Any]) -> List[str]:
    """What the plan says: each view, who reads it, who does not and why, and what it does not
    carry."""
    try:
        plan = plan_semantic_views(contract)
    except (AttributeError, TypeError, ValueError, RecursionError):
        return []
    out: List[str] = []
    for view in plan.views:
        readers = view.readers
        shown = ".".join(spell(part) for part in (view.database, view.schema, view.name))
        who = (
            f"SELECT on it goes to {_roles(readers)}, the roles that read every table it names"
            if readers
            else "no role reads every table it names, so only its owner can query it"
        )
        out.append(
            f"{view.where}: semantics become the semantic view {shown} "
            f"({len(view.dimensions)} dimension(s), {len(view.metrics)} metric(s)); {who}. A "
            "change to its tables, relationships, dimensions or metrics replaces it, and its "
            "grants with it: "
            "until the apply has created it again, its queries fail and its readers have no "
            "access. A change to its comment alone is made in place"
        )
        main = view.tables[0]
        partial = sorted(main.readers - set(readers))
        if partial:
            joined = ", ".join(spell(t.table) for t in view.tables[1:])
            out.append(
                f"{view.where}: {_roles(partial)} read {spell(main.table)} but not every table "
                f"the semantic view {shown} joins ({joined}), so they get no SELECT on it"
            )
        for table in view.tables:
            for role, privileges in sorted(table.all_only.items()):
                out.append(
                    f"{view.where}: {spell(role)} holds {spell(table.table)} through "
                    f"{' and '.join(privileges)} in security.access_control.grants, which is not "
                    f"read as SELECT, so it gets no SELECT on the semantic view {shown}; grant it "
                    "SELECT on the table to give it the view"
                )
        if view.descriptive:
            out.append(
                f"{view.where} semantics: {', '.join(view.descriptive)} "
                f"{'is' if len(view.descriptive) == 1 else 'are'} not carried into the semantic "
                f"view {shown} (descriptive only: no answer of the view changes)"
            )
    out.extend(_unwritten_line(u) for u in plan.unwritten)
    out.extend(
        f"{where}: its semantics hold no dimension and no metric, so no semantic view is built "
        "for it"
        for where in plan.descriptive_only
    )
    return [_mask(line, plan.secrets) for line in out]


# ── the module ─────────────────────────────────────────────────────────


def emit_semantic_views(resources: Dict[str, Any], contract: Mapping[str, Any], cid: str) -> None:
    """Write each view, its definition digest and its grants, beside the tables the module writes.
    Semantics that do not fit a view get none (:attr:`SemanticPlan.unwritten`)."""
    try:
        plan = plan_semantic_views(contract)
    except (AttributeError, TypeError, ValueError, RecursionError):
        raise _unreadable() from None
    for view in plan.views:
        if any(t.resource[1] not in (resources.get(t.resource[0]) or {}) for t in view.tables):
            continue  # a relation the module does not write: no view over it
        main = view.tables[0]
        kind, table_key = main.resource
        trigger = f"{view.key}_definition"
        resources.setdefault(_TRIGGER, {})[trigger] = {"input": view.digest}
        replaced = {"replace_triggered_by": [f"{_TRIGGER}.{trigger}"]}
        body: Dict[str, Any] = {
            "name": view.name,
            "database": tofu_ref(f"{kind}.{table_key}.database"),
            "schema": tofu_ref(f"{kind}.{table_key}.schema"),
            "tables": [t.body() for t in view.tables],
            "lifecycle": dict(replaced),
        }
        if view.comment:
            body["comment"] = view.comment
        if view.relationships:
            body["relationships"] = [r.body() for r in view.relationships]
        if view.dimensions:
            body["dimensions"] = [f.body() for f in view.dimensions]
        if view.metrics:
            body["metrics"] = [{"semantic_expression": [f.body()]} for f in view.metrics]
        resources.setdefault(_VIEW, {})[view.key] = body
        masks = _masks_on(resources, view)
        for role in view.readers:
            held = _table_grants_of(resources, view, role)
            if held is None:
                continue  # a table grant the role is counted for is not in the module: fail closed
            digest = hashlib.sha256(role.encode("utf-8")).hexdigest()[:8]
            # Written only with a grant in it: an empty map is a module OpenTofu refuses.
            grants = resources.setdefault(_GRANT, {})
            grants[f"{view.key}_read_{safe_ident(role)}_{digest}"] = {
                "account_role_name": role,
                "privileges": ["SELECT"],
                "on_schema_object": {
                    "object_type": "SEMANTIC VIEW",
                    "object_name": tofu_ref(f"{_VIEW}.{view.key}.fully_qualified_name"),
                },
                # The view reads its tables with its owner's rights: SELECT on it waits for every
                # mask on them and for the role's own grant on each, so a grant that fails leaves
                # the role without the view too (the rule the table grants follow).
                "depends_on": masks + held,
                "lifecycle": dict(replaced),
            }


_MASK_APPLICATION = "snowflake_table_column_masking_policy_application"


def _reads_table(text: Any, keys: Iterable[str]) -> bool:
    """``text`` (a reference the module wrote) names one of the tables ``keys``."""
    return any(f"snowflake_table.{key}." in str(text or "") for key in keys)


def _masks_on(resources: Mapping[str, Any], view: SemanticView) -> List[str]:
    """The mask attachments on the view's tables."""
    keys = [t.resource[1] for t in view.tables]
    return sorted(
        f"{_MASK_APPLICATION}.{name}"
        for name, body in (resources.get(_MASK_APPLICATION) or {}).items()
        if isinstance(body, Mapping) and _reads_table(body.get("table"), keys)
    )


def _table_grants_of(
    resources: Mapping[str, Any], view: SemanticView, role: str
) -> Optional[List[str]]:
    """The grants that give ``role`` each table of the view, or ``None`` when one table has
    none in the module (the role is then not given the view). A grant counts when it names the
    table itself: the module's reference to it, or (a legacy grant) the object name the provider
    reads, paired part for part with the table, as the readers are counted."""
    from .snowflake import _declared_key, _object_parts

    found: List[str] = []
    for table in view.tables:
        key = table.resource[1]
        wanted = ("RELATION", table.database, table.schema, table.table)

        def names_it(target: Mapping[str, Any]) -> bool:
            named = target.get("object_name")
            if _reads_table(named, [key]):
                return True
            if not isinstance(named, str) or "${" in named or not _DOTTED_NAME.fullmatch(named):
                return False
            return _declared_key("TABLE", _object_parts(named)) == wanted

        mine = [
            f"{_GRANT}.{name}"
            for name, body in (resources.get(_GRANT) or {}).items()
            if isinstance(body, Mapping)
            and _legacy_role_name(body.get("account_role_name")) == role
            and any(str(p).strip().upper() == "SELECT" for p in body.get("privileges") or [])
            and isinstance(body.get("on_schema_object"), Mapping)
            and str(body["on_schema_object"].get("object_type") or "").upper() == "TABLE"
            and names_it(body["on_schema_object"])
        ]
        if not mine:
            return None
        found.extend(mine)
    return sorted(found)


_OWN_NAMES: Dict[str, "re.Pattern[str]"] = {
    # \w is what safe_ident keeps: letters and digits of any script, and the underscore.
    _VIEW: re.compile(r"\w+" + re.escape(ADDRESS_MARK)),
    _TRIGGER: re.compile(r"\w+" + re.escape(ADDRESS_MARK) + r"_definition"),
}


def _own(address: str, kind: Optional[str] = None) -> bool:
    written, _, name = (address or "").partition(".")
    if kind is not None and written != kind:
        return False
    pattern = _OWN_NAMES.get(written)
    return pattern is not None and pattern.fullmatch(name) is not None


def semantic_view_definitions(removals: Sequence[Tuple[str, str]]) -> List[str]:
    """The removals that are this module's: a semantic view or its definition digest. They hold
    no data: a semantic view is a definition over the tables, which keep their rows, and the
    digest is a text. A changed definition replaces the view, which must not need
    ``--allow-data-loss``."""
    return [address for address, kind in removals if _own(address, kind)]


__all__ = [
    "ADDRESS_MARK",
    "ExpressionRefused",
    "Field",
    "LogicalTable",
    "PREVIEW_FEATURE",
    "Relationship",
    "SUFFIX",
    "SemanticPlan",
    "SemanticView",
    "emit_semantic_views",
    "guard_over_metrics",
    "guard_scalar",
    "notices",
    "plan_semantic_views",
    "semantic_view_definitions",
    "validate_findings",
]
