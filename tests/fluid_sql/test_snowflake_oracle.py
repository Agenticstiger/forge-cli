# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Snowflake computes the date moves FLUID SQL/1 specifies (RFC-data-rules.md §2.8).

``ADD_DAYS``, ``ADD_MONTHS`` and ``ADD_YEARS`` clamp to a shorter month's last day, and are
NULL when the result would leave 0001-01-01..9999-12-31. Snowflake's own ``ADD_MONTHS`` keeps
a month end instead (2023-02-28 plus one month is 2023-03-31 there, and 2023-03-28 here), so
the rendering is ``DATEADD`` behind a range guard. DuckDB checks every vector on each change
(``test_duckdb_oracle.py``); this file runs every accepted vector that moves a date on a real
Snowflake account, through the rendering ``render_sql(..., "snowflake")`` produces, the way
the DuckDB oracle runs them: one row per case, its values cast to the column's type.

Live and opt-in (``tests/_infrastructure/live_snowflake.py``): it skips unless
``FLUID_IAC_LIVE_SNOWFLAKE=1`` and a Snowflake credential are set. It creates nothing; each
query only selects.
"""

from __future__ import annotations

import datetime
import re
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, Iterator, List, Optional

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql._render import column_reader, sql_literal
from fluid_build.fluid_sql._types import Model
from fluid_build.fluid_sql._vectors import build_models, decode, load_vectors
from fluid_build.providers._sql_safety import quote_identifier_for
from tests._infrastructure import live_snowflake

pytestmark = [pytest.mark.integration, pytest.mark.snowflake]

DOCUMENT = load_vectors()
MODELS = build_models(DOCUMENT)
_DATE_MOVE = re.compile(r"\bADD_(?:DAYS|MONTHS|YEARS)\b")
CASES = [
    v
    for v in DOCUMENT["vectors"]
    if _DATE_MOVE.search(v["text"]) and v["expect"]["verdict"] == "accepted" and v["expect"]["eval"]
]


def _sql_type(model: Model, name: str) -> str:
    column = model.columns[name]
    if column.type is None:
        return "VARCHAR"
    kind = column.type.type.kind
    if kind == "number":
        if column.type.is_float:
            return "FLOAT"
        if column.type.precision is not None:
            width = min(column.type.precision, 38)
            return f"NUMBER({width}, {min(column.type.type.scale, width)})"
        return "NUMBER(38, 0)" if column.type.type.scale == 0 else "NUMBER(38, 10)"
    return {
        "bool": "BOOLEAN",
        "string": "VARCHAR",
        "date": "DATE",
        "timestamp": "TIMESTAMP_NTZ",
        "timestamptz": "TIMESTAMP_TZ",
    }[kind]


def _value_sql(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return sql_literal("snowflake", str(value))


def _table(model: Model, row: Optional[Dict[str, Any]]) -> str:
    """A subquery of one row (``row``), or of none (``row`` is None), with literal values."""
    selects = []
    for name in sorted(model.columns):
        value = None if row is None else row.get(name)
        selects.append(
            f"CAST({_value_sql(value)} AS {_sql_type(model, name)}) "
            f"AS {quote_identifier_for('snowflake', name)}"
        )
    where = " WHERE FALSE" if row is None else ""
    return f"(SELECT {', '.join(selects)}{where})"


def _query(vector: Dict[str, Any], case: Dict[str, Any], rendered: str) -> str:
    model = MODELS[vector["model"]]
    sql = (
        f"SELECT {rendered} AS result FROM {_table(model, case.get('row') or {})} "
        f"AS {quote_identifier_for('snowflake', 't')}"
    )
    links = case.get("links") or {}
    for link_name, link in sorted(model.links.items()):
        if link.target is None:
            continue
        joined = _table(link.target, links.get(link_name))
        sql += f" LEFT JOIN {joined} AS {quote_identifier_for('snowflake', link_name)} ON TRUE"
    return sql


def _from_snowflake(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, Decimal)):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(Decimal(repr(value)))
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value
    raise TypeError(f"unexpected Snowflake value {value!r}")


@pytest.fixture(scope="module")
def snowflake() -> Iterator[Any]:
    reason = live_snowflake.skip_reason()
    if reason:
        pytest.skip(reason)
    with live_snowflake.connection() as conn:
        yield conn


@pytest.mark.parametrize("vector", CASES, ids=[v["id"] for v in CASES])
def test_snowflake_computes_the_date_move(vector: Dict[str, Any], snowflake: Any) -> None:
    model = MODELS[vector["model"]]
    site = vector["site"]
    derive = model.columns[vector["derive"]] if vector.get("derive") else None
    tree = fs.parse(vector["text"])
    checked = fs.check(tree, model, site, derive)
    rendered = fs.render_sql(
        tree, checked, column_reader("snowflake", "t"), "snowflake", predicate=site == fs.PREDICATE
    )
    failures: List[str] = []
    for case in vector["expect"]["eval"]:
        rows = snowflake.execute(_query(vector, case, rendered))
        got = _from_snowflake(rows[0][0])
        expected = case["result"]
        want = expected if site == fs.PREDICATE else decode(expected, checked.type.kind)
        if got != want or isinstance(got, bool) != isinstance(want, bool):
            failures.append(f"{case}: Snowflake gave {got!r}, the vector says {want!r}")
    assert not failures, (vector["id"], rendered, failures)


def test_every_date_move_vector_is_in_the_run() -> None:
    """A guard against a filter that silently drops the vectors this file exists for."""
    units = {m.group(0) for v in CASES for m in _DATE_MOVE.finditer(v["text"])}
    assert units == {"ADD_DAYS", "ADD_MONTHS", "ADD_YEARS"}
    assert sum(len(v["expect"]["eval"]) for v in CASES) >= 60
