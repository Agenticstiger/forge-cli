# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""FLUID SQL/1: the expression language of a contract's rules about valid data.

``RFC-data-rules.md`` §2 defines it: a closed SQL expression subset, two-valued,
with exact numbers, in which ``check``, ``expr``, ``when`` and
``aggregate.filter`` are written (schema 0.7.7). ``fluid-sql-vectors.json``, next
to this module, is the conformance suite that forge-cli and flux-expr/2 both run.

- :func:`parse` reads a text into its tree, refusing anything the grammar does
  not derive (:class:`FluidSqlError` carries one of :data:`REASONS`).
- :func:`check` resolves its names against a :class:`Model` (one expose) and
  infers its type and static scale.
- :func:`evaluate` computes its value for a row, exactly.
- :func:`canonical` writes the canonical text; :func:`render_sql` the SQL an engine
  runs (§2.8; one of :data:`DIALECTS`, :func:`render_duckdb` for DuckDB), and
  :func:`render_cel` the CEL a Confluent data-contract rule runs (refusing what has
  no exact form).
- :func:`compile_rules` compiles a contract's rules about valid data into the SQL that
  counts each rule's covered and violating rows, and :func:`judge_rules` runs them on a
  DB-API connection the caller holds and says whether each rule's band holds.

Standard library only, and never imported by ``fluid --help``. The two rules functions
live in ``fluid_build.data_rules`` (private modules); the two names here import them on the call, so
importing the language alone does not load the rules compiler.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from ._canonical import canonical, quote_name, quote_string
from ._checker import (
    PREDICATE,
    VALUE,
    VERSIONED_REMEDY,
    Checked,
    check,
    check_derive_fit,
    check_derive_target,
    versioned_read,
    versioned_refusal,
)
from ._errors import REASONS, FluidSqlError
from ._evaluate import add_months, evaluate, months_between, round_fraction, years_between
from ._lexer import FUNCTIONS, KEYWORDS, MAX_CODE_POINTS, MAX_DEPTH, MAX_ROUND_PLACES
from ._nodes import Node, from_json, to_json, walk
from ._parser import parse
from ._render import (
    DIALECTS,
    MAX_RENDERED_CHARS,
    RenderTooLarge,
    as_of_columns,
    as_of_condition,
    as_of_nonempty,
    column_reader,
    exact_number_cast,
    exact_number_type,
    fresh_name,
    number_literal,
    render_duckdb,
    render_sql,
    sql_literal,
    sql_name,
)
from ._render_cel import CelUntranslatable, render_cel
from ._types import AS_OF, BY_ENTITY, Column, ColumnType, Link, Model, SqlType, column_type


def compile_rules(contract: Mapping[str, Any], dialect: Optional[str] = None) -> List[Any]:
    """Compile ``contract``'s rules about valid data into one ``Rule`` each, in contract order.

    ``contract`` is a contract mapping; a contract below ``fluidVersion`` 0.7.7, or with no
    rules, gives ``[]``. ``dialect`` (one of :data:`DIALECTS`) renders every rule for that
    engine and raises :class:`ValueError` for any other name; without it each rule is written
    in the dialect of its expose's platform, and each expose is read as a table named by its
    ``exposeId``, so the connection that runs the SQL must speak that dialect.

    A ``Rule`` (``fluid_build.data_rules._compile.Rule``, an immutable dataclass) carries ``id``,
    ``kind``, ``expose``, ``status`` (``executable``, ``informational`` or ``unsupported``),
    ``reason`` and ``code`` (why a rule has no SQL), ``severity``, ``band`` (operator, value,
    unit), ``column``, ``dialect`` and ``counts``, a function from a table renderer to the SQL
    that counts the rule's covered and violating rows. Every declared rule is returned, also
    one that has no SQL.

    The compiler is imported on the call, so importing this package does not load it.
    """
    from ..data_rules._compile import compile_rules as _compile_rules

    return _compile_rules(contract, dialect)


def judge_rules(
    connection: Any, contract: Mapping[str, Any], *, dialect: str
) -> Dict[str, Dict[str, Any]]:
    """Run ``contract``'s rules on ``connection`` and say whether each rule's band holds.

    ``connection`` is a DB-API connection (``cursor()`` with ``execute`` and ``fetchall``);
    forge imports no driver. ``dialect`` is required (a keyword argument) and names the one
    engine the connection speaks: every rule is written in it, whatever its expose's binding
    says, so contract text is only ever quoted for that engine. Each expose is read as a table named by
    its ``exposeId``. One cursor serves every rule and is closed at the end; a connection with
    no ``cursor`` (one that executes itself) is used as it is and left open.

    Returns one entry per rule :func:`compile_rules` returns, in compile order. A judged rule
    is ``{"covered": int, "violating": int, "holds": bool}``. A rule that cannot be judged is
    ``{"covered": None, "violating": None, "holds": None, "skipped": <code>}`` with a code of
    ``duplicate-id``, ``refused-by-validator``, ``informational`` or
    ``unsupported``, so ``all(v["holds"] for v in result.values())`` is false whenever
    anything was skipped. A contract below ``fluidVersion`` 0.7.7, or with no rules, returns
    ``{}``, the only empty result.

    A key is the rule's id when no other rule has it, and ``"<expose>:<id>"`` when another
    rule has the same id or when the id spells another rule's key. When the same id appears
    twice in one expose its key has one skipped entry (``duplicate-id``) and none of those
    rules is judged.

    Raises :class:`ValueError` before any query runs for a ``dialect`` that is not one of
    :data:`DIALECTS`, an ``exposeId`` the engine cannot name, and a band with no exact SQL
    (naming the rule), and :class:`ValueError` naming the rule for a malformed result row.

    The judge is imported on the call, so importing this package does not load it.
    """
    from ..data_rules._judge import judge_rules as _judge_rules

    return _judge_rules(connection, contract, dialect=dialect)


__all__ = [
    "compile_rules",
    "judge_rules",
    "as_of_columns",
    "as_of_condition",
    "as_of_nonempty",
    "fresh_name",
    "AS_OF",
    "BY_ENTITY",
    "VERSIONED_REMEDY",
    "versioned_read",
    "versioned_refusal",
    "DIALECTS",
    "MAX_RENDERED_CHARS",
    "RenderTooLarge",
    "column_reader",
    "exact_number_cast",
    "exact_number_type",
    "number_literal",
    "render_sql",
    "sql_literal",
    "sql_name",
    "FUNCTIONS",
    "KEYWORDS",
    "MAX_CODE_POINTS",
    "MAX_DEPTH",
    "MAX_ROUND_PLACES",
    "PREDICATE",
    "REASONS",
    "VALUE",
    "CelUntranslatable",
    "Checked",
    "Column",
    "ColumnType",
    "FluidSqlError",
    "Link",
    "Model",
    "Node",
    "SqlType",
    "add_months",
    "canonical",
    "check",
    "check_derive_fit",
    "check_derive_target",
    "column_type",
    "evaluate",
    "from_json",
    "months_between",
    "parse",
    "quote_name",
    "quote_string",
    "render_cel",
    "render_duckdb",
    "round_fraction",
    "to_json",
    "walk",
    "years_between",
]
