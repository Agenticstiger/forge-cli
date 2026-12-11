# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Render a checked FLUID SQL/1 tree as SQL for one engine (``RFC-data-rules.md`` §2.8).

SQL is printed from the tree, never from the raw text: every name goes through
:func:`~fluid_build.providers._sql_safety.quote_identifier_for` and every string
literal through :func:`~fluid_build.providers._sql_safety.quote_string_literal_for`,
so a text cannot carry a second statement, a comment or a subquery into SQL.

:data:`DIALECTS` are the engines rendered: ``duckdb``, ``snowflake``, ``bigquery``,
``databricks``, ``postgres`` and ``athena`` (Athena's queries run on Trino). The
rendering is exact where FLUID SQL/1 and the engine agree:

- every comparison, ``IN`` and ``BETWEEN`` is wrapped in ``COALESCE(p, FALSE)``,
  and a bool column, ``CASE`` or ``COALESCE`` where a predicate is expected in
  ``COALESCE(e, FALSE)``, so ``NOT``, ``AND`` and ``OR`` only ever see TRUE or
  FALSE (SQL's ``x NOT BETWEEN a AND b`` is ``x < a OR x > b`` in three-valued
  logic too, so the wrapper is exact for it);
- the operands of a comparison, ``IN``, ``BETWEEN`` and ``IS [NOT] DISTINCT FROM``, and the
  branches of a ``CASE`` or ``COALESCE``, are cast to one exact decimal of the largest scale a
  value of them can hold (:meth:`_Renderer.effective_scale`), which is the static scale
  except for ``ROUND``: ``ROUND(x, 38)`` is of scale 38 and holds the digits ``x`` holds, and
  a cast to scale 38 would leave it no room for an integer digit;
- ``a / b`` is ``CAST(a AS <exact type>) / NULLIF(b, 0)``, so ``x / 0`` is NULL;
- ``ROUND(x, s)`` is the engine's ``ROUND`` on a fixed-point value, which rounds ties
  away from zero; ``'HALF_TO_EVEN'`` is Snowflake's own mode, Databricks' ``bround``,
  and elsewhere the ``CASE`` form of §2.8 in fixed point;
- ``DAYS_BETWEEN`` is each engine's day difference; ``MONTHS_BETWEEN`` and
  ``YEARS_BETWEEN`` are DuckDB's ``date_sub`` (whole units) and elsewhere the
  ``EXTRACT`` form of §2.8, never an engine's ``DATEDIFF`` (unit boundaries crossed);
- ``ADD_DAYS``, ``ADD_MONTHS`` and ``ADD_YEARS`` are the engine's date plus a count of
  days, months or years, which clamps to a shorter month's last day (Snowflake's own
  ``ADD_MONTHS`` keeps month ends, so it is ``DATEADD``). The count is first made NULL when
  the result would leave 0001-01-01..9999-12-31 (an inner ``CASE`` that only selects), so
  the engine never adds a count that overflows, even when it evaluates ``CASE`` branches
  eagerly or the count is far beyond its integer type;
- a string compared with ``<``, ``<=``, ``>`` or ``>=`` gets ``COLLATE "C"`` on
  PostgreSQL, so text orders by code point as in the other engines.

Two constructs are exact in FLUID SQL/1 and approximate in the engines: a ``/``,
and arithmetic on a float column (:attr:`~fluid_build.fluid_sql.Checked.approximate`).

``column_sql(relationship, name)`` returns the SQL of a column reference: the
caller owns the aliases of the expose's row and of each relationship's target
(left-joined, so a path through a missing row reads NULL).

**Bounded output.** Some forms repeat an operand (the ``CASE`` form of half-to-even
names its value five times, the ``EXTRACT`` form of a month difference each date
eight times), so a deep text could print exponentially much SQL. Each node is
rendered once and its text reused, and a rendering longer than
:data:`MAX_RENDERED_CHARS` raises :class:`RenderTooLarge` instead.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Set, Tuple

from fluid_build.providers._sql_safety import quote_identifier_for, quote_string_literal_for

from . import _nodes as n
from ._checker import Checked
from ._types import NUMBER, STRING, SqlType

ColumnSql = Callable[[Optional[str], str], str]

#: The engines :func:`render_sql` writes SQL for.
DIALECTS = ("duckdb", "snowflake", "bigquery", "databricks", "postgres", "athena")

#: The longest SQL one rendering may print (a contract's text is at most 4,096 code points).
MAX_RENDERED_CHARS = 1_000_000

_PREDICATES = (n.Compare, n.In, n.Between, n.IsNull, n.DistinctFrom, n.Not, n.And, n.Or)
_ORDERING = frozenset({"<", "<=", ">", ">="})


class RenderTooLarge(ValueError):
    """The SQL of a text would be longer than :data:`MAX_RENDERED_CHARS`."""


def sql_name(dialect: str, name: str) -> str:
    """``name`` as a quoted identifier of ``dialect``."""
    return quote_identifier_for(dialect, name)


def sql_literal(dialect: str, value: str, *, single_token: bool = False) -> str:
    """``value`` as a string literal of ``dialect``. ``single_token`` for a place that takes
    exactly one literal, such as a typed literal (``DATE '...'``): see
    :func:`~fluid_build.providers._sql_safety.quote_string_literal_for`."""
    return quote_string_literal_for(dialect, value, single_token=single_token)


def exact_number_type(dialect: str, scale: Optional[int]) -> str:
    """The engine's exact decimal type with ``scale`` digits of scale, or its double when
    ``scale`` is ``None`` (unbounded: approximate in the engine either way)."""
    if scale is None:
        # PostgreSQL's NUMERIC without a typmod is exact and unbounded, and round(x, s),
        # mod and trunc take no double precision there.
        return {"bigquery": "FLOAT64", "postgres": "NUMERIC"}.get(dialect, "DOUBLE")
    if dialect == "bigquery":
        # BigQuery refuses a parameterized type in a CAST ("Parameterized types are not
        # allowed in CAST expressions"); the bare BIGNUMERIC holds scale 38.
        return "BIGNUMERIC"
    scale = min(max(scale, 0), 38)
    name = {"snowflake": "NUMBER", "postgres": "NUMERIC"}.get(dialect, "DECIMAL")
    return f"{name}(38, {scale})"


def exact_number_cast(dialect: str, sql: str, scale: Optional[int]) -> str:
    """``sql`` cast to the exact decimal of ``scale`` digits, or to the double when ``scale``
    is ``None``. Every engine but BigQuery rounds a double to the scale in a ``CAST``; a bare
    BIGNUMERIC cast there keeps the double's binary expansion (``0.29`` becomes
    ``0.28999999999999998...``), so BigQuery rounds explicitly. ``ROUND`` there rounds half
    away from zero, as BigQuery's other functions do, so the two agree on an exact tie; a
    double just off a tie, such as ``2.675``, casts to 2.68 on DuckDB and rounds to 2.67 here."""
    if scale is not None and dialect == "bigquery":
        return (
            f"ROUND(CAST({sql} AS {exact_number_type(dialect, scale)}), {min(max(scale, 0), 38)})"
        )
    return f"CAST({sql} AS {exact_number_type(dialect, scale)})"


def number_literal(dialect: str, text: str) -> str:
    """An exact number literal: BigQuery reads ``1.15`` as FLOAT64, which turns NUMERIC
    arithmetic binary, so a fraction is ``BIGNUMERIC '1.15'`` there."""
    if dialect == "bigquery" and "." in text:
        return f"BIGNUMERIC {sql_literal(dialect, text)}"
    return text


def as_of_columns(start: str, partition: str) -> Tuple[str, str]:
    """The two window columns an as-of join reads beside a versioned table's rows, as SQL:
    the start of the entity's next version, and how many versions of the entity start on this
    version's start. ``start`` and ``partition`` (the natural key) are quoted references."""
    return (
        f"LEAD({start}) OVER (PARTITION BY {partition} ORDER BY {start})",
        f"COUNT(*) OVER (PARTITION BY {partition}, {start})",
    )


def fresh_name(base: str, taken: Set[str]) -> str:
    """``base``, with ``_`` added until it differs, case folded, from every name in ``taken``
    (BigQuery and Snowflake fold unquoted names, so ``n`` and ``N`` would collide there); the
    name is then added to ``taken`` folded."""
    name = base
    while name.casefold() in taken:
        name += "_"
    taken.add(name.casefold())
    return name


def _is_open(end: str, open_end: Optional[str]) -> str:
    return f"{end} IS NULL" if open_end is None else f"{end} = {open_end}"


def as_of_nonempty(
    start: str, end: str, open_end: Optional[str] = None, closed: bool = False
) -> str:
    """The ``WHERE`` of the versions an as-of join reads: those that can be valid on some date,
    an open one (``end IS NULL``, or ``end = <open_end>``) or one whose interval is not empty
    (``start < end``, or ``start <= end`` when ``closed``). A version that is never valid
    would otherwise count as a version starting on its start, or as the next start, in
    :func:`as_of_columns`, and hide the real version. Every argument is quoted SQL."""
    return f"({_is_open(end, open_end)} OR {start} {'<=' if closed else '<'} {end})"


def as_of_condition(
    date: str,
    start: str,
    end: str,
    following: str,
    matches: str,
    open_end: Optional[str] = None,
    closed: bool = False,
) -> str:
    """The part of an as-of join's ``ON`` after the key equality (RFC-versioned-relationships
    §2.2): the version is valid on ``date`` (``start <= date``, and the end not yet reached:
    ``date < end``, or ``date <= end`` when ``closed``; an open version, ``end IS NULL`` or
    ``end = <open_end>``, never ends), and it is the one version of the entity that starts last
    on or before ``date`` where no other starts with it (``matches``, ``following`` from
    :func:`as_of_columns`). So a row reaches at most one version, and on versions that never
    overlap, the one valid on its date. Every argument is quoted SQL."""
    is_open = _is_open(end, open_end)
    return (
        f"{matches} = 1 AND {start} <= {date} "
        f"AND ({following} IS NULL OR {date} < {following}) "
        f"AND ({is_open} OR {date} {'<=' if closed else '<'} {end})"
    )


def column_reader(dialect: str, alias: str = "t") -> ColumnSql:
    """A ``column_sql`` that reads the expose's columns from ``alias`` and each
    relationship's target from an alias named like the relationship."""

    def column(relationship: Optional[str], name: str) -> str:
        return f"{sql_name(dialect, relationship or alias)}.{sql_name(dialect, name)}"

    return column


def duckdb_column(alias: str = "t") -> ColumnSql:
    """:func:`column_reader` for DuckDB."""
    return column_reader("duckdb", alias)


def render_sql(
    node: n.Node,
    checked: Checked,
    column_sql: ColumnSql,
    dialect: str,
    predicate: bool = False,
) -> str:
    """The SQL of ``node`` for ``dialect``; with ``predicate``, an expression that is never
    NULL. Raises :class:`ValueError` for a dialect not in :data:`DIALECTS`."""
    if dialect not in DIALECTS:
        raise ValueError(f"FLUID SQL/1 renders no SQL for dialect {dialect!r}")
    renderer = _Renderer(dialect, checked, column_sql)
    return renderer.truth(node) if predicate else renderer.value(node)


def render_duckdb(
    node: n.Node, checked: Checked, column_sql: ColumnSql, predicate: bool = False
) -> str:
    """The DuckDB SQL of ``node``; with ``predicate``, an expression that is never NULL."""
    return render_sql(node, checked, column_sql, "duckdb", predicate)


class _Renderer:
    def __init__(self, dialect: str, checked: Checked, column_sql: ColumnSql) -> None:
        self.dialect = dialect
        self.types = checked.types
        self.column_sql = column_sql
        self.done: Dict[Tuple[str, int], str] = {}
        self.scales: Dict[int, Optional[int]] = {}
        #: DuckDB's ``date_sub`` counts whole months and years; elsewhere the EXTRACT form.
        self.whole_units = dialect == "duckdb"

    # -- bounded, memoised entry points ------------------------------------------------

    def truth(self, node: n.Node) -> str:
        """``node`` where a predicate is expected: TRUE or FALSE, never NULL."""
        return self._once(("truth", id(node)), lambda: self._truth(node))

    def value(self, node: n.Node) -> str:
        return self._once(("value", id(node)), lambda: self._value(node))

    def _once(self, key: Tuple[str, int], build: Callable[[], str]) -> str:
        done = self.done.get(key)
        if done is None:
            done = build()
            if len(done) > MAX_RENDERED_CHARS:
                raise RenderTooLarge(
                    f"the SQL of this text would be longer than {MAX_RENDERED_CHARS:,} characters"
                )
            self.done[key] = done
        return done

    # -- predicates ------------------------------------------------------------------

    def _truth(self, node: n.Node) -> str:
        if isinstance(node, (n.Compare, n.In, n.Between)):
            return f"COALESCE({self.comparison(node)}, FALSE)"
        if isinstance(node, (n.IsNull, n.DistinctFrom)):
            return self.comparison(node)
        if isinstance(node, n.Not):
            return f"(NOT {self.truth(node.operand)})"
        if isinstance(node, (n.And, n.Or)):
            word = "AND" if isinstance(node, n.And) else "OR"
            return f"({self.truth(node.left)} {word} {self.truth(node.right)})"
        if isinstance(node, n.Bool):
            return "TRUE" if node.value else "FALSE"
        if isinstance(node, n.Null):
            return "FALSE"
        return f"COALESCE({self.value(node)}, FALSE)"

    def comparison(self, node: n.Node) -> str:
        if isinstance(node, n.Compare):
            left, right = self.common(node.left, node.right)
            if node.op in _ORDERING:
                left = self.collate(node.left, left)
            return f"({left} {node.op} {right})"
        if isinstance(node, n.In):
            left, *items = self.common(node.left, *node.items)
            keyword = "NOT IN" if node.negated else "IN"
            return f"({left} {keyword} ({', '.join(items)}))"
        if isinstance(node, n.Between):
            keyword = "NOT BETWEEN" if node.negated else "BETWEEN"
            left, low, high = self.common(node.left, node.low, node.high)
            return f"({self.collate(node.left, left)} {keyword} {low} AND {high})"
        if isinstance(node, n.IsNull):
            return f"({self.value(node.operand)} IS {'NOT ' if node.negated else ''}NULL)"
        assert isinstance(node, n.DistinctFrom)
        middle = "IS NOT DISTINCT FROM" if node.negated else "IS DISTINCT FROM"
        left, right = self.common(node.left, node.right)
        return f"({left} {middle} {right})"

    def collate(self, node: n.Node, sql: str) -> str:
        """PostgreSQL orders text by its database collation; ``COLLATE "C"`` orders it by
        code point, as Snowflake, BigQuery, Databricks, Trino and DuckDB do."""
        own = self.types.get(id(node))
        if self.dialect == "postgres" and own is not None and own.kind == STRING:
            return f'({sql} COLLATE "C")'
        return sql

    def common(self, *nodes: n.Node) -> List[str]:
        """The SQL of ``nodes``, numbers cast to one exact type.

        DuckDB unifies two DECIMALs by keeping both integer parts and the larger scale,
        and when that needs more than 38 digits it drops scale silently:
        ``COALESCE(a, b)`` of a ``DECIMAL(38,2)`` and a ``DECIMAL(38,4)`` is
        ``DECIMAL(38,2)``. An explicit ``DECIMAL(38, s)`` keeps every digit of scale,
        and a value too wide for it raises instead of comparing wrong. Every engine
        gets the same cast, so no engine's own unification rule is relied on. The scale
        is the largest one a value can hold (:meth:`effective_scale`), never the static
        scale of a ``ROUND`` to many places, which no value needs.
        """
        types = [self.types.get(id(node)) for node in nodes]
        numbers = [
            node for node, t in zip(nodes, types, strict=True) if t is not None and t.kind == NUMBER
        ]
        if not numbers:
            return [self.value(node) for node in nodes]
        scale = self.number_scale(numbers)
        return [
            (
                exact_number_cast(self.dialect, self.value(node), scale)
                if t is None or t.kind == NUMBER
                else self.value(node)
            )
            for node, t in zip(nodes, types, strict=True)
        ]

    def number_scale(self, nodes: List[n.Node]) -> Optional[int]:
        """The largest effective scale of ``nodes``, or ``None`` (the double) when one of them
        is unbounded (approximate in the engine either way)."""
        scales = [self.effective_scale(node) for node in nodes]
        if any(scale is None for scale in scales):
            return None
        return max(scale or 0 for scale in scales)

    def effective_scale(self, node: n.Node) -> Optional[int]:
        """The most digits after the point a value of the number ``node`` can hold, or ``None``
        when it has no bound (a float, a quotient, and anything computed over one).

        It is the static scale (§2.4) except under ``ROUND(x, s)``, whose static scale is ``s``
        however few digits ``x`` holds: ``ROUND(x, 38)`` holds the digits of ``x`` and no more,
        so it is of effective scale ``x``'s. A cast to this scale keeps every digit of every
        value, and leaves the integer digits that a cast to the static scale would take away.
        It never exceeds the static scale, and is unbounded exactly when that is."""
        key = id(node)
        if key not in self.scales:
            self.scales[key] = self._effective_scale(node)
        return self.scales[key]

    def _effective_scale(self, node: n.Node) -> Optional[int]:
        own = self.types.get(id(node))
        if own is None or own.kind != NUMBER or own.scale is None:
            return None
        held: Optional[int] = own.scale
        if isinstance(node, n.Round):
            arg = self.effective_scale(node.arg)
            held = node.scale if arg is None else min(node.scale, arg)
        elif isinstance(node, n.Neg):
            held = self.effective_scale(node.operand)
        elif isinstance(node, (n.Arith, n.Case, n.Coalesce)):
            parts = [
                self.effective_scale(operand)
                for operand in self.number_operands(node)
                if self.types.get(id(operand)) is not None
            ]
            if parts and None not in parts:
                known = [part for part in parts if part is not None]
                held = sum(known) if isinstance(node, n.Arith) and node.op == "*" else max(known)
        return None if held is None else min(held, own.scale)

    @staticmethod
    def number_operands(node: n.Node) -> List[n.Node]:
        """The nodes whose values ``node`` (an arithmetic, a ``CASE`` or a ``COALESCE``) holds."""
        if isinstance(node, n.Arith):
            return [node.left, node.right]
        if isinstance(node, n.Case):
            values = [then for _when, then in node.whens]
            return values + ([node.else_] if node.else_ is not None else [])
        assert isinstance(node, n.Coalesce)
        return list(node.args)

    # -- values ----------------------------------------------------------------------

    def _value(self, node: n.Node) -> str:  # noqa: C901 - one branch per construct
        if isinstance(node, _PREDICATES):
            return self.truth(node)
        if isinstance(node, n.Number):
            return number_literal(self.dialect, node.text)
        if isinstance(node, n.String):
            return sql_literal(self.dialect, node.value)
        if isinstance(node, n.Bool):
            return "TRUE" if node.value else "FALSE"
        if isinstance(node, n.Null):
            return "NULL"
        if isinstance(node, n.Date):
            return f"DATE {sql_literal(self.dialect, node.text, single_token=True)}"
        if isinstance(node, n.Column):
            return self.column_sql(node.relationship, node.name)
        if isinstance(node, n.Neg):
            return f"(-{self.value(node.operand)})"
        if isinstance(node, n.Arith):
            if node.op == "/":
                scale = self.exact_scale(node.left)
                dividend = exact_number_cast(self.dialect, self.value(node.left), scale)
                return f"({dividend} / NULLIF({self.value(node.right)}, 0))"
            return f"({self.value(node.left)} {node.op} {self.value(node.right)})"
        if isinstance(node, n.Case):
            values = [then for _when, then in node.whens]
            if node.else_ is not None:
                values.append(node.else_)
            rendered = self.branches(node, values)
            parts = ["CASE"]
            for (when, _then), sql in zip(node.whens, rendered, strict=False):
                parts.append(f"WHEN {self.truth(when)} THEN {sql}")
            if node.else_ is not None:
                parts.append(f"ELSE {rendered[-1]}")
            parts.append("END")
            return "(" + " ".join(parts) + ")"
        if isinstance(node, n.Coalesce):
            return "COALESCE(" + ", ".join(self.branches(node, list(node.args))) + ")"
        if isinstance(node, n.Round):
            return self.round(node)
        if isinstance(node, n.DateDiff):
            return self.date_diff(node)
        if isinstance(node, n.DateAdd):
            return self.date_add(node)
        if isinstance(node, n.DateOf):
            # All six engines cast a timestamp without a zone to its stored calendar date.
            return f"CAST({self.value(node.arg)} AS DATE)"
        raise TypeError(f"not a FLUID SQL/1 node: {node!r}")  # pragma: no cover

    def branches(self, node: n.Node, values: List[n.Node]) -> List[str]:
        """The value branches of a CASE or COALESCE, numbers cast to the node's own type
        (see :meth:`common`: an engine would otherwise unify them and may drop scale)."""
        own = self.types.get(id(node))
        if own is None or own.kind != NUMBER:
            return [self.value(value) for value in values]
        scale = self.number_scale([node])
        return [exact_number_cast(self.dialect, self.value(value), scale) for value in values]

    def exact_scale(self, node: n.Node) -> Optional[int]:
        """The scale of the engine's exact type for a dividend: a decimal of its scale, or
        ``None`` (the double) when its scale is unbounded (it is a float or a quotient
        already). An engine's quotient scale depends on its dividend's, so the dividend keeps
        up to 18 places of its static scale even where its value holds fewer (20 integer
        digits remain)."""
        sql_type = self.types.get(id(node))
        held = self.effective_scale(node)
        if sql_type is None or sql_type.kind != NUMBER or held is None:
            return None
        assert sql_type.scale is not None  # held is not None, so the static scale is bounded
        scale = max(held, min(sql_type.scale, 18))
        if self.dialect == "athena":
            scale = max(scale, 18)  # Trino divides at the larger operand scale
        return scale

    def round(self, node: n.Round) -> str:
        value = self.value(node.arg)
        arg = self.types.get(id(node.arg))
        if self.dialect == "postgres" and (arg is None or arg.scale is None):
            # PostgreSQL has no round(double precision, integer): a float rounds in NUMERIC.
            value = f"CAST({value} AS NUMERIC)"
        exact = arg is not None and arg.scale is not None and arg.scale <= node.scale
        if node.mode == n.DEFAULT_ROUND_MODE or exact:
            # The two modes differ only on a tie, and no digit is cut when the places
            # cover the value's scale: the CASE form's * 10^s could then only overflow.
            return f"ROUND({value}, {node.scale})"
        if self.dialect == "snowflake":
            return f"ROUND({value}, {node.scale}, 'HALF_TO_EVEN')"
        if self.dialect == "databricks":
            return f"bround({value}, {node.scale})"
        # Half to even in fixed point: y = x * 10^s, then back by * 10^-s (an exact
        # literal, so the engine stays in DECIMAL instead of dividing in DOUBLE).
        up = "1" + "0" * node.scale
        down = "1" if node.scale == 0 else "0." + "0" * (node.scale - 1) + "1"
        half, down = number_literal(self.dialect, "0.5"), number_literal(self.dialect, down)
        y = f"({value} * {up})"
        trunc = f"{'truncate' if self.dialect == 'athena' else 'TRUNC'}({y})"
        even = f"({trunc} % 2)" if self.dialect == "duckdb" else f"MOD({trunc}, 2)"
        return (
            f"((CASE WHEN ABS({y} - {trunc}) = {half} THEN {trunc} + "
            f"(CASE WHEN {even} = 0 THEN 0 ELSE SIGN({y}) END) "
            f"ELSE ROUND({y}) END) * {down})"
        )

    # -- date differences --------------------------------------------------------------

    def days(self, a: str, b: str) -> str:
        """The whole days from ``a`` to ``b`` (both rendered dates)."""
        return {
            "duckdb": f"date_sub('day', {a}, {b})",
            "snowflake": f"DATEDIFF(day, {a}, {b})",
            "bigquery": f"DATE_DIFF({b}, {a}, DAY)",
            "databricks": f"datediff({b}, {a})",
            "postgres": f"({b} - {a})",
            "athena": f"date_diff('day', {a}, {b})",
        }[self.dialect]

    def date_diff(self, node: n.DateDiff) -> str:
        a, b = self.value(node.from_), self.value(node.to)
        if node.unit == "day":
            return self.days(a, b)
        if self.whole_units:
            return f"date_sub('{node.unit}', {a}, {b})"
        months = self.whole_months
        if node.unit == "month":
            return f"(CASE WHEN {b} >= {a} THEN {months(a, b)} ELSE -{months(b, a)} END)"
        return (
            f"(CASE WHEN {b} >= {a} THEN {self.div12(months(a, b))} "
            f"ELSE -{self.div12(months(b, a))} END)"
        )

    def whole_months(self, a: str, b: str) -> str:
        """The whole months from ``a`` to ``b`` when ``b`` is on or after ``a`` (§2.8)."""

        def part(unit: str, x: str) -> str:
            return f"EXTRACT({unit} FROM {x})"

        return (
            f"(12 * ({part('YEAR', b)} - {part('YEAR', a)}) "
            f"+ ({part('MONTH', b)} - {part('MONTH', a)}) "
            f"- (CASE WHEN {part('DAY', a)} > {part('DAY', b)} AND {b} < {self.last_day(b)} "
            "THEN 1 ELSE 0 END))"
        )

    def last_day(self, x: str) -> str:
        if self.dialect == "postgres":
            return f"CAST(DATE_TRUNC('month', {x}) + INTERVAL '1 month' - INTERVAL '1 day' AS DATE)"
        if self.dialect == "athena":
            return f"last_day_of_month({x})"
        return f"LAST_DAY({x})"

    def div12(self, months: str) -> str:
        """``months`` (never negative here) divided by 12, rounded toward zero, as an integer."""
        return {
            "snowflake": f"TRUNC({months} / 12)",
            "bigquery": f"DIV({months}, 12)",
            "databricks": f"({months} div 12)",
            "postgres": f"DIV({months}, 12)",
            "athena": f"({months} / 12)",
        }[self.dialect]

    # -- date additions ----------------------------------------------------------------

    def date_add(self, node: n.DateAdd) -> str:
        d, k = self.value(node.date), self.value(node.count)
        guard = self.in_range(node.unit, d, k)
        # Trino adds a BIGINT, and coerces no DECIMAL count (a decimal(10,0) column) to one.
        cast = {"bigquery": "INT64", "databricks": "INT", "athena": "BIGINT"}.get(
            self.dialect, "INTEGER"
        )
        whole = f"CAST({guard} AS {cast})"
        unit = node.unit
        if self.dialect == "duckdb":
            if unit == "day":
                return f"({d} + {whole})"
            return f"CAST({d} + to_{unit}s({whole}) AS DATE)"
        if self.dialect == "postgres":
            if unit == "day":
                return f"({d} + {whole})"
            return f"CAST({d} + {whole} * INTERVAL '1 {unit}' AS DATE)"
        if self.dialect == "snowflake":
            return f"DATEADD({unit}, {guard}, {d})"
        if self.dialect == "bigquery":
            return f"DATE_ADD({d}, INTERVAL {whole} {unit.upper()})"
        if self.dialect == "databricks":
            if unit == "day":
                return f"date_add({d}, {whole})"
            return f"add_months({d}, {whole}{' * 12' if unit == 'year' else ''})"
        if unit == "day":  # athena (Trino)
            return f"date_add('day', {whole}, {d})"
        return f"({d} + {whole} * INTERVAL '1' {unit.upper()})"

    def in_range(self, unit: str, d: str, k: str) -> str:
        """``k``, or NULL when ``d`` moved by ``k`` units leaves 0001-01-01..9999-12-31.

        Each bound is compared with ``k`` alone, never with a sum: ``k`` may be far beyond
        any integer type, and a sum would overflow before the comparison."""
        year = f"EXTRACT(YEAR FROM {d})"
        if unit == "day":
            low = self.days(d, self.date_literal("0001-01-01"))
            high = self.days(d, self.date_literal("9999-12-31"))
        elif unit == "month":
            index = f"({year} * 12 + EXTRACT(MONTH FROM {d}) - 1)"
            low, high = f"(12 - {index})", f"(119999 - {index})"
        else:
            low, high = f"(1 - {year})", f"(9999 - {year})"
        return f"(CASE WHEN {k} BETWEEN {low} AND {high} THEN {k} END)"

    def date_literal(self, text: str) -> str:
        return f"DATE {sql_literal(self.dialect, text, single_token=True)}"
