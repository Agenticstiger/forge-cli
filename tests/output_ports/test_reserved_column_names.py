# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column whose name is a word the engine reserves (``order``, ``user``) can be read, grouped
by, filtered on and joined on through ``query``, and a statement without one is as it was."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.output_ports.mcp.drivers import build_driver
from fluid_build.output_ports.mcp.drivers.base import guard_against_injection_markers
from fluid_build.output_ports.mcp.query_compiler import (
    QueryValidationError,
    RelatedTable,
    _reserved_words,
    compile_semantic_query,
)

pytestmark = pytest.mark.unit


def _loans(path: str, **extra: Any) -> Dict[str, Any]:
    """Loans of a library, in the order they were made, by the user who made them."""
    columns = [("order", "integer"), ("user", "string"), ("branch", "string"), ("end", "date")]
    return {
        "exposeId": "loans",
        "kind": "table",
        "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": path, "table": "loans"},
        },
        "semantics": {
            "measures": [
                {"name": "loans", "agg": "count", "expr": "branch"},
                {"name": "order", "agg": "max"},
            ],
            "metrics": [{"name": "last_order", "type": "simple", "measure": "order"}],
            "dimensions": [
                {"name": "user", "type": "categorical"},
                {"name": "borrower", "type": "categorical", "expr": "user"},
                {"name": "end", "type": "time", "typeParams": {"timeGranularity": "month"}},
            ],
            "relationships": [
                {
                    "name": "branch_then",
                    "to": "branches",
                    "fromColumns": ["order"],
                    "toColumns": ["group"],
                    "cardinality": "many_to_one",
                    "asOf": "end",
                }
            ],
        },
        **extra,
    }


def _branches(path: str) -> Dict[str, Any]:
    """The versions of a branch, whose key and window are reserved words too."""
    columns = [("group", "integer"), ("from", "date"), ("to", "date"), ("table", "string")]
    window = [("from", "isStart"), ("to", "isEnd")]
    return {
        "exposeId": "branches",
        "kind": "table",
        "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
        "binding": {
            "platform": "local",
            "format": "csv",
            "location": {"path": path, "table": "branches"},
        },
        "semantics": {
            "entities": [{"name": "group", "type": "natural"}],
            "dimensions": [
                {"name": name, "type": "time", "typeParams": {"validityParams": {part: True}}}
                for name, part in window
            ],
        },
    }


_RESTRICTED = {
    "authz": {
        "columnRestrictions": [
            {"principal": "group:readers", "columns": ["branch"], "access": "deny"}
        ]
    }
}
_FILTERED = {"authz": {"rowFilters": [{"principal": "group:readers", "where": "branch = 'north'"}]}}


@pytest.mark.parametrize("policy", [None, _RESTRICTED, _FILTERED], ids=["open", "columns", "rows"])
def test_duckdb_reads_groups_and_filters_by_reserved_names(
    policy: Optional[Dict[str, Any]], tmp_path: Path
) -> None:
    pytest.importorskip("duckdb")
    path = tmp_path / "loans.csv"
    path.write_text(
        "order,user,branch,end\n1,ada,north,2026-01-10\n2,ada,north,2026-01-20\n"
        "3,bo,north,2026-02-01\n",
        encoding="utf-8",
    )
    expose = _loans(str(path), **({"policy": policy} if policy else {}))
    contract = {"exposes": [expose]}
    driver = build_driver(expose=expose, contract=contract)

    def ask(**question: Any) -> List[Dict[str, Any]]:
        compiled = compile_semantic_query(
            expose=expose,
            contract=contract,
            limit=10,
            table_reference=driver.descriptor().table_reference,
            dialect="duckdb",
            restricted_columns=driver.restricted_columns,
            caller_attributes={"principal": "group:readers"},
            **question,
        )
        return list(driver.query(compiled=compiled).rows)

    assert ask(measure="order", dimensions=["user"]) == [
        {"user": "bo", "order": 3},
        {"user": "ada", "order": 2},
    ]
    assert ask(metric="last_order", dimensions=["borrower"], filters={"user": "ada"}) == [
        {"borrower": "ada", "last_order": 2}
    ]
    assert ask(measure="order", filters={"order": 1}) == [{"order": 1}]
    months = [row["order"] for row in ask(measure="order", dimensions=["end"])]
    assert months == [3, 2]


def test_duckdb_joins_as_of_on_reserved_names(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    loans, branches = tmp_path / "loans.csv", tmp_path / "branches.csv"
    loans.write_text(
        "order,user,branch,end\n1,ada,n,2026-01-10\n1,bo,n,2026-03-10\n", encoding="utf-8"
    )
    branches.write_text(
        "group,from,to,table\n1,2026-01-01,2026-02-01,old\n1,2026-02-01,2027-01-01,new\n",
        encoding="utf-8",
    )
    expose, target = _loans(str(loans)), _branches(str(branches))
    driver = build_driver(expose=expose, contract={"exposes": [expose, target]})
    compiled = compile_semantic_query(
        expose=expose,
        contract={"exposes": [expose, target]},
        measure="loans",
        dimensions=["user", "branch_then.table"],
        limit=10,
        table_reference=driver.descriptor().table_reference,
        dialect="duckdb",
        related={"branch_then": RelatedTable(target, driver.related_table_reference(target))},
    )

    rows = driver.query(compiled=compiled).rows

    assert sorted((row["user"], row["branch_then_table"]) for row in rows) == [
        ("ada", "old"),
        ("bo", "new"),
    ]


_QUOTED = {
    "duckdb": ('"order"', '"user"'),
    "postgres": ('"order"', '"user"'),
    "snowflake": ('"ORDER"', "user"),
    "bigquery": ("`order`", "user"),
    "athena": ('"order"', "user"),
}


@pytest.mark.parametrize("dialect", _QUOTED)
def test_each_engine_gets_its_own_reserved_words_quoted(dialect: str) -> None:
    import sqlglot

    order, user = _QUOTED[dialect]
    compiled = compile_semantic_query(
        expose=_loans("loans.csv"),
        measure="order",
        dimensions=["user"],
        filters={"order": 1},
        limit=10,
        table_reference="loans",
        dialect=dialect,
        restricted_columns=("branch",),
    )

    sql = compiled.render_sql_for_dialect(dialect)
    assert f"MAX({order}) AS {order}" in sql
    assert f"{user} AS {user}" in sql and f"GROUP BY {user}\n" in sql
    assert f"(({order}) = " in sql and f"ORDER BY {order} DESC, {user} ASC" in sql
    assert f"SELECT {order}, {user}, " in sql
    guard_against_injection_markers(sql, dialect=dialect)
    read = {"athena": "trino"}.get(dialect, dialect)
    bound = re.sub(r"%\(p_0\)s|[:@]p_0|\?", "1", sql)
    assert sqlglot.parse_one(bound, read=read)
    assert list(compiled.columns) == ["user", "order"]


@pytest.mark.parametrize("dialect", [None, *_QUOTED])
def test_a_statement_without_a_reserved_name_has_no_quotes(dialect: Optional[str]) -> None:
    expose = _loans("loans.csv")
    expose["semantics"]["dimensions"].append(
        {"name": "today", "type": "time", "expr": "current_date"}
    )
    sql = compile_semantic_query(
        expose=expose,
        measure="loans",
        dimensions=["branch", "today"],
        filters={"branch": "north"},
        limit=10,
        table_reference="loans",
        dialect=dialect,
    ).sql
    assert '"' not in sql and "`" not in sql
    assert "current_date AS today" in sql  # the contract's own SQL, no column of that name


def test_a_reserved_name_that_is_restricted_is_still_refused() -> None:
    for question in ({"dimensions": ["user"]}, {"filters": {"user": "ada"}}):
        with pytest.raises(QueryValidationError, match="restricted"):
            compile_semantic_query(
                expose=_loans("loans.csv"),
                measure="loans",
                limit=10,
                table_reference="loans",
                dialect="postgres",
                restricted_columns=("user",),
                **question,
            )


def test_a_column_named_like_a_statement_does_not_stop_the_others(tmp_path: Path) -> None:
    """The driver refuses a statement word (``show``, ``update``) in a statement's body, quoted
    too. The projection may name such a column; a question that names it is refused."""
    pytest.importorskip("duckdb")
    path = tmp_path / "loans.csv"
    path.write_text("show,title,branch\nopera,Aida,north\n", encoding="utf-8")
    expose = _loans(str(path), policy=_RESTRICTED)
    names = ("show", "title", "branch")
    expose["contract"]["schema"] = [{"name": name, "type": "string"} for name in names]
    expose["semantics"] = {"measures": [{"name": "titles", "agg": "count", "expr": "title"}]}
    driver = build_driver(expose=expose, contract={"exposes": [expose]})

    def ask(**question: Any) -> Any:
        compiled = compile_semantic_query(
            expose=expose,
            measure="titles",
            limit=10,
            table_reference=driver.descriptor().table_reference,
            dialect="duckdb",
            restricted_columns=driver.restricted_columns,
            **question,
        )
        return driver.query(compiled=compiled).rows

    assert ask() == ({"titles": 1},)
    with pytest.raises(ValueError, match="banned keyword"):
        ask(dimensions=["show"])


def test_duckdbs_own_reserved_words_are_all_known() -> None:
    duckdb = pytest.importorskip("duckdb")
    rows = duckdb.sql(
        "SELECT keyword_name FROM duckdb_keywords() "
        "WHERE keyword_category IN ('reserved', 'type_function')"
    ).fetchall()
    # One word is left out where sqlglot's list lacks it: an option of VACUUM and COPY.
    missing = {row[0].lower() for row in rows} - _reserved_words("duckdb")
    assert len(missing) <= 1, missing


def test_the_words_an_older_sqlglot_does_not_list_are_quoted_too() -> None:
    assert {"asc", "desc", "group", "left", "show"} <= _reserved_words("duckdb")
    assert {"current_date", "grouping", "localtime", "unnest"} <= _reserved_words("trino")
