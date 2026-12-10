# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A PIVOT without an IN list, on DuckDB 1.5.x, is read from the raw input.

DuckDB 1.5.x rewrites such a PIVOT into a CREATE whose text is empty, so there is no parser text
to read and the checks read the input as it is. A Unicode space or format character inside a
string, a quoted name or a comment changes no token and is fine; one outside them could join a
word to the name after it, and is refused. A refused call inside the PIVOT is refused too.
"""

from __future__ import annotations

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.providers._duckdb_compat import query_relation  # noqa: E402
from fluid_build.providers._duckdb_sandbox import (  # noqa: E402
    DuckDBAllowlist,
    DuckDBSandboxError,
    secure_duckdb_connect,
)

NB, ZWJ, ZW = " ", "‍", "​"
BASE = "PIVOT (SELECT * FROM (VALUES ({v},1),('b',2)) t(k,v)) ON k USING sum(v)"

LEGIT = [
    BASE.format(v="'a'"),
    BASE.format(v="'São" + NB + "Paulo'"),
    BASE.format(v="'\U0001f469" + ZWJ + "\U0001f4bb'"),
    "-- note:" + NB + "totals\n" + BASE.format(v="'a'"),
    BASE.replace("t(k,v)", 't("k' + ZW + '",v)')
    .replace("ON k", 'ON "k' + ZW + '"')
    .format(v="'a'"),
    "CREATE TABLE p AS " + BASE.format(v="'São" + NB + "Paulo'"),
    # a comment after a token (DuckDB 1.5 folds it into the span of the token before it)
    "PIVOT (SELECT * FROM (VALUES ('a',1),('b',2)) t(k,v)) /* n" + NB + "x */ ON k USING sum(v)",
    "PIVOT (SELECT * FROM (VALUES ('a',1),('b',2)) t(k,v)) /* n" + ZW + "x */ ON k USING sum(v)",
    BASE.format(v="'a'") + " -- note" + NB + "x",
    "PIVOT (SELECT * FROM (VALUES ('a',1),('b',2)) t(k,v)) -- n" + NB + "x\nON k USING sum(v)",
    "CREATE TABLE p AS PIVOT (SELECT * FROM (VALUES ('a',1),('b',2)) t(k,v) /* "
    + NB
    + " */) ON k USING sum(v)",
    "/* n" + NB + "x */ " + BASE.format(v="'a'"),
]

BYPASS = [
    BASE.format(v="'a'") + "; SELECT" + NB + "current_setting('threads')",
    BASE.format(v="'a'") + "; SELECT " + ZW + "current_setting('threads')",
    "PIVOT (SELECT current_setting('threads') AS k, 1 AS v) ON k USING sum(v)",
    "PIVOT (SELECT * FROM" + NB + "query('SELECT 1 AS k, 2 AS v')) ON k USING sum(v)",
]


@pytest.mark.parametrize("sql", LEGIT)
def test_a_pivot_with_a_space_like_character_inside_text_still_runs(sql: str) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        rel = query_relation(con, sql)
        if rel is not None:
            rel.fetchall()
    finally:
        con.close()


@pytest.mark.parametrize("sql", BYPASS)
def test_a_pivot_that_calls_a_refused_name_is_refused(sql: str) -> None:
    con = secure_duckdb_connect(":memory:", allow=DuckDBAllowlist.none())
    try:
        with pytest.raises(DuckDBSandboxError):
            query_relation(con, sql)
    finally:
        con.close()
