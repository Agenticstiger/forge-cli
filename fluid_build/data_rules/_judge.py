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
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fluid_build import fluid_sql as fs

from ._compile import EXECUTABLE, Band, Rule, _literal, _Refused, compile_rules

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
    empty = " AND ".join(compare("0", band.value, False))
    shared = " AND ".join(compare(f"100 * {violating}", band.value, True))
    return f"(({covered} = 0 AND {empty}) OR ({covered} > 0 AND {shared}))"


def _keys(rules: List[Rule]) -> List[str]:
    """One verdict key per rule, all distinct: the rule's id, ``"<expose>:<id>"`` when its id
    repeats, and ``"#<n>"`` appended (in compile order) when a key still collides, so no
    verdict overwrites another."""
    taken: Dict[str, int] = {}
    for rule in rules:
        taken[rule.id] = taken.get(rule.id, 0) + 1
    wanted = [r.id if taken[r.id] == 1 else f"{r.expose}:{r.id}" for r in rules]
    counts: Dict[str, int] = {}
    for key in wanted:
        counts[key] = counts.get(key, 0) + 1
    keys: List[str] = []
    used = set(k for k in wanted if counts[k] == 1)
    seen: Dict[str, int] = {}
    for key in wanted:
        if counts[key] == 1:
            keys.append(key)
            continue
        n = seen.get(key, 0)
        while True:
            n += 1
            candidate = f"{key}#{n}"
            if candidate not in used:
                break
        seen[key] = n
        used.add(candidate)
        keys.append(candidate)
    return keys


def _plan(rule: Rule) -> str:
    """The query that returns ``covered``, ``violating`` and 1 when they meet the band."""
    dialect, band, counts_of = rule.dialect, rule.band, rule.counts
    assert dialect is not None and band is not None and counts_of is not None

    def q(name: str) -> str:
        """A name (a column, a table, an alias) quoted for the rule's engine."""
        return fs.sql_name(dialect, name)

    try:
        holds = holds_sql(dialect, band)
    except _Refused as why:
        raise ValueError(f"rule {rule.id!r} on {rule.expose!r}: its band {why}") from None
    try:
        counts = counts_of(q)
    except ValueError as why:
        raise ValueError(f"rule {rule.id!r} on {rule.expose!r}: {why}") from None
    return (
        f"SELECT {q('covered')}, {q('violating')}, "
        f"CASE WHEN {holds} THEN 1 ELSE 0 END "
        f"FROM ({counts}) AS {q('fluid_counts')}"
    )


def judge_rules(
    connection: Any, contract: Mapping[str, Any], dialect: Optional[str] = None
) -> Dict[str, Dict[str, Any]]:
    """Run each executable rule of ``contract`` on ``connection``.

    ``connection`` is a DB-API connection (``cursor()`` and ``execute``/``fetchall``); forge
    imports no driver for it. One cursor serves every rule and is closed at the end; a
    connection with no ``cursor`` (one that executes itself) is used as is and left open.
    Each expose is read as a table of the same name. Returns
    ``{rule id: {"covered": int, "violating": int, "holds": bool}}`` in compile order, for
    every rule that is executable, has SQL and a band; ``holds`` is the band's predicate
    evaluated by the engine on the two counts. A column rule's id (``code.identifierFormat``)
    repeats per expose: its key is ``"<expose>:<id>"`` when two rules share an id, and
    ``"#<n>"`` is appended to a key that still collides, so every judged rule keeps its own
    verdict.

    Every query is written before the first one runs: a band with no exact SQL (a value that
    is not a finite number, ``mustBeBetween`` without two bounds) raises :class:`ValueError`
    naming the rule, and nothing has run.

    ``dialect`` renders every rule for one engine; without it each rule is written in its
    expose's platform dialect (:func:`compile_rules`), so the connection must speak that
    dialect.
    """
    rules: List[Rule] = compile_rules(contract, dialect=dialect)
    planned: List[Tuple[str, str]] = []
    keys = _keys(rules)
    for index, rule in enumerate(rules):
        if rule.status != EXECUTABLE or rule.counts is None or rule.dialect is None:
            continue
        if rule.band is None:
            continue  # declared, and no operator bounds it: nothing to judge
        planned.append((keys[index], _plan(rule)))
    verdicts: Dict[str, Dict[str, Any]] = {}
    if not planned:
        return verdicts
    make = getattr(connection, "cursor", None)
    cursor = make() if callable(make) else connection
    close = getattr(cursor, "close", None) if cursor is not connection else None
    try:
        for key, sql in planned:
            cursor.execute(sql)
            # One aggregate row; read whole, so no driver keeps a result open (DuckDB 2.0
            # holds its connection busy while a result is read partway).
            rows = cursor.fetchall()
            if len(rows) != 1 or len(rows[0]) != 3:
                raise ValueError(f"rule {key!r}: the counts query returned {len(rows)} rows")
            covered, violating, holding = rows[0]
            verdicts[key] = {
                "covered": int(covered),
                "violating": int(violating),
                "holds": bool(holding),
            }
    except BaseException:
        if callable(close):
            with contextlib.suppress(Exception):
                close()  # the query's error is the one the caller needs
        raise
    if callable(close):
        close()
    return verdicts
