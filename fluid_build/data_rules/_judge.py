# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The verdict: does a rule's data meet its band?

:func:`holds_sql` writes the predicate over a rule's ``covered`` and ``violating`` counts that
holds when they meet its band, compared exactly (RFC-data-rules.md section 1.4). dbt runs it as
a generic test (:mod:`fluid_build.data_rules._dbt`), and :func:`judge_rules` runs it on a
connection the caller holds.

Standard library only. This module never imports a database driver, reads no file, no
environment variable and no network: the caller opens the connection and owns what it may
read. The shape follows the PEP 249 cursor (``cursor``, ``execute``, ``fetchall``), as data
quality tools that take a caller's connection do (soda-core's programmatic scan).
"""

from __future__ import annotations

import contextlib
import numbers
from collections.abc import Sized
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build import fluid_sql as fs

from . import _compile
from ._compile import (
    CODE_INFORMATIONAL,
    CODE_NO_DIALECT,
    CODE_REFUSED,
    CODE_UNSUPPORTED,
    EXECUTABLE,
    Band,
    Rule,
    _literal,
    _Refused,
    compile_rules,
)

#: Why :func:`judge_rules` did not judge a rule (the ``"skipped"`` value of its entry).
#: Two or more rules share one key, so none of them is judged.
DUPLICATE_ID = "duplicate-id"
#: The validator refuses the declaration.
REFUSED_BY_VALIDATOR = CODE_REFUSED
#: The expose's binding has no FLUID SQL/1 dialect: what :func:`compile_rules` gives a rule
#: when it is called without a ``dialect``. :func:`judge_rules` always has one, so it skips
#: no rule with this code.
NO_DIALECT = CODE_NO_DIALECT
#: Declared, with no operator to bound it: there is no band to judge.
INFORMATIONAL = CODE_INFORMATIONAL
#: Any other rule with no SQL (a dependency naming no columns, an entry with no form).
UNSUPPORTED = CODE_UNSUPPORTED
#: ``table_of`` names no table for an expose the rule reads.
NO_TABLE = "no-table"
#: The engine failed the rule's query (only with ``skip_on_error``); the entry's ``"error"`` is
#: the exception's class name, never its text.
ENGINE_ERROR = "engine-error"
SKIP_CODES = (DUPLICATE_ID, REFUSED_BY_VALIDATOR, NO_DIALECT, INFORMATIONAL, UNSUPPORTED)

_OPERATORS = {
    "mustBe": "=",
    "mustBeLessThan": "<",
    "mustBeLessOrEqualTo": "<=",
    "mustBeGreaterThan": ">",
    "mustBeGreaterOrEqualTo": ">=",
}


def holds_sql(dialect: str, band: Band) -> str:
    """The predicate over ``covered`` and ``violating`` that holds when they meet ``band``,
    compared exactly (RFC 1.4)."""
    q = lambda name: fs.sql_name(dialect, name)  # noqa: E731
    covered, violating = q("covered"), q("violating")

    def number(value: Any) -> str:
        return fs.number_literal(dialect, _literal(value))

    def compare(left: str, value: Any, scaled: bool) -> List[str]:
        def side(v: Any) -> str:
            return f"{number(v)} * {covered}" if scaled else number(v)

        if band.operator == "mustBeBetween":
            if not isinstance(value, list) or len(value) != 2:
                raise _Refused("mustBeBetween takes [lo, hi]")
            return [f"{left} >= {side(value[0])}", f"{left} <= {side(value[1])}"]
        op = _OPERATORS.get(band.operator)
        if op is None:
            raise _Refused(f"{band.operator} is not a band operator")
        return [f"{left} {op} {side(value)}"]

    if band.unit != "percent":
        return " AND ".join(compare(violating, band.value, False))
    empty = "TRUE" if band.vacuous else " AND ".join(compare("0", band.value, False))
    shared = " AND ".join(compare(f"100 * {violating}", band.value, True))
    return f"(({covered} = 0 AND {empty}) OR ({covered} > 0 AND {shared}))"


class _NoTable(ValueError):
    """``table_of`` has no table for an expose a rule reads."""


def rule_keys(rules: List[Rule]) -> List[str]:
    """The key :func:`judge_rules` gives each of ``rules`` (see its docstring), in the same
    order, for a caller that holds the compiled rules and reads the verdicts by key."""
    return _keys(rules)


def _keys(rules: List[Rule]) -> List[str]:
    """One key per rule, computed over every compiled rule: the rule's id when no other rule
    has it, ``"<expose>:<id>"`` when the id repeats, and ``"<expose>:<id>"`` too for an id
    that spells another rule's key. Rules that still share a key (the same id twice in one
    expose) share it here too; :func:`judge_rules` gives that key one skipped entry and
    judges none of them."""
    taken: Dict[str, int] = {}
    for rule in rules:
        taken[rule.id] = taken.get(rule.id, 0) + 1
    key_of = {(r.expose, r.id): r.id if taken[r.id] == 1 else f"{r.expose}:{r.id}" for r in rules}
    while True:  # each id escalates at most once, so this ends
        owners: Dict[str, int] = {}
        for key in key_of.values():
            owners[key] = owners.get(key, 0) + 1
        clash = [pair for pair, key in key_of.items() if owners[key] > 1 and key == pair[1]]
        if not clash:
            return [key_of[(r.expose, r.id)] for r in rules]
        for expose, rule_id in clash:
            key_of[(expose, rule_id)] = f"{expose}:{rule_id}"


def _skip_code(rule: Rule) -> Optional[str]:
    """Why ``rule`` cannot be judged, or None when it can."""
    if rule.status == _compile.INFORMATIONAL:
        return INFORMATIONAL
    if rule.status == EXECUTABLE and rule.counts is not None and rule.dialect is not None:
        return INFORMATIONAL if rule.band is None else None
    if rule.code in SKIP_CODES:
        return rule.code
    return NO_DIALECT if rule.dialect is None and rule.status == EXECUTABLE else UNSUPPORTED


def _skipped(code: str) -> Dict[str, Any]:
    return {"covered": None, "violating": None, "holds": None, "skipped": code}


_TEXT_HOLDS = {"0": False, "false": False, "1": True, "true": True}


def _holds(key: str, value: Any) -> bool:
    """The engine's verdict as a bool: a bool, 0 or 1 (an integer, a float or a Decimal), or the
    text ``0``, ``1``, ``false`` or ``true`` (any case, spaces around it ignored). Anything
    else, NULL included, is refused naming the rule."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        meant = _TEXT_HOLDS.get(value.strip().lower())
        if meant is not None:
            return meant
    elif isinstance(value, numbers.Integral):
        if int(value) in (0, 1):
            return bool(int(value))
    elif isinstance(value, (float, Decimal)):
        with contextlib.suppress(ArithmeticError):  # a signalling NaN does not compare
            if value in (0, 1):
                return bool(value)
    raise ValueError(f"rule {key!r}: the holds value is not 0, 1, true or false")


def _count(key: str, name: str, value: Any) -> int:
    """A count as an int: an int, or a float, Decimal or numeric text that is a whole number."""
    try:
        if value is None or isinstance(value, bool):
            raise ValueError
        number = Decimal(value) if isinstance(value, float) else Decimal(str(value).strip())
        if not number.is_finite() or number != number.to_integral_value() or number < 0:
            raise ValueError
        return int(number)
    except (ValueError, ArithmeticError):
        raise ValueError(f"rule {key!r}: the {name} count is not a whole number of rows") from None


def _read(key: str, rows: Any) -> Dict[str, Any]:
    """The one row of the counts query as a verdict, or a ValueError naming the rule."""
    if isinstance(rows, (str, bytes, Mapping)) or not isinstance(rows, Sized):
        raise ValueError(f"rule {key!r}: the counts query returned no sequence of rows")
    if len(rows) != 1:
        raise ValueError(f"rule {key!r}: the counts query returned {len(rows)} rows, not one")
    try:
        row = rows[0]
    except (TypeError, LookupError):
        raise ValueError(f"rule {key!r}: the counts query returned no sequence of rows") from None
    if isinstance(row, (str, bytes, Mapping)) or not hasattr(row, "__len__"):
        raise ValueError(f"rule {key!r}: the counts query returned a row that is not a sequence")
    if len(row) != 3:
        raise ValueError(
            f"rule {key!r}: the counts query returned a row of {len(row)} values, expected 3 "
            "(covered, violating, holds)"
        )
    covered, violating, holding = row
    return {
        "covered": _count(key, "covered", covered),
        "violating": _count(key, "violating", violating),
        "holds": _holds(key, holding),
    }


def _plan(rule: Rule, table_of: Optional[Mapping[str, str]] = None) -> str:
    """The query that returns ``covered``, ``violating`` and 1 when they meet the band."""
    dialect, band, counts_of = rule.dialect, rule.band, rule.counts
    assert dialect is not None and band is not None and counts_of is not None

    def q(name: str) -> str:
        """A name (a column, a table, an alias) quoted for the rule's engine."""
        return fs.sql_name(dialect, name)

    def table(name: str) -> str:
        """An expose as the table the caller says holds it: ``table_of`` answers a complete,
        already quoted table reference, and an expose it does not list has none."""
        if table_of is None:
            return q(name)
        if name not in table_of:
            raise _NoTable(name)
        return table_of[name]

    try:
        holds = holds_sql(dialect, band)
    except _Refused as why:
        raise ValueError(f"rule {rule.id!r} on {rule.expose!r}: its band {why}") from None
    try:
        counts = counts_of(table)
    except _NoTable:
        raise
    except ValueError as why:
        raise ValueError(f"rule {rule.id!r} on {rule.expose!r}: {why}") from None
    return (
        f"SELECT {q('covered')}, {q('violating')}, "
        f"CASE WHEN {holds} THEN 1 ELSE 0 END "
        f"FROM ({counts}) AS {q('fluid_counts')}"
    )


def _triage(
    rules: List[Rule],
    table_of: Optional[Mapping[str, str]] = None,
    skip_on_error: bool = False,
) -> Tuple[Dict[str, Optional[Dict[str, Any]]], List[Tuple[str, str]]]:
    """Every rule's entry in compile order, ``None`` for one to judge, and the queries for
    those: each written before any runs, so a band with no exact SQL refuses up front."""
    keys = _keys(rules)
    shared: Dict[str, int] = {}
    for key in keys:
        shared[key] = shared.get(key, 0) + 1
    verdicts: Dict[str, Optional[Dict[str, Any]]] = {}
    planned: List[Tuple[str, str]] = []
    for key, rule in zip(keys, rules, strict=True):
        if key in verdicts:
            continue
        code = DUPLICATE_ID if shared[key] > 1 else _skip_code(rule)
        if code is not None:
            verdicts[key] = _skipped(code)
            continue
        try:
            sql = _plan(rule, table_of)
        except _NoTable:
            verdicts[key] = _skipped(NO_TABLE)
            continue
        except ValueError:
            if not skip_on_error:
                raise
            verdicts[key] = _skipped(UNSUPPORTED)  # one rule with no exact SQL, not the run
            continue
        verdicts[key] = None  # judged below, in this place
        planned.append((key, sql))
    return verdicts, planned


def _require_methods(cursor: Any, close: Any) -> None:
    """:class:`TypeError` naming the methods ``cursor`` lacks, before any query; a cursor opened
    here is closed first."""
    lacking = [
        name for name in ("execute", "fetchall") if not callable(getattr(cursor, name, None))
    ]
    if not lacking:
        return
    if callable(close):
        with contextlib.suppress(Exception):
            close()
    raise TypeError(
        "judge_rules needs a connection that has cursor(), or that itself has execute() "
        f"and fetchall(); this one has no {' and no '.join(lacking)}. No query was run."
    )


def judge_rules(
    connection: Any,
    contract: Mapping[str, Any],
    *,
    dialect: str,
    table_of: Optional[Mapping[str, str]] = None,
    skip_on_error: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """Run each rule of ``contract`` that can be judged on ``connection``, and answer for all.

    ``connection`` is a DB-API connection (``cursor()`` and ``execute``/``fetchall``); forge
    imports no driver for it. One that has neither ``cursor()`` nor both ``execute()`` and
    ``fetchall()`` is a :class:`TypeError` naming what it lacks, raised before any query. The
    engine must have every function the compiled rules call: stdlib ``sqlite3`` has no
    ``regexp_matches``, which a rule with a pattern (an identifier format, a regex) calls, so a
    caller on ``sqlite3`` registers one or gets an engine error on that rule. One cursor serves every rule and is closed at the end; a
    connection with no ``cursor`` (one that executes itself) is used as is and left open.
    Each expose is read as a table named by its ``exposeId``. ``dialect`` is required and
    renders every rule for the one engine the connection speaks, whatever each expose's own
    binding says: a rule written in another engine's quoting could carry contract text past
    that engine's string escapes, so no rule is written in any other dialect than this one.
    Pass the dialect of the connection, and treat a contract you did not write as untrusted.

    ``table_of`` maps an ``exposeId`` to the complete table reference that holds it on this
    connection (a project-qualified BigQuery table, a Unity Catalog table, a view the caller made).
    The caller quotes each reference with its engine's own identifier rules; nothing in it is
    quoted here. A rule that reads an expose ``table_of`` does not list is skipped as
    ``no-table`` and no query runs for it. Without ``table_of``, each expose is the table
    its ``exposeId`` names.

    With ``skip_on_error`` an engine that fails a rule's query (an unreadable table, a refused
    statement) gives that rule a skipped entry, ``"skipped": "engine-error"`` with the error's
    class name under ``"error"`` (never its text), and the next rule runs; by default the
    exception is raised.

    Returns one entry per rule :func:`compile_rules` returns, in compile order. A judged rule
    is ``{"covered": int, "violating": int, "holds": bool}`` (``holds`` is the band's
    predicate evaluated by the engine on the two counts) and has no ``"skipped"`` key. A rule
    that cannot be judged is ``{"covered": None, "violating": None, "holds": None,
    "skipped": <code>}``, so ``all(v["holds"] for v in result.values())`` is false whenever
    a rule was skipped. The codes are ``duplicate-id``,
    ``refused-by-validator`` (the validator refuses the declaration), ``informational``
    (declared with no operator to bound it) and ``unsupported`` (any other rule with no SQL,
    such as a dependency naming no columns); ``no-dialect`` is not one of them. Every rule is
    judged in the one ``dialect`` given, on the one connection, so an expose bound to another
    platform is read as a table of that connection and is not skipped. A contract below
    ``fluidVersion`` 0.7.7, or with no rules, compiles to no rules and returns ``{}``; that is
    the only empty result.

    Keys: a rule's own id when no other rule in the contract has it; ``"<expose>:<id>"`` when
    another rule has the same id, and also for an id that spells another rule's key. When
    rules still share a key (the same id twice in one expose) the key has one entry, skipped
    as ``duplicate-id``, and none of them is judged. Keys are computed over every compiled
    rule, judged or not.

    Every query is written before the first one runs: a band with no exact SQL (a value that
    is not a finite number, ``mustBeBetween`` without two bounds) raises :class:`ValueError`
    naming the rule, and nothing has run; so does a ``dialect`` that is not one of
    ``fluid_sql.DIALECTS`` (checked first, even for a contract with no rules) and an
    ``exposeId`` the engine cannot name. Calling without ``dialect`` is a :class:`TypeError`. A malformed result row (NULL or non-whole counts,
    a row of the wrong width, a verdict other than a bool, 0, 1 or the text ``0``, ``1``,
    ``false``, ``true``) raises :class:`ValueError` naming the rule.
    """
    if not isinstance(dialect, str) or dialect not in fs.DIALECTS:
        raise ValueError("judge_rules needs a dialect that is one of fluid_sql.DIALECTS")
    verdicts, planned = _triage(compile_rules(contract, dialect=dialect), table_of, skip_on_error)
    if not planned:
        return {k: v for k, v in verdicts.items() if v is not None}
    make = getattr(connection, "cursor", None)
    cursor = make() if callable(make) else connection
    close = getattr(cursor, "close", None) if cursor is not connection else None
    _require_methods(cursor, close)
    try:
        for key, sql in planned:
            try:
                cursor.execute(sql)
                # One aggregate row; read whole, so no driver keeps a result open (DuckDB 2.0
                # holds its connection busy while a result is read partway).
                verdicts[key] = _read(key, cursor.fetchall())
            except Exception as exc:  # noqa: BLE001 - kept by class when asked, else re-raised
                if not skip_on_error:
                    raise
                verdicts[key] = {**_skipped(ENGINE_ERROR), "error": type(exc).__name__}
    except BaseException:
        if callable(close):
            with contextlib.suppress(Exception):
                close()  # the query's error is the one the caller needs
        raise
    if callable(close):
        close()
    return {k: v for k, v in verdicts.items() if v is not None}
