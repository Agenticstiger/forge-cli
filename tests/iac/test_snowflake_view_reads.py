# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake view the module makes waits for the tables and views its body reads.

Without the dependency OpenTofu may create the view before its table, and Snowflake refuses a
view over a relation that does not exist yet ("object does not exist or not authorized"), so the
first apply of a contract with a table and an expose view over it failed half way.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.providers.snowflake_view_reads import read_names

pytestmark = pytest.mark.unit

PLUGIN = get_iac_plugin("snowflake")


def _table(table: str = "SITES", *, database: str = "GARDEN", schema: str = "S") -> Dict[str, Any]:
    return {
        "exposeId": table.lower(),
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": schema, "table": table},
        },
        "contract": {"schema": [{"name": "SITE_ID", "type": "integer"}]},
    }


def _view(query: str, name: str = "SITES_V", *, schema: str = "S") -> Dict[str, Any]:
    return {
        "exposeId": name.lower(),
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_view",
            "location": {"database": "GARDEN", "schema": schema, "view": name, "query": query},
        },
    }


def _depends(*exposes: Dict[str, Any], actions: Optional[List[Any]] = None) -> Dict[str, Any]:
    """Each view of the module, by its relation name, to what it depends on."""
    module = PLUGIN.emit({"id": "garden.sites", "exposes": list(exposes)}, actions or [])
    return {
        body["name"]: list(body.get("depends_on") or [])
        for body in module["snowflake_view"].values()
    }


SITES = "snowflake_table.garden_sites_GARDEN_S_SITES"
PLOTS = "snowflake_table.garden_sites_GARDEN_S_PLOTS"


def test_an_expose_view_waits_for_the_table_its_body_reads() -> None:
    """The view comes after its table, wherever the contract lists it."""
    view = _view('SELECT SITE_ID FROM "GARDEN"."S"."SITES"')
    assert _depends(view, _table()) == {"SITES_V": [SITES]}
    assert _depends(_table(), view) == {"SITES_V": [SITES]}


@pytest.mark.parametrize(
    "query",
    [
        "SELECT site_id FROM sites",
        "SELECT site_id FROM s.sites",
        "SELECT site_id FROM garden.s.sites",
        'SELECT "SITE_ID" FROM "SITES"',
        "WITH open AS (SELECT * FROM sites) SELECT * FROM open",
        "SELECT * FROM (SELECT * FROM sites) AS x",
        "SELECT 1 AS one UNION ALL SELECT site_id FROM sites",
        "SELECT * FROM t WHERE EXISTS (SELECT 1 FROM sites)".replace("t WHERE", "sites WHERE"),
    ],
    ids=["unqualified", "schema", "database", "quoted", "cte", "derived", "union", "exists"],
)
def test_names_resolve_as_snowflake_resolves_them(query: str) -> None:
    assert _depends(_view(query), _table()) == {"SITES_V": [SITES]}


def test_a_quoted_lower_case_name_is_another_relation() -> None:
    """``"sites"`` is not ``SITES``: no dependency on the module's ``SITES``."""
    assert _depends(_view('SELECT * FROM "sites"'), _table()) == {"SITES_V": []}


def test_a_relation_outside_the_module_adds_no_dependency() -> None:
    assert _depends(_view("SELECT * FROM other_db.s.sites"), _table()) == {"SITES_V": []}


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM IDENTIFIER('GARDEN.S.SITES')",
        "SELECT * FROM TABLE(GENERATOR(ROWCOUNT => 3))",
        "SELECT FROM WHERE",
    ],
    ids=["identifier", "table function", "unparseable"],
)
def test_a_body_that_cannot_be_read_waits_for_every_table(query: str) -> None:
    assert _depends(_view(query), _table(), _table("PLOTS")) == {"SITES_V": [PLOTS, SITES]}


def test_a_view_waits_for_a_view_it_reads_and_an_unread_body_waits_for_tables_only() -> None:
    """A readable body may read another view; an unreadable one waits for the tables only, so
    two views never wait for each other."""
    depends = _depends(
        _table(),
        _view("SELECT * FROM sites", "SITES_V"),
        _view("SELECT * FROM sites_v", "OPEN_SITES"),
        _view("SELECT * FROM IDENTIFIER('X')", "ODD"),
    )
    assert depends["OPEN_SITES"] == ["snowflake_view.garden_sites_GARDEN_S_SITES_V"]
    assert depends["ODD"] == [SITES]


def test_a_planned_view_waits_too_and_keeps_its_own_dependencies() -> None:
    action = {
        "op": "sf.view.ensure",
        "name": "OPEN_SITES",
        "database": "GARDEN",
        "schema": "S",
        "query": "SELECT * FROM sites",
    }
    module = PLUGIN.emit({"id": "garden.sites", "exposes": [_table()]}, [action])
    (body,) = module["snowflake_view"].values()
    assert SITES in body["depends_on"]


def test_read_names_reads_each_relation_once() -> None:
    names = read_names(
        'SELECT * FROM a JOIN "B" USING (id) JOIN s2.c USING (id) JOIN a AS again USING (id)',
        "DB",
        "S",
    )
    assert names == frozenset({("DB", "S", "A"), ("DB", "S", "B"), ("DB", "S2", "C")})
    assert read_names("", "DB", "S") is None and read_names(None, "DB", "S") is None


@pytest.mark.parametrize(
    "query, waits",
    [
        ("SELECT " + "(" * 3000 + "1" + ")" * 3000 + " FROM sites", [PLOTS, SITES]),
        ("SELECT " + ", ".join(f"c{i}" for i in range(20000)) + " FROM sites", [PLOTS, SITES]),
        ("SELECT * FROM sites; DROP TABLE sites", [PLOTS, SITES]),
        ("DROP TABLE sites", [PLOTS, SITES]),
        ("SELECT * FROM straße", [PLOTS, SITES]),
        ("SELECT $1 FROM @garden_stage", [PLOTS, SITES]),
        ("SELECT $$ FROM sites $$", []),
    ],
    ids=[
        "deep nesting",
        "huge",
        "two statements",
        "not a query",
        "outside ascii unquoted",
        "a stage",
        "dollar quoted text",
    ],
)
def test_an_unreadable_body_never_stops_the_emit_and_waits_for_every_table(
    query: str, waits: List[str]
) -> None:
    """A body that cannot be read as one query of resolvable names is read as reading every
    table: the view waits for all of them, and nothing raises past the emit. Dollar quoted text
    is a literal, and reads nothing."""
    assert _depends(_view(query), _table(), _table("PLOTS"))["SITES_V"] == waits


@pytest.mark.parametrize(
    "query",
    [
        "SELECT /* FROM plots */ 'FROM plots' AS x -- FROM plots\nFROM sites",
        "SELECT * FROM sites WHERE note = '\x00\u202e FROM plots'",
    ],
    ids=["comments", "control characters in text"],
)
def test_comments_and_quoted_text_do_not_count_as_relations(query: str) -> None:
    assert _depends(_view(query), _table(), _table("PLOTS")) == {"SITES_V": [SITES]}


def test_a_body_longer_than_the_bound_is_not_parsed() -> None:
    from fluid_build.iac.providers import snowflake_view_reads

    long = "SELECT * FROM sites WHERE " + " OR ".join(["1 = 1"] * 30000)
    assert len(long) > snowflake_view_reads._MAX_BODY
    assert read_names(long, "GARDEN", "S") is None


@pytest.mark.parametrize(
    "query",
    [
        "SELECT s.*, f.value FROM sites s, LATERAL FLATTEN(input => s.tags) f",
        "SELECT * FROM sites s JOIN LATERAL (SELECT 1 AS one) l ON TRUE",
        "SELECT * FROM sites MATCH_RECOGNIZE(ORDER BY site_id MEASURES 1 AS m "
        "PATTERN (x) DEFINE x AS TRUE)",
        "WITH open AS (SELECT * FROM sites MATCH_RECOGNIZE(ORDER BY site_id MEASURES 1 AS m "
        "PATTERN (x) DEFINE x AS TRUE)) SELECT * FROM open",
    ],
    ids=["lateral flatten", "lateral subquery", "match_recognize", "match_recognize in a cte"],
)
def test_flatten_lateral_and_match_recognize_bodies_are_read(query: str) -> None:
    assert _depends(_view(query), _table()) == {"SITES_V": [SITES]}


def test_table_flatten_reads_nothing_and_another_table_function_everything() -> None:
    flatten = "SELECT f.value FROM TABLE(FLATTEN(input => PARSE_JSON('[1, 2]'))) f"
    assert read_names(flatten, "GARDEN", "S") == frozenset()
    assert read_names("SELECT * FROM TABLE(garden_udtf())", "GARDEN", "S") is None


def test_a_view_over_a_view_that_flattens_waits_for_that_view() -> None:
    depends = _depends(
        _table(),
        _view("SELECT * FROM sites", "SITES_V"),
        _view("SELECT v.*, f.value FROM sites_v v, LATERAL FLATTEN(input => v.tags) f", "TAGGED"),
    )
    assert depends["TAGGED"] == ["snowflake_view.garden_sites_GARDEN_S_SITES_V"]


def test_a_name_two_resources_share_waits_for_both() -> None:
    action = {
        "op": "sf.view.ensure",
        "name": "SITES_V",
        "database": "GARDEN",
        "schema": "S",
        "query": "SELECT * FROM sites",
    }
    module = PLUGIN.emit(
        {
            "id": "garden.sites",
            "exposes": [
                _table(),
                _view("SELECT * FROM sites"),
                _view("SELECT * FROM sites_v", "TOP"),
            ],
        },
        [action],
    )
    (top,) = [b for b in module["snowflake_view"].values() if b["name"] == "TOP"]
    assert {
        "snowflake_view.garden_sites_GARDEN_S_SITES_V",
        "snowflake_view.garden_sites_view_GARDEN_S_SITES_V",
    } <= set(top["depends_on"])


def test_a_large_module_and_a_deep_chain_of_views_are_ordered_quickly() -> None:
    import time

    from fluid_build.iac.naming import tofu_ref
    from fluid_build.iac.providers import snowflake_view_reads

    resources: Dict[str, Any] = {"snowflake_table": {}, "snowflake_view": {}}
    masks: Dict[str, Any] = {}
    for i in range(2000):
        resources["snowflake_table"][f"t{i}"] = {"database": "DB", "schema": "S", "name": f"T{i}"}
        for c in range(5):
            masks[f"t{i}_m{c}"] = {"table": tofu_ref(f"snowflake_table.t{i}.fully_qualified_name")}
    resources["snowflake_table_column_masking_policy_application"] = masks
    for i in range(40):
        reads = "T0" if i < 2 else f"V{i - 1} JOIN V{i - 2} USING (id)"
        resources["snowflake_view"][f"v{i}"] = {
            "database": "DB",
            "schema": "S",
            "name": f"V{i}",
            "statement": f"SELECT * FROM {reads}",
        }
    resources["snowflake_grant_privileges_to_account_role"] = {
        "g": {
            "on_schema_object": {"object_name": tofu_ref("snowflake_view.v39.fully_qualified_name")}
        }
    }
    started = time.perf_counter()
    reads = snowflake_view_reads.depend_on_read_relations(resources)
    snowflake_view_reads.order_grants(resources, reads)
    assert time.perf_counter() - started < 5
    assert (
        "snowflake_table.t0"
        in resources["snowflake_grant_privileges_to_account_role"]["g"]["depends_on"]
    )


@pytest.mark.parametrize(
    "query, read",
    [
        ('WITH "sites" AS (SELECT 1 AS x) SELECT * FROM sites', {("GARDEN", "S", "SITES")}),
        ('WITH gov AS (SELECT 1 AS x) SELECT * FROM "gov"', {("GARDEN", "S", "gov")}),
        (
            "SELECT * FROM (WITH sites AS (SELECT 1 AS id) SELECT * FROM sites) a "
            "JOIN sites USING (id)",
            {("GARDEN", "S", "SITES")},
        ),
        ("WITH sites AS (SELECT 1 AS id) SELECT * FROM sites", set()),
        (
            "WITH a AS (WITH sites AS (SELECT 1 AS x) SELECT * FROM sites) "
            "SELECT * FROM a JOIN sites USING (x)",
            {("GARDEN", "S", "SITES")},
        ),
    ],
    ids=[
        "quoted cte, unquoted table",
        "unquoted cte, quoted table",
        "cte in a subquery",
        "cte",
        "cte inside a cte",
    ],
)
def test_a_cte_shadows_a_table_only_where_snowflake_resolves_it_so(query: str, read: Any) -> None:
    assert read_names(query, "GARDEN", "S") == frozenset(read)


def test_tables_in_parenthesized_joins_are_read() -> None:
    query = "SELECT * FROM (sites) JOIN (plots JOIN beds ON TRUE) ON TRUE"
    assert read_names(query, "GARDEN", "S") == frozenset(
        {("GARDEN", "S", "SITES"), ("GARDEN", "S", "PLOTS"), ("GARDEN", "S", "BEDS")}
    )


def test_a_long_chain_of_views_raises_nothing_and_orders_quickly() -> None:
    import time

    from fluid_build.iac.naming import tofu_ref
    from fluid_build.iac.providers import snowflake_view_reads

    resources: Dict[str, Any] = {
        "snowflake_table": {
            "t": {"database": "DB", "schema": "S", "name": "T", "row_access_policy": [{}]}
        },
        "snowflake_view": {},
    }
    for i in range(1500):
        source = "T" if i == 0 else f"V{i - 1}"
        resources["snowflake_view"][f"v{i}"] = {
            "database": "DB",
            "schema": "S",
            "name": f"V{i}",
            "statement": f"SELECT * FROM {source}",
        }
    resources["snowflake_grant_privileges_to_account_role"] = {
        "g": {
            "on_schema_object": {
                "object_name": tofu_ref("snowflake_view.v1499.fully_qualified_name")
            }
        }
    }
    started = time.perf_counter()
    reads = snowflake_view_reads.depend_on_read_relations(resources)
    snowflake_view_reads.order_grants(resources, reads)
    assert time.perf_counter() - started < 20
    assert resources["snowflake_grant_privileges_to_account_role"]["g"]["depends_on"] == [
        "snowflake_table.t"
    ]


def test_a_body_with_too_many_ctes_is_not_scoped() -> None:
    ctes = ", ".join(f"c{i} AS (SELECT 1 AS x)" for i in range(250))
    assert read_names(f"WITH {ctes} SELECT * FROM sites", "GARDEN", "S") is None


def test_sqlglot_never_logs_the_body(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.DEBUG):
        read_names("SELECT JSON_EXTRACT_PATH_TEXT(v, '[[[secret') FROM sites", "GARDEN", "S")
    assert "secret" not in caplog.text
