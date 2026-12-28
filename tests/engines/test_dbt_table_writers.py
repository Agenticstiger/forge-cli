# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated dbt model does not get the name of a table that another build writes, and what a
model would replace beyond that is said: at a full build dbt replaces the table with its rows.
Nothing here is refused."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pytest
import yaml

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._capabilities import MODERN
from fluid_build.engines.dbt._model_sql import read_model
from fluid_build.engines.dbt._relations import Relation, relations_of
from fluid_build.engines.dbt._table_writers import contract_lines

pytestmark = pytest.mark.unit

_PLATFORMS: Dict[str, Any] = {
    "snowflake": ("snowflake_table", {"database": "LIB", "schema": "LENDING"}, "LIB.LENDING."),
    "databricks": ("delta_table", {"database": "lib", "schema": "lending"}, "lib.lending."),
    "gcp": ("bigquery_table", {"project": "library-prod", "dataset": "lending"}, ""),
}
_ON = pytest.mark.parametrize("platform", list(_PLATFORMS))
_NAMED = pytest.mark.parametrize("table", ["loans_curated", "loans"], ids=["own-name", "equal"])


def _contract(
    platform: str,
    table: str,
    *,
    sql: str = "select loan_id from raw.raw_loans",
    ours: Optional[List[str]] = None,
    theirs: Optional[List[str]] = None,
    another: bool = True,
    access_rules: bool = True,
) -> Dict[str, Any]:
    """An expose with embedded SQL in a dbt build of its name, and a Python build beside it."""
    fmt, place, _prefix = _PLATFORMS[platform]
    name = table.upper() if platform == "snowflake" else table
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {"platform": platform, "format": fmt, "location": {**place, "table": name}},
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }
    if platform == "gcp" and access_rules:
        reader = {"principal": "group:clerks@library.example", "name": "mine", "where": "TRUE"}
        expose["policy"] = {"authz": {"rowFilters": [reader]}}
    engine = {"gcp": "bigquery"}.get(platform, platform)
    dbt = {"id": "loans", "engine": f"dbt-{engine}", "pattern": "embedded-logic"}
    dbt["properties"] = {"sql": sql}
    load = {"id": "ingest", "engine": "python", "properties": {"model": "ingest.py"}}
    between = {"id": "checks", "engine": "python", "properties": {}, "outputs": []}
    for build, outputs in ((dbt, ours), (load, theirs)):
        if outputs is not None:
            build["outputs"] = outputs
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [expose],
        "builds": [load, between, dbt] if another else [dbt],
    }


def _files(contract: Dict[str, Any]) -> Dict[str, str]:
    return DbtEngine().generate(contract, contract["builds"][-1])


def _said(contract: Dict[str, Any]) -> List[str]:
    """What generate says of the tables, which is what validate says. It writes a project."""
    heard: List[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: heard.append(record.getMessage())  # type: ignore[method-assign]
    writers = logging.getLogger("fluid_build.engines.dbt._table_writers")
    writers.addHandler(handler)
    try:
        assert _files(contract)["dbt_project.yml"]
    finally:
        writers.removeHandler(handler)
    lines = [line.partition(": ")[2] for line in heard if line.startswith("dbt_table_replaced")]
    assert lines == _of_tables(contract_lines(contract, contract["builds"][-1]).values())
    return lines


def _of_tables(lines: Iterable[str]) -> List[str]:
    """Without those of a BigQuery table that no model builds (``test_dbt_unbuilt_tables.py``)."""
    return [line for line in lines if " declares the BigQuery table " not in line]


def _names_given(files: Dict[str, str]) -> Dict[str, Any]:
    """Each entry of the ``schema.yml`` with the alias it gives, if it gives one."""
    models = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    given = {}
    for model in models:
        configs = [model, *model.get("versions", [])]
        given[model["name"]] = next(
            (c["config"]["alias"] for c in configs if "alias" in c.get("config", {})), None
        )
    return given


@_ON
def test_a_model_does_not_take_the_table_that_only_another_build_writes(
    platform: str, caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(platform, "loans_curated", theirs=["loans"])
    with caplog.at_level(logging.WARNING):
        files = _files(contract)
    assert relations_of(files)["loans"].name == "loans"
    assert _names_given(files) == {"loans": None}
    assert "dbt_table_of_another_build: exposes[loans]: the build 'ingest'" in caplog.text


def _the_same(platform: str) -> str:
    """On Snowflake only the environment names the database of a model that is not pinned."""
    return "may build the same one" if platform == "snowflake" else "builds the same one"


@_ON
def test_a_model_that_builds_it_by_its_own_name_is_said(platform: str) -> None:
    [said] = _said(_contract(platform, "loans", theirs=["loans"]))
    assert "the build 'ingest' writes the table" in said and _the_same(platform) in said
    if platform != "snowflake":
        assert "name everything that it writes in its outputs" in said
        assert "its old file in models/ has to be deleted" in said


@_ON
@_NAMED
def test_sql_that_reads_the_table_it_builds_is_said(platform: str, table: str) -> None:
    source = _source(platform, table)
    [said] = _said(
        _contract(platform, table, sql=f"select distinct * from {source}", another=False)
    )
    assert "the table that the model builds" in said
    adds = "{{ config(materialized='incremental') }} " + f"select * from {source}"
    assert _said(_contract(platform, table, sql=adds, another=False)) == []


@_ON
@_NAMED
@pytest.mark.parametrize("outputs", [["loans"], None], ids=["both-name-it", "neither-names-it"])
def test_two_writers_are_said(
    platform: str, table: str, outputs: Optional[List[str]], caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(platform, table, ours=outputs, theirs=outputs)
    with caplog.at_level(logging.WARNING):
        files = _files(contract)
    assert str(relations_of(files)["loans"].name).lower() == table
    assert list(_names_given(files)) == ["loans"]
    [note] = _said(contract)
    assert f"dbt_table_replaced: {note}" in caplog.text
    if outputs:
        assert "the dbt build 'loans' and the build 'ingest' write the same table" in note
    else:  # nothing says that ``ingest`` writes it
        assert "no build names it" in note and "the build 'ingest' may have written" in note


def test_a_bigquery_model_that_builds_another_table_is_no_second_writer() -> None:
    contract = _contract("gcp", "loans_curated", access_rules=False)
    assert _said(contract) == []
    assert _said(_contract("gcp", "loans", access_rules=False))


@_ON
@_NAMED
def test_one_writer_is_left_alone(
    platform: str, table: str, caplog: pytest.LogCaptureFixture
) -> None:
    alone = _files(_contract(platform, table, another=False))
    assert _files(_contract(platform, table, ours=["loans"], theirs=["members"])) == alone
    assert "dbt_table_" not in caplog.text


def _source(platform: str, table: str) -> str:
    _fmt, _place, prefix = _PLATFORMS[platform]
    return f"{prefix}{table}" if prefix else f"`library-prod.lending.{table}`"


# ── Any model, whatever its name ───────────────────────────────────────────


def _named_after_the_table(platform: str, how: str) -> Dict[str, Any]:
    contract = _contract(platform, "loans_curated", theirs=["loans"], access_rules=False)
    build = contract["builds"][-1]
    if how == "build":
        build["id"] = "loans_curated"
    elif how == "alias":
        build["properties"]["sql"] = "{{- config(tags=['a'], alias='loans_curated') -}} select 1"
    else:
        stage = {"name": "last", "outputs": ["loans_curated"], "properties": {"sql": "select 1"}}
        build.update(id="job", pattern="multi-stage", properties={"stages": [stage]})
    return contract


@_ON
@pytest.mark.parametrize("how", ["build", "alias", "stage"])
def test_a_model_of_any_name_is_judged_by_the_table_it_builds(platform: str, how: str) -> None:
    contract = _named_after_the_table(platform, how)
    [said] = _said(contract)
    assert "the build 'ingest' writes the table" in said and _the_same(platform) in said


def test_a_model_named_like_the_table_of_another_expose_is_said() -> None:
    contract = _contract("gcp", "loans_report", ours=["loans"], access_rules=False)
    raw = {"dataset": "lending", "project": "library-prod", "table": "loans"}
    binding = {"platform": "gcp", "format": "bigquery_table", "location": raw}
    contract["exposes"].append({"exposeId": "raw", "kind": "table", "binding": binding})
    contract["builds"][0]["outputs"] = ["raw"]
    [said] = _said(contract)
    assert said.startswith("exposes[raw]: the build 'ingest'") and "builds the same one" in said


@_ON
def test_the_same_table_name_in_another_place_is_another_table(platform: str) -> None:
    """Rows go from one project, database or catalog to the next under the same name."""
    contract = _contract(platform, "loans", ours=["loans"], access_rules=False)
    key = {"gcp": "project"}.get(platform, "database")
    first = {**contract["exposes"][0]["binding"]["location"], key: "landing"}
    binding = {**contract["exposes"][0]["binding"], "location": first}
    contract["exposes"].append({"exposeId": "raw", "kind": "table", "binding": binding})
    contract["builds"][0]["outputs"] = ["raw"]
    sql = "select distinct * from " + ".".join(
        str(first.get(k)) for k in (key, "dataset" if platform == "gcp" else "schema", "table")
    )
    contract["builds"][-1]["properties"]["sql"] = sql
    assert _said(contract) == []


@_ON
def test_an_expose_with_the_table_of_another_build_does_not_give_its_name(platform: str) -> None:
    """Two exposes declare one table, and only another build names one of them."""
    contract = _contract(platform, "loans_curated", theirs=["loans"], access_rules=False)
    twin = {**contract["exposes"][0], "exposeId": "members"}
    location = {**twin["binding"]["location"], "table": "visits"}
    mine = {**twin, "exposeId": "visits", "binding": {**twin["binding"], "location": location}}
    contract["exposes"] += [twin, mine]
    stage = {"name": "last", "outputs": ["members"], "properties": {"sql": "select 1 as loan_id"}}
    contract["builds"][-1].update(
        id="job", pattern="multi-stage", outputs=["visits"], properties={"stages": [stage]}
    )
    files = _files(contract)
    assert _names_given(files)["members"] is None
    assert relations_of(files)["members"].name == "members"


@_ON
@pytest.mark.parametrize("access_rules", [True, False])
def test_a_versioned_model_keeps_its_own_name_and_gets_no_view_of_the_table_s(
    platform: str, access_rules: bool
) -> None:
    """Without its versions the model would build ``loans``, the table of the other build, and
    so would the view that a current dbt makes under the name of the model."""
    contract = _contract(platform, "loans", theirs=["loans"], access_rules=access_rules)
    contract["exposes"][0]["contract"]["version"] = "1"
    files = DbtEngine().generate(contract, contract["builds"][-1], capabilities=MODERN)
    assert relations_of(files)["loans"].name == "loans_v1"
    [entry] = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    assert entry["config"]["latest_version_pointer"] == {"enabled": False}
    assert _said(contract) == []


def test_a_model_without_its_name_can_meet_another_table_of_its_own_build() -> None:
    """``loans`` may not be ``loans_raw``, and by its own name it is the table of ``mart``."""
    contract = _contract("databricks", "loans_raw", ours=["mart"], theirs=["loans"])
    binding = contract["exposes"][0]["binding"]
    mart = {**binding, "location": {**binding["location"], "table": "loans"}}
    contract["exposes"].append({**contract["exposes"][0], "exposeId": "mart", "binding": mart})
    sql = {"sql": "select 1 as loan_id"}
    stages = [{"name": n, "outputs": [n], "properties": sql} for n in ("loans", "mart")]
    contract["builds"][-1].update(id="job", pattern="multi-stage", properties={"stages": stages})
    [said] = _said(contract)
    assert "the dbt model 'loans'" in said and "declares for 'mart'" in said


def test_a_withheld_name_goes_to_no_other_model() -> None:
    """Two exposes declare one table name. Before, neither model got it, and dbt would replace the
    rows of the other build if the second one did now."""
    contract = _contract("databricks", "loans_raw", ours=["members"], theirs=["loans"])
    contract["exposes"].append({**contract["exposes"][0], "exposeId": "members"})
    sql = {"sql": "select 1 as loan_id"}
    stages = [{"name": n, "outputs": [n], "properties": sql} for n in ("loans", "members")]
    contract["builds"][-1].update(id="job", pattern="multi-stage", properties={"stages": stages})
    assert _names_given(_files(contract)) == {"loans": None, "members": None}


def test_a_generation_asks_once_for_each_expose_who_writes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """validate generates each build in memory, so to ask every build here would cost the third
    power of their number."""
    from fluid_build.engines.dbt import _exposes

    contract = _contract("databricks", "loans", another=False)
    dbt, expose = contract["builds"][0], contract["exposes"][0]
    names = [f"loans_{number}" for number in range(12)]
    contract["builds"] = [{**dbt, "id": name, "outputs": [name]} for name in names]
    contract["exposes"] = [{**expose, "exposeId": name} for name in names]
    asked: List[Any] = []
    real = _exposes.build_models_expose
    monkeypatch.setattr(
        _exposes, "build_models_expose", lambda *args: asked.append(args) or real(*args)
    )
    assert _files(contract)
    assert len(asked) <= 2 * len(names)


def test_two_exposes_with_one_table_and_a_build_for_each() -> None:
    contract = _contract("databricks", "loans", ours=["curated"], theirs=["loans"])
    contract["exposes"].append({**contract["exposes"][0], "exposeId": "curated"})
    [said] = _said(contract)
    assert "the build 'ingest' write the same table" in said and "no build names" not in said


def test_a_model_that_has_the_name_already_keeps_its_layout() -> None:
    """It builds the table all the same, so nothing may be taken from it."""
    contract = _contract("gcp", "loans", theirs=["loans"], access_rules=False)
    contract["exposes"][0]["binding"]["location"]["partitionBy"] = ["day"]
    schema = contract["exposes"][0]["contract"]["schema"]
    schema[0]["required"] = True
    schema.append({"name": "day", "type": "date"})
    files = _files(contract)
    del contract["builds"][0]["outputs"]
    contract["builds"][-1]["outputs"] = ["loans"]
    assert _files(contract) == files
    [entry] = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    assert entry["config"]["partition_by"]["field"] == "day"
    assert entry["config"]["contract"] == {"enforced": True}


def test_a_modelling_layout_leaves_the_file_of_another_dbt_build(tmp_path: Path) -> None:
    contract = _contract("gcp", "loans", ours=["loans"], access_rules=False)
    dims = {"id": "dims", "engine": "dbt-bigquery", "pattern": "hybrid-reference", "outputs": []}
    contract["builds"] = [contract["builds"][-1], {**dims, "properties": {"model": "dims"}}]
    (tmp_path / "models" / "marts").mkdir(parents=True)
    for path, text in DbtEngine().generate(contract, contract["builds"][0]).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    intent = TransformationIntent(data_modeling_technique="dimensional")
    files = DbtEngine().generate(
        contract, contract["builds"][1], output_dir=tmp_path, transformation_intent=intent
    )
    assert "models/marts/schema.yml" not in files


@_ON
def test_the_old_name_goes_when_the_project_is_generated_again(
    platform: str, tmp_path: Path
) -> None:
    contract = _contract(platform, "loans_curated", ours=["loans"])
    (tmp_path / "models" / "marts").mkdir(parents=True)
    for path, text in _files(contract).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    del contract["builds"][-1]["outputs"]
    contract["builds"][0]["outputs"] = ["loans"]
    files = DbtEngine().generate(contract, contract["builds"][-1], output_dir=tmp_path)
    assert _names_given(files) == {"loans": None}


@_ON
def test_a_model_of_this_run_is_not_taken_for_one_of_the_other_dbt_build(
    platform: str, tmp_path: Path
) -> None:
    contract = _contract(platform, "loans_curated", theirs=["loans"], access_rules=False)
    contract["builds"][0].update(contract["builds"][-1], id="load", outputs=["loans"])
    (tmp_path / "models" / "marts").mkdir(parents=True)
    (tmp_path / "models" / "marts" / "loans.sql").write_text("select 1", encoding="utf-8")
    files = DbtEngine().generate(contract, contract["builds"][-1], output_dir=tmp_path)
    assert _names_given(files) == {"loans": None}


@_ON
def test_a_model_the_author_added_does_not_get_the_name_either(
    platform: str, tmp_path: Path
) -> None:
    contract = _contract(platform, "loans_curated", theirs=["loans"])
    contract["builds"][-1]["id"] = "job"
    (tmp_path / "models" / "marts").mkdir(parents=True)
    (tmp_path / "models" / "marts" / "loans.sql").write_text("select 1", encoding="utf-8")
    files = DbtEngine().generate(contract, contract["builds"][-1], output_dir=tmp_path)
    assert _names_given(files) == {"loans": None}


# ── Certain, open, and different ──────────────────────────────────────────

_KEYS = {"snowflake": ("database", "schema"), "databricks": ("database", "schema")}


def _raw_and_mart(
    platform: str, raw: Any, mart: Any, *, outputs: Optional[List[str]], raw_first: bool = False
) -> Dict[str, Any]:
    """A Python build loads ``loans`` into one place. A dbt build has a stage of that name and
    writes ``loan_report`` in another."""
    contract = _contract(platform, "loans", theirs=["raw"], access_rules=False)
    keys = _KEYS.get(platform, ("project", "dataset"))
    fmt = _PLATFORMS[platform][0]

    def expose(name: str, place: Any, table: str) -> Dict[str, Any]:
        location = {**dict(zip(keys, place, strict=True)), "table": table}
        binding = {"platform": platform, "format": fmt, "location": location}
        return {"exposeId": name, "kind": "table", "binding": binding}

    exposes = [expose("report", mart, "loan_report"), expose("raw", raw, "loans")]
    contract["exposes"] = exposes[::-1] if raw_first else exposes
    stage = {"name": "loans", "outputs": ["loans"], "properties": {"sql": "select 1 as loan_id"}}
    job = contract["builds"][-1]
    job.update(id="job", pattern="multi-stage", properties={"stages": [stage]})
    if outputs is not None:
        job["outputs"] = outputs
    return contract


@pytest.mark.parametrize("outputs", [["report"], None], ids=["named", "not-named"])
@pytest.mark.parametrize(
    ("platform", "raw", "mart"),
    [
        (
            "databricks",
            ("lib", "{{ env.DATABRICKS_RAW_SCHEMA }}"),
            ("lib", "{{ env.DATABRICKS_MART_SCHEMA }}"),
        ),
        ("databricks", ("{{ env.RAW_CATALOG }}", "a"), ("{{ env.MART_CATALOG }}", "a")),
        ("gcp", ("{{ env.GCP_RAW_PROJECT }}", "a"), ("{{ env.GCP_MART_PROJECT }}", "a")),
        ("gcp", ("p", "{{ env.BIGQUERY_RAW_DATASET }}"), ("p", "{{ env.BIGQUERY_MART_DATASET }}")),
        (
            "snowflake",
            ("LIB", "{{ env.SNOWFLAKE_RAW_SCHEMA }}"),
            ("LIB", "{{ env.SNOWFLAKE_MART_SCHEMA }}"),
        ),
        ("databricks", ("lib", "bronze"), ("lib", "silver")),
    ],
)
def test_two_places_that_the_contract_names_are_two(
    platform: str, raw: Any, mart: Any, outputs: Optional[List[str]]
) -> None:
    contract = _raw_and_mart(platform, raw, mart, outputs=outputs)
    # Without outputs a BigQuery profile leaves the choice between two projects to the environment.
    open_place = platform == "gcp" and outputs is None and raw[0] != mart[0]
    assert ["may build the same one" in said for said in _said(contract)] == [True] * open_place


@pytest.mark.parametrize("raw_first", [False, True])
@pytest.mark.parametrize("outputs", [["report"], None], ids=["named", "not-named"])
def test_a_database_that_only_the_environment_names_is_said_with_may(
    outputs: Optional[List[str]], raw_first: bool
) -> None:
    """The profile for Snowflake takes the database from SNOWFLAKE_DATABASE."""
    contract = _raw_and_mart(
        "snowflake", ("LANDING", "A"), ("LIB", "A"), outputs=outputs, raw_first=raw_first
    )
    [said] = _said(contract)
    assert "LANDING.A.loans" in said and "may build the same one" in said


def test_a_read_that_only_the_environment_places_is_said_with_may() -> None:
    contract = _contract("snowflake", "loans", sql="select * from LENDING.LOANS", another=False)
    [said] = _said(contract)
    assert (
        "reads LENDING.LOANS" in said.replace("{{ env_var('SNOWFLAKE_DATABASE') }}.", "")
        and "may build" in said
    )


def test_what_the_environment_leaves_open_is_said_with_may_for_two_writers_and_a_source() -> None:
    """Two databases in the contract and a model that no entry pins to one of them."""
    contract = _raw_and_mart("snowflake", ("LANDING", "A"), ("LIB", "A"), outputs=["raw", "report"])
    [said] = _said(contract)
    assert "'job' and the build 'ingest' may write the same table, LANDING.A.loans" in said
    contract["builds"] = contract["builds"][-1:]
    stage = contract["builds"][0]["properties"]["stages"][0]
    stage["properties"]["sql"] = "select * from LIB.A.LOANS"
    [said] = _said(contract)
    assert "reads LIB.A.LOANS, and the model may build that same table" in said


@_ON
def test_a_transformation_in_place_that_both_builds_name_is_said(platform: str) -> None:
    sql = f"select distinct * from {_source(platform, 'loans')}"
    contract = _contract(platform, "loans", sql=sql, ours=["loans"], theirs=["loans"])
    [said] = _said(contract)
    assert "write the same table" in said


@_ON
def test_a_schema_in_the_sql_is_one_behind_the_profile_s(platform: str) -> None:
    """dbt builds in <target schema>_<custom schema> unless a macro of the project says else."""
    contract = _contract(platform, "loans", theirs=["loans"], access_rules=False)
    sql = "{{ config(schema='gold') }} select 1 as loan_id"
    contract["builds"][-1]["properties"]["sql"] = sql
    key = "dataset" if platform == "gcp" else "schema"
    location = contract["exposes"][0]["binding"]["location"]
    target = {**location, "table": "other"}
    first = {**contract["exposes"][0], "exposeId": "other"}
    first["binding"] = {**first["binding"], "location": target}
    contract["exposes"].insert(0, first)  # the profile takes the schema of the first one
    location[key] = "gold"
    assert _said(contract) == []
    location[key] = f"{target[key]}_gold"
    [said] = _said(contract)
    assert _the_same(platform) in said


# ── What the model's SQL says ─────────────────────────────────────────────


@_ON
@pytest.mark.parametrize(
    "sql",
    [
        "select distinct * from {{ this }}",
        "with loans as (select * from SOURCE) select * from loans",
        "-- was materialized='incremental' before\nselect * from SOURCE",
        "select * from SOURCE {% if var('x', 1) %} where 1 = 1 {% else %} where 2 = 2 {% endif %}",
        "select * from SOURCE {% if var('x') %} where 1=1 {% endif %} {% if var('y') %} where 2=2 "
        "{% endif %}",
        "{% for i in [1, 2] %}{% if not loop.first %} union all {% endif %} select * from SOURCE "
        "{% endfor %}",
    ],
    ids=["this", "with", "comment", "every-path", "two-ifs", "loop"],
)
def test_a_model_that_reads_its_own_table_for_certain_is_said(platform: str, sql: str) -> None:
    sql = sql.replace("SOURCE", _source(platform, "loans"))
    [said] = _said(_contract(platform, "loans", sql=sql, another=False))
    assert "the table that the model builds" in said


@_ON
@pytest.mark.parametrize(
    "sql",
    [
        "with loans as (select * from raw.a) select * from loans {% if var('x') %} where 1=1 "
        "{% else %} where 2=2 {% endif %}",
        "select 'from loans' as hint from raw.a -- copied from loans",
        "{{- config(alias='loans_out') -}} select * from SOURCE",
        "{{ config(meta={'o': 'l'}, schema='gold') }} select * from SOURCE",
        "{{ config(database='silver') }} select * from SOURCE",
        "{{ config(materialized='ephemeral') }} select * from SOURCE",
        "{{ config(materialized=var('kind')) }} select * from SOURCE",
        "select * from {% if var('x') %} SOURCE {% else %} raw.a {% endif %}",
        "select * from {{ ref('loans_of_today') }}",
        "this is no sql ((",
        "{% broken",
        "{{ config(enabled=false) }} select * from SOURCE",
    ],
)
def test_of_another_table_or_a_guess_nothing_is_said(platform: str, sql: str) -> None:
    sql = sql.replace("SOURCE", _source(platform, "loans"))
    contract = _contract(platform, "loans", sql=sql, another=False, access_rules=False)
    assert _said(contract) == []


@pytest.mark.parametrize(
    ("sql", "tables"),
    [
        ("select 1", set()),
        ("select * from lib.lending.loans", {("lib", "lending", "loans")}),
        ("with loans as (select 1) select * from loans", set()),
        (
            "with x as (select * from a.b) select * from x join c",
            {(None, "a", "b"), (None, None, "c")},
        ),
        ("select * from {{ var('db') }}.lending.loans", {("{{ }}", "lending", "loans")}),
        ("select * from {{ env_var('DB') }}.a.b", {("{{ env_var('DB') }}", "a", "b")}),
        ('select * from A."loans"', {(None, "A", "{{ }}")}),
        ("{# from a.b #} select '-- from c.d' from e.f -- from g.h", {(None, "e", "f")}),
        ("{% raw %} select * from a.b {% endraw %}", {(None, "a", "b")}),
        ("{% set x %} select * from a.b {% endset %} select * from c.d", {(None, "c", "d")}),
        ("delete from a.b", set()),
    ],
)
def test_the_tables_that_a_sql_reads(sql: str, tables: Any) -> None:
    assert read_model(sql, "snowflake").reads == {Relation(*parts) for parts in tables}


@pytest.mark.parametrize(
    ("sql", "config"),
    [
        ("{{ config(alias='x', schema=var('s')) }}", {"alias": "x", "schema": "{{ }}"}),
        ("{{ config({'alias': 'x'}) }}", {"alias": "x"}),
        ("{{ config(**{'alias': 'x'}) }}", {"alias": "x"}),
        ("{% do config.set('alias', 'x') %}", {"alias": "x"}),
        ("-- config(alias='x')", {}),
        ("{% raw %}{{ config(alias='x') }}{% endraw %}", {}),
    ],
)
def test_the_settings_of_a_model(sql: str, config: Dict[str, Any]) -> None:
    assert read_model(sql, "snowflake").config == config


# ── validate says what generate says ──────────────────────────────────────


def _validated(contract: Dict[str, Any]) -> List[str]:
    """The notes that validate gives. It finds no error and no warning."""
    from fluid_build.cli.validate import _dbt_table_notes
    from fluid_build.schema_manager import ValidationResult

    result = ValidationResult(is_valid=True, schema_version=None)
    _dbt_table_notes(result, contract)
    assert result.is_valid and not result.errors and not result.warnings
    return _of_tables(result.notes)


@_ON
@pytest.mark.parametrize("theirs", [["loans"], None])
@pytest.mark.parametrize("sql", ["select 1 as loan_id", "select * from {{ this }}"])
def test_validate_says_what_generate_says(
    platform: str, sql: str, theirs: Optional[List[str]]
) -> None:
    contract = _contract(platform, "loans", sql=sql, theirs=theirs)
    assert _validated(contract) == _said(contract) != []


def test_validate_reads_a_build_without_an_engine_by_its_sql() -> None:
    contract = _contract("gcp", "loans", sql="select * from {{ this }}", another=False)
    del contract["builds"][0]["engine"]
    contract["builds"][0]["execution"] = {"runtime": {"platform": "gcp"}}
    [note] = _validated(contract)
    assert "the table that the model builds" in note
    load = {"id": "a", "pattern": "acquisition", "properties": {}}
    contract["builds"] = [load, {**load, "id": "b"}]
    assert _validated(contract) == []


def test_an_odd_build_does_not_hide_what_the_next_one_is_told() -> None:
    contract = _contract("snowflake", "loans")
    contract["builds"][0]["execution"] = "daily"
    contract["builds"].insert(0, {"id": "odd", "engine": "dbt-snowflake", "execution": ["daily"]})
    [note] = _validated(contract)
    assert "the table LIB.LENDING.LOANS" in note


def test_a_crash_of_the_comparison_is_said_and_stops_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_args: Any) -> None:
        raise KeyError("planted")

    contract = _contract("snowflake", "loans")
    files = _files(contract)
    monkeypatch.setattr("fluid_build.engines.dbt._table_writers._models", broken)
    assert _files(contract) == files and "dbt_tables_not_compared: KeyError" in caplog.text
    [note] = _validated(contract)
    assert "could not run (KeyError" in note


def test_validate_says_nothing_of_a_project_of_the_author() -> None:
    contract = _contract("snowflake", "loans")
    own = {"pattern": "hybrid-reference", "repository": "./dbt", "properties": {"model": "loans"}}
    contract["builds"][-1].update(own)
    assert _validated(contract) == []


def test_validate_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    level = logging.getLogger("fluid_build").level
    assert _validated(_contract("snowflake", "loans"))
    assert caplog.text == "" and logging.getLogger("fluid_build").level == level
