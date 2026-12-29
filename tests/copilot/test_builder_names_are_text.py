# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A name in a model sidecar is a name in the generated files, and never code.

``fluid generate transformation`` writes the SQL of a forged model into dbt, Dataform, Spark and
SQL files. Each name field of the sidecar goes through the command here, in each of them. The dbt
files are rendered with Jinja, with functions that note what the file calls.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import jinja2
import pytest
import yaml

from fluid_build.cli import main

pytestmark = pytest.mark.unit

ENGINES = ["dbt", "dataform", "spark", "sql"]
KINDS = pytest.mark.parametrize("kind", ["ddl", "described"])

VAULT: Dict[str, Any] = {
    "technique": "data_vault_2",
    "dv2": {
        "hubs": [
            {
                "entity_name": "plant",
                "hub_table_name": "hub_plant",
                "business_key_columns": ["plant_id"],
                "mapped_source_tables": ["plants"],
            },
            {"entity_name": "bed", "hub_table_name": "hub_bed", "business_key_columns": ["bed_id"]},
        ],
        "links": [
            {
                "link_name": "grows",
                "link_table_name": "lnk_grows",
                "hubs_involved": ["hub_plant", "hub_bed"],
                "join_keys": [
                    {"table1": "plants", "column1": "bed", "table2": "beds", "column2": "id"}
                ],
            }
        ],
        "satellites": [
            {
                "entity_name": "plant",
                "satellite_table_name": "sat_plant",
                "parent_hub": "hub_plant",
                "attributes": ["height"],
                "mapped_source_tables": ["plants"],
            },
            {
                "entity_name": "bed",
                "satellite_table_name": "sat_bed",
                "parent_hub": "hub_bed",
                "attributes": ["length"],
            },
        ],
    },
}
STAR: Dict[str, Any] = {
    "technique": "dimensional",
    "dimensional": {
        "dimensions": [
            {"name": "dim_plant", "attributes": [{"name": "height", "data_type": "INT"}]}
        ],
        "facts": [
            {
                "name": "fact_harvest",
                "grain_statement": "one row per harvest",
                "measures": [{"name": "weight", "data_type": "NUMBER"}],
                "foreign_keys": ["plant_id"],
            }
        ],
    },
}
#: Each field a name comes from: the model, and the way to it.
TABLES: List[Tuple[Dict[str, Any], Tuple[Any, ...]]] = [
    (VAULT, ("dv2", "hubs", 0, "mapped_source_tables", 0)),
    (VAULT, ("dv2", "hubs", 1, "entity_name")),
    (VAULT, ("dv2", "links", 0, "join_keys", 0, "table1")),
    (VAULT, ("dv2", "links", 0, "join_keys", 0, "table2")),
    (VAULT, ("dv2", "satellites", 0, "mapped_source_tables", 0)),
    (VAULT, ("dv2", "satellites", 1, "entity_name")),
]
COLUMNS: List[Tuple[Dict[str, Any], Tuple[Any, ...]]] = [
    (VAULT, ("dv2", "hubs", 0, "business_key_columns", 0)),
    (VAULT, ("dv2", "links", 0, "join_keys", 0, "column1")),
    (VAULT, ("dv2", "links", 0, "join_keys", 0, "column2")),
    (VAULT, ("dv2", "satellites", 0, "attributes", 0)),
    (STAR, ("dimensional", "dimensions", 0, "attributes", 0, "name")),
    (STAR, ("dimensional", "facts", 0, "measures", 0, "name")),
    (STAR, ("dimensional", "facts", 0, "foreign_keys", 0)),
]


def _field_id(field: Any) -> str:
    return ".".join(str(part) for part in field[1][1:])


FIELDS = pytest.mark.parametrize("field", TABLES + COLUMNS, ids=_field_id)
#: Names that are code to something that reads one of the files.
HOSTILE = {
    "jinja call": "a{{ env_vars('CANARY') }}",
    "jinja statement": "a') %}{% set z = called('CANARY') %}{% set y = called('b",
    "jinja comment": "a{# b",
    "env placeholder": "a{{ env.CANARY }}",
    "shell variable": "SYS$CANARY",
    "backtick": "a`b`",
    "another source": "a{{ source('raw', 'CANARY') }}",
}


@pytest.fixture(autouse=True)
def _here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def _generate(
    engine: str, kind: str, model: Dict[str, Any], *names: Tuple[Any, str], platform: str = ""
) -> int:
    """Put each name at its place in ``model`` and generate the files into ``out``."""
    model = copy.deepcopy(model)
    for way, value in names:
        at: Any = model
        for part in way[:-1]:
            at = at[part]
        at[way[-1]] = value
    model |= {
        "name": "garden",
        "osi": {"name": "garden", "datasets": []},
        "source_summary": {"source_kind": kind},
    }
    build = {
        "id": "b",
        "engine": engine,
        "pattern": "hybrid-reference",
        "properties": {"model": "x"},
    }
    if platform:
        build["execution"] = {"runtime": {"platform": platform}}
    if engine in ("dataform", "spark"):
        stages = [{"name": "s", "properties": {"sql": "select 1"}}]
        build |= {"pattern": "multi-stage", "properties": {"stages": stages}}
    contract = {"id": "gold.garden", "name": "Garden", "metadata": {}, "builds": [build]}
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    Path("m.json").write_text(json.dumps(model), encoding="utf-8")
    return main(["generate", "transformation", "c.fluid.yaml", "--model", "m.json", "-o", "out"])


def _files() -> Dict[str, str]:
    return {
        str(path.relative_to("out")): path.read_text(encoding="utf-8")
        for path in sorted(Path("out").rglob("*"))
        if path.suffix in (".sql", ".sqlx", ".py")
    }


def _unescaped(source: str) -> str:
    """``source`` with each ``\\uXXXX`` as its character."""
    return re.sub(r"\\u([0-9a-f]{4})", lambda found: chr(int(found.group(1), 16)), source)


class _Source(str):
    database = schema = identifier = "x"


class _Config:
    def __call__(self, **_kw: Any) -> str:
        return ""

    get = staticmethod(lambda _name: "table")


def _rendered(source: str, relation: bool) -> Tuple[str, List[Tuple[str, Tuple[Any, ...]]]]:
    """A dbt model as dbt renders it, and the calls it makes. ``relation``: the table is there."""
    calls: List[Tuple[str, Tuple[Any, ...]]] = []

    def noted(name: str, answer: Any) -> Any:
        def call(*args: Any, **_kw: Any) -> Any:
            calls.append((name, args))
            return answer(*args) if callable(answer) else answer

        return call

    class Adapter:
        get_relation = staticmethod(lambda **_kw: "there" if relation else None)
        quote = staticmethod(lambda name: f'"{name}"')

    env = jinja2.Environment(undefined=jinja2.StrictUndefined)
    text = env.from_string(source).render(
        config=_Config(),
        fluid_placeholder=lambda *_args, **_kw: "",
        this="this",
        source=noted("source", lambda *a: _Source(f"<{a[1]}>")),
        env_var=noted("env_var", "LEAKED"),
        env_vars=noted("env_vars", "LEAKED"),
        called=noted("called", "LEAKED"),
        adapter=Adapter(),
        execute=True,
    )
    return text, calls


@KINDS
@FIELDS
@pytest.mark.parametrize("name", list(HOSTILE.values()), ids=list(HOSTILE))
def test_dbt_renders_the_name_and_calls_nothing_of_it(field: Any, name: str, kind: str) -> None:
    model, way = field
    assert _generate("dbt", kind, model, (way, name)) == 0

    assert _files()
    texts, tables = [], []
    for source in _files().values():
        for relation in (True, False):
            text, calls = _rendered(source, relation)
            texts.append(text)
            assert {called for called, _ in calls} <= {"source"}
            assert ("source", ("raw", "CANARY")) not in calls
            tables += [args[1] for _, args in calls]
    said = "\n".join(texts)
    assert "LEAKED" not in said
    if field in TABLES and "join_keys" in way and kind == "described":
        return  # a join of tables that are only described is written without their names
    if field in TABLES and kind == "described" and "{" in name:
        assert "-- TODO: Write the transformation\n" in said  # a comment names no such table
        return
    assert (f'"{name}"' if field in COLUMNS else name) in said or name in tables


@KINDS
@FIELDS
@pytest.mark.parametrize("name", list(HOSTILE.values()), ids=list(HOSTILE))
def test_dataform_finds_no_javascript_in_the_name(field: Any, name: str, kind: str) -> None:
    model, way = field
    assert _generate("dataform", kind, model, (way, name)) == 0
    text = ""
    for source in _files().values():
        # What is left in ${ } is one string literal of escapes, so it calls nothing.
        literal = re.compile(r'\$\{"((?:\\u[0-9a-f]{4})+)"\}')
        rest = literal.sub("", source)
        assert "${" not in rest and "`" not in rest
        text += literal.sub(lambda found: json.loads(f'"{found.group(1)}"'), source)
    if field in TABLES and "join_keys" in way and kind == "described":
        return
    assert name in _unescaped(text)


NAMED = [
    (VAULT, ("dv2", "hubs", 0, "hub_table_name")),
    (VAULT, ("dv2", "links", 0, "link_table_name")),
    (VAULT, ("dv2", "satellites", 0, "satellite_table_name")),
    (STAR, ("dimensional", "dimensions", 0, "name")),
    (STAR, ("dimensional", "facts", 0, "name")),
]
EVERY = pytest.mark.parametrize("field", TABLES + COLUMNS + NAMED, ids=_field_id)
RUNS_ON_SPARK = [
    ("spark", ""),
    ("sql", "databricks"),
    ("dbt", "databricks"),
    ("dbt-databricks", ""),
    ("dbt-spark", ""),
    ("dbt-glue", ""),
]


@EVERY
@pytest.mark.parametrize(("engine", "platform"), [*RUNS_ON_SPARK, ("dbt", ""), ("dataform", "")])
def test_what_spark_and_dataform_replace_is_refused(
    field: Any, engine: str, platform: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Spark SQL puts a setting or an environment variable in its place, whichever engine sends
    the statement, and Dataform runs it. One rule for all of them."""
    model, way = field
    assert _generate(engine, "ddl", model, (way, "a${env:CANARY}"), platform=platform) == 1
    said = "".join(capsys.readouterr())
    assert "it holds ${" in said and not Path("out").exists()


@pytest.mark.parametrize("engine", ["spark", "sql"])
def test_a_name_is_checked_as_it_is_written(
    engine: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The source of a dimension is its name without ``dim_``, wherever that stands."""
    way = ("dimensional", "dimensions", 0, "name")
    assert _generate(engine, "ddl", STAR, (way, "a$dim_{env:CANARY}")) == 1
    assert "it holds ${" in "".join(capsys.readouterr()) and not Path("out").exists()


@EVERY
@pytest.mark.parametrize(("engine", "platform"), [("dbt-glue", ""), ("dbt", "glue")])
@pytest.mark.parametrize(
    "name", ["a''');print(1);W.execute('''", "plant's", "Custom_Glue_Code_For_Dbt_Adapter"]
)
def test_a_name_dbt_glue_cannot_send_is_refused(
    field: Any, engine: str, platform: str, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """dbt-glue sends a statement as Python source, and the same text of a contract is refused."""
    model, way = field
    assert _generate(engine, "ddl", model, (way, name), platform=platform) == 1
    said = "".join(capsys.readouterr())
    assert "dbt-glue" in said and "model's" in said and not Path("out").exists()


@pytest.mark.parametrize("engine", ENGINES)
@EVERY
@pytest.mark.parametrize("name", ["a''');print(1);W.execute('''", "DBT_next_query"])
def test_what_leaves_the_string_of_dbt_glue_is_refused_everywhere(
    engine: str, field: Any, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """An overlay can make a build a Glue one after its files are written."""
    model, way = field
    assert _generate(engine, "ddl", model, (way, name)) == 1
    assert "dbt-glue" in "".join(capsys.readouterr()) and not Path("out").exists()


def test_one_glue_build_of_the_contract_is_enough() -> None:
    """Both builds may write into one dbt project, and only the first is generated here."""
    model = copy.deepcopy(VAULT)
    model["dv2"]["hubs"][0]["business_key_columns"] = ["plant's"]
    model |= {"name": "garden", "osi": {"name": "garden", "datasets": []}}
    plain = {"pattern": "hybrid-reference", "properties": {"model": "x"}}
    builds = [{"id": "a", "engine": "dbt", **plain}, {"id": "b", "engine": "dbt-glue", **plain}]
    contract = {"id": "gold.garden", "name": "Garden", "metadata": {}, "builds": builds}
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    Path("m.json").write_text(json.dumps(model), encoding="utf-8")
    command = ["generate", "transformation", "c.fluid.yaml", "--model", "m.json", "-o", "out"]
    assert main([*command, "--build-index", "0"]) == 1
    assert not Path("out").exists()


@pytest.mark.parametrize(
    ("engine", "pattern"),
    [
        ("dbt", "multi-stage"),
        ("dbt", "embedded-logic"),
        ("spark", "embedded-logic"),
        ("dataform", "embedded-logic"),
    ],
)
def test_a_build_with_sql_of_its_own_does_not_stop_for_the_model(engine: str, pattern: str) -> None:
    model = copy.deepcopy(VAULT)
    model["dv2"]["hubs"][0]["business_key_columns"] = ["DOM\\user"]
    model |= {"name": "garden", "osi": {"name": "garden", "datasets": []}}
    own = {"stages": [{"name": "s", "properties": {"sql": "select 1"}}], "sql": "select 1"}
    build = {"id": "b", "engine": engine, "pattern": pattern, "properties": own}
    contract = {"id": "gold.garden", "name": "Garden", "metadata": {}, "builds": [build]}
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    Path("m.json").write_text(json.dumps(model), encoding="utf-8")
    command = ["generate", "transformation", "c.fluid.yaml", "--model", "m.json", "-o", "out"]
    assert main(command) == 0
    files = "".join(p.read_text(encoding="utf-8") for p in Path("out").rglob("*") if p.is_file())
    assert "DOM" not in files


@pytest.mark.parametrize("engine", ["dbt-glue", "dbt-databricks", "spark"])
def test_a_harmless_name_passes_there_too(engine: str) -> None:
    model, way = COLUMNS[0]
    assert _generate(engine, "described", model, (way, "plant name")) == 0
    for name, source in _files().items():
        if name.endswith(".py"):
            compile(source, name, "exec")


@pytest.mark.parametrize("engine", ["glue", "dataflow"])
def test_an_engine_that_writes_no_name_refuses_none(engine: str) -> None:
    model, way = COLUMNS[0]
    assert _generate(engine, "described", model, (way, "DOM\\user")) == 0


def test_a_table_that_is_not_written_is_not_refused() -> None:
    """The rows come from the first table in the order of their names."""
    way = ("dv2", "hubs", 0, "mapped_source_tables")
    assert _generate("dbt", "ddl", VAULT, (way, ["plants", "z\\plants"])) == 0


def test_no_build_is_written_when_a_later_one_cannot_be() -> None:
    model = copy.deepcopy(VAULT)
    model["dv2"]["hubs"][0]["business_key_columns"] = ["plant's"]
    model |= {"name": "garden", "osi": {"name": "garden", "datasets": []}}
    plain = {"pattern": "hybrid-reference", "properties": {"model": "x"}}
    builds = [
        {"id": "first", "engine": "dbt", **plain},
        {"id": "second", "engine": "dbt-glue", "dependsOn": ["first"], **plain},
    ]
    contract = {"id": "gold.garden", "name": "Garden", "metadata": {}, "builds": builds}
    Path("c.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    Path("m.json").write_text(json.dumps(model), encoding="utf-8")
    command = ["generate", "transformation", "c.fluid.yaml", "--model", "m.json", "-o", "out"]
    assert main([*command, "--all-builds"]) == 1
    assert not Path("out").exists()


@pytest.mark.parametrize("engine", ENGINES)
def test_a_join_key_is_written_without_the_space_around_it(engine: str) -> None:
    way = ("dv2", "links", 0, "join_keys", 0, "column1")
    assert _generate(engine, "ddl", VAULT, (way, " bed\n")) == 0
    (source,) = (s for s in _files().values() if re.search(r"\bl\.", s))
    assert re.search(r'l\.\\?"bed\\?" as \\?"bed\\?"', source)


@pytest.mark.parametrize("engine", ENGINES)
@FIELDS
@pytest.mark.parametrize(
    ("name", "why"),
    [
        ("a\nselect 1 --", "line break"),
        ("a\u2028b", "line break"),
        ("a\tb", "control character"),
        ("a\\", "a backslash"),
    ],
    ids=["line", "separator", "tab", "backslash"],
)
def test_a_name_no_file_can_hold_is_refused_and_its_field_named(
    engine: str, field: Any, name: str, why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    model, way = field
    assert _generate(engine, "described", model, (way, name)) == 1
    said = "".join(capsys.readouterr())
    fields = [part for part in way[1:] if isinstance(part, str)]
    assert why in said and all(part in said for part in fields) and not Path("out").exists()


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("name", ['"a', 'a"', 'a""b'])
def test_a_column_that_makes_three_quotes_in_a_row_is_refused(
    engine: str, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    model, way = COLUMNS[0]
    assert _generate(engine, "described", model, (way, name)) == 1
    assert "three in a row" in "".join(capsys.readouterr()) and not Path("out").exists()


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("field", NAMED, ids=_field_id)
@pytest.mark.parametrize("name", ["a\nselect 1", 'a"b', "a`b", "a'b", "a;b", "a--b", "a\u00a0b"])
def test_the_name_of_a_table_that_is_made_holds_no_quote_and_no_line_break(
    engine: str, field: Any, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """It names a file, a dbt model and what the warehouse makes."""
    model, way = field
    assert _generate(engine, "described", model, (way, name)) == 1
    said = "".join(capsys.readouterr())
    assert f"the model's {way[1]}[].{way[-1]}" in said and not Path("out").exists()


@pytest.mark.parametrize("kind", ["ddl", "described"])
@pytest.mark.parametrize(
    "name", ["plant_id", "plant name", "Stra\u00dfe", "plant's name", 'a"b', "a{b}"]
)
def test_dbt_sends_a_column_in_quotes(kind: str, name: str) -> None:
    model, way = COLUMNS[0]
    assert _generate("dbt", kind, model, (way, name)) == 0
    said, _ = _rendered(_files()["models/staging/hub_plant.sql"], False)
    quoted = '"' + name.replace('"', '""') + '"'
    assert f"    cast(null as varchar) as {quoted}\nlimit 0" in said


@KINDS
@FIELDS
@pytest.mark.parametrize("name", ["plain", *HOSTILE.values()], ids=["plain", *HOSTILE])
def test_the_model_asks_for_its_table_whatever_a_name_holds(
    field: Any, name: str, kind: str
) -> None:
    """The placeholder keeps dbt from replacing a table that holds rows (``_placeholder``). It is
    put where the builder's own zero-row select stands, so both must write a name alike."""
    model, way = field
    assert _generate("dbt", kind, model, (way, name)) == 0
    models = {path: text for path, text in _files().items() if path.startswith("models/")}
    assert models
    for path, text in models.items():
        assert "fluid_placeholder(this" in text and "where false" not in text, path


@pytest.mark.parametrize("name", ["plants", "my plants", "Stra\u00dfe"])
def test_a_harmless_table_is_written_as_it_is(name: str) -> None:
    model, way = TABLES[0]
    assert _generate("dbt", "ddl", model, (way, name)) == 0
    source = _files()["models/staging/hub_plant.sql"]
    assert f"{{% set _src = source('raw', '{name}') %}}\n" in source
    assert f"-- TODO: Write the transformation of {name}\n" in source


def test_a_table_with_an_apostrophe_can_be_read_by_dbt() -> None:
    model, way = TABLES[0]
    assert _generate("dbt", "ddl", model, (way, "gardener's plants")) == 0
    _, calls = _rendered(_files()["models/staging/hub_plant.sql"], True)
    assert calls == [("source", ("raw", "gardener's plants"))]


def test_a_forge_that_only_keeps_the_plan_does_not_stop_for_a_name() -> None:
    """``fluid forge data-model`` makes the plan and writes none of its SQL."""
    from fluid_build.copilot.agents.transformation_agent import TransformationAgent
    from fluid_build.copilot.schemas.stage_outputs import LogicalDraft

    model = copy.deepcopy(VAULT)
    model["dv2"]["hubs"][0]["business_key_columns"] = ["a\\b"]
    model |= {"name": "garden", "osi": {"name": "garden", "datasets": []}}
    plan = TransformationAgent().run(LogicalDraft.model_validate(model), engine="dbt")
    assert len(plan.builds) == 5


def test_the_line_of_dependencies_in_a_sql_script_stays_one_line() -> None:
    from fluid_build.engines.base import TransformationIntent
    from fluid_build.engines.sql.scripts import _generate_from_intent

    stage = {"name": "s", "sql": "select 1", "depends_on": ["a\ndrop table beds; --"]}
    (source,) = _generate_from_intent({"id": "g"}, TransformationIntent(stages=[stage])).values()
    assert not any(line.startswith("drop") for line in source.splitlines())
