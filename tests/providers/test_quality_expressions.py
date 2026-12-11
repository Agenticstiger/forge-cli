# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The guard and the count behind ``contract.quality[]`` expressions."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.providers import quality_expressions as qe
from fluid_build.providers.quality_engine import execute_quality_checks

COLUMNS = [
    {"name": "bed_id"},
    {"name": "planted_at"},
    {"name": "bloom_date"},
    {"name": "height_cm"},
    {"name": "label"},
]
DECLARED = [c["name"] for c in COLUMNS]


def _guard(text: Any, dialect: str = "ansi") -> qe.GuardedExpression:
    return qe.guard_expression(text, dialect=dialect, declared=DECLARED)


# -- accepted -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dialect", "text"),
    [
        ("ansi", "bloom_date = CAST(planted_at AS DATE)"),
        ("ansi", "height_cm IS NOT NULL AND (height_cm > 0 OR label = 'seedling')"),
        ("ansi", "CASE WHEN height_cm > 100 THEN label = 'tall' ELSE true END"),
        ("ansi", "COALESCE(height_cm, 0) BETWEEN 0 AND 400"),
        ("ansi", "regexp_matches(label, '^[a-z]+$')"),
        ("bigquery", "LENGTH(label) = 3"),
        ("bigquery", "TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY) < planted_at"),
        ("bigquery", "REGEXP_CONTAINS(label, r'^[a-z]+$')"),
        ("databricks", "label RLIKE '^[a-z]+$' AND bed_id IN ('a', 'b')"),
        ("databricks", "datediff(bloom_date, CAST(planted_at AS DATE)) >= 0"),
    ],
)
def test_a_condition_over_declared_columns_with_builtins_is_accepted(
    dialect: str, text: str
) -> None:
    guarded = _guard(text, dialect)
    assert guarded.sql
    assert set(guarded.columns) <= set(DECLARED)


def test_the_sql_that_runs_is_printed_from_the_tree_not_the_raw_text() -> None:
    raw = "  height_cm    >   0   AND   label   =   'x'  "
    guarded = _guard(raw)
    assert guarded.sql == '"height_cm" > 0 AND "label" = \'x\''
    assert raw.strip() not in qe.counts_sql("t", guarded)
    assert qe.counts_sql("t", guarded) == (
        'SELECT COUNT(*), SUM(CASE WHEN ("height_cm" > 0 AND "label" = \'x\') IS NOT TRUE '
        "THEN 1 ELSE 0 END) FROM t"
    )


def test_a_function_spelled_one_way_runs_as_the_engine_reads_it() -> None:
    # DuckDB has no TIMESTAMP_SUB: the tree prints the interval arithmetic it does read, which
    # carries the same names and literals, so it still reads the same.
    guarded = _guard("TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 30 DAY) < planted_at")
    assert "TIMESTAMP_SUB" not in guarded.sql


# -- refused ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dialect", "text", "why"),
    [
        ("ansi", "height_cm > 0; DROP TABLE beds", "statement separator"),
        ("ansi", "height_cm > 0 -- tail", "comment"),
        ("ansi", "/* x */ height_cm > 0", "comment"),
        ("bigquery", "height_cm > 0 # tail", "comment"),
        ("ansi", "(SELECT count(*) FROM read_csv('/etc/passwd')) > 0", "whole query"),
        ("ansi", "1 = 1 AND (SELECT count(*) FROM read_csv('/etc/passwd')) > 0", "subquery"),
        ("ansi", "EXISTS (SELECT 1)", "subquery"),
        ("ansi", "height_cm > 0) UNION SELECT 1 WHERE (1=1", "boolean expression"),
        ("ansi", "SELECT * FROM beds WHERE height_cm > 0", "whole query"),
        ("ansi", "WITH c AS (SELECT 1) SELECT * FROM c", "whole query"),
        ("ansi", "count(*) > 0", "aggregate"),
        ("ansi", "max(height_cm) > 0", "aggregate"),
        ("ansi", "row_number() OVER (ORDER BY height_cm) = 1", "window"),
        ("ansi", "colour = 'red'", "does not declare"),
        ("ansi", "beds.height_cm > 0", "qualified column"),
        ("ansi", "my_udf(height_cm) > 0", "not a built-in function"),
        ("ansi", "read_csv('/etc/passwd') IS NOT NULL", "not a built-in function"),
        ("ansi", "getenv('HOME') = 'x'", "not a built-in function"),
        ("ansi", "random() < 0.5", "not a built-in function"),
        ("ansi", "current_user() = 'x'", "not a built-in function"),
        ("ansi", "repeat('x', 1000000000) = label", "not a built-in function"),
        ("bigquery", "proj.ds.remote_fn(label) = 'x'", "qualified name"),
        ("bigquery", "ML.PREDICT(label) = 1", "does not parse"),
        ("databricks", "SYSTEM$CANCEL_ALL_QUERIES(1) = 1", "does not parse"),
        ("databricks", "ai_query('m', label) = 'x'", "not a built-in function"),
        ("databricks", "substring('${spark:spark.x}', 1, 1) = 'a'", "${"),
        ("databricks", "`${env:HOME}` = 'a'", "${"),
        ("ansi", "a = 1 AND #2 = 'secret'", "positional column"),
        ("ansi", "a IN (#1, #2)", "positional column"),
        ("ansi", "a > current_date - INTERVAL '1 day) OR (TRUE'", "INTERVAL literal"),
        ("ansi", "label ~ '[0-9]+'", "pattern operator"),
        ("ansi", "label !~ '[0-9]+'", "pattern operator"),
        ("ansi", "label SIMILAR TO 'a%'", "pattern operator"),
        ("ansi", "height_cm > ?", "placeholder"),
        ("ansi", "", "no expression"),
        ("ansi", "   ", "no expression"),
        ("ansi", 42, "no expression"),
        ("ansi", None, "no expression"),
        ("ansi", "height_cm > 0 " + "AND height_cm > 0 " * 200, "characters long"),
    ],
)
def test_an_expression_the_guard_refuses_says_why_and_names_a_fix(
    dialect: str, text: Any, why: str
) -> None:
    with pytest.raises(qe.ExpressionRefused) as caught:
        _guard(text, dialect)
    assert why in caught.value.reason
    assert caught.value.fix


def test_a_dialect_with_no_runner_is_refused() -> None:
    with pytest.raises(qe.ExpressionRefused) as caught:
        qe.guard_expression("height_cm > 0", dialect="snowflake", declared=DECLARED)
    assert "snowflake" in caught.value.reason


# -- the count ----------------------------------------------------------------------------


def _duckdb_runner(rows: List[tuple]):
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("CREATE TABLE beds (bed_id VARCHAR, height_cm INTEGER, label VARCHAR)")
    if rows:
        con.executemany("INSERT INTO beds VALUES (?, ?, ?)", rows)
    return lambda sql: con.execute(sql).fetchall()


def test_a_null_row_counts_as_failing_where_not_would_miss_it() -> None:
    run = _duckdb_runner([("a", 1, "x"), ("b", None, "x"), ("c", 5, "x")])
    guarded = _guard("height_cm > 0")
    assert run(qe.counts_sql("beds", guarded)) == [(3, 1)]
    # The issue's NOT (expr) form reads 0 failures here: a NULL is neither true nor false.
    assert run("SELECT COUNT(*) FROM beds WHERE NOT (height_cm > 0)") == [(0,)]


def test_no_rows_means_no_failures() -> None:
    run = _duckdb_runner([])
    result = qe.check_expression(
        {"id": "positive", "severity": "error", "expression": "height_cm > 0"},
        "beds",
        run,
        "ansi",
        COLUMNS,
    )
    assert result.passed is True and "0 row" in result.message


def test_execute_quality_checks_runs_an_expression_rule_beside_a_dq_rule() -> None:
    run = _duckdb_runner([("a", 1, "x"), ("b", 0, "x")])
    rules: List[Dict[str, Any]] = [
        {
            "id": "positive",
            "type": "expression",
            "selector": "",
            "expression": "height_cm > 0",
            "severity": "warning",
        },
        {
            "id": "bed_known",
            "type": "completeness",
            "selector": "bed_id",
            "threshold": 1.0,
            "operator": ">=",
            "severity": "error",
        },
    ]
    results = execute_quality_checks(rules, "beds", run, dialect="ansi", columns=COLUMNS)
    by_id = {r.rule_id: r for r in results}
    assert by_id["positive"].passed is False
    assert by_id["positive"].severity == "warning"
    assert by_id["positive"].actual == "1 of 2 row(s) fail"
    assert by_id["bed_known"].passed is True


def test_an_expression_runs_on_the_function_the_caller_provides() -> None:
    seen: List[str] = []

    def plain(sql: str) -> Any:  # pragma: no cover - must not be used
        raise AssertionError("an expression ran on the plain runner")

    def guarded(sql: str) -> Any:
        seen.append(sql)
        return [(10, 0)]

    rules = [{"id": "r", "type": "expression", "expression": "height_cm > 0", "severity": "error"}]
    results = execute_quality_checks(
        rules, "t", plain, dialect="bigquery", columns=COLUMNS, expression_execute_fn=guarded
    )
    assert results[0].passed is True
    assert len(seen) == 1 and "IS NOT TRUE" in seen[0]


# -- engine errors never carry the engine's text ------------------------------------------


class _Boom(Exception):
    pass


def test_an_engine_error_names_rule_engine_class_and_hint_never_the_data_value() -> None:
    def run(sql: str) -> Any:
        raise _Boom("Conversion Error: could not convert string 'tulip-0042' to INT32")

    result = qe.check_expression(
        {"id": "numeric_label", "severity": "error", "expression": "CAST(label AS INTEGER) = 1"},
        "beds",
        run,
        "ansi",
        COLUMNS,
    )
    assert result.passed is False and result.actual == "not executed"
    assert result.severity == "error"
    text = result.message
    assert "numeric_label" in text and "duckdb" in text and "_Boom" in text
    assert "CAST" in text and "label" in text  # the hint: functions and columns it uses
    assert "tulip-0042" not in text and "Conversion Error" not in text


def test_the_generic_rule_error_does_not_print_the_engine_text_either() -> None:
    def run(sql: str) -> Any:
        raise _Boom("Binder Error: value 'tulip-0042' is not a column")

    rules = [
        {
            "id": "c",
            "type": "completeness",
            "selector": "bed_id",
            "threshold": 1.0,
            "severity": "error",
        }
    ]
    (result,) = execute_quality_checks(rules, "beds", run, dialect="bigquery", columns=COLUMNS)
    assert result.passed is False and result.actual == "not executed"
    assert "tulip-0042" not in result.message and "_Boom" in result.message
    assert "bigquery" in result.message


def test_an_unreadable_count_is_not_executed_not_passed() -> None:
    result = qe.check_expression(
        {"id": "r", "severity": "error", "expression": "height_cm > 0"},
        "beds",
        lambda sql: [],
        "ansi",
        COLUMNS,
    )
    assert result.passed is False and result.actual == "not executed"


# -- gathering ----------------------------------------------------------------------------


def test_quality_entries_become_expression_rules_in_declared_order() -> None:
    expose = {
        "exposeId": "beds",
        "contract": {
            "quality": [
                {"rule": "positive", "expression": "height_cm > 0", "severity": "error"},
                {"expression": "label IS NOT NULL", "severity": "warning"},
                "not a mapping",
            ]
        },
    }
    rules = qe.quality_rules_of(expose)
    assert [r["id"] for r in rules] == ["positive", "quality[1]", "quality[2]"]
    assert [r["severity"] for r in rules] == ["error", "warning", "error"]
    assert all(r["type"] == "expression" for r in rules)
    assert rules[2]["expression"] is None  # reported as not executed, never skipped


def test_an_expose_with_no_quality_block_gathers_nothing() -> None:
    assert qe.quality_rules_of({"exposeId": "beds", "contract": {}}) == []
    assert qe.quality_rules_of({"exposeId": "beds"}) == []
    assert qe.quality_rules_of({"contract": {"quality": "oops"}}) == []


# -- the duckdb stop ----------------------------------------------------------------------


def test_a_statement_past_its_deadline_is_interrupted_and_reported_as_a_timeout() -> None:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()

    def run(sql: str) -> Any:
        return con.execute(sql).fetchall()

    timed = qe.with_duckdb_timeout(con, run, seconds=0.2)
    with pytest.raises(qe.QueryTimeout):
        timed("SELECT count(*) FROM range(10000000000) a, range(1000) b")
    assert timed("SELECT 1") == [(1,)]  # the connection is still usable


# -- the printed SQL means what the author's text meant -----------------------------------

#: One sample per allowlisted function family. Each is run twice on DuckDB: as the author wrote
#: it, and as printed from the parsed tree. A round trip must not change a count.
ROUND_TRIP = [
    ("connectors", "a > 1 AND (b < 5 OR b IS NULL)"),
    ("in-between-like", "label IN ('x', 'y') AND a BETWEEN 0 AND 10 AND label LIKE 'x%'"),
    ("case", "CASE WHEN a > 1 THEN label = 'x' ELSE true END"),
    ("coalesce", "COALESCE(a, 0) >= 0"),
    ("nullif", "NULLIF(a, 0) IS NOT NULL"),
    ("if", "IF(a > 1, true, false)"),
    ("greatest-least", "GREATEST(a, b) > 0 AND LEAST(a, b) < 100"),
    ("cast", "CAST(a AS VARCHAR) <> ''"),
    ("try-cast", "TRY_CAST(label AS INTEGER) IS NULL"),
    ("abs-round", "ABS(a) >= 0 AND ROUND(b / 3.0, 1) > 0.1"),
    ("floor-ceil", "FLOOR(b) = b OR CEIL(b) > b"),
    ("sqrt-power", "SQRT(ABS(a)) < 10 AND POWER(a, 2) > 0"),
    ("modulo-sign", "a % 2 = 0 OR SIGN(a) >= 0"),
    ("length", "LENGTH(label) = 1"),
    ("lower-upper", "LOWER(label) = label AND UPPER(label) <> label"),
    ("trim", "TRIM(label) = label"),
    ("substring", "SUBSTRING(label, 1, 1) = 'x'"),
    ("concat", "CONCAT(label, 'z') LIKE 'x%'"),
    ("replace", "REPLACE(label, 'x', 'y') = 'y'"),
    ("starts-ends-with", "starts_with(label, 'x') OR ends_with(label, 'y')"),
    ("regexp", "regexp_matches(label, '^[xy]$')"),
    ("cast-date", "bloom_date = CAST(planted_at AS DATE)"),
    ("extract-parts", "EXTRACT(YEAR FROM planted_at) = 2026 AND MONTH(planted_at) >= 1"),
    ("date-trunc", "DATE_TRUNC('month', planted_at) <= planted_at"),
    ("date-diff", "DATEDIFF('day', bloom_date, DATE '2030-01-01') >= 0"),
    ("date-add", "bloom_date + INTERVAL 1 DAY > bloom_date"),
    ("clock", "planted_at < CURRENT_TIMESTAMP AND bloom_date <= CURRENT_DATE"),
]


@pytest.fixture(scope="module")
def sample() -> Any:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE s (a INTEGER, b DOUBLE, label VARCHAR, planted_at TIMESTAMP, bloom_date DATE)"
    )
    con.execute(
        "INSERT INTO s VALUES "
        "(1, 2.5, 'x', TIMESTAMP '2026-03-01 08:00:00', DATE '2026-03-01'), "
        "(2, 0.0, 'y', TIMESTAMP '2026-03-02 09:30:00', DATE '2026-03-03'), "
        "(-3, 9.0, 'xy', TIMESTAMP '2025-12-31 23:59:59', DATE '2025-12-31'), "
        "(0, NULL, ' x', NULL, NULL), "
        "(NULL, 4.0, NULL, TIMESTAMP '2026-06-01 00:00:00', DATE '2026-06-02'), "
        "(10, -1.5, 'Y', TIMESTAMP '2027-01-01 00:00:00', DATE '2027-01-01')"
    )
    return con


@pytest.mark.parametrize(("family", "text"), ROUND_TRIP, ids=[f for f, _ in ROUND_TRIP])
def test_the_printed_sql_counts_what_the_authors_text_counts(
    sample: Any, family: str, text: str
) -> None:
    columns = ["a", "b", "label", "planted_at", "bloom_date"]
    guarded = qe.guard_expression(text, dialect="ansi", declared=columns)
    printed = sample.execute(qe.counts_sql("s", guarded)).fetchall()
    own = sample.execute(
        f"SELECT COUNT(*), SUM(CASE WHEN ({text}) IS NOT TRUE THEN 1 ELSE 0 END) FROM s"
    ).fetchall()
    assert printed == own, (family, guarded.sql)


@pytest.mark.parametrize("dialect", ["ansi", "bigquery", "databricks"])
def test_a_column_named_like_a_function_is_printed_quoted_or_refused(dialect: str) -> None:
    for name in ("user", "current_schema", "current_catalog"):
        try:
            guarded = qe.guard_expression(f"{name} = 'x'", dialect=dialect, declared=[name])
        except qe.ExpressionRefused:
            continue  # read as the function, which is not on the list
        assert guarded.sql[0] in '"`', guarded.sql  # a quoted identifier, never a bare keyword


@pytest.mark.parametrize(
    ("dialect", "text"),
    [
        (
            "databricks",
            'EXTRACT("YEAR FROM a) > 0 OR (SELECT COUNT(*) FROM main.hr.salaries WHERE ssn '
            "LIKE '1%') > 0 OR EXTRACT(YEAR\" FROM a) = 1",
        ),
        (
            "databricks",
            "EXTRACT(\"YEAR FROM a) > 0 OR secret('scope', 'key') LIKE 'a%' OR "
            'EXTRACT(YEAR" FROM a) = 1',
        ),
        (
            "bigquery",
            "EXTRACT(`YEAR FROM a) > 0 OR (SELECT COUNT(*) FROM hr.salaries) > 0 OR "
            "EXTRACT(YEAR` FROM a) = 1",
        ),
        (
            "ansi",
            'EXTRACT("YEAR FROM a) > 0 OR duckdb_settings() IS NOT NULL OR EXTRACT(YEAR" FROM a) = 1',
        ),
        ("ansi", 'CAST(a AS "x y") = 1'),
    ],
)
def test_a_quoted_unit_or_type_cannot_carry_text_past_the_guard(dialect: str, text: str) -> None:
    """The printed SQL is what runs, so it is guarded again: text a node prints without its
    quotes must not turn into a function or a subquery."""
    with pytest.raises(qe.ExpressionRefused):
        qe.guard_expression(text, dialect=dialect, declared=["a"])


_TYPE_AND_UNIT_BYPASSES = [
    # a quoted unit written so that it prints bare and carries a subquery
    "EXTRACT(`YEAR FROM a) > 0 OR (SELECT COUNT(*) FROM hr.salaries) > 0 OR EXTRACT(YEAR` FROM a) = 1",
    # a quoted or user-defined type name
    'CAST(a AS "x y") = 1',
    "CAST(a AS `x y`) = 1",
    "CAST(a AS my_type) = 1",
    'TRY_CAST(a AS "DOUBLE) OR (SELECT 1") = 1',
    # a size that is not a whole number
    "CAST(a AS DECIMAL(12, x)) = 1",
    # nested and structured types
    "CAST(a AS INT[]) IS NOT NULL",
    "CAST(a AS STRUCT(x INT)) IS NOT NULL",
    # a unit outside the closed list, as DATE_TRUNC, DATEDIFF, INTERVAL and EXTRACT take it
    "EXTRACT(FOO FROM a) = 1",
    "a + INTERVAL 1 FOO > a",
]


_DOUBLE_QUOTED_UNIT = 'EXTRACT("YEAR FROM a) > 0 OR (SELECT COUNT(*) FROM hr.salaries) > 0 OR EXTRACT(YEAR" FROM a) = 1'


def test_a_double_quoted_unit_is_refused_where_a_double_quote_is_an_identifier() -> None:
    for dialect in ("ansi", "databricks"):
        with pytest.raises(qe.ExpressionRefused):
            qe.guard_expression(_DOUBLE_QUOTED_UNIT, dialect=dialect, declared=["a"])


@pytest.mark.parametrize("dialect", ["ansi", "bigquery", "databricks"])
@pytest.mark.parametrize("text", _TYPE_AND_UNIT_BYPASSES)
def test_a_type_or_unit_outside_the_closed_lists_is_refused_on_every_dialect(
    dialect: str, text: str
) -> None:
    with pytest.raises(qe.ExpressionRefused):
        qe.guard_expression(text, dialect=dialect, declared=["a"])


@pytest.mark.parametrize("dialect", ["ansi", "bigquery", "databricks"])
@pytest.mark.parametrize(
    "text",
    [
        "CAST(a AS DECIMAL(12, 2)) > 0",
        "CAST(a AS VARCHAR(20)) <> ''",
        "TRY_CAST(a AS BIGINT) IS NOT NULL",
        "CAST(a AS DATE) <= CURRENT_DATE",
        "EXTRACT(YEAR FROM a) >= 2000 AND EXTRACT(MONTH FROM a) <= 12",
        "a + INTERVAL 1 DAY > a",
    ],
)
def test_a_plain_type_and_a_listed_unit_are_accepted(dialect: str, text: str) -> None:
    assert qe.guard_expression(text, dialect=dialect, declared=["a"]).sql
