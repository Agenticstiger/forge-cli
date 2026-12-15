# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the engine oracles share: the query that runs one vector case on an engine, the
column types it casts the case's values to, and how an engine's value is compared.

A case is one row of the expose's model, cast to each column's type, left-joined with one row
(or none) of each relationship's target, so a path through a missing row reads NULL. Each
engine says how it writes a row (``table``: a subquery and its parameters) and its type names.
"""

from __future__ import annotations

import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from fluid_build.fluid_sql._types import Model
from fluid_build.providers._sql_safety import quote_identifier_for

#: ``table(model, row)``: a subquery of one row (``row``) or of none (``row`` is None), and
#: the parameters it binds.
Table = Callable[[Model, Optional[Dict[str, Any]]], Tuple[str, List[Any]]]


def sql_type(model: Model, name: str, names: Mapping[str, str]) -> str:
    """The engine type of column ``name``. ``names`` gives the engine's ``float``, ``decimal``
    (formatted with ``width`` and ``scale``), ``integer``, ``number`` (no precision, a scale)
    and ``string``, ``bool``, ``date``, ``timestamp`` and ``timestamptz``."""
    column = model.columns[name]
    if column.type is None:
        return names["string"]
    kind = column.type.type.kind
    if kind == "number":
        if column.type.is_float:
            return names["float"]
        if column.type.precision is not None:
            # 38 digits at most, its scale at most its width (decimal(1000, 1000) is clamped);
            # the vectors' values fit the clamp.
            width = min(column.type.precision, 38)
            return names["decimal"].format(width=width, scale=min(column.type.type.scale, width))
        return names["integer"] if column.type.type.scale == 0 else names["number"]
    return names[kind]


def query(
    models: Mapping[str, Model],
    vector: Mapping[str, Any],
    case: Mapping[str, Any],
    rendered: str,
    table: Table,
    dialect: str,
) -> Tuple[str, List[Any]]:
    """The query that computes ``rendered`` for ``case``, and its parameters."""
    model = models[vector["model"]]
    base, params = table(model, case.get("row") or {})
    sql = f"SELECT {rendered} AS result FROM {base} AS {quote_identifier_for(dialect, 't')}"
    links = case.get("links") or {}
    for link_name, link in sorted(model.links.items()):
        if link.target is None:
            continue
        joined, more = table(link.target, links.get(link_name))
        sql += f" LEFT JOIN {joined} AS {quote_identifier_for(dialect, link_name)} ON TRUE"
        params += more
    return sql, params


def engine_value(value: Any) -> Any:
    """An engine's value as the evaluator holds it: numbers as exact fractions."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, Decimal)):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(Decimal(repr(value)))
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value
    raise TypeError(f"unexpected engine value {value!r}")


__all__ = ["Table", "engine_value", "query", "sql_type"]
