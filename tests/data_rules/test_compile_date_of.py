# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A rule that states the date of a timestamp (FLUID SQL/1 ``DATE(ts)``), compiled and counted.

DuckDB runs the compiled query on seeded rows, so a row whose date is one day off the date of
its timestamp is counted as violating; every dialect's query parses with sqlglot.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build import fluid_sql as fs
from fluid_build.data_rules._compile import EXECUTABLE, compile_rules

pytestmark = pytest.mark.unit

duckdb = pytest.importorskip("duckdb")


def _readings() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "x",
        "name": "x",
        "exposes": [
            {
                "exposeId": "readings",
                "binding": {"platform": "local", "format": "parquet"},
                "contract": {
                    "schema": [
                        {"name": "reading_ts", "type": "timestamp"},
                        {"name": "reading_date", "type": "date"},
                    ],
                    "invariants": [
                        {
                            "id": "date_of_ts",
                            "check": "reading_date = DATE(reading_ts)",
                            "mustBe": 100,
                            "unit": "percent",
                        }
                    ],
                },
            }
        ],
    }


def _db(statements: List[str]) -> Any:
    db = duckdb.connect()
    for statement in statements:
        db.execute(statement)
    return db


def test_a_row_whose_date_is_a_day_off_violates_the_date_of_its_timestamp() -> None:
    db = _db(
        [
            "CREATE TABLE readings (reading_ts TIMESTAMP, reading_date DATE)",
            (
                "INSERT INTO readings VALUES "
                "('2026-03-01 23:59:59.999999','2026-03-01'),"  # holds
                "('2026-03-01 00:00:00','2026-03-01'),"  # holds
                "('2026-03-01 23:00:00','2026-03-02'),"  # a day late
                "('2026-03-02 00:00:00','2026-03-01'),"  # a day early
                "(NULL,'2026-03-01')"  # a NULL timestamp makes the comparison FALSE (RFC 2.5)
            ),
        ]
    )
    (rule,) = compile_rules(_readings())
    assert rule.status == EXECUTABLE and rule.counts is not None
    table = lambda e: fs.sql_name("duckdb", e)  # noqa: E731
    covered, violating = db.execute(rule.counts(table)).fetchone()
    assert (covered, violating) == (5, 3)


@pytest.mark.parametrize("dialect", fs.DIALECTS)
def test_the_date_of_a_timestamp_compiles_in_every_dialect(dialect: str) -> None:
    sqlglot = pytest.importorskip("sqlglot")
    (rule,) = compile_rules(_readings(), dialect=dialect)
    assert rule.status == EXECUTABLE and rule.counts is not None
    table = lambda e: fs.sql_name(dialect, e)  # noqa: E731
    sql = rule.counts(table)
    assert "AS DATE)" in sql
    sqlglot.parse_one(sql, read={"postgres": "postgres", "athena": "athena"}.get(dialect, dialect))


def test_the_generated_dbt_tests_carry_the_date_of_a_timestamp_for_every_adapter() -> None:
    from fluid_build.data_rules import _dbt

    tests, skipped = _dbt.rule_tests(_readings(), lambda e: e)
    assert skipped == []
    (entry,) = tests["readings"]
    sql = entry["fluid_rule"]["sql"]
    assert set(sql) == set(_dbt.ADAPTERS)
    assert all("AS DATE)" in text for text in sql.values())
