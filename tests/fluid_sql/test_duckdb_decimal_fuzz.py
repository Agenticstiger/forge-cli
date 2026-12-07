# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A differential test of the exact casts of a rendering (RFC-data-rules.md §2.8).

Random predicates over decimal columns of many scales (a ``ROUND`` to many places, sums,
products, ``COALESCE`` and ``CASE`` of them, compared, bounded, listed) are rendered for
DuckDB and run on random rows, and each verdict must be the exact evaluator's. DuckDB may
refuse a row (a cast or an arithmetic that does not fit 38 digits raises); it may never
answer differently. A cast that kept too few digits of scale would round a value and flip a
verdict, so the test is what holds ``_Renderer.effective_scale`` to never being too small.
"""

from __future__ import annotations

import random
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql._render import _Renderer, duckdb_column
from fluid_build.fluid_sql._types import Column, Model, column_type
from fluid_build.providers._sql_safety import quote_identifier_for

duckdb = pytest.importorskip("duckdb")

pytestmark = pytest.mark.unit

#: Every scale class: whole, money, fractions, and wide declared scales up to 38.
COLUMNS = {
    "i": "bigint",
    "s2": "decimal(18,2)",
    "s4": "decimal(12,4)",
    "s10": "decimal(20,10)",
    "s18": "decimal(38,18)",
    "s30": "decimal(38,30)",
    "s38": "decimal(38,38)",
    "flag": "boolean",
}
NUMBERS = [name for name in COLUMNS if name != "flag"]
#: How often each number column is read: the widest scales, which hold no value of 1 or more at
#: all (decimal(38,38)), would otherwise make most rows refusals.
WEIGHTS = {"i": 3, "s2": 3, "s4": 3, "s10": 3, "s18": 2, "s30": 1, "s38": 1}
PLACES = (0, 1, 2, 4, 10, 18, 30, 38)
COMPARISONS = ("=", "<>", "<", "<=", ">", ">=")
SEEDS = range(8)
EXPRESSIONS_PER_SEED = 60


def _number(rng: random.Random, depth: int) -> str:
    """A random number expression of at most ``depth`` levels."""
    if depth <= 0 or rng.random() < 0.25:
        if rng.random() < 0.7:
            return rng.choices(NUMBERS, [WEIGHTS[name] for name in NUMBERS])[0]
        whole = rng.choice(("0", "1", "7", "250", "9999"))
        places = rng.choice((0, 1, 2, 4, 10))
        return (
            whole
            if places == 0
            else f"{whole}.{''.join(rng.choice('0123456789') for _ in range(places))}"
        )
    kind = rng.choice(("round", "round", "sum", "product", "negation", "coalesce", "case"))
    if kind == "round":
        return f"ROUND({_number(rng, depth - 1)}, {rng.choice(PLACES)})"
    if kind == "sum":
        return f"({_number(rng, depth - 1)} {rng.choice('+-')} {_number(rng, depth - 1)})"
    if kind == "product":
        return f"({_number(rng, depth - 1)} * {_number(rng, depth - 1)})"
    if kind == "negation":
        return f"(-{_number(rng, depth - 1)})"
    if kind == "coalesce":
        return f"COALESCE({_number(rng, depth - 1)}, {_number(rng, depth - 1)})"
    return f"CASE WHEN flag THEN {_number(rng, depth - 1)} ELSE {_number(rng, depth - 1)} END"


#: A difference no cast that kept too few places could see: a verdict between a value and the
#: value moved by it flips when the cast rounds the move away.
TINY = ("0.000001", "0.00000000000001", "0.000000000000000000000001")


def _predicate(rng: random.Random) -> str:
    left, right = _number(rng, 3), _number(rng, 2)
    kind = rng.choice(("compare", "compare", "between", "in", "distinct", "near", "near"))
    if kind == "near":
        return f"{left} {rng.choice(COMPARISONS)} ({left} {rng.choice('+-')} {rng.choice(TINY)})"
    if kind == "compare":
        return f"{left} {rng.choice(COMPARISONS)} {right}"
    if kind == "between":
        return f"{left} BETWEEN {_number(rng, 1)} AND {_number(rng, 1)}"
    if kind == "in":
        items = ", ".join(rng.choice(("0", "1", "1.25", "250.5", "0.000001")) for _ in range(3))
        return f"{left} IN ({items})"
    return f"{left} IS {rng.choice(('', 'NOT '))}DISTINCT FROM {right}"


def _value(rng: random.Random, declared: str) -> Optional[str]:
    """A random value that fits the declared decimal: usually a few digits, sometimes all."""
    if rng.random() < 0.1:
        return None
    sized = declared.partition("(")[2].rstrip(")")
    precision, _, scale = sized.partition(",")
    if not sized:
        precision, scale = "18", "0"
    width, places = int(precision), int(scale or 0)
    whole_digits = rng.choice((0, 1, 2, 3, width - places)) if width > places else 0
    whole_digits = min(whole_digits, width - places)
    places_used = min(rng.choice((0, 1, 2, 3, places)), places)
    whole = "".join(rng.choice("0123456789") for _ in range(whole_digits)) or "0"
    fraction = "".join(rng.choice("0123456789") for _ in range(places_used))
    text = whole.lstrip("0") or "0"
    text += f".{fraction}" if fraction else ""
    return ("-" if rng.random() < 0.3 and set(text) - {"0", "."} else "") + text


def _cases() -> List[Tuple[str, Dict[str, Any]]]:
    cases = []
    for seed in SEEDS:
        rng = random.Random(20261206 + seed)
        for _ in range(EXPRESSIONS_PER_SEED):
            row = {
                name: (rng.random() < 0.5) if name == "flag" else _value(rng, declared)
                for name, declared in COLUMNS.items()
            }
            cases.append((_predicate(rng), row))
    return cases


CASES = _cases()
MODEL = Model("fuzz", {name: Column(name, t, column_type(t)) for name, t in COLUMNS.items()})


def _sql_type(declared: str) -> str:
    return {"bigint": "BIGINT", "boolean": "BOOLEAN"}.get(declared, declared.upper())


@pytest.fixture(scope="module")
def connection() -> Any:
    con = duckdb.connect()
    yield con
    con.close()


def _run(text: str, row: Dict[str, Any], connection: Any) -> Tuple[Any, Any]:
    """The exact verdict and DuckDB's, or ``"refused"`` where DuckDB raised on the row."""
    tree = fs.parse(text)
    checked = fs.check(tree, MODEL, fs.PREDICATE)
    rendered = fs.render_duckdb(tree, checked, duckdb_column("t"), predicate=True)
    names = sorted(COLUMNS)
    selects = ", ".join(
        f"CAST(? AS {_sql_type(COLUMNS[name])}) AS {quote_identifier_for('duckdb', name)}"
        for name in names
    )
    sql = f'SELECT {rendered} FROM (SELECT {selects}) AS "t"'
    exact_row = {
        name: (value if name == "flag" else None if value is None else Fraction(value))
        for name, value in row.items()
    }
    want = fs.evaluate(tree, exact_row, predicate=True)
    try:
        got = connection.execute(sql, [row[name] for name in names]).fetchone()[0]
    except (duckdb.ConversionException, duckdb.OutOfRangeException):
        return want, "refused"
    return want, got


def test_a_rendered_verdict_is_the_exact_one_or_the_engine_refuses_the_row(connection) -> None:
    refused: List[str] = []
    for text, row in CASES:
        want, got = _run(text, row, connection)
        if got == "refused":
            refused.append(text)
            continue
        assert got is want, (text, row)
    # The test is only worth its name when most rows are answered. A refusal is a row whose
    # arithmetic or cast does not fit 38 digits, and most of those read a column of scale 30
    # or 38, which holds almost no value of 1 or more.
    assert len(CASES) >= 400
    assert len(refused) <= len(CASES) * 0.4, f"{len(refused)} of {len(CASES)} rows refused"
    narrow = [text for text, _ in CASES if "s30" not in text and "s38" not in text]
    narrow_refused = [text for text in refused if "s30" not in text and "s38" not in text]
    assert len(narrow_refused) <= len(narrow) * 0.1, narrow_refused[:3]


def test_the_effective_scale_holds_every_digit_of_every_value() -> None:
    """The property the casts rest on, apart from any engine: a value of a number never has
    a digit after the point past its effective scale, so a cast to that scale rounds nothing."""
    names = sorted(COLUMNS)
    checked_values = 0
    for text, row in CASES:
        tree = fs.parse(text)
        checked = fs.check(tree, MODEL, fs.PREDICATE)
        renderer = _Renderer("duckdb", checked, duckdb_column("t"))
        exact_row = {
            name: (
                row[name] if name == "flag" else None if row[name] is None else Fraction(row[name])
            )
            for name in names
        }
        for node in fs.walk(tree):
            static = checked.types.get(id(node))
            held = (
                renderer.effective_scale(node)
                if static is not None and static.kind == "number"
                else None
            )
            if held is None:
                continue
            value = fs.evaluate(node, exact_row)
            if value is None:
                continue
            checked_values += 1
            assert (Fraction(value) * 10**held).denominator == 1, (text, node, value, held)
    assert checked_values >= 2000
