# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``exposes[].contract.quality[]``: the guard, and the one query that counts a rule's failures.

An entry is ``{rule, expression, severity}``: ``expression`` is a SQL condition that must be
true for every row. ``fluid test`` runs it, and the text is contract input that reaches a
warehouse under the operator's credentials, so it is never run as written:

1. :func:`guard_expression` parses it with :func:`_row_filters.parse_predicate` in the engine's
   own dialect (the guard the row filters already pass through) and then refuses what a
   condition over one table's own columns does not need: an aggregate, a window, a subquery,
   a comment, a qualified name, a column the expose's schema does not declare, and any
   function that is not a pure scalar built-in on this engine's list (a user function, a
   qualified function, ``SYSTEM$`` and remote functions, anything that reads a file or the
   clock of another system).
2. The SQL that runs is **regenerated from the parsed tree** (``tree.sql(dialect)``), never
   the raw text, so what the guard saw is what the engine reads. The pattern is the one tools
   that run untrusted SQL on sqlglot use: decide on the tree, run what the tree prints.
3. :func:`counts_sql` counts ``(<expression>) IS NOT TRUE``, so a NULL row fails, as the schema
   says the expression "must evaluate to true" (the ODCS export and dbt's ``expression_is_true``
   read it the same way). One table scan gives the rows and the failing rows.

A rule that cannot run (refused, an engine error, no runner for the platform) is **not
executed**: ``passed=False``, ``actual="not executed"``, at the rule's own severity, never a
pass. An engine's own error text is never printed (``quality_engine.engine_failure``): it can quote the
data it choked on.

Only the standard library is imported at module scope; sqlglot is imported when an expression
is guarded.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Collection, Dict, List, Tuple

from .quality_engine import ENGINE_NAMES, QualityCheckResult, QueryTimeout, engine_failure

#: ``execute_quality_checks``' dialect to the sqlglot dialect that reads the engine's SQL.
#: ``ansi`` is what the local provider passes: its engine is DuckDB.
SQLGLOT_DIALECTS: Dict[str, str] = {
    "ansi": "duckdb",
    "duckdb": "duckdb",
    "bigquery": "bigquery",
    "databricks": "databricks",
}

#: Longest expression run. A condition over one row is short; a very long text is a sign of
#: generated or hostile input, and parsing it costs time.
MAX_EXPRESSION_CHARS = 2000

#: A statement a warehouse treats as a query: never run (the ODCS export passes such text through
#: as a whole query, which is not a condition over the rows).
_QUERY_FORM = re.compile(r"^\s*\(*\s*(select|with)\b", re.IGNORECASE)

#: Seconds an expression query may run: DuckDB is interrupted, BigQuery's job and Databricks'
#: statement are stopped. Fixed here and not read from the environment: a setting beside the
#: contract must not be able to lift the cap the guard relies on.
STATEMENT_TIMEOUT_SECONDS = 120.0
DUCKDB_TIMEOUT_SECONDS = 60.0
#: BigQuery refuses a job that would bill more bytes than this (nothing is charged). A rule reads
#: the columns it names, once.
MAX_BYTES_BILLED = 100 * 2**30
#: DuckDB's memory ceiling for a run that holds an expression; it spills to its own directory.
DUCKDB_MEMORY_LIMIT = "2GB"


#: sqlglot token types of ``~``, ``~*`` and ``SIMILAR TO`` (an identifier or a string that merely
#: spells one is not an operator).
_PATTERN_TOKENS = frozenset({"TILDE", "IRLIKE", "SIMILAR_TO"})
_INTERVAL_TEXT = re.compile(r"^\s*\d+(\.\d+)?(\s+[A-Za-z]+)?\s*$")


class ExpressionRefused(ValueError):
    """An expression the guard will not run. ``reason`` says why, ``fix`` what to write."""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.fix = fix


@dataclass(frozen=True)
class GuardedExpression:
    """An expression the guard accepted: ``sql`` is the condition printed from the parsed tree."""

    sql: str
    columns: Tuple[str, ...]
    functions: Tuple[str, ...]


# -- what a condition may call ---------------------------------------------------------------


def _common_classes() -> Tuple[type, ...]:
    from sqlglot import exp

    return (
        # AND, OR and XOR, which sqlglot models as functions
        exp.Connector,
        # conditional
        exp.Case,
        exp.If,
        exp.Coalesce,
        exp.Nullif,
        exp.Nvl2,
        exp.Greatest,
        exp.Least,
        # conversion
        exp.Cast,
        exp.TryCast,
        # numbers
        exp.Abs,
        exp.Round,
        exp.Floor,
        exp.Ceil,
        exp.Sqrt,
        exp.Pow,
        exp.Exp,
        exp.Ln,
        exp.Log,
        exp.Sign,
        exp.IsNan,
        exp.IsInf,
        # text. The generators (repeat, lpad, rpad, generate_series) are not listed: one call can
        # build a string or a set of rows far larger than the cap a rule is meant to cost.
        exp.Length,
        exp.Lower,
        exp.Upper,
        exp.Trim,
        exp.Substring,
        exp.Concat,
        exp.ConcatWs,
        exp.Replace,
        exp.Left,
        exp.Right,
        exp.StrPosition,
        exp.Initcap,
        exp.StartsWith,
        exp.EndsWith,
        exp.Contains,
        exp.RegexpLike,
        # dates and times (no function reads another system's clock or a time zone database
        # the contract names)
        exp.Extract,
        exp.CurrentDate,
        exp.CurrentTimestamp,
        exp.Date,
        exp.Timestamp,
        exp.Year,
        exp.Month,
        exp.Day,
        exp.Quarter,
        exp.Week,
        exp.Hour,
        exp.Minute,
        exp.Second,
        exp.DayOfWeek,
        exp.DateAdd,
        exp.DateSub,
        exp.DateDiff,
        exp.DateTrunc,
        exp.TimestampAdd,
        exp.TimestampSub,
        exp.TimestampDiff,
        exp.TsOrDsToDate,
        exp.DateStrToDate,
        exp.ArraySize,
    )


def _extra_classes(dialect: str) -> Tuple[type, ...]:
    from sqlglot import exp

    return {
        "duckdb": (exp.TimestampTrunc, exp.LastDay),
        "bigquery": (
            exp.SafeDivide,
            exp.TimestampTrunc,
            exp.DatetimeAdd,
            exp.DatetimeSub,
            exp.DatetimeDiff,
            exp.DatetimeTrunc,
        ),
        "databricks": (exp.TimestampTrunc, exp.AddMonths, exp.MonthsBetween, exp.LastDay),
    }.get(dialect, ())


#: Calls sqlglot leaves unparsed on an engine that are still pure built-ins there.
_ANONYMOUS_BUILTINS: Dict[str, frozenset] = {
    "duckdb": frozenset({"regexp_matches", "len"}),
    "bigquery": frozenset({"char_length", "character_length"}),
    "databricks": frozenset({"char_length", "character_length"}),
}


def _refused_nodes() -> Tuple[Tuple[type, str], ...]:
    from sqlglot import exp

    """Nodes a condition over one table's own columns never needs, whatever they are called."""
    return (
        (exp.AggFunc, "an aggregate, which is not a condition on each row"),
        (exp.Window, "a window function"),
        (exp.Subquery, "a subquery"),
        (exp.Select, "a query"),
        (exp.Star, "a star"),
        (exp.PositionalColumn, "a positional column"),
        (exp.Pseudocolumn, "a pseudo column"),
        (exp.Dot, "a qualified name"),
        (exp.Lambda, "a lambda"),
        (exp.Command, "a command"),
        (exp.Table, "a table"),
    )


#: The type names a CAST may name, as sqlglot spells them. Closed: a quoted or user-defined type
#: name prints without its quotes, so it is never allowed.
_CAST_TYPES = frozenset(
    {
        "BOOLEAN", "TINYINT", "SMALLINT", "INT", "BIGINT", "FLOAT", "DOUBLE", "DECIMAL",
        "CHAR", "VARCHAR", "TEXT", "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ", "TIMESTAMPLTZ",
        "DATETIME",
    }
)  # fmt: skip

#: The units EXTRACT, DATE_TRUNC, DATE_PART, DATEDIFF and INTERVAL may name. Closed, for the
#: same reason: a unit is printed as bare text.
_UNITS = frozenset(
    {
        "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND", "MILLISECOND",
        "MICROSECOND", "DOW", "DOY", "EPOCH", "DAYOFWEEK", "DAYOFYEAR", "ISOWEEK", "ISOYEAR",
        "YEARS", "QUARTERS", "MONTHS", "WEEKS", "DAYS", "HOURS", "MINUTES", "SECONDS",
    }
)  # fmt: skip


def _check_types_and_units(predicate: Any) -> None:
    """Refuse a type or a unit outside the closed lists, and a type with anything but whole-number
    precision and scale."""
    from sqlglot import exp

    for cast in predicate.find_all(exp.Cast, exp.TryCast):
        target = cast.args.get("to")
        if not isinstance(target, exp.DataType) or target.this.name not in _CAST_TYPES:
            raise _refuse(
                "the expression casts to a type this check does not allow",
                "Cast to a plain type: INT, BIGINT, DECIMAL(p, s), DOUBLE, VARCHAR, BOOLEAN, "
                "DATE, TIMESTAMP",
            )
        if target.args.get("nested") or target.args.get("kind"):
            raise _refuse("the expression casts to a nested type", "Cast to a plain type")
        for param in target.expressions:
            number = param.this if isinstance(param, exp.DataTypeParam) else None
            if not (
                isinstance(number, exp.Literal)
                and not number.is_string
                and str(number.this).isdigit()
            ):
                raise _refuse(
                    "the expression casts to a type whose size is not a whole number",
                    "Write precision and scale as whole numbers, for example DECIMAL(12, 2)",
                )
    for unit in predicate.find_all(exp.Var):
        if str(unit.this).upper() not in _UNITS:
            raise _refuse(
                f"the expression names {_shown(str(unit.this))} where a time unit is expected",
                "Use one of YEAR, QUARTER, MONTH, WEEK, DAY, HOUR, MINUTE, SECOND",
            )


def _shape(node: Any) -> List[Tuple[str, str]]:
    """What a tree says in text: its identifiers, literals, units and unknown function names, in
    order (type names are held to the closed list instead: engines print them differently). Two trees with the same shape say the same things; a printer that adds,
    drops or re-quotes any of them changes it. (An equivalent rewrite that carries no text of its
    own, such as ``IF`` printed as ``CASE``, does not.)"""
    from sqlglot import exp

    carriers = (exp.Identifier, exp.Literal, exp.RawString, exp.Var, exp.Anonymous)
    shape: List[Tuple[str, str]] = []
    for n in node.walk():
        if isinstance(n, carriers) and n.find_ancestor(exp.DataType) is None:
            text = n.this
            # a raw string (BigQuery r'...') prints as the plain literal with the same text
            kind = "Literal" if isinstance(n, (exp.Literal, exp.RawString)) else type(n).__name__
            shape.append((kind, str(text)))
    return shape


def _shown(text: str) -> str:
    """Contract text as one short, printable token for a message."""
    return ascii(text[:64])


def _refuse(reason: str, fix: str) -> ExpressionRefused:
    return ExpressionRefused(reason, fix)


_FIX_CONDITION = (
    "Write one condition over this expose's columns, for example "
    "`end_date >= start_date`, using only built-in functions"
)


def guard_expression(
    expression: Any, *, dialect: str, declared: Collection[Any]
) -> GuardedExpression:
    """The accepted form of ``expression``, or :class:`ExpressionRefused` saying why not.

    ``dialect`` is ``execute_quality_checks``' dialect name; ``declared`` holds the column names
    of the expose's ``contract.schema``.
    """
    read = SQLGLOT_DIALECTS.get(dialect)
    if read is None:
        raise _refuse(
            f"contract.quality[] expressions are not run on {dialect}",
            "Run them on local DuckDB, BigQuery or Databricks",
        )
    if not isinstance(expression, str) or not expression.strip():
        raise _refuse(
            "the rule has no expression text, so there is no condition to check", _FIX_CONDITION
        )
    text = expression.strip()
    if len(text) > MAX_EXPRESSION_CHARS:
        raise _refuse(
            f"the expression is {len(text)} characters long (the limit is "
            f"{MAX_EXPRESSION_CHARS})",
            "Split it into several rules, or move the logic into a derived column",
        )
    if "${" in text and read == "databricks":
        raise _refuse(
            "the expression holds ${...}, which Databricks replaces with a session setting or "
            "an environment value before it parses the text",
            "Remove the ${...} from the expression",
        )
    if _QUERY_FORM.match(text):
        raise _refuse(
            "the expression is a whole query, and a query is never run",
            "Write the condition alone, for example `amount > 0`, not `SELECT ... WHERE ...`",
        )

    from sqlglot import exp
    from sqlglot.dialects.dialect import Dialect
    from sqlglot.errors import SqlglotError

    from ._row_filters import RowFilterError, parse_predicate

    # The engine's own tokenizer: a BigQuery `#` starts a comment there and is nothing in DuckDB.
    try:
        tokens = Dialect.get_or_raise(read).tokenize(text)
    except (SqlglotError, RecursionError):
        tokens = []
    if any(token.comments for token in tokens):
        raise _refuse("the expression holds a comment", "Remove the comment from the expression")
    # The pattern operators mean a full match on some engines and a partial one on others, and
    # the tree prints them as one function: refuse them so what runs is what the author meant.
    if any(token.token_type.name in _PATTERN_TOKENS for token in tokens):
        raise _refuse(
            "the expression uses a pattern operator (~, !~ or SIMILAR TO), which the engines "
            "read differently",
            "Write the test as regexp_matches(...), REGEXP_CONTAINS(...) or RLIKE",
        )

    # A type name written as a quoted identifier (CAST(a AS "x y")) is never a plain type.
    for before, after in zip(tokens, tokens[1:], strict=False):
        if before.token_type.name == "ALIAS" or before.text.upper() == "AS":
            if after.token_type.name == "IDENTIFIER":
                raise _refuse(
                    "the expression casts to a quoted type name",
                    "Cast to a plain type: INT, BIGINT, DECIMAL(p, s), DOUBLE, VARCHAR, BOOLEAN, "
                    "DATE, TIMESTAMP",
                )

    # An INTERVAL literal is a whole number with an optional unit: sqlglot reads a longer text
    # into a plain interval, which would run something the author did not write.
    for before, after in zip(tokens, tokens[1:], strict=False):
        if (
            before.token_type.name == "INTERVAL"
            and after.token_type.name == "STRING"
            and not _INTERVAL_TEXT.match(after.text)
        ):
            raise _refuse(
                "the expression holds an INTERVAL literal that is not a number with a unit",
                "Write the interval as INTERVAL 30 DAY or INTERVAL '30' DAY",
            )

    at = "the expression"
    try:
        tree = parse_predicate(text, at, dialect=read)
    except RowFilterError as exc:
        raise _refuse(str(exc).replace(f"{at}.where", at), _FIX_CONDITION) from None

    known = {str(name).casefold() for name in declared if isinstance(name, str)}
    allowed = _common_classes() + _extra_classes(read)
    anonymous = _ANONYMOUS_BUILTINS.get(read, frozenset())

    def walk(predicate: Any) -> Tuple[List[str], List[str]]:
        """Refuse what a condition over this table's columns never holds; answer the columns and
        functions it reads."""
        if any(node.comments for node in predicate.walk()):
            raise _refuse(
                "the expression holds a comment", "Remove the comment from the expression"
            )
        for node_type, what in _refused_nodes():
            if predicate.find(node_type) is not None:
                raise _refuse(f"the expression holds {what}", _FIX_CONDITION)

        _check_types_and_units(predicate)

        columns: List[str] = []
        for column in predicate.find_all(exp.Column):
            if column.table or column.args.get("db") or column.args.get("catalog"):
                raise _refuse(
                    f"the expression names a qualified column ({_shown(column.sql(dialect=read))})",
                    "Name the column alone, as exposes[].contract.schema declares it",
                )
            if column.name.casefold() not in known:
                shown = ", ".join(sorted(known)[:10]) or "none declared"
                raise _refuse(
                    f"the expression reads column {_shown(column.name)}, which "
                    "exposes[].contract.schema does not declare",
                    f"Declare the column in contract.schema, or name one of: {shown}",
                )
            columns.append(column.name)

        functions: List[str] = []
        for func in predicate.find_all(exp.Func):
            if isinstance(func, exp.Anonymous):
                name = str(func.name)
                if name.casefold() not in anonymous:
                    raise _refuse(
                        f"the expression calls {_shown(name)}, which is not a built-in "
                        f"function this check allows on {ENGINE_NAMES[dialect]}",
                        "Use built-in functions only (no user-defined, qualified, system or "
                        "remote functions)",
                    )
                functions.append(name.upper())
                continue
            if not isinstance(func, allowed):
                raise _refuse(
                    f"the expression calls {type(func).sql_names()[0]}, which is not a built-in "
                    f"function this check allows on {ENGINE_NAMES[dialect]}",
                    "Use built-in functions only (no user-defined, qualified, system or "
                    "remote functions)",
                )
            if not isinstance(func, exp.Connector):
                functions.append(type(func).sql_names()[0])
        return columns, functions

    predicate = tree.args["where"].this
    columns, functions = walk(predicate)
    try:
        printed = predicate.sql(dialect=read, identify=True)
        if "${" in printed and read == "databricks":
            raise _refuse(
                "the expression holds ${...} in a name, which Databricks substitutes before parsing",
                "Rename the column, or remove the ${...}",
            )
        # What runs is the printed text, so it is guarded again as the engine will read it: the tree
        # must parse back, pass every check above, and print to the same text. A node that prints
        # more than it held (a quoted unit or type name written out bare) fails here, closed.
        try:
            again = parse_predicate(printed, at, dialect=read)
        except RowFilterError:
            raise _refuse(
                "the expression does not read the same once printed for the engine",
                "Write the condition with plain names, literals, operators and built-in functions",
            ) from None
        reread = again.args["where"].this
        walk(reread)
        if (
            reread.sql(dialect=read, identify=True) != printed
            or _shape(reread) != _shape(predicate)
            or any(token.comments for token in Dialect.get_or_raise(read).tokenize(printed))
        ):
            raise _refuse(
                "the expression does not read the same once printed for the engine",
                "Write the condition with plain names, literals, operators and built-in functions",
            )
    except (RecursionError, SqlglotError):
        raise _refuse(
            "the expression nests too deeply to be checked as the engine will read it",
            "Write the condition with fewer nested operators",
        ) from None
    return GuardedExpression(
        # Every identifier is quoted, so a column named like a function that takes no
        # parentheses (user, current_schema) is read as the column, never as the call.
        sql=printed,
        columns=tuple(dict.fromkeys(columns)),
        functions=tuple(dict.fromkeys(functions)),
    )


def counts_sql(table_ref: str, guarded: GuardedExpression) -> str:
    """One scan: the rows, and the rows where ``(<expression>) IS NOT TRUE`` (NULL included).

    ``guarded.sql`` was printed from the parsed tree and ``table_ref`` was built by the provider
    from validated identifiers, so neither carries text the guard did not read.
    """
    return (
        f"SELECT COUNT(*), SUM(CASE WHEN ({guarded.sql}) IS NOT TRUE THEN 1 ELSE 0 END) "
        f"FROM {table_ref}"
    )


# -- gathering -------------------------------------------------------------------------------


def quality_rules_of(expose: Any) -> List[Dict[str, Any]]:
    """``exposes[].contract.quality[]`` as rules of ``type: expression`` for
    ``execute_quality_checks``, in declared order. The rule's id is its ``rule``
    (``quality[<n>]`` when it has none); an entry that is not a mapping stays in the list so it
    is reported, never skipped."""
    contract = expose.get("contract") if isinstance(expose, dict) else None
    entries = contract.get("quality") if isinstance(contract, dict) else None
    if not isinstance(entries, list):
        return []
    rules: List[Dict[str, Any]] = []
    for index, entry in enumerate(entries):
        entry = entry if isinstance(entry, dict) else {}
        rule_id = entry.get("rule")
        severity = entry.get("severity")
        rules.append(
            {
                "id": rule_id if isinstance(rule_id, str) and rule_id else f"quality[{index}]",
                "type": "expression",
                "selector": "",
                "expression": entry.get("expression"),
                "severity": severity if isinstance(severity, str) and severity else "error",
            }
        )
    return rules


# -- running ---------------------------------------------------------------------------------


def _hint(guarded: GuardedExpression) -> str:
    parts = []
    if guarded.functions:
        parts.append(f"it calls {', '.join(guarded.functions)}")
    if guarded.columns:
        parts.append(f"it reads {', '.join(guarded.columns)}")
    return (
        ("Check that " + " and ".join(parts) + " exist and fit their column types.")
        if parts
        else ""
    )


def check_expression(
    rule: Dict[str, Any],
    table_ref: str,
    execute_fn: Callable[[str], Any],
    dialect: str,
    columns: Any = None,
) -> Any:
    """Run one ``type: expression`` rule and answer a ``QualityCheckResult``."""
    rule_id = str(rule.get("id") or "unnamed")
    severity = str(rule.get("severity") or "error")
    engine = ENGINE_NAMES.get(dialect, dialect)

    def not_executed(message: str, expected: str) -> Any:
        return QualityCheckResult(
            rule_id=rule_id,
            rule_type="expression",
            selector="",
            passed=False,
            severity=severity,
            message=message,
            expected=expected,
            actual="not executed",
        )

    declared = [c.get("name") for c in columns or [] if isinstance(c, dict)]
    try:
        guarded = guard_expression(rule.get("expression"), dialect=dialect, declared=declared)
    except (RecursionError, ValueError) as exc:
        if isinstance(exc, ExpressionRefused):
            return not_executed(
                f"Rule '{rule_id}' was not executed: {exc.reason}. {exc.fix}.",
                "a condition over this expose's columns that every row satisfies",
            )
        return not_executed(
            f"Rule '{rule_id}' was not executed: the expression could not be checked "
            f"({type(exc).__name__}).",
            "a condition over this expose's columns that every row satisfies",
        )
    except ExpressionRefused as exc:
        return not_executed(
            f"Rule '{rule_id}' was not executed: {exc.reason}. {exc.fix}.",
            "a condition over this expose's columns that every row satisfies",
        )
    try:
        rows = execute_fn(counts_sql(table_ref, guarded))
    except Exception as exc:  # noqa: BLE001 - reported by class, never by the engine's text
        return not_executed(
            engine_failure(rule_id, engine, exc, _hint(guarded)),
            "a condition the engine can evaluate on every row",
        )
    try:
        total, failing = rows[0][0], rows[0][1]
        total, failing = int(total or 0), int(failing or 0)
    except (IndexError, TypeError, ValueError):
        return not_executed(
            f"Rule '{rule_id}' was not executed: the {engine} engine returned a count this "
            "check cannot read.",
            "a row count and a failing-row count",
        )
    passed = failing == 0
    return QualityCheckResult(
        rule_id=rule_id,
        rule_type="expression",
        selector="",
        passed=passed,
        severity=severity,
        message=(
            f"Rule '{rule_id}' holds on all {total} row(s)"
            if passed
            else f"Rule '{rule_id}': {failing} of {total} row(s) do not satisfy the "
            "expression (a NULL result counts as a failure)"
        ),
        expected="every row satisfies the expression",
        actual=f"{failing} of {total} row(s) fail",
    )


def with_duckdb_timeout(
    connection: Any, run: Callable[[str], Any], seconds: float = DUCKDB_TIMEOUT_SECONDS
) -> Callable[[str], Any]:
    """``run`` with a stop: a statement still running after ``seconds`` is interrupted and
    raises :class:`QueryTimeout`."""

    def timed(sql: str) -> Any:
        fired = threading.Event()

        def stop() -> None:
            fired.set()
            connection.interrupt()

        timer = threading.Timer(seconds, stop)
        timer.daemon = True
        timer.start()
        try:
            return run(sql)
        except Exception:
            if fired.is_set():
                raise QueryTimeout(seconds) from None
            raise
        finally:
            timer.cancel()

    return timed


__all__ = [
    "DUCKDB_MEMORY_LIMIT",
    "ExpressionRefused",
    "GuardedExpression",
    "MAX_BYTES_BILLED",
    "STATEMENT_TIMEOUT_SECONDS",
    "check_expression",
    "counts_sql",
    "guard_expression",
    "quality_rules_of",
    "with_duckdb_timeout",
]
