# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Spark or Databricks identifier never holds ``${``.

``spark.sql()`` replaces ``${env:X}``, ``${system:x}`` and ``${spark:x}`` anywhere in a
statement, backticked identifiers included, before it parses it, and an unresolved column error
quotes the result. A contract column named ``${env:NAME}`` would be read from the server's
environment. The identifier helper refuses such a name on those two engines, so neither the DDL
emitters nor ``judge_rules`` can write one. Other engines read ``${`` as ordinary text.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build import fluid_sql
from fluid_build.providers._sql_safety import quote_identifier_for
from tests.data_rules.test_judge_rules import _expose

pytestmark = pytest.mark.unit

NAMES = ["${env:NAME}", "a${spark:x}b", "${", "x${"]


@pytest.mark.parametrize("dialect", ["databricks", "spark", "Databricks", " SPARK "])
@pytest.mark.parametrize("name", NAMES)
def test_a_spark_identifier_holding_a_substitution_is_refused(dialect, name):
    with pytest.raises(ValueError) as err:
        quote_identifier_for(dialect, name)
    message = str(err.value)
    assert "${" in message
    assert "env:NAME" not in message and "spark:x" not in message  # the name is not repeated


def test_the_sql_one_renderer_names_columns_through_the_same_refusal():
    from fluid_build.fluid_sql._render import sql_name

    with pytest.raises(ValueError, match=r"\$\{"):
        sql_name("databricks", "${env:NAME}")
    assert sql_name("databricks", "amount") == "`amount`"


@pytest.mark.parametrize("dialect", ["databricks", "spark"])
def test_a_spark_identifier_without_one_is_quoted_as_before(dialect):
    assert quote_identifier_for(dialect, "Net $ Amount{") == "`Net $ Amount{`"
    assert quote_identifier_for(dialect, "a`b") == "`a``b`"


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "snowflake", "bigquery", "athena"])
def test_other_engines_read_a_dollar_brace_as_text(dialect):
    assert "${env:NAME}" in quote_identifier_for(dialect, "${env:NAME}")


class _Cursor:
    def __init__(self) -> None:
        self.seen: List[str] = []

    def execute(self, sql: str) -> None:
        self.seen.append(sql)

    def fetchall(self) -> list:
        return [(0, 0, 1)]


def _contract(column: str) -> Dict[str, Any]:
    quoted = '"' + column + '"'
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "p",
        "name": "p",
        "exposes": [
            _expose(
                "t",
                [{"name": column, "type": "integer"}],
                [{"id": "positive", "check": quoted + " > 0"}],
            )
        ],
    }


def test_judge_rules_on_databricks_writes_no_query_for_a_column_named_as_a_substitution():
    """The rule cannot be written, so it is skipped and nothing reaches the connection."""
    cursor = _Cursor()
    verdicts = fluid_sql.judge_rules(cursor, _contract("${env:TOKEN}"), dialect="databricks")
    assert verdicts == {
        "positive": {"covered": None, "violating": None, "holds": None, "skipped": "unsupported"}
    }
    assert cursor.seen == []


def test_judge_rules_on_duckdb_still_judges_that_column():
    cursor = _Cursor()
    verdicts = fluid_sql.judge_rules(cursor, _contract("${env:TOKEN}"), dialect="duckdb")
    assert verdicts["positive"]["holds"] is True and len(cursor.seen) == 1


def test_judge_rules_on_databricks_judges_an_ordinary_column():
    cursor = _Cursor()
    verdicts = fluid_sql.judge_rules(cursor, _contract("amount"), dialect="databricks")
    assert verdicts["positive"]["holds"] is True and "`amount`" in cursor.seen[0]
