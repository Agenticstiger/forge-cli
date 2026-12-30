# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The model files the dbt engine writes carry a contract's names as names.

dbt renders a model file as Jinja before it reads the SQL, comments included, so a name
written between the quotes of ``ref('...')`` or ``source('raw', '...')`` that held a quote, a
brace or a line break could close the call and add one of its own. Every name the writers in
``engines/dbt/models.py`` put into a file goes through ``dbt_name``
(``fluid_build/util/dbt_jinja.py``), which refuses what dbt would read as code. A name that
gets through is written as the text it is: the file's Jinja holds the ``config``, ``ref`` and
``source`` calls the writer wrote and nothing else.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Tuple

import jinja2
import pytest
import sqlglot

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt.models import (
    _HEADER,
    _mart_skeleton,
    _staging_skeleton,
    generate_models,
)
from fluid_build.util.dbt_jinja import UnsafeDbtName, jinja_literal

pytestmark = pytest.mark.unit

CLOSED_CALL = "x') }}{{ run_query('select 1') }}{{ ref('y"

#: Text dbt would read as code where a writer pastes a name between quotes.
REFUSED = [
    pytest.param(CLOSED_CALL, id="closed-call"),
    pytest.param("a'b", id="quote"),
    pytest.param('a"b', id="double-quote"),
    pytest.param("a`b", id="backtick"),
    pytest.param("a\\b", id="backslash"),
    pytest.param("a{{b", id="expression-open"),
    pytest.param("a{%b", id="statement-open"),
    pytest.param("a{#b", id="comment-open"),
    pytest.param("a}b", id="brace"),
    pytest.param("a\nb", id="line-feed"),
    pytest.param("a\rb", id="carriage-return"),
    pytest.param("a\x00b", id="nul"),
]

#: Column names that are not one plain identifier: written through the adapter's quoting.
COLUMNS_QUOTED = [
    pytest.param(
        "a from (select 1) s); create table pwned as (select 42 as v", id="second-statement"
    ),
    pytest.param("Order Date", id="space"),
    pytest.param("order-id", id="hyphen"),
    pytest.param("a.b", id="dot"),
    pytest.param("1a", id="leading-digit"),
    pytest.param("a;b", id="semicolon"),
    pytest.param("a,b", id="comma"),
    pytest.param("a(b)", id="parentheses"),
    pytest.param("a--b", id="line-comment"),
    pytest.param("a/*b", id="block-comment"),
    pytest.param("Caf\N{LATIN SMALL LETTER E WITH ACUTE} Order", id="non-ascii-with-space"),
    pytest.param("x\x85y", id="next-line-control"),
    pytest.param("x\N{LINE SEPARATOR}y", id="line-separator"),
]

#: One plain identifier, accented letters included: written bare, as before.
COLUMNS_BARE = ["id", "_a1", "Order_Id", "caf\N{LATIN SMALL LETTER E WITH ACUTE}"]

#: Names with characters that are only text to dbt: written as they are.
KEPT = [
    "a b",
    "a#b",
    "a%b",
    "a-b",
    "a.b",
    "a;b",
    "a(b)",
    "caf\N{LATIN SMALL LETTER E WITH ACUTE}",
]


def multi_stage(*stages: Dict[str, Any]) -> Dict[str, str]:
    build = {"id": "b", "pattern": "multi-stage", "properties": {"stages": list(stages)}}
    return generate_models({}, build)


def hybrid(consume: str = "raw_orders", expose: str = "orders", column: str = "id"):
    contract = {
        "consumes": [{"exposeId": consume}],
        "exposes": [
            {
                "exposeId": expose,
                "contract": {"schema": [{"name": column, "type": "string"}]},
            }
        ],
    }
    return generate_models(contract, {"id": "b"})


def embedded(build_id: str) -> Dict[str, str]:
    build = {"id": build_id, "pattern": "embedded-logic", "properties": {"sql": "select 1"}}
    return generate_models({}, build)


def forged(name: str, sql: str, outputs: Tuple[str, ...] = ()) -> Dict[str, str]:
    stage = {"name": name, "sql": sql, "layer": "marts", "outputs": list(outputs)}
    intent = TransformationIntent(stages=[stage])
    return generate_models({}, {"id": "b"}, transformation_intent=intent)


#: Every place a writer puts a contract name into a model file or its path.
POSITIONS: Dict[str, Callable[[str], Dict[str, str]]] = {
    "stage name": lambda text: multi_stage({"name": text}),
    "stage name beside an output": lambda text: multi_stage({"name": text, "outputs": ["out"]}),
    "stage output": lambda text: multi_stage({"name": "s", "outputs": [text]}),
    "dependsOn id": lambda text: multi_stage(
        {"name": "first"}, {"name": "third", "dependsOn": [text]}
    ),
    "consumed id": lambda text: hybrid(consume=text),
    "expose id": lambda text: hybrid(expose=text),
    "column name": lambda text: hybrid(column=text),
    "build id": embedded,
    "forged stage name": lambda text: forged(text, "select 1"),
    "forged stage name without sql": lambda text: forged(text, ""),
    "forged stage name beside an output": lambda text: forged(text, "", outputs=("out",)),
}

#: The skeleton writers check the names they write themselves, whoever calls them.
SKELETONS: Dict[str, Callable[[], str]] = {
    "staging source id": lambda: _staging_skeleton(CLOSED_CALL),
    "mart expose id": lambda: _mart_skeleton(CLOSED_CALL, [], []),
    "mart column name": lambda: _mart_skeleton("orders", [{"name": CLOSED_CALL}], []),
    "mart staging ref": lambda: _mart_skeleton("orders", [], [f"stg_{CLOSED_CALL}"]),
    # names no adapter can safely quote: each holds the character that closes the quotes
    "mart column with a double quote": lambda: _mart_skeleton("orders", [{"name": 'a"b'}], []),
    "mart column with a backtick": lambda: _mart_skeleton("orders", [{"name": "a`b"}], []),
    "mart column with an opening bracket": lambda: _mart_skeleton("orders", [{"name": "a[b"}], []),
    "mart column with a closing bracket": lambda: _mart_skeleton("orders", [{"name": "a]b"}], []),
}


def jinja_shape(text: str) -> List[str]:
    """The node kinds of a file's Jinja, and the name of every call it makes."""
    shape = []
    for node in jinja2.Environment().parse(text).find_all(jinja2.nodes.Node):
        label = type(node).__name__
        if isinstance(node, jinja2.nodes.Call):
            target = node.node
            if isinstance(target, jinja2.nodes.Getattr) and isinstance(
                target.node, jinja2.nodes.Name
            ):
                label += f":{target.node.name}.{target.attr}"
            elif isinstance(target, jinja2.nodes.Name):
                label += ":" + target.name
        shape.append(label)
    return shape


def select_statements(sql: str) -> list:
    """The statements of a model's SQL once dbt has rendered it for DuckDB, as sqlglot reads them."""
    adapter = SimpleNamespace(quote=lambda name: '"' + name.replace('"', '""') + '"')

    class Config:
        """dbt's ``config``: called for the settings, and asked for one."""

        def __call__(self, **_: Any) -> str:
            return ""

        def get(self, _: str) -> str:
            return "table"

    stubs = {
        "adapter": adapter,
        "config": Config(),
        "ref": str,
        "source": lambda *_: "src",
        "this": "town.own.orders",
        "fluid_placeholder": lambda *_, **__: "",
    }
    rendered = jinja2.Environment().from_string(sql).render(**stubs)
    return [statement for statement in sqlglot.parse(rendered, read="duckdb") if statement]


@pytest.mark.parametrize("text", REFUSED)
@pytest.mark.parametrize("position", sorted(POSITIONS))
def test_a_name_dbt_would_read_as_code_is_refused(position: str, text: str) -> None:
    with pytest.raises(UnsafeDbtName, match="cannot name a dbt node|cannot be quoted for every"):
        POSITIONS[position](text)


@pytest.mark.parametrize("writer", sorted(SKELETONS))
def test_each_skeleton_writer_checks_the_names_it_writes(writer: str) -> None:
    with pytest.raises(UnsafeDbtName):
        SKELETONS[writer]()


def test_a_closed_call_in_a_dependency_id_is_refused_by_field() -> None:
    first = {"name": "first", "outputs": ["first"]}
    with pytest.raises(UnsafeDbtName, match=r"stages\[\]\.dependsOn"):
        multi_stage(first, {"name": "third", "dependsOn": [CLOSED_CALL]})


@pytest.mark.parametrize("text", KEPT)
@pytest.mark.parametrize("position", sorted(set(POSITIONS) - {"column name"}))
def test_a_name_with_odd_characters_is_written_as_text(position: str, text: str) -> None:
    plain = POSITIONS[position]("abc")
    files = POSITIONS[position](text)
    assert sorted(map(jinja_shape, files.values())) == sorted(map(jinja_shape, plain.values()))
    assert any(text in path or text in body for path, body in files.items())


@pytest.mark.parametrize("text", COLUMNS_QUOTED)
def test_a_column_name_that_is_not_one_identifier_is_quoted(text: str) -> None:
    """The SELECT list is SQL the warehouse reads, so a column that is not one plain identifier
    goes through the adapter's quoting and stays one select item of one statement."""
    mart = hybrid(column=text)["models/marts/orders.sql"]
    assert f"as {{{{ adapter.quote({jinja_literal(text)}) }}}}\n" in mart
    plain = jinja_shape(hybrid(column="abc")["models/marts/orders.sql"])
    assert sorted(jinja_shape(mart)) == sorted(
        plain + ["Call:adapter.quote", "Getattr", "Name", "Const", "TemplateData"]
    )
    (statement,) = select_statements(mart)
    assert [item.alias for item in statement.expressions] == [text]


@pytest.mark.parametrize("text", COLUMNS_BARE)
def test_a_column_name_that_is_one_identifier_is_written_as_it_is(text: str) -> None:
    mart = hybrid(column=text)["models/marts/orders.sql"]
    assert f"cast(null as varchar) as {text}\n" in mart
    assert jinja_shape(mart) == jinja_shape(hybrid(column="abc")["models/marts/orders.sql"])


def test_a_plain_contract_without_sql_is_written_so() -> None:
    files = multi_stage(
        {"name": "stg_orders", "outputs": ["orders_clean"]},
        {"name": "mart_sales", "dependsOn": ["stg_orders"]},
    )
    check = (
        "-- This is a placeholder and selects no row. Delete the next line together with it.\n"
        "{{ fluid_placeholder(this, config.get('materialized')) }}\n"
    )
    assert files == {
        "models/staging/orders_clean.sql": (
            f"{_HEADER}{{{{ config(materialized='view') }}}}\n\n"
            "-- TODO: Write the transformation of stage 'stg_orders'\n"
            f"{check}select\n    1 as placeholder\nlimit 0\n"
        ),
        "models/marts/mart_sales.sql": (
            f"{_HEADER}{{{{ config(materialized='table') }}}}\n\n"
            "-- depends on: {{ ref('orders_clean') }}\n"
            "-- TODO: Write the transformation of stage 'mart_sales'\n"
            f"{check}select\n    *\nfrom {{{{ ref('orders_clean') }}}}\nlimit 0\n"
        ),
    }
    assert hybrid() == {
        "models/staging/stg_raw_orders.sql": (
            f"{_HEADER}{{{{ config(materialized='view') }}}}\n\n"
            "-- The next line keeps dbt from putting this view in the place of a table.\n"
            "{{ fluid_placeholder(this, config.get('materialized'), own_rows=true) }}\n"
            "select\n    *\n    -- TODO: Add column cleaning and standardization\n\n"
            "from {{ source('raw', 'raw_orders') }}\n"
        ),
        "models/marts/orders.sql": (
            f"{_HEADER}{{{{ config(materialized='table') }}}}\n\n"
            "-- TODO: Write the transformation (joins, aggregations, filters)\n"
            f"{check}select\n    cast(null as varchar) as id\n"
            "from {{ ref('stg_raw_orders') }}\nlimit 0\n"
        ),
    }
    assert embedded("m") == {
        "models/marts/m.sql": f"{_HEADER}{{{{ config(materialized='table') }}}}\n\nselect 1\n"
    }


def test_the_authors_own_sql_is_still_written_as_authored() -> None:
    """A stage's ``sql`` is the author's own dbt code, so only its placeholders are rewritten."""
    sql = "select * from {{ ref('first') }} where d > {{ env.CUTOFF }}"
    files = multi_stage({"name": "first"}, {"name": "third", "properties": {"sql": sql}})
    assert files["models/marts/third.sql"].endswith(
        "select * from {{ ref('first') }} where d > {{ env_var('CUTOFF') }}\n"
    )
