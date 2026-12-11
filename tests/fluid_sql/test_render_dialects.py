# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The six SQL renderings of FLUID SQL/1 (``RFC-data-rules.md`` §2.8).

``test_duckdb_oracle.py`` runs the DuckDB rendering against the vectors. This file
covers what that cannot reach, because the other five engines are not installed:

- every accepted vector renders in every dialect, as a value and as a predicate, and
  the SQL parses with sqlglot in that dialect (a syntax check, not a semantics one);
- the generic forms that DuckDB does not itself use (the ``EXTRACT`` month and year
  difference, whole months divided by 12) are forced on in DuckDB and compared with
  the exact evaluators over a grid of dates; so is the ``CASE`` form of half-to-even;
- a deep text prints bounded SQL (a form that repeats its operand never blows up);
- the per-dialect spellings: quoting, collation, exact types and day differences.
"""

from __future__ import annotations

import datetime
import sys
import time
from fractions import Fraction
from typing import Any, Dict, List, Optional, Tuple

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.fluid_sql._render import _Renderer
from fluid_build.fluid_sql._types import Column, Model, column_type
from fluid_build.fluid_sql._vectors import build_models, load_vectors

pytestmark = pytest.mark.unit

sqlglot = pytest.importorskip("sqlglot")

DOCUMENT = load_vectors()
MODELS = build_models(DOCUMENT)
ACCEPTED = [v for v in DOCUMENT["vectors"] if v["expect"]["verdict"] == "accepted"]

#: FLUID dialect name -> sqlglot dialect name. Athena's queries run on Trino, and sqlglot's own
#: "athena" dialect tokenizes a SELECT with Hive's backslash escapes (it fails on ``'C:\\'``, valid
#: in Trino), so Athena is read as "trino": a sqlglot gap, not ours.
SQLGLOT_DIALECT = {
    "duckdb": "duckdb",
    "snowflake": "snowflake",
    "bigquery": "bigquery",
    "databricks": "databricks",
    "postgres": "postgres",
    "athena": "trino",
}

#: Vector ids sqlglot cannot parse for one dialect, with why. Each one was checked by
#: hand: the SQL is valid in the engine, the gap is in sqlglot's grammar.
SQLGLOT_GAPS: Dict[Tuple[str, str], str] = {}


def model_of(columns: Dict[str, str]) -> Model:
    return Model("m", {name: Column(name, t, column_type(t)) for name, t in columns.items()})


def compile_text(text: str, columns: Dict[str, str], site: str = fs.VALUE) -> Tuple[Any, Any]:
    tree = fs.parse(text)
    return tree, fs.check(tree, model_of(columns), site)


def render(text: str, columns: Dict[str, str], dialect: str, site: str = fs.VALUE) -> str:
    tree, checked = compile_text(text, columns, site)
    return fs.render_sql(
        tree, checked, fs.column_reader(dialect, "t"), dialect, predicate=site == fs.PREDICATE
    )


def cast_tail(dialect: str, scale: int) -> str:
    """What follows the operand in an exact cast to ``scale``, e.g. ``AS DECIMAL(38, 2))``."""
    return fs.exact_number_cast(dialect, "@", scale).split("@", 1)[1]


def parses(sql: str, dialect: str) -> None:
    # sqlglot's parser recurses once per nesting level (several frames each), and the vectors
    # nest 64 deep: give it room instead of reading its RecursionError as our bug.
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, 20_000))
    try:
        sqlglot.parse_one(f"SELECT {sql} AS r FROM tbl AS t", read=SQLGLOT_DIALECT[dialect])
    finally:
        sys.setrecursionlimit(limit)


# -- 1. every accepted vector, every dialect -----------------------------------------------


def _vector_sql(vector: Dict[str, Any], dialect: str, predicate: bool) -> str:
    model = MODELS[vector["model"]]
    derive = model.columns[vector["derive"]] if vector.get("derive") else None
    tree = fs.parse(vector["text"])
    checked = fs.check(tree, model, vector["site"], derive)
    return fs.render_sql(tree, checked, fs.column_reader(dialect, "t"), dialect, predicate)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
@pytest.mark.parametrize("vector", ACCEPTED, ids=[v["id"] for v in ACCEPTED])
def test_every_accepted_vector_renders_and_parses(vector: Dict[str, Any], dialect: str) -> None:
    gap = SQLGLOT_GAPS.get((vector["id"], dialect))
    if gap:
        pytest.xfail(f"sqlglot gap: {gap}")
    modes = [vector["site"] == fs.PREDICATE]
    if vector["site"] == fs.PREDICATE:
        modes.append(False)  # a predicate is also a value (a bool)
    for predicate in modes:
        sql = _vector_sql(vector, dialect, predicate)
        assert sql and "\n" not in sql
        parses(sql, dialect)


def test_there_are_enough_vectors_to_mean_something() -> None:
    assert len(ACCEPTED) >= 100


# -- 2. the generic month / year difference, run in DuckDB ----------------------------------


class _GenericDuckDb(_Renderer):
    """DuckDB with the EXTRACT form of a month and year difference forced on, and whole
    months divided by 12 as in the other engines' ``div12`` (never negative here)."""

    def __init__(self, checked: Any, column_sql: Any) -> None:
        super().__init__("duckdb", checked, column_sql)
        self.whole_units = False

    def div12(self, months: str) -> str:
        return f"({months} // 12)"


def _generic_sql(text: str, columns: Dict[str, str], site: str = fs.VALUE) -> str:
    tree, checked = compile_text(text, columns, site)
    renderer = _GenericDuckDb(checked, fs.column_reader("duckdb", "t"))
    sql = renderer.value(tree)
    assert "date_sub" not in sql
    return sql


def _dates() -> List[datetime.date]:
    days = {
        (1900, 2, 28),
        (1900, 3, 1),
        (1999, 12, 31),
        (2000, 2, 29),
        (2000, 3, 31),
        (2023, 1, 31),
        (2023, 2, 28),
        (2023, 3, 31),
        (2023, 4, 30),
        (2023, 5, 31),
        (2023, 6, 15),
        (2023, 12, 31),
        (2024, 1, 1),
        (2024, 1, 30),
        (2024, 1, 31),
        (2024, 2, 28),
        (2024, 2, 29),
        (2024, 3, 1),
        (2024, 3, 29),
        (2024, 3, 31),
        (2024, 4, 30),
        (2024, 5, 31),
        (2024, 6, 30),
        (2024, 12, 31),
        (2025, 1, 31),
        (2025, 2, 28),
        (2025, 3, 1),
        (2025, 3, 31),
        (2025, 4, 30),
        (2025, 12, 31),
        (2026, 1, 1),
        (2026, 1, 30),
        (2026, 2, 28),
        (2026, 3, 1),
        (2026, 3, 31),
        (2028, 2, 28),
        (2028, 2, 29),
        (2028, 3, 29),
        (2028, 3, 31),
        (2100, 2, 28),
        (2100, 3, 31),
    }
    return sorted(datetime.date(*d) for d in days)


@pytest.fixture(scope="module")
def duck() -> Any:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    yield con
    con.close()


@pytest.fixture(scope="module")
def date_grid(duck: Any) -> int:
    dates = _dates()
    assert len(dates) >= 40
    duck.execute("CREATE TABLE grid (a DATE, b DATE)")
    pairs = [(a, b) for a in dates for b in dates]  # both orders, and every date with itself
    duck.executemany("INSERT INTO grid VALUES (?, ?)", pairs)
    return len(pairs)


@pytest.mark.parametrize(
    "function, exact",
    [("MONTHS_BETWEEN", fs.months_between), ("YEARS_BETWEEN", fs.years_between)],
)
def test_generic_unit_difference_equals_the_exact_evaluator(
    function: str, exact: Any, duck: Any, date_grid: int
) -> None:
    sql = _generic_sql(f"{function}(a, b)", {"a": "date", "b": "date"})
    rows = duck.execute(f'SELECT a, b, {sql} FROM grid AS "t"').fetchall()
    assert len(rows) == date_grid
    wrong = [(a, b, got, exact(a, b)) for a, b, got in rows if got != exact(a, b)]
    assert not wrong, (sql, wrong[:5])


@pytest.mark.parametrize("function", ["MONTHS_BETWEEN", "YEARS_BETWEEN"])
def test_duckdb_native_unit_difference_equals_the_exact_evaluator(
    function: str, duck: Any, date_grid: int
) -> None:
    exact = {"MONTHS_BETWEEN": fs.months_between, "YEARS_BETWEEN": fs.years_between}[function]
    sql = render(f"{function}(a, b)", {"a": "date", "b": "date"}, "duckdb")
    assert "date_sub(" in sql
    rows = duck.execute(f'SELECT a, b, {sql} FROM grid AS "t"').fetchall()
    wrong = [(a, b, got, exact(a, b)) for a, b, got in rows if got != exact(a, b)]
    assert not wrong, (sql, wrong[:5])


@pytest.mark.parametrize("function", ["MONTHS_BETWEEN", "YEARS_BETWEEN"])
def test_generic_unit_difference_of_null_is_null(function: str, duck: Any) -> None:
    sql = _generic_sql(f"{function}(a, b)", {"a": "date", "b": "date"})
    for a, b in [(None, "2024-03-31"), ("2024-03-31", None), (None, None)]:
        got = duck.execute(
            f'SELECT {sql} FROM (SELECT CAST(? AS DATE) AS a, CAST(? AS DATE) AS b) AS "t"',
            [a, b],
        ).fetchone()[0]
        assert got is None


# -- 3. half to even ---------------------------------------------------------------------


TIES = [
    "0.125",
    "-0.125",
    "2.5",
    "-2.5",
    "0.135",
    "-0.135",
    "1.0005",
    "-1.0005",
    "0.5",
    "-0.5",
    "1.5",
    "-1.5",
    "0.0000",
    "0.0049",
    "0.0051",
    "1.2345",
    "-1.2355",
    "123456.7895",
    "-123456.7885",
    "0.3750",
    "0.6250",
    "9999999.9995",
]


@pytest.mark.parametrize("places", [0, 1, 2, 3])
def test_case_form_of_half_to_even_equals_round_fraction(places: int, duck: Any) -> None:
    text = f"ROUND(x, {places}, 'HALF_TO_EVEN')"
    sql = render(text, {"x": "decimal(12,4)"}, "duckdb")
    assert "CASE WHEN ABS(" in sql  # the generic form, not an engine mode
    duck.execute(f"CREATE OR REPLACE TABLE ties_{places} (x DECIMAL(12, 4))")
    duck.executemany(f"INSERT INTO ties_{places} VALUES (?)", [(t,) for t in TIES])
    rows = duck.execute(f'SELECT x, {sql} FROM ties_{places} AS "t"').fetchall()
    assert len(rows) == len(TIES)
    for x, got in rows:
        want = fs.round_fraction(Fraction(x), places, "HALF_TO_EVEN")
        assert Fraction(got) == want, (x, places, got, want, sql)
        tree = fs.parse(text)
        assert fs.evaluate(tree, {"x": Fraction(x)}) == want


def test_half_to_even_differs_from_the_default_on_ties(duck: Any) -> None:
    even = render("ROUND(x, 2, 'HALF_TO_EVEN')", {"x": "decimal(12,4)"}, "duckdb")
    away = render("ROUND(x, 2)", {"x": "decimal(12,4)"}, "duckdb")
    assert away.startswith("ROUND(") and "CASE" not in away
    sql = f"SELECT {even}, {away} FROM (SELECT CAST('0.1250' AS DECIMAL(12, 4)) AS x) AS \"t\""
    got_even, got_away = duck.execute(sql).fetchone()
    assert (Fraction(got_even), Fraction(got_away)) == (Fraction("0.12"), Fraction("0.13"))


def test_half_to_even_spelling_per_dialect() -> None:
    cols = {"x": "decimal(12,4)"}
    text = "ROUND(x, 2, 'HALF_TO_EVEN')"
    assert render(text, cols, "snowflake") == 'ROUND("t"."x", 2, \'HALF_TO_EVEN\')'
    assert render(text, cols, "databricks") == "bround(`t`.`x`, 2)"
    athena = render(text, cols, "athena")
    assert "truncate(" in athena and "MOD(" in athena and "TRUNC(" not in athena
    for dialect in ("postgres", "bigquery"):
        sql = render(text, cols, dialect)
        assert "TRUNC(" in sql and "MOD(" in sql and "truncate(" not in sql
    duck = render(text, cols, "duckdb")
    assert "TRUNC(" in duck and " % 2" in duck and "MOD(" not in duck


def test_round_that_cuts_no_digit_is_the_plain_round() -> None:
    cols = {"x": "decimal(12,2)"}
    for dialect in fs.DIALECTS:
        sql = render("ROUND(x, 2, 'HALF_TO_EVEN')", cols, dialect)
        assert sql.startswith("ROUND(") and "CASE" not in sql and "bround" not in sql


# -- 4. bounded output -------------------------------------------------------------------


def _nested_round(depth: int) -> str:
    text = "x"
    for _ in range(depth):
        text = f"ROUND({text} * 1.5, 6, 'HALF_TO_EVEN')"
    return text


def test_nested_half_even_rounds_are_bounded() -> None:
    cols = {"x": "decimal(20,8)"}
    shallow = render(_nested_round(2), cols, "postgres")
    assert shallow.count("CASE WHEN ABS(") >= 2 and len(shallow) < fs.MAX_RENDERED_CHARS
    text = _nested_round(25)
    assert len(text) <= fs.MAX_CODE_POINTS
    start = time.perf_counter()
    try:
        sql = render(text, cols, "postgres")
    except fs.RenderTooLarge:
        pass  # each level repeats its operand ~6 times: the cap is what stops it
    else:
        assert len(sql) <= fs.MAX_RENDERED_CHARS
    assert time.perf_counter() - start < 5.0  # linear work; slack for a loaded runner


def test_the_render_cap_is_a_value_error() -> None:
    assert issubclass(fs.RenderTooLarge, ValueError)
    assert fs.MAX_RENDERED_CHARS == 1_000_000


def _coalesced_date(depth: int) -> str:
    text = "a"
    for _ in range(depth):
        text = f"COALESCE({text}, b)"
    return f"MONTHS_BETWEEN(c, {text})"


def test_month_difference_output_grows_polynomially() -> None:
    cols = {"a": "date", "b": "date", "c": "date"}
    sizes = {}
    for depth in (8, 16, 32):
        text = _coalesced_date(depth)
        assert len(text) <= fs.MAX_CODE_POINTS
        sizes[depth] = len(render(text, cols, "postgres"))
    assert sizes[16] < 3 * sizes[8]
    assert sizes[32] < 3 * sizes[16]


def _case_date(depth: int) -> str:
    text = "a"
    for _ in range(depth):
        text = f"CASE WHEN MONTHS_BETWEEN(c, {text}) > 0 THEN a ELSE b END"
    return text


def test_a_date_that_repeats_itself_each_level_hits_the_cap_not_a_hang() -> None:
    cols = {"a": "date", "b": "date", "c": "date"}
    text = _case_date(12)  # every level prints the one below it eight times
    assert len(text) <= fs.MAX_CODE_POINTS
    start = time.perf_counter()
    with pytest.raises(fs.RenderTooLarge):
        render(text, cols, "postgres")
    assert time.perf_counter() - start < 5.0  # linear work; slack for a loaded runner


# -- 5. dialect specifics ----------------------------------------------------------------


def test_postgres_collates_string_ordering_only() -> None:
    cols = {"s": "string", "t": "string", "n": "bigint", "d": "date"}
    sql = render("s < 'b' AND s >= t AND s BETWEEN 'a' AND 'z'", cols, "postgres", fs.PREDICATE)
    assert sql.count('COLLATE "C"') == 3
    assert '("t"."s" COLLATE "C") < ' in sql
    plain = render("n < 1 AND n BETWEEN 1 AND 5 AND d > DATE '2024-01-01'", cols, "postgres")
    assert "COLLATE" not in plain
    equality = render("s = 'b' AND s IN ('a', 'b')", cols, "postgres", fs.PREDICATE)
    assert "COLLATE" not in equality
    for dialect in fs.DIALECTS:
        if dialect != "postgres":
            assert "COLLATE" not in render("s < 'b'", cols, dialect, fs.PREDICATE)


def test_identifier_quoting_per_dialect() -> None:
    cols = {"a`b": "bigint"}
    expect = {
        "bigquery": r"`t`.`a\`b`",
        "databricks": "`t`.`a``b`",
        "duckdb": '"t"."a`b"',
        "snowflake": '"t"."a`b"',
        "postgres": '"t"."a`b"',
        "athena": '"t"."a`b"',
    }
    assert set(expect) == set(fs.DIALECTS)
    for dialect, want in expect.items():
        assert render('"a`b"', cols, dialect) == want
    double = {'a"b': "bigint"}
    for dialect in ("duckdb", "snowflake", "postgres", "athena"):
        assert render('"a""b"', double, dialect) == '"t"."a""b"'
    assert fs.sql_name("databricks", "x") == "`x`"
    assert fs.sql_name("bigquery", "x") == "`x`"
    assert fs.sql_name("postgres", "x") == '"x"'


def test_string_literal_with_a_quote_and_a_backslash_per_dialect() -> None:
    text = "'it''s a\\b'"
    cols: Dict[str, str] = {}
    assert render(text, cols, "bigquery") == r"'it\'s a\\b'"
    assert render(text, cols, "databricks") == r"'it\'s a\\b'"
    assert render(text, cols, "snowflake") == r"'it''s a\\b'"
    for dialect in ("duckdb", "athena"):
        assert render(text, cols, dialect) == "'it''s a\\b'"
    # An escape string: it reads the same whatever standard_conforming_strings says.
    assert render(text, cols, "postgres") == r"E'it''s a\\b'"
    for dialect in fs.DIALECTS:
        assert fs.sql_literal(dialect, "x") == "'x'"


def test_exact_number_type_per_dialect() -> None:
    assert fs.exact_number_type("snowflake", 4) == "NUMBER(38, 4)"
    assert fs.exact_number_type("postgres", 4) == "NUMERIC(38, 4)"
    for dialect in ("duckdb", "databricks", "athena"):
        assert fs.exact_number_type(dialect, 4) == "DECIMAL(38, 4)"
    assert fs.exact_number_type("bigquery", None) == "FLOAT64"
    assert fs.exact_number_type("postgres", None) == "NUMERIC"  # exact; round() takes it
    for dialect in ("duckdb", "snowflake", "databricks", "athena"):
        assert fs.exact_number_type(dialect, None) == "DOUBLE"
    assert fs.exact_number_type("duckdb", 99) == "DECIMAL(38, 38)"
    assert fs.exact_number_type("duckdb", -1) == "DECIMAL(38, 0)"


def test_bigquery_exact_type_takes_no_parameter() -> None:
    # BigQuery refuses a parameterized type in a CAST, so the scale is not written there.
    for scale in (0, 2, 4, 38):
        assert fs.exact_number_type("bigquery", scale) == "BIGNUMERIC"
    assert fs.exact_number_type("bigquery", None) == "FLOAT64"
    assert fs.exact_number_type("snowflake", 2) == "NUMBER(38, 2)"
    assert fs.exact_number_type("postgres", 0) == "NUMERIC(38, 0)"
    assert fs.exact_number_type("duckdb", 38) == "DECIMAL(38, 38)"


def test_exact_number_cast_per_dialect() -> None:
    """Every engine but BigQuery rounds a double to the scale in a CAST; a bare BIGNUMERIC cast
    keeps the binary expansion (0.29 is 0.28999999999999998...), so BigQuery rounds first. Its
    ROUND rounds half away from zero, an engine property like its other functions, and DuckDB's
    cast to DECIMAL rounds half away from zero too, so the two agree on an exact tie; a double
    just off a tie, such as 2.675, casts to 2.68 on DuckDB and rounds to 2.67 here."""
    assert fs.exact_number_cast("bigquery", "x", 2) == "ROUND(CAST(x AS BIGNUMERIC), 2)"
    assert fs.exact_number_cast("bigquery", "x", 0) == "ROUND(CAST(x AS BIGNUMERIC), 0)"
    assert fs.exact_number_cast("bigquery", "x", 99) == "ROUND(CAST(x AS BIGNUMERIC), 38)"
    assert fs.exact_number_cast("bigquery", "x", None) == "CAST(x AS FLOAT64)"
    assert fs.exact_number_cast("duckdb", "x", 2) == "CAST(x AS DECIMAL(38, 2))"
    assert fs.exact_number_cast("snowflake", "x", 2) == "CAST(x AS NUMBER(38, 2))"
    assert fs.exact_number_cast("postgres", "x", 2) == "CAST(x AS NUMERIC(38, 2))"
    assert fs.exact_number_cast("databricks", "x", 2) == "CAST(x AS DECIMAL(38, 2))"
    assert fs.exact_number_cast("athena", "x", 2) == "CAST(x AS DECIMAL(38, 2))"
    for dialect in ("duckdb", "snowflake", "postgres", "databricks", "athena"):
        assert (
            fs.exact_number_cast(dialect, "x", 4)
            == f"CAST(x AS {fs.exact_number_type(dialect, 4)})"
        )
        assert fs.exact_number_cast(dialect, "x", None) == (
            f"CAST(x AS {fs.exact_number_type(dialect, None)})"
        )


_FLOAT_COLUMNS = {"f": "double", "x": "decimal(12,4)", "y": "decimal(12,2)"}

#: The renderings of the other five engines, as they were before BigQuery's cast was rounded.
_OTHER_ENGINES_PINS = {
    ("ROUND(f, 2) = 0.33", fs.PREDICATE): {
        "duckdb": 'COALESCE((CAST(ROUND("t"."f", 2) AS DECIMAL(38, 2)) = CAST(0.33 AS DECIMAL(38, 2))), FALSE)',
        "snowflake": 'COALESCE((CAST(ROUND("t"."f", 2) AS NUMBER(38, 2)) = CAST(0.33 AS NUMBER(38, 2))), FALSE)',
        "databricks": "COALESCE((CAST(ROUND(`t`.`f`, 2) AS DECIMAL(38, 2)) = CAST(0.33 AS DECIMAL(38, 2))), FALSE)",
        "postgres": 'COALESCE((CAST(ROUND(CAST("t"."f" AS NUMERIC), 2) AS NUMERIC(38, 2)) = CAST(0.33 AS NUMERIC(38, 2))), FALSE)',
        "athena": 'COALESCE((CAST(ROUND("t"."f", 2) AS DECIMAL(38, 2)) = CAST(0.33 AS DECIMAL(38, 2))), FALSE)',
    },
    ("ROUND(f, 2) < 0.29", fs.PREDICATE): {
        "duckdb": 'COALESCE((CAST(ROUND("t"."f", 2) AS DECIMAL(38, 2)) < CAST(0.29 AS DECIMAL(38, 2))), FALSE)',
        "snowflake": 'COALESCE((CAST(ROUND("t"."f", 2) AS NUMBER(38, 2)) < CAST(0.29 AS NUMBER(38, 2))), FALSE)',
        "databricks": "COALESCE((CAST(ROUND(`t`.`f`, 2) AS DECIMAL(38, 2)) < CAST(0.29 AS DECIMAL(38, 2))), FALSE)",
        "postgres": 'COALESCE((CAST(ROUND(CAST("t"."f" AS NUMERIC), 2) AS NUMERIC(38, 2)) < CAST(0.29 AS NUMERIC(38, 2))), FALSE)',
        "athena": 'COALESCE((CAST(ROUND("t"."f", 2) AS DECIMAL(38, 2)) < CAST(0.29 AS DECIMAL(38, 2))), FALSE)',
    },
    ("x / y > 1", fs.PREDICATE): {
        "duckdb": 'COALESCE((CAST((CAST("t"."x" AS DECIMAL(38, 4)) / NULLIF("t"."y", 0)) AS DOUBLE) > CAST(1 AS DOUBLE)), FALSE)',
        "snowflake": 'COALESCE((CAST((CAST("t"."x" AS NUMBER(38, 4)) / NULLIF("t"."y", 0)) AS DOUBLE) > CAST(1 AS DOUBLE)), FALSE)',
        "databricks": "COALESCE((CAST((CAST(`t`.`x` AS DECIMAL(38, 4)) / NULLIF(`t`.`y`, 0)) AS DOUBLE) > CAST(1 AS DOUBLE)), FALSE)",
        "postgres": 'COALESCE((CAST((CAST("t"."x" AS NUMERIC(38, 4)) / NULLIF("t"."y", 0)) AS NUMERIC) > CAST(1 AS NUMERIC)), FALSE)',
        "athena": 'COALESCE((CAST((CAST("t"."x" AS DECIMAL(38, 18)) / NULLIF("t"."y", 0)) AS DOUBLE) > CAST(1 AS DOUBLE)), FALSE)',
    },
    ("COALESCE(y, x)", fs.VALUE): {
        "duckdb": 'COALESCE(CAST("t"."y" AS DECIMAL(38, 4)), CAST("t"."x" AS DECIMAL(38, 4)))',
        "snowflake": 'COALESCE(CAST("t"."y" AS NUMBER(38, 4)), CAST("t"."x" AS NUMBER(38, 4)))',
        "databricks": "COALESCE(CAST(`t`.`y` AS DECIMAL(38, 4)), CAST(`t`.`x` AS DECIMAL(38, 4)))",
        "postgres": 'COALESCE(CAST("t"."y" AS NUMERIC(38, 4)), CAST("t"."x" AS NUMERIC(38, 4)))',
        "athena": 'COALESCE(CAST("t"."y" AS DECIMAL(38, 4)), CAST("t"."x" AS DECIMAL(38, 4)))',
    },
}


@pytest.mark.parametrize(("text", "site"), list(_OTHER_ENGINES_PINS))
def test_every_other_engine_casts_as_before(text: str, site: str) -> None:
    for dialect, want in _OTHER_ENGINES_PINS[(text, site)].items():
        assert render(text, _FLOAT_COLUMNS, dialect, site) == want, dialect


def test_bigquery_rounds_a_scaled_cast_to_its_scale() -> None:
    import re

    bare = re.compile(r"AS BIGNUMERIC\)(?!, \d+\))")
    cases = [
        ("ROUND(f, 2) = 0.33", fs.PREDICATE, "ROUND(CAST(ROUND(`t`.`f`, 2) AS BIGNUMERIC), 2)"),
        ("ROUND(f, 2) < 0.29", fs.PREDICATE, "ROUND(CAST(ROUND(`t`.`f`, 2) AS BIGNUMERIC), 2)"),
        ("ROUND(f, 2) < 0.29", fs.PREDICATE, "ROUND(CAST(BIGNUMERIC '0.29' AS BIGNUMERIC), 2)"),
        ("x / y > 1", fs.PREDICATE, "ROUND(CAST(`t`.`x` AS BIGNUMERIC), 4) / NULLIF("),
        ("COALESCE(y, x)", fs.VALUE, "ROUND(CAST(`t`.`y` AS BIGNUMERIC), 4)"),
        ("y = 0.5", fs.PREDICATE, "ROUND(CAST(`t`.`y` AS BIGNUMERIC), 2)"),
    ]
    for text, site, want in cases:
        sql = render(text, _FLOAT_COLUMNS, "bigquery", site)
        assert want in sql, (text, sql)
        assert not bare.search(sql), (text, sql)
        parses(sql, "bigquery")


def test_bigquery_keeps_a_double_comparison_in_the_double() -> None:
    # An unbounded operand has no scale to round to: the comparison is in FLOAT64 as before.
    sql = render("f < 0.29", _FLOAT_COLUMNS, "bigquery", fs.PREDICATE)
    assert sql == "COALESCE((CAST(`t`.`f` AS FLOAT64) < CAST(BIGNUMERIC '0.29' AS FLOAT64)), FALSE)"


def test_division_and_comparison_use_the_exact_type_per_dialect() -> None:
    cols = {"x": "decimal(12,4)", "y": "decimal(12,2)", "f": "double"}
    names = {
        "snowflake": "NUMBER(38, 4)",
        "bigquery": "BIGNUMERIC",
        "postgres": "NUMERIC(38, 4)",
        "duckdb": "DECIMAL(38, 4)",
        "databricks": "DECIMAL(38, 4)",
        "athena": "DECIMAL(38, 18)",  # Trino divides at the larger operand scale
    }
    for dialect, name in names.items():
        assert "CAST(" in render("x / y", cols, dialect)
        if dialect == "bigquery":  # rounded to the scale first: see the cast tests below
            assert " AS BIGNUMERIC), 4) / NULLIF(" in render("x / y", cols, dialect)
            assert "AS BIGNUMERIC), 4)" in render("x = y", cols, dialect, fs.PREDICATE)
            continue
        assert f" AS {name}) / NULLIF(" in render("x / y", cols, dialect)
        compared = name if dialect != "athena" else "DECIMAL(38, 4)"
        assert f"AS {compared})" in render("x = y", cols, dialect, fs.PREDICATE)
    doubles = {"bigquery": "FLOAT64", "postgres": "NUMERIC", "duckdb": "DOUBLE"}
    for dialect, name in doubles.items():
        assert f"AS {name})" in render("f / y", cols, dialect)


def test_days_between_per_dialect() -> None:
    cols = {"a": "date", "b": "date"}
    text = "DAYS_BETWEEN(a, b)"
    q = {d: fs.column_reader(d, "t") for d in fs.DIALECTS}
    a = {d: q[d](None, "a") for d in fs.DIALECTS}
    b = {d: q[d](None, "b") for d in fs.DIALECTS}
    expect = {
        "duckdb": f"date_sub('day', {a['duckdb']}, {b['duckdb']})",
        "snowflake": f"DATEDIFF(day, {a['snowflake']}, {b['snowflake']})",
        "bigquery": f"DATE_DIFF({b['bigquery']}, {a['bigquery']}, DAY)",
        "databricks": f"datediff({b['databricks']}, {a['databricks']})",
        "postgres": f"({b['postgres']} - {a['postgres']})",
        "athena": f"date_diff('day', {a['athena']}, {b['athena']})",
    }
    for dialect, want in expect.items():
        assert render(text, cols, dialect) == want


def test_month_and_year_difference_spelling_per_dialect() -> None:
    cols = {"a": "date", "b": "date"}
    assert render("MONTHS_BETWEEN(a, b)", cols, "duckdb") == 'date_sub(\'month\', "t"."a", "t"."b")'
    assert render("YEARS_BETWEEN(a, b)", cols, "duckdb") == 'date_sub(\'year\', "t"."a", "t"."b")'
    last_day = {
        "snowflake": "LAST_DAY(",
        "bigquery": "LAST_DAY(",
        "databricks": "LAST_DAY(",
        "postgres": "DATE_TRUNC('month'",
        "athena": "last_day_of_month(",
    }
    div = {
        "snowflake": "TRUNC(",
        "bigquery": "DIV(",
        "databricks": " div 12",
        "postgres": "DIV(",
        "athena": " / 12)",
    }
    for dialect, marker in last_day.items():
        months = render("MONTHS_BETWEEN(a, b)", cols, dialect)
        years = render("YEARS_BETWEEN(a, b)", cols, dialect)
        assert marker in months and "EXTRACT(YEAR FROM" in months
        assert "date_sub" not in months + years and "DATEDIFF" not in months + years
        assert div[dialect] in years
        assert months.count("CASE WHEN") >= 3


def _guard(unit: str, d: str, k: str, dialect: str) -> str:
    """The count made NULL when the result would leave 0001-01-01..9999-12-31."""
    year = f"EXTRACT(YEAR FROM {d})"
    if unit == "day":
        days = {
            "duckdb": lambda a, b: f"date_sub('day', {a}, {b})",
            "snowflake": lambda a, b: f"DATEDIFF(day, {a}, {b})",
            "bigquery": lambda a, b: f"DATE_DIFF({b}, {a}, DAY)",
            "databricks": lambda a, b: f"datediff({b}, {a})",
            "postgres": lambda a, b: f"({b} - {a})",
            "athena": lambda a, b: f"date_diff('day', {a}, {b})",
        }[dialect]
        low, high = days(d, "DATE '0001-01-01'"), days(d, "DATE '9999-12-31'")
    elif unit == "month":
        index = f"({year} * 12 + EXTRACT(MONTH FROM {d}) - 1)"
        low, high = f"(12 - {index})", f"(119999 - {index})"
    else:
        low, high = f"(1 - {year})", f"(9999 - {year})"
    return f"(CASE WHEN {k} BETWEEN {low} AND {high} THEN {k} END)"


def test_date_addition_spelling_per_dialect() -> None:
    cols = {"a": "date", "k": "int"}
    for dialect in fs.DIALECTS:
        q = fs.column_reader(dialect, "t")
        d, k = q(None, "a"), q(None, "k")
        for unit, name in n.DATE_ADD_FUNCTIONS.items():
            guard = _guard(unit, d, k, dialect)
            whole = {
                "bigquery": f"CAST({guard} AS INT64)",
                "databricks": f"CAST({guard} AS INT)",
                "athena": f"CAST({guard} AS BIGINT)",
            }
            whole_sql = whole.get(dialect, f"CAST({guard} AS INTEGER)")
            upper = unit.upper()
            want = {
                "duckdb": {
                    "day": f"({d} + {whole_sql})",
                    "month": f"CAST({d} + to_months({whole_sql}) AS DATE)",
                    "year": f"CAST({d} + to_years({whole_sql}) AS DATE)",
                },
                "postgres": {
                    "day": f"({d} + {whole_sql})",
                    "month": f"CAST({d} + {whole_sql} * INTERVAL '1 month' AS DATE)",
                    "year": f"CAST({d} + {whole_sql} * INTERVAL '1 year' AS DATE)",
                },
                "snowflake": {u: f"DATEADD({u}, {guard}, {d})" for u in n.DATE_ADD_FUNCTIONS},
                "bigquery": {
                    u: f"DATE_ADD({d}, INTERVAL {whole_sql} {u.upper()})"
                    for u in n.DATE_ADD_FUNCTIONS
                },
                "databricks": {
                    "day": f"date_add({d}, {whole_sql})",
                    "month": f"add_months({d}, {whole_sql})",
                    "year": f"add_months({d}, {whole_sql} * 12)",
                },
                "athena": {
                    "day": f"date_add('day', {whole_sql}, {d})",
                    "month": f"({d} + {whole_sql} * INTERVAL '1' MONTH)",
                    "year": f"({d} + {whole_sql} * INTERVAL '1' YEAR)",
                },
            }[dialect][unit]
            sql = render(f"{name}(a, k)", cols, dialect)
            assert sql == want, (dialect, name, upper)
            parses(sql, dialect)
    # Snowflake's own ADD_MONTHS keeps month ends, which FLUID SQL/1 does not.
    assert "ADD_MONTHS" not in render("ADD_MONTHS(a, k)", cols, "snowflake")


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_the_date_of_a_timestamp_is_a_cast_in_every_dialect(dialect: str) -> None:
    q = fs.column_reader(dialect, "t")
    ts = q(None, "ts")
    sql = render("DATE(ts)", {"ts": "timestamp"}, dialect)
    assert sql == f"CAST({ts} AS DATE)"
    parses(sql, dialect)
    # The argument is rendered whole, so a nested value is cast as one operand.
    nested = render("DATE(COALESCE(ts, ntz))", {"ts": "timestamp", "ntz": "timestamp_ntz"}, dialect)
    assert nested == f"CAST(COALESCE({ts}, {q(None, 'ntz')}) AS DATE)"
    parses(nested, dialect)


def test_a_deeply_nested_date_addition_hits_the_cap_not_a_hang() -> None:
    text = "a"
    for _ in range(30):
        text = f"ADD_DAYS({text}, 1)"  # every level prints the one below it three times
    assert len(text) <= fs.MAX_CODE_POINTS
    start = time.perf_counter()
    with pytest.raises(fs.RenderTooLarge):
        render(text, {"a": "date"}, "postgres")
    assert time.perf_counter() - start < 5.0  # linear work; slack for a loaded runner


@pytest.mark.parametrize("unit", ["DAYS", "MONTHS", "YEARS"])
@pytest.mark.parametrize("sign", ["", "-"])
def test_duckdb_gives_null_for_a_count_far_beyond_its_integer_type(unit: str, sign: str) -> None:
    duckdb = pytest.importorskip("duckdb")
    cols = {"a": "date", "k": "decimal(38,0)"}
    sql = render(f"ADD_{unit}(a, k)", cols, "duckdb")
    con = duckdb.connect()
    try:
        for day in ("2026-11-16", "0001-01-01", "9999-12-31"):
            query = (
                f"SELECT {sql} FROM (SELECT CAST('{day}' AS DATE) AS a, "
                f"CAST('{sign}1' || repeat('0', 30) AS DECIMAL(38,0)) AS k) AS t"
            )
            assert con.execute(query.replace('"t".', "")).fetchone()[0] is None
    finally:
        con.close()


def test_an_unknown_dialect_is_refused() -> None:
    tree, checked = compile_text("1 + 1", {})
    with pytest.raises(ValueError):
        fs.render_sql(tree, checked, fs.column_reader("duckdb", "t"), "oracle")
    with pytest.raises(ValueError):
        fs.render_sql(tree, checked, fs.column_reader("duckdb", "t"), "oracle", predicate=True)
    assert set(fs.DIALECTS) == {
        "duckdb",
        "snowflake",
        "bigquery",
        "databricks",
        "postgres",
        "athena",
    }


def test_links_read_from_an_alias_named_like_the_relationship() -> None:
    tree = fs.parse("o.amount > 1")
    model = model_of({})
    target = model_of({"amount": "bigint"})
    model.links["o"] = fs.Link("o", target, target_name="m")
    checked = fs.check(tree, model, fs.PREDICATE)
    for dialect in fs.DIALECTS:
        sql = fs.render_sql(tree, checked, fs.column_reader(dialect, "t"), dialect, True)
        assert fs.sql_name(dialect, "o") + "." + fs.sql_name(dialect, "amount") in sql
        parses(sql, dialect)


def test_node_module_is_the_one_the_renderer_uses() -> None:
    assert n.DEFAULT_ROUND_MODE
    assert _Renderer("duckdb", compile_text("1", {})[1], fs.column_reader("duckdb")).whole_units
    assert not _Renderer("athena", compile_text("1", {})[1], fs.column_reader("athena")).whole_units
    _unused: Optional[int] = None
    assert _unused is None


def test_bigquery_reads_a_decimal_literal_as_bignumeric() -> None:
    cols = {"net": "decimal(12,2)"}
    sql = render("ROUND(net * 1.15, 2)", cols, "bigquery")
    assert "BIGNUMERIC '1.15'" in sql and " 1.15" not in sql
    assert "* 2)" in render("net * 2", cols, "bigquery")  # an integer stays INT64
    parses(sql, "bigquery")


def test_postgres_rounds_a_quotient_or_a_float_in_numeric() -> None:
    cols = {"net": "decimal(12,2)", "qty": "integer", "f": "double"}
    for text in ("ROUND(net / qty / 12, 2)", "ROUND(f * 2, 2)", "ROUND(f, 2, 'HALF_TO_EVEN')"):
        sql = render(text, cols, "postgres")
        assert "DOUBLE PRECISION" not in sql
        parses(sql, "postgres")


def test_athena_divides_with_eighteen_places_at_least() -> None:
    assert "AS DECIMAL(38, 18)) / NULLIF(" in render("net / 3", {"net": "decimal(12,2)"}, "athena")


def test_bigquery_half_even_stays_exact_and_postgres_rounds_a_float_in_numeric() -> None:
    sql = render("ROUND(m, 2, 'HALF_TO_EVEN')", {"m": "decimal(12,4)"}, "bigquery")
    assert "BIGNUMERIC '0.5'" in sql and "BIGNUMERIC '0.01'" in sql and " 0.5" not in sql
    parses(sql, "bigquery")
    float_round = render("ROUND(f, 2)", {"f": "double"}, "postgres")
    assert float_round.startswith("ROUND(CAST(") and "AS NUMERIC), 2)" in float_round


# -- the cast keeps the digits a value holds ------------------------------------------------


def _renderer(text: str, columns: Dict[str, str], site: str = fs.VALUE) -> Tuple[Any, _Renderer]:
    tree, checked = compile_text(text, columns, site)
    return tree, _Renderer("duckdb", checked, fs.column_reader("duckdb", "t"))


_SCALES = {
    "net": "decimal(12,2)",
    "rate": "decimal(5,4)",
    "qty": "integer",
    "f": "double",
    "wide": "decimal(38,30)",
    "d1": "date",
    "d2": "date",
    "flag": "boolean",
}


@pytest.mark.parametrize(
    "text, effective",
    [
        ("net", 2),
        ("1.250", 3),
        ("qty", 0),
        ("-net", 2),
        ("net + rate", 4),
        ("net * rate", 6),
        ("net * rate * qty", 6),
        ("DAYS_BETWEEN(d1, d2)", 0),
        # A ROUND sets the static scale to its places, but holds only what its argument holds.
        ("ROUND(net, 38)", 2),
        ("ROUND(net, 2)", 2),
        ("ROUND(net, 1)", 1),
        ("ROUND(net, 0)", 0),
        ("ROUND(net * rate, 38)", 6),
        ("ROUND(ROUND(net, 38), 38)", 2),
        ("ROUND(ROUND(net, 38), 1)", 1),
        ("ROUND(wide, 38)", 30),
        ("COALESCE(ROUND(net, 38), rate)", 4),
        ("CASE WHEN flag THEN ROUND(net, 38) ELSE qty END", 2),
        ("CASE WHEN flag THEN ROUND(net, 38) END", 2),
        ("COALESCE(NULL, ROUND(rate, 38))", 4),
        ("ROUND(net, 38) + 1.5", 2),
        ("ROUND(net, 38) * ROUND(rate, 38)", 6),
        # No bound at all: a quotient, a float, and anything over one.
        ("net / 3", None),
        ("f", None),
        ("net + f", None),
        ("COALESCE(net, f)", None),
        # ROUND bounds what is not bounded.
        ("ROUND(f, 38)", 38),
        ("ROUND(net / 3, 4)", 4),
    ],
)
def test_the_effective_scale_is_what_a_value_can_hold(text: str, effective: Optional[int]) -> None:
    tree, renderer = _renderer(text, _SCALES)
    assert renderer.effective_scale(tree) == effective


def test_the_effective_scale_never_passes_the_static_one_and_is_unbounded_together() -> None:
    for vector in ACCEPTED:
        model = MODELS[vector["model"]]
        derive = model.columns[vector["derive"]] if vector.get("derive") else None
        tree = fs.parse(vector["text"])
        checked = fs.check(tree, model, vector["site"], derive)
        renderer = _Renderer("duckdb", checked, fs.column_reader("duckdb", "t"))
        for node in n.walk(tree):
            static = checked.types.get(id(node))
            if static is None or static.kind != "number":
                continue
            effective = renderer.effective_scale(node)
            assert (effective is None) == (static.scale is None), (vector["id"], node)
            if effective is not None:
                assert 0 <= effective <= static.scale, (vector["id"], node)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_a_round_to_many_places_casts_at_the_scale_its_argument_holds(dialect: str) -> None:
    cols = {"net": "decimal(12,2)", "qty": "integer"}
    held, whole = cast_tail(dialect, 2), cast_tail(dialect, 38)
    for text, site in [
        ("ROUND(net, 38) = net", fs.PREDICATE),
        ("ROUND(net, 38) <> net", fs.PREDICATE),
        ("net < ROUND(net, 38)", fs.PREDICATE),
        ("ROUND(net, 38) BETWEEN 1 AND 2", fs.PREDICATE),
        ("ROUND(net, 38) IN (1.25, 2)", fs.PREDICATE),
        ("ROUND(net, 38) IS NOT DISTINCT FROM net", fs.PREDICATE),
        ("COALESCE(ROUND(net, 38), net)", fs.VALUE),
        ("CASE WHEN qty > 1 THEN ROUND(net, 38) ELSE net END", fs.VALUE),
    ]:
        sql = render(text, cols, dialect, site)
        assert held in sql, (text, sql)
        assert whole not in sql, (text, sql)
        parses(sql, dialect)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_a_scale_that_is_really_wide_still_casts_at_it(dialect: str) -> None:
    cols = {"wide": "decimal(38,30)", "net": "decimal(12,2)"}
    full = cast_tail(dialect, 30)
    for text, site in [("wide = net", fs.PREDICATE), ("COALESCE(net, wide)", fs.VALUE)]:
        sql = render(text, cols, dialect, site)
        assert full in sql, (text, sql)
        assert cast_tail(dialect, 2) not in sql, (text, sql)


def test_the_dividend_of_a_quotient_casts_at_up_to_18_places_of_its_static_scale() -> None:
    cols = {"net": "decimal(12,2)"}
    # A static scale of 38 casts at 18, so an integer digit still fits.
    for dialect in ("duckdb", "athena"):
        assert "AS DECIMAL(38, 18)) / NULLIF(" in render("ROUND(net, 38) / 3", cols, dialect)


def test_the_dividend_keeps_the_places_its_round_names() -> None:
    cols = {"net": "decimal(12,2)"}
    for dialect in ("snowflake", "databricks", "postgres", "athena"):
        sql = render("ROUND(ROUND(net, 10) / 3, 10) = net", cols, dialect)
        places = 18 if dialect == "athena" else 10  # Athena keeps 18 at least
        assert f"AS {fs.exact_number_type(dialect, places)}) / NULLIF(" in sql, (dialect, sql)
        assert f"AS {fs.exact_number_type(dialect, 2)}) / NULLIF(" not in sql, (dialect, sql)
