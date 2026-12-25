# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated dbt model without its SQL replaces nothing.

dbt is not needed here: the check is rendered as dbt renders it, over an adapter written down below.
``test_dbt_placeholder_run.py`` runs the same cases with dbt itself, where it is installed.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._placeholder import (
    CALL,
    MACRO,
    MACRO_PATH,
    SENTENCE,
    STAGING_CHECK,
)
from fluid_build.engines.dbt.models import _any_column

pytestmark = pytest.mark.unit

PLATFORMS = {
    "snowflake": ("snowflake", "snowflake_table", {"database": "TOWN", "schema": "OWN"}),
    "bigquery": ("gcp", "bigquery_table", {"project": "town", "dataset": "own"}),
    "databricks": ("databricks", "delta_table", {"database": "town", "schema": "own"}),
    "redshift": ("redshift", "redshift_table", {"database": "town", "schema": "own"}),
    "duckdb": ("local", "parquet", {"path": "runtime/books.parquet"}),
}


def _contract(platform: str = "snowflake", consumes: bool = False, **build: Any) -> Dict[str, Any]:
    name, fmt, place = PLATFORMS[platform]
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "town.library",
        "name": "Library",
        "domain": "town",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "builds": [
            {"id": "main", "engine": "dbt", "pattern": "hybrid-reference", "repository": "./p"}
            | build
        ],
        "exposes": [
            {
                "exposeId": "books",
                "kind": "table",
                "version": "1.0.0",
                "binding": {"platform": name, "format": fmt, "location": dict(place)},
                "contract": {
                    "schema": [
                        {"name": "id", "type": "string"},
                        {"name": "day", "type": "timestamp"},
                        {"name": "two words", "type": "integer"},
                    ]
                },
            }
        ],
    }
    if consumes:
        contract["consumes"] = [{"productId": "town.raw", "exposeId": name} for name in ("a", "b")]
    return contract


def _models(contract: Dict[str, Any], intent: Any = None) -> Dict[str, str]:
    files = DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)
    return {
        path.rsplit("/", 1)[-1]: text
        for path, text in files.items()
        if path.startswith("models/") and path.endswith(".sql")
    } | {"macro": files.get(MACRO_PATH, "")}


def _code(text: str) -> str:
    """The lines that are no comment, on one line."""
    return " ".join(line for line in text.splitlines() if line and not line.startswith("--"))


# ── What a placeholder looks like ──────────────────────────────────────────


@pytest.mark.parametrize("consumes", [False, True])
@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_table_without_sql(platform: str, consumes: bool) -> None:
    models = _models(_contract(platform, consumes))
    code = _code(models["books.sql"])

    assert models["macro"] == MACRO
    # The check stands before the select, and what is selected is no row, on every adapter.
    assert code.index(CALL) < code.index("select") and code.endswith("limit 0")
    assert "dual" not in code and "where false" not in code
    assert ("from {{ ref('stg_a') }}" in code) is consumes
    expected = "string" if platform in ("bigquery", "databricks") else "varchar"
    assert f"cast(null as {expected}) as id" in code


def test_a_stage_without_sql_and_one_with_it() -> None:
    stages = [
        {"name": "raw", "outputs": ["raw"]},
        {"name": "clean", "dependsOn": ["raw"], "outputs": ["clean"]},
        {"name": "done", "outputs": ["books"], "properties": {"sql": "select 1 as id"}},
    ]
    models = _models(_contract(pattern="multi-stage", properties={"stages": stages}))

    assert _code(models["raw.sql"]).endswith(f"{CALL} select     1 as placeholder limit 0")
    assert _code(models["clean.sql"]).endswith("select     * from {{ ref('raw') }} limit 0")
    assert CALL in models["clean.sql"] and CALL not in models["books.sql"]


def test_sql_of_ones_own_gets_no_check() -> None:
    models = _models(_contract(pattern="embedded-logic", properties={"sql": "select 1 as id"}))
    assert CALL not in "".join(models.values()) and models["macro"] == ""


def test_the_layout_of_a_forged_model() -> None:
    """The select that a modelling layout puts where nothing is known yet, alone or as the way out
    of a select that reads a source."""
    empty = 'select\n    cast(null as varchar) as "day"\nwhere false'
    given = {"sql": empty, "columns": [("day", "timestamp")], "todo": "Write it"}
    reads = "{% if _rel is not none %}\nselect 1\n{% else %}\n" + empty + "\n{% endif %}"
    intent = TransformationIntent(
        stages=[
            {"name": "hub_a", "layer": "staging", "sql": empty, "placeholder": given},
            {"name": "hub_b", "layer": "staging", "sql": reads, "placeholder": given},
            {"name": "hub_c", "layer": "staging", "sql": "select 2 as x", "placeholder": given},
            {"name": "hub_d", "layer": "staging", "sql": ""},
        ],
        data_modeling_technique="data_vault_2",
    )
    models = _models(_contract("bigquery"), intent)

    assert "cast(null as timestamp) as {{ adapter.quote(" in models["hub_a.sql"]
    way_out = models["hub_b.sql"].partition("{% else %}")
    assert CALL not in way_out[0] and CALL in way_out[2] and "limit 0\n{% endif %}" in way_out[2]
    assert CALL not in models["hub_c.sql"] and CALL in models["hub_d.sql"]
    assert "where false" not in "".join(models.values())


def test_what_a_source_calls_its_tables_and_columns_is_not_run() -> None:
    empty = "select 1 where false"
    columns = [("reader's note", "varchar"), ("{{ run_query('x') }}", "varchar")]
    given = {"sql": empty, "columns": columns, "todo": "of\n{{ run_query('x') }}"}
    stage = {"name": "hub_a", "layer": "staging", "sql": empty, "placeholder": given}
    intent = TransformationIntent(stages=[stage], data_modeling_technique="data_vault_2")

    text = _models(_contract(), intent)["hub_a.sql"]

    assert "-- TODO: Write the transformation\n" in text
    assert """{{ adapter.quote("reader's note") }}""" in text
    # As text inside a string of the call that quotes it, never as an expression of its own.
    assert text.count("run_query") == 1 and """adapter.quote("{{ run_query('x') }}")""" in text


# ── What the check does ────────────────────────────────────────────────────


class _Stopped(Exception):
    pass


def _check(
    there: Optional[str],
    rows: int = 0,
    materialized: str = "table",
    command: str = "run",
    call: str = CALL,
    warehouse: str = "default",
    answers: Any = (),
    bq_table: Any = None,
    database: str = "town",
    logged: Optional[List[str]] = None,
) -> List[str]:
    """Render the check for a relation of the kind ``there``; the queries it made. ``answers`` are
    the rows of a query by a word it holds."""
    jinja2 = pytest.importorskip("jinja2")
    asked: List[str] = []

    class Relation:
        schema, identifier = "O'wn", "books_alias"
        is_table, is_view = there == "table", there == "view"

        def __str__(self) -> str:
            return "town.own.books"

    Relation.database = database

    def query(sql: str) -> Any:
        asked.append(sql)
        found = next((held for word, held in dict(answers).items() if word in sql), None)
        return SimpleNamespace(rows=[(1,)] * rows if found is None else found)

    def log(message: str, info: bool = False) -> str:
        assert info, "dbt keeps it from the terminal"
        if logged is not None:
            logged.append(message)
        return ""

    def stop(message: str) -> None:
        raise _Stopped(message)

    class _Answer(Exception):
        """dbt's ``return``, which leaves the macro with a value."""

    def answer(value: Any) -> None:
        raise _Answer(value)

    def get_relation(database: str, schema: str, identifier: str) -> Any:
        # The alias, as dbt has it in ``this``, and not the model's name.
        assert (database, schema, identifier) == ("town", "own", "books_alias")
        return Relation() if there else None

    environment = jinja2.Environment(undefined=jinja2.StrictUndefined)
    environment.globals.update(
        execute=True,
        flags=SimpleNamespace(WHICH=command),
        run_query=query,
        log=log,
        exceptions=SimpleNamespace(raise_compiler_error=stop),
        this=SimpleNamespace(database="town", schema="own", identifier="books_alias"),
        config={"materialized": materialized},
        **{"return": answer},
    )

    def dispatch(name: str) -> Any:
        def macro(*args: Any) -> Any:
            try:
                getattr(module, f"{warehouse}__{name}")(*args)
            except _Answer as given:
                return given.args[0]
            raise AssertionError("the macro returned nothing")

        return macro

    environment.globals["adapter"] = SimpleNamespace(
        get_relation=get_relation,
        dispatch=dispatch,
        quote=lambda name: f'"{name}"',
        **({} if bq_table == "no such method" else {"get_bq_table": lambda _: bq_table}),
    )
    module = environment.from_string(MACRO).module
    assert environment.from_string(MACRO + call).render().strip() == ""
    return asked


@pytest.mark.parametrize("command", ["run", "build", "retry", "something new"])
def test_a_table_that_holds_a_row_stops_the_model(command: str) -> None:
    with pytest.raises(_Stopped) as stopped:
        _check("table", rows=1, command=command)
    said = str(stopped.value)
    assert said.startswith("town.own.books exists already and holds rows.")
    assert SENTENCE in said and "binding.location" in said and "\n" not in said


@pytest.mark.parametrize(
    ("there", "materialized"), [(None, "table"), ("table", "table"), ("view", "view")]
)
def test_what_a_placeholder_may_build_over(there: Optional[str], materialized: str) -> None:
    """Nothing, an empty table, and an empty view when the model is one: its own of the last run."""
    asked = _check(there, materialized=materialized)
    assert asked == ([] if there is None else ["select 1 from town.own.books limit 1"])


@pytest.mark.parametrize("rows", [0, 1])
@pytest.mark.parametrize("there", ["view", "materialized_view", "external"])
def test_what_is_no_table_is_not_dropped_for_one(there: str, rows: int) -> None:
    with pytest.raises(_Stopped, match="it is no table"):
        _check(there, rows=rows)


def test_a_staging_view_replaces_itself_and_nothing_else() -> None:
    """Its select works as it stands, so its own view has rows; a table is somebody's."""
    staging = _models(_contract(consumes=True))["stg_a.sql"]
    (call,) = (line for line in staging.splitlines() if "fluid_placeholder(" in line)
    assert staging.index(call) < staging.index("select")
    assert _check("view", rows=1, materialized="view", call=call) == []
    with pytest.raises(_Stopped, match="holds rows"):
        _check("table", rows=1, materialized="view", call=call)
    with pytest.raises(_Stopped, match="it is no table"):
        _check("materialized_view", materialized="view", call=call)


def _bq(rows: Optional[int], buffer: Any = None) -> Any:
    return SimpleNamespace(num_rows=rows, streaming_buffer=buffer)


@pytest.mark.parametrize(
    ("warehouse", "given"),
    [
        ("bigquery", {"bq_table": _bq(5)}),
        ("bigquery", {"bq_table": _bq(0, buffer="some")}),
        ("snowflake", {"answers": {"information_schema.tables": [(5, "NO")]}}),
        ("snowflake", {"answers": {"information_schema.tables": [(5, "YES")]}}),
        ("snowflake", {"answers": {"information_schema.tables": [(None, "NO")]}}),
        ("snowflake", {"answers": {"information_schema.tables": []}}),
        ("databricks", {"answers": {"row_filters": [(1,)]}}),
        ("redshift", {"answers": {"has_table_privilege": [(True,)], "tbl_rows": [(1,)]}}),
    ],
)
def test_rows_the_role_does_not_see(warehouse: str, given: Any) -> None:
    """The select finds none: a policy hides them. What the warehouse itself says stops it."""
    with pytest.raises(_Stopped, match="holds rows"):
        _check("table", rows=0, warehouse=warehouse, **given)


@pytest.mark.parametrize(
    ("warehouse", "given"),
    [
        ("bigquery", {"bq_table": _bq(0)}),
        ("bigquery", {"bq_table": None}),
        ("snowflake", {"answers": {"information_schema.tables": [(0, "NO")]}}),
        ("snowflake", {"answers": {"information_schema.tables": [(None, "YES")]}}),
        ("databricks", {"answers": {"row_filters": []}}),
        ("redshift", {"answers": {"has_table_privilege": [(True,)], "tbl_rows": []}}),
        ("redshift", {"answers": {"has_table_privilege": [(False,)]}}),
    ],
)
def test_an_empty_table_passes_on_every_warehouse(warehouse: str, given: Any) -> None:
    asked = " ".join(_check("table", warehouse=warehouse, **given))
    assert "O'wn" not in asked, "a quote in a name ends the string of the query"


def test_an_adapter_without_the_call_for_the_count_is_asked_by_the_select_alone() -> None:
    assert len(_check("table", warehouse="bigquery", bq_table="no such method")) == 1
    with pytest.raises(_Stopped, match="holds rows"):
        _check("table", rows=1, warehouse="bigquery", bq_table="no such method")


def test_hive_metastore_has_no_row_filters() -> None:
    asked = _check("table", warehouse="databricks", database="hive_metastore")
    assert len(asked) == 1 and "row_filters" not in asked[0]


def test_what_is_built_empty_says_so() -> None:
    """In a new environment nothing stops, and a run of empty models is green."""
    said: List[str] = []
    _check(None, logged=said)
    assert len(said) == 1 and said[0].endswith("it has no SQL yet and is built empty.")
    staging = STAGING_CHECK.splitlines()[-1]
    _check("view", materialized="view", call=staging, logged=said)
    _check("table", command="compile", logged=said)
    with pytest.raises(_Stopped):
        _check("table", rows=1, logged=said)
    assert len(said) == 1


def test_a_table_bigquery_does_not_list_for_the_role() -> None:
    with pytest.raises(_Stopped, match="may not list its schema"):
        _check(None, warehouse="bigquery", bq_table=_bq(5))
    assert _check(None, warehouse="snowflake") == []


def test_a_view_that_shows_rows_is_not_replaced_by_an_empty_one() -> None:
    with pytest.raises(_Stopped, match="holds rows"):
        _check("view", rows=1, materialized="view")


@pytest.mark.parametrize("command", ["compile", "show", "generate", "test", "list"])
def test_a_command_that_builds_nothing_is_not_stopped(command: str) -> None:
    assert _check("table", rows=1, command=command) == []


# ── The command ────────────────────────────────────────────────────────────


def test_an_old_model_of_a_table_the_contract_has_no_more(
    tmp_path: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    contract = _contract()
    path = tmp_path / "contract.fluid.yaml"
    argv = ["generate", "transformation", str(path), "-o", "out", "--overwrite"]
    for expose in ("books", "loans"):
        contract["exposes"][0]["exposeId"] = expose
        path.write_text(yaml.safe_dump(contract), encoding="utf-8")
        own = tmp_path / "out/models/marts/mine.sql"
        assert main(argv) == 0
        own.write_text("select 1 as id\n", encoding="utf-8")
        printed = capsys.readouterr()

    said = re.sub(r"\s+", " ", printed.out + printed.err)
    assert said.count("dbt still builds it") == 1 and "marts/books.sql" in said
    assert "1 model(s) have no SQL yet and build an empty table or view: loans" in said
    assert "mine.sql" not in said and (tmp_path / "out/models/marts/books.sql").exists()
    # At the end, where it is read.
    assert said.index("dbt still builds it") > said.index("Generated ")


@pytest.mark.parametrize(
    ("adapter", "name", "column"),
    [
        ("snowflake", "tags[0]", '"tags[0]"'),
        ("snowflake", 'size "eu"', '"size ""eu"""'),
        ("databricks", "a`b", "`a``b`"),
        ("duckdb", '{{ 1 }}"', '"{{ 1 }}"""'),
    ],
)
def test_a_column_name_no_adapter_quotes_safely(adapter: str, name: str, column: str) -> None:
    """A catalog reported it: the project is written, and dbt reads the name as it stands."""
    jinja2 = pytest.importorskip("jinja2")
    assert jinja2.Template(_any_column(name, adapter)).render() == column
