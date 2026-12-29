# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A model that dbt builds for a declared Snowflake table has the names of that table, whatever
the build's ``outputs`` say and whichever build of the folder was generated last."""

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.build_runners.dbt import runner
from fluid_build.cli import main as cli_main
from fluid_build.compute_run import BuildCompute
from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine, _placeholder
from fluid_build.engines.dbt import _old_project as _old_project_module
from fluid_build.engines.dbt._old_project import UntiedModelError, refuse_old_project
from fluid_build.engines.dbt._pins import _is_empty_mart
from fluid_build.iac.providers.snowflake_identifiers import lower_case_name_notices

pytestmark = pytest.mark.unit

MACRO = "macros/fluid_generate_schema_name.sql"


def _expose(name: str, table: str, governed: bool = True) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": name,
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "SHELF_DB", "schema": "LENDING", "table": table},
        },
        "contract": {"schema": [{"name": "loan_id", "type": "string", "required": True}]},
    }
    if governed:
        rule = {"principal": "role:LIBRARIAN", "name": "mine", "where": "loan_id IS NOT NULL"}
        expose["policy"] = {"authz": {"rowFilters": [rule]}}
    return expose


def _build(
    name: str, outputs: Optional[List[str]], engine: str = "dbt-snowflake"
) -> Dict[str, Any]:
    build = {"id": name, "engine": engine, "pattern": "hybrid-reference", "properties": {}}
    return build if outputs is None else {**build, "outputs": outputs}


def _contract(*builds: Dict[str, Any], governed: bool = True) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "shelf.loans",
        "name": "Shelf loans",
        "metadata": {"owner": {"team": "shelf"}},
        "exposes": [
            _expose("loans", "LOAN_EVENTS", governed),
            _expose("returns", "RETURN_EVENTS", governed),
        ],
        "builds": list(builds),
    }


def _shared(governed: bool = True, second: str = "dbt-snowflake") -> Dict[str, Any]:
    return _contract(
        _build("loans_model", ["loans"]),
        _build("returns_model", ["returns"], second),
        governed=governed,
    )


def _into(project: Path, contract: Dict[str, Any], index: int, **options: Any) -> None:
    files = DbtEngine().generate(contract, contract["builds"][index], output_dir=project, **options)
    for path, text in files.items():
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text(text, encoding="utf-8")


def _aliases(schema_yml: str) -> Dict[str, Optional[str]]:
    models = yaml.safe_load(schema_yml)["models"]
    return {model["name"]: model["config"].get("alias") for model in models}


def _layout(table: str) -> Dict[str, Any]:
    stage = {"name": table.lower(), "sql": "select 1 as loan_id", "layer": "marts"}
    return {
        "transformation_intent": TransformationIntent(
            data_modeling_technique="dimensional", stages=[stage]
        )
    }


BOTH = {"loans": "LOAN_EVENTS", "returns": "RETURN_EVENTS"}


@pytest.mark.parametrize("governed", [True, False], ids=["governed", "plain"])
@pytest.mark.parametrize("outputs", [None, [], ["LOAN_EVENTS"]], ids=["none", "empty", "table"])
def test_outputs_that_name_no_expose_keep_the_declared_names(
    outputs: Optional[List[str]], governed: bool
) -> None:
    contract = _contract(_build("loans_model", outputs), governed=governed)
    files = DbtEngine().generate(contract, contract["builds"][0])
    assert _aliases(files["models/marts/schema.yml"]) == BOTH
    assert "set pinned = ['loans', 'returns']" in files[MACRO]


def test_outputs_that_name_no_expose_still_refuse_a_name_dbt_cannot_write() -> None:
    contract = _contract(_build("loans_model", []))
    contract["exposes"][0]["binding"]["location"]["table"] = "loan_events"
    with pytest.raises(ValueError, match="loan_events"):
        DbtEngine().generate(contract, contract["builds"][0])
    assert any("is refused until" in line for line in lower_case_name_notices(contract))


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_builds_in_one_folder_keep_each_others_names(tmp_path: Path, order: Any) -> None:
    for index in order:
        _into(tmp_path, _shared(), index)
    assert _aliases((tmp_path / "models/marts/schema.yml").read_text(encoding="utf-8")) == BOTH
    assert "set pinned = ['loans', 'returns']" in (tmp_path / MACRO).read_text(encoding="utf-8")


def test_an_author_s_model_for_a_table_another_engine_writes_is_not_tied_to_it(
    tmp_path: Path,
) -> None:
    """The ``sql`` build writes the table: a dbt model of that name must not replace it."""
    (tmp_path / "models").mkdir()
    (tmp_path / "models/returns.sql").write_text("select 1 as loan_id\n", encoding="utf-8")
    _into(tmp_path, _shared(second="sql"), 0)
    aliases = _aliases((tmp_path / "models/marts/schema.yml").read_text(encoding="utf-8"))
    assert aliases == {"loans": "LOAN_EVENTS", "returns": None}


@pytest.mark.parametrize("layout_first", [True, False])
def test_a_layout_and_another_project_do_not_share_a_folder(
    tmp_path: Path, layout_first: bool
) -> None:
    """One ties its models in ``dbt_project.yml``, the other in ``schema.yml``, and each writes
    the file that lists them: the second run would leave the first one's tables untied."""
    contract = _shared()
    options = [_layout("LOAN_EVENTS"), {}] if layout_first else [{}, _layout("RETURN_EVENTS")]
    _into(tmp_path, contract, 0, **options[0])
    with pytest.raises(
        ValueError,
        match="into a folder of its own|take models/marts/loans.sql out of this one",
    ):
        _into(tmp_path, contract, 1, **options[1])


def test_a_layout_again_into_its_own_folder_is_no_conflict(tmp_path: Path) -> None:
    contract = _shared()
    for _ in range(2):
        _into(tmp_path, contract, 0, **_layout("LOAN_EVENTS"))


def test_an_ungoverned_table_stops_no_run(tmp_path: Path) -> None:
    contract = _shared(governed=False)
    _into(tmp_path, contract, 0)
    _into(tmp_path, contract, 1, **_layout("RETURN_EVENTS"))


def test_the_way_out_of_a_shared_folder_works(tmp_path: Path) -> None:
    """What the message says: a folder for each build, without the other one's model in it."""
    contract = _shared()
    shared, other = tmp_path / "shared", tmp_path / "other"
    _into(shared, contract, 0)
    with pytest.raises(ValueError, match="take models/marts/loans.sql out of this one"):
        _into(shared, contract, 1, **_layout("RETURN_EVENTS"))
    _into(other, contract, 0)
    (shared / "models/marts/loans.sql").unlink()
    _into(shared, contract, 1, **_layout("RETURN_EVENTS"))
    assert "set pinned = ['loans']" in (other / MACRO).read_text(encoding="utf-8")
    assert "set pinned = ['return_events']" in (shared / MACRO).read_text(encoding="utf-8")


def _put(project: Path, path: str, text: str = "select loan_id from src\n") -> None:
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text(text, encoding="utf-8")


def _macro(project: Path) -> str:
    return (project / MACRO).read_text(encoding="utf-8")


def test_models_filled_in_before_forge_wrote_the_names_get_them(tmp_path: Path) -> None:
    """A folder of an earlier version: no macro, and the SQL of both builds in it."""
    contract = _shared()
    for index in (0, 1):
        _into(tmp_path, contract, index)
    (tmp_path / MACRO).unlink()
    _put(tmp_path, "models/marts/returns.sql")
    _into(tmp_path, contract, 0)
    assert _aliases((tmp_path / "models/marts/schema.yml").read_text(encoding="utf-8")) == BOTH


def test_an_empty_model_of_another_build_never_takes_the_place_of_its_table(
    tmp_path: Path,
) -> None:
    """An earlier version wrote a model of NULLs for every expose into each build's folder."""
    contract = _shared()
    _into(tmp_path, contract, 1)
    (tmp_path / MACRO).unlink()
    _into(tmp_path, contract, 0)
    assert "set pinned = ['loans']" in _macro(tmp_path)


def test_a_model_of_a_build_with_its_own_folder_stops_the_run(tmp_path: Path) -> None:
    contract = _shared()
    contract["builds"][0]["repository"] = "./loans"
    contract["builds"][1]["repository"] = "./returns"
    _put(tmp_path, "models/marts/returns.sql")
    with pytest.raises(ValueError, match="take models/marts/returns.sql out of this one"):
        _into(tmp_path, contract, 0)


@pytest.mark.parametrize("own_folder", [True, False])
def test_an_author_s_model_named_like_a_table_stops_nothing(
    tmp_path: Path, own_folder: bool
) -> None:
    _put(tmp_path, "models/staging/return_events.sql")
    _into(tmp_path, _shared(), 0, own_folder=own_folder)
    assert "set pinned = ['loans']" in _macro(tmp_path)


def test_a_folder_of_its_own_ties_no_author_s_model(tmp_path: Path) -> None:
    _put(tmp_path, "models/marts/returns.sql")
    _into(tmp_path, _shared(), 0, own_folder=True)
    assert "set pinned = ['loans']" in _macro(tmp_path)


def test_a_run_that_replaces_no_name_stops_nothing(tmp_path: Path) -> None:
    contract = _shared()
    contract["exposes"][1].pop("policy")
    _into(tmp_path, contract, 0)
    _into(tmp_path, contract, 1, **_layout("FACT_RETURNS"))
    assert "set pinned = ['loans']" in _macro(tmp_path)


@pytest.mark.parametrize("change", ["renamed", "another contract", "layout", "versioned", "python"])
def test_a_model_left_without_its_names_stops_the_run(tmp_path: Path, change: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0)
    left, options = tmp_path / "models/marts/loans.sql", {}
    if change == "renamed":
        contract["exposes"][0]["exposeId"] = "loan_facts"
        contract["builds"][0]["outputs"] = ["loan_facts"]
    elif change == "layout":
        options = _layout("LOAN_EVENTS")
    else:
        contract = _contract(_build("returns_model", ["returns"]))
        del contract["exposes"][0]
        if change != "another contract":
            left = left.rename(
                left.with_name({"versioned": "loans_v2.sql"}.get(change, "loans.py"))
            )
    with pytest.raises(ValueError, match=f"{left.name} builds a declared Snowflake table"):
        _into(tmp_path, contract, 0, **options)
    left.unlink()
    _into(tmp_path, contract, 0, **options)


def test_a_run_for_another_warehouse_does_not_drop_the_names(tmp_path: Path) -> None:
    contract = _shared(second="dbt-duckdb")
    _into(tmp_path, contract, 0)
    with pytest.raises(ValueError, match="take models/marts/loans.sql out of this one"):
        _into(tmp_path, contract, 1)


@pytest.mark.parametrize("other", [True, False], ids=["another build's", "no build's"])
@pytest.mark.parametrize("technique", [None, "dimensional"])
def test_a_model_for_an_expose_the_build_does_not_name_is_refused(
    technique: Optional[str], other: bool
) -> None:
    contract = _shared() if other else _contract(_build("loans_model", ["loans"]))
    names = ["loan_events", "return_events"] if technique else ["loans", "returns"]
    stages = [{"name": n, "sql": "select 1 as loan_id", "layer": "marts"} for n in names]
    intent = TransformationIntent(data_modeling_technique=technique, stages=stages)
    with pytest.raises(ValueError, match="Name 'returns' in the outputs"):
        DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)


def test_an_author_s_model_no_build_names_is_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _put(tmp_path, "models/marts/returns.sql")
    _into(tmp_path, _contract(_build("loans_model", ["loans"])), 0)
    assert "models/marts/returns.sql is named after exposes[returns]" in caplog.text


def test_a_build_of_another_engine_without_outputs_keeps_its_table() -> None:
    audit = _build("audit", [], "dbt-snowflake")
    audit.update(pattern="embedded-logic", properties={"sql": "select 1 as checked"})
    contract = _contract(_build("load", None, "sql"), audit)
    files = DbtEngine().generate(contract, audit)
    assert MACRO not in files


@pytest.mark.parametrize("fresh", [True, False])
def test_a_model_this_run_writes_is_not_taken_for_the_other_build_s(
    tmp_path: Path, fresh: bool
) -> None:
    contract = _shared()
    if not fresh:
        _into(tmp_path, contract, 1)
    stages = [{"name": n, "sql": "select 1 as loan_id", "layer": "marts"} for n in BOTH]
    with pytest.raises(ValueError, match="Name 'returns' in the outputs"):
        _into(tmp_path, contract, 0, transformation_intent=TransformationIntent(stages=stages))


def test_an_author_s_model_is_not_tied_to_the_table_of_another_engine(tmp_path: Path) -> None:
    """The dbt build with empty ``outputs`` does not write what the ``sql`` build writes."""
    audit = _build("audit", [])
    contract = _contract(_build("loans_model", ["loans"]), audit, _build("load", None, "sql"))
    _put(tmp_path, "models/marts/returns.sql")
    _into(tmp_path, contract, 0)
    assert "set pinned = ['loans']" in _macro(tmp_path)


def test_a_file_that_differs_only_in_case_stops_the_run(tmp_path: Path) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0)
    contract["exposes"][0]["exposeId"] = "Loans"
    contract["builds"][0]["outputs"] = ["Loans"]
    with pytest.raises(ValueError, match="Rename the file to Loans.sql"):
        _into(tmp_path, contract, 0)
    marts = tmp_path / "models/marts"
    (marts / "loans.sql").rename(marts / "aside").rename(marts / "Loans.sql")
    _into(tmp_path, contract, 0)
    assert "set pinned = ['Loans']" in _macro(tmp_path)


def test_a_layout_stage_named_like_another_expose_is_refused() -> None:
    contract = _shared()
    stages = [
        {"name": n, "sql": "select 1 as loan_id", "layer": "marts"}
        for n in ("loan_events", "returns")
    ]
    intent = TransformationIntent(data_modeling_technique="dimensional", stages=stages)
    with pytest.raises(ValueError, match="writes models/marts/returns.sql"):
        DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)


def test_a_stage_named_like_another_table_is_named(caplog: pytest.LogCaptureFixture) -> None:
    contract = _shared()
    stages = [
        {"name": n, "sql": "select 1 as loan_id", "layer": "marts"}
        for n in ("loans", "return_events")
    ]
    intent = TransformationIntent(stages=stages)
    DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)
    assert "return_events.sql has the name of the table of exposes[returns]" in caplog.text


@pytest.mark.parametrize("had_macro", [True, False])
def test_an_unknown_model_in_an_old_folder_is_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, had_macro: bool
) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0)
    text = (tmp_path / "models/marts/loans.sql").read_text(encoding="utf-8")
    _put(tmp_path, "models/marts/old_loans.sql", text.replace("cast(null as varchar) as ", ""))
    if not had_macro:
        (tmp_path / MACRO).unlink()
    _into(tmp_path, contract, 0)
    assert ("old_loans.sql is a generated model" in caplog.text) is not had_macro


def test_a_layout_s_model_in_an_old_folder_is_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0, **_layout("LOAN_EVENTS"))
    (tmp_path / MACRO).unlink()
    _into(tmp_path, contract, 0)
    assert "loan_events.sql is a generated model" in caplog.text


def test_a_name_that_only_looks_like_a_version_is_another_model(tmp_path: Path) -> None:
    _put(tmp_path, "models/staging/returns_vendor.sql")
    _into(tmp_path, _shared(), 0)
    assert "set pinned = ['loans']" in _macro(tmp_path)


SKELETON = "{{ config(materialized='table') }}\n\nselect\n"


@pytest.mark.parametrize(
    ("body", "empty"),
    [
        ("    *\n    -- TODO: Define output columns\n\nfrom dual\n", True),
        (
            '    cast(null as number(38, 0)) as a,\n    cast(null as date) as "b c"\nfrom dual\n',
            True,
        ),
        ("    cast(null as date) as a\nfrom {{ ref('stg_x') }}\n", True),
        ("    *\nfrom {{ ref('stg_x') }}\n", False),
        ("    cast(null as varchar) as note, l.id as id\nfrom {{ ref('l') }}\n", False),
        (
            "    cast(null as varchar) as a, cast(l.id as varchar) as b\nfrom {{ ref('l') }}\n",
            False,
        ),
        ("    cast(null as date) as a\nfrom dual union all select d from {{ ref('l') }}\n", False),
        ("    cast(null as date) as a\nfrom {{ ref('l') }}\nwhere x\n", False),
        ("    l.id as id\nfrom {{ ref('l') }}\nlimit 0\n", False),
    ],
)
def test_only_a_model_nobody_filled_in_is_empty(body: str, empty: bool) -> None:
    assert _is_empty_mart(SKELETON + body) is empty


@pytest.mark.parametrize(
    ("columns", "source"),
    [(["cast(null as date) as a"], None), ([], None), (["*"], "{{ ref('stg_x') }}")],
)
def test_a_placeholder_is_empty_and_sql_beside_its_call_is_not(
    columns: List[str], source: Optional[str]
) -> None:
    """The call may stay by mistake when somebody writes the SQL: dbt then builds the model."""
    text = SKELETON.replace("select\n", "") + _placeholder.body(columns, "Write it", source=source)
    assert _is_empty_mart(text)
    assert not _is_empty_mart(text.replace("limit 0\n", ""))
    assert not _is_empty_mart(text.replace("select\n", "select\n    l.id as id,\n"))


def test_a_generated_model_is_empty_until_it_is_filled_in() -> None:
    contract = _contract(_build("loans_model", ["loans", "returns"]))
    del contract["exposes"][1]["contract"]["schema"]
    contract["consumes"] = []
    files = DbtEngine().generate(contract, contract["builds"][0])
    assert _is_empty_mart(files["models/marts/loans.sql"])
    assert _is_empty_mart(files["models/marts/returns.sql"])


def test_one_table_on_two_exposes_keeps_the_stop(tmp_path: Path) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    contract["exposes"][1] = _expose("loans_open", "LOAN_EVENTS", governed=False)
    _into(tmp_path, contract, 0, **_layout("LOAN_EVENTS"))
    with pytest.raises(ValueError, match="loan_events.sql builds a declared Snowflake table"):
        _into(tmp_path, contract, 0)


@pytest.mark.parametrize("text", ["models: !!int ''", "[" * 5000, "updated: 2024-13-01", "- a", ""])
def test_a_schema_file_of_another_shape_is_no_error(tmp_path: Path, text: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0)
    _put(tmp_path, "models/marts/schema.yml", text)
    _into(tmp_path, contract, 0)
    assert "set pinned = ['loans']" in _macro(tmp_path)


FILLED = "{{ config(materialized='table') }}\n\nselect loan_id from {{ ref('src') }}\n"


def _old_project(project: Path, contract: Dict[str, Any], version: str = "none tied") -> None:
    """The project of an earlier version: its SQL filled in, its models without their names."""
    layout = _layout("LOAN_EVENTS") if version == "layout" else {}
    _into(project, contract, 0, **layout)
    name = "loan_events" if layout else "loans"
    _put(project, f"models/marts/{name}.sql", FILLED)
    if version == "another tied":
        text = _macro(project).replace("'loans'", "'returns'")
        _put(project, MACRO, text)
        return
    (project / MACRO).unlink()
    schema = project / "models/marts/schema.yml"
    if schema.exists():
        _put(
            project, "models/marts/schema.yml", "models: [{name: loans, config: {access: public}}]"
        )


def _listed(name: str, relation: str, **config: Any) -> Dict[str, Any]:
    """A model as ``dbt ls --output json`` shows it."""
    path = f"models/marts/{name}.sql"
    return {
        "resource_type": "model",
        "name": name,
        "original_file_path": path,
        "relation_name": relation,
        "config": config,
    }


def _not_asked() -> List[Any]:
    pytest.fail("dbt was asked, though the files leave no doubt")


@pytest.mark.parametrize("version", ["none tied", "another tied", "layout"])
def test_a_dbt_run_in_an_old_project_stops(tmp_path: Path, version: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract, version)
    name = "loan_events" if version == "layout" else "loans"
    listed = [_listed(name, f"SHELF_DB.PUBLIC.{name}")]
    with pytest.raises(UntiedModelError, match=f"{name}.sql as SHELF_DB.PUBLIC.{name.upper()}, w"):
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)
    for path in (tmp_path / "models").rglob("*.sql"):
        path.unlink()
    _into(tmp_path, contract, 0)
    _put(tmp_path, "models/marts/loans.sql", FILLED)
    refuse_old_project(contract, contract["builds"][0], tmp_path, _not_asked)


@pytest.mark.parametrize(
    "why", ["own project", "empty", "no policy", "other folder", "name in a template"]
)
def test_dbt_is_not_asked_where_the_files_leave_no_doubt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    contract = _shared()
    _old_project(tmp_path, contract)
    build = contract["builds"][0]
    if why == "own project":
        _put(tmp_path, "dbt_project.yml", "name: shelf\n")
    elif why == "empty":
        empty = SKELETON + "    cast(null as date) as a\nfrom dual\n"
        _put(tmp_path, "models/marts/loans.sql", empty)
    elif why == "no policy":
        contract["exposes"][0].pop("policy")
    elif why == "other folder":
        build = contract["builds"][1]
        build["repository"] = "./returns"
    else:
        monkeypatch.setenv("SHELF", "SHELF_DB")
        contract["exposes"][0]["binding"]["location"]["database"] = "{{ env.SHELF }}"
        _into(tmp_path, contract, 0)
        _put(tmp_path, "models/marts/loans.sql", FILLED)
    refuse_old_project(contract, build, tmp_path, _not_asked)


@pytest.mark.parametrize(
    "relation",
    ["SHELF_DB.LENDING.LOAN_EVENTS", "shelf_db.lending.loan_events", '"SHELF_DB"."LENDING".x']
    + [None],
)
def test_a_model_that_dbt_builds_as_the_declared_table_goes_on(
    tmp_path: Path, relation: Optional[str]
) -> None:
    """Whichever file of the project gave it the name: only what dbt says counts."""
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    model = _listed("loans", (relation or "").replace(".x", '."LOAN_EVENTS"'))
    if relation is None:  # a dbt that names the relation later
        model = {**model, "database": "shelf_db", "schema": "LENDING", "alias": "loan_events"}
    refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: [model])


@pytest.mark.parametrize(
    "relation",
    ["DEV_DB.LENDING.LOAN_EVENTS", "SHELF_DB.PUBLIC.LOAN_EVENTS", '"shelf_db".LENDING.LOAN_EVENTS']
    + ["", "SHELF_DB.LENDING.LOANS"],
)
def test_a_model_that_dbt_builds_elsewhere_stops(tmp_path: Path, relation: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    with pytest.raises(UntiedModelError, match="LENDING.LOAN_EVENTS, which has grants"):
        refuse_old_project(
            contract, contract["builds"][0], tmp_path, lambda: [_listed("loans", relation)]
        )


@pytest.mark.parametrize(
    "path, text",
    [
        ("models/marts/loans.sql", FILLED.replace("'table'", "'table', alias='X'")),
        ("models/marts/loans.sql", FILLED.replace("'table'", "'table', schema='X'")),
        ("models/marts/loans.sql", FILLED.replace("materialized='table'", "**settings")),
        ("models/marts/loans.sql", FILLED.replace("'table'", "'view'")),
        ("models/marts/loans.sql", "select 1 as loan_id"),
        ("macros/names.sql", "{% macro generate_alias_name(name, node) %}X{% endmacro %}"),
    ],
    ids=["alias", "schema", "settings", "view", "no config", "macro"],
)
def test_what_wins_over_the_names_forge_writes_is_asked_of_dbt(
    tmp_path: Path, path: str, text: str
) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0)
    _put(tmp_path, "models/marts/loans.sql", FILLED)
    refuse_old_project(contract, contract["builds"][0], tmp_path, _not_asked)
    _put(tmp_path, path, text)
    with pytest.raises(UntiedModelError, match="loans.sql as SHELF_DB.LENDING.X, without them"):
        refuse_old_project(
            contract,
            contract["builds"][0],
            tmp_path,
            lambda: [_listed("loans", "SHELF_DB.LENDING.X")],
        )


@pytest.mark.parametrize("kind", ["view", "dynamic_table", "incremental", "shelf_table"])
def test_a_view_in_the_place_of_the_table_stops(tmp_path: Path, kind: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    listed = [_listed("loans", "SHELF_DB.LENDING.LOAN_EVENTS", materialized=kind)]
    if kind in ("incremental", "shelf_table"):  # a table, and a kind of the project's own
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)
        return
    with pytest.raises(UntiedModelError, match=f"loans.sql as a {kind}, which takes the place"):
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)


def test_a_model_named_like_the_table_is_not_the_expose_s(tmp_path: Path) -> None:
    """The run selects an author's view named like the table, and not the expose's own model."""
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    _put(tmp_path, "models/staging/loan_events.sql", "select 1 as loan_id")
    listed = [_listed("loan_events", "SHELF_DB.STAGE.LOAN_EVENTS", materialized="view")]
    refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)


@pytest.mark.parametrize("empty", [False, True], ids=["filled", "still-empty"])
def test_an_expose_named_like_a_version_of_another_is_not_judged_as_it(
    tmp_path: Path, empty: bool
) -> None:
    """``loans_v2`` is an expose of its own, not version 2 of ``loans``."""
    contract = _contract(_build("loans_model", ["loans"]))
    second = json.loads(json.dumps(contract["exposes"][0]))
    second["exposeId"] = "loans_v2"
    second["binding"]["location"]["table"] = "LOAN_EVENTS_V2"
    contract["exposes"].append(second)
    contract["builds"][0]["outputs"] = ["loans", "loans_v2"]
    _old_project(tmp_path, contract)
    if empty:
        path = tmp_path / "models/marts/loans.sql"
        path.write_text(SKELETON + "    cast(null as date) as a\nfrom dual\n", encoding="utf-8")
    _put(tmp_path, "models/marts/loans_v2.sql", FILLED)
    listed = [_listed("loans_v2", "SHELF_DB.LENDING.LOAN_EVENTS_V2")]
    refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)
    listed = [_listed("loans_v2", "SHELF_DB.PUBLIC.LOANS_V2")]
    with pytest.raises(UntiedModelError, match=r"exposes\[loans_v2\]"):
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)


def test_builds_without_an_id_are_judged_each_in_its_own_folder(tmp_path: Path) -> None:
    contract = _contract(_build("loans_model", ["loans"]), _build("returns_model", ["returns"]))
    for build, folder in zip(contract["builds"], ("one", "two"), strict=True):
        del build["id"]
        build["repository"] = folder
    _into(tmp_path, contract, 1)
    _put(tmp_path, "models/marts/returns.sql", FILLED)
    _put(tmp_path, "models/staging/loans.sql", FILLED)  # a model of this project's own
    staging = {**_listed("loans", "SHELF_DB.LENDING.LOANS")}
    staging["original_file_path"] = "models/staging/loans.sql"
    refuse_old_project(contract, contract["builds"][1], tmp_path, lambda: [staging])
    contract["builds"][1]["repository"] = "one"
    with pytest.raises(UntiedModelError, match=r"exposes\[loans\]"):
        refuse_old_project(contract, contract["builds"][1], tmp_path, lambda: [staging])


@pytest.mark.parametrize("before", ["plain", "layout"])
def test_a_macro_left_behind_ties_no_model(tmp_path: Path, before: str) -> None:
    """A run of an earlier version that named no outputs left the macro and dropped the names."""
    contract = _contract(_build("loans_model", ["loans"]))
    options = _layout("LOAN_EVENTS") if before == "layout" else {}
    name = "loan_events" if options else "loans"
    _into(tmp_path, contract, 0, **options)
    _old_project(tmp_path / "old", contract)
    for path in ("dbt_project.yml", "models/marts/schema.yml"):
        _put(tmp_path, path, (tmp_path / "old" / path).read_text(encoding="utf-8"))
    _put(tmp_path, f"models/marts/{name}.sql", FILLED)
    assert f"set pinned = ['{name}']" in _macro(tmp_path)
    with pytest.raises(UntiedModelError, match="as SHELF_DB.PUBLIC.X"):
        refuse_old_project(
            contract,
            contract["builds"][0],
            tmp_path,
            lambda: [_listed(name, "SHELF_DB.PUBLIC.X")],
        )


def test_an_empty_model_does_not_hide_a_filled_one(tmp_path: Path) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    empty = SKELETON + "    cast(null as date) as a\nfrom dual\n"
    _put(tmp_path, "models/marts/loans.sql", empty)
    _put(tmp_path, "models/marts/loan_events.sql", FILLED)
    listed = [
        _listed("loans", "SHELF_DB.LENDING.LOAN_EVENTS"),
        _listed("loan_events", "SHELF_DB.PUBLIC.LOAN_EVENTS"),
    ]
    with pytest.raises(UntiedModelError, match="marts/loan_events.sql as SHELF_DB.PUBLIC"):
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)


@pytest.mark.parametrize("part, value", [("schema", "OTHER"), ("table", "LOAN_FACTS")])
def test_names_of_an_earlier_contract_are_no_tie(tmp_path: Path, part: str, value: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _into(tmp_path, contract, 0)
    _put(tmp_path, "models/marts/loans.sql", FILLED)
    contract["exposes"][0]["binding"]["location"][part] = value
    listed = [_listed("loans", "SHELF_DB.LENDING.LOAN_EVENTS")]
    with pytest.raises(UntiedModelError, match="as SHELF_DB.LENDING.LOAN_EVENTS, without them"):
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)


@pytest.mark.parametrize("why", ["not selected", "ephemeral", "another model has it"])
def test_a_run_that_does_not_build_the_model_elsewhere_goes_on(tmp_path: Path, why: str) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    listed = {
        "not selected": [_listed("other", "SHELF_DB.PUBLIC.OTHER")],
        "ephemeral": [_listed("loans", "SHELF_DB.PUBLIC.LOANS", materialized="ephemeral")],
        "another model has it": [
            _listed("loans", "SHELF_DB.PUBLIC.LOANS"),
            _listed("fact_loans", "SHELF_DB.LENDING.LOAN_EVENTS"),
        ],
    }[why]
    refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)


def test_a_build_stops_for_the_model_of_another_one_in_its_folder(tmp_path: Path) -> None:
    """A build that names its model runs ``+returns+``: what the model reads from as well."""
    contract = _shared()
    _old_project(tmp_path, contract)
    listed = [_listed("loans", "SHELF_DB.PUBLIC.LOANS")]
    with pytest.raises(UntiedModelError, match="models of build 'loans_model'.*--build-index 0 "):
        refuse_old_project(contract, contract["builds"][1], tmp_path, lambda: listed)


def test_the_command_of_the_message_repairs_the_stopped_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dbt build is not the contract's first one, and its folder is not the default."""
    contract = _contract(_build("load", ["returns"], "sql"), _build("loans_model", ["loans"]))
    project, file = tmp_path / "my dbt", tmp_path / "contract.fluid.yaml"
    _into(project, contract, 1)
    _put(project, "models/marts/loans.sql", FILLED)
    (project / MACRO).unlink()
    _put(project, "models/marts/schema.yml", "models: []")
    file.write_text(yaml.safe_dump(contract), encoding="utf-8")
    with pytest.raises(UntiedModelError) as stopped:
        refuse_old_project(
            contract,
            contract["builds"][1],
            project,
            lambda: [_listed("loans", "SHELF_DB.PUBLIC.LOANS")],
        )
    command = re.search(r"fluid (generate transformation .* --overwrite)", str(stopped.value))
    assert command is not None
    monkeypatch.chdir(tmp_path)
    assert cli_main(shlex.split(command.group(1))) == 0
    _put(project, "models/marts/loans.sql", FILLED)
    refuse_old_project(contract, contract["builds"][1], project, _not_asked)


def test_a_project_without_a_model_of_the_table_is_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    _old_project(tmp_path, contract)
    marts = tmp_path / "models/marts"
    (marts / "loans.sql").rename(marts / "fact_loans.sql")
    refuse_old_project(contract, contract["builds"][0], tmp_path, _not_asked)
    assert "no model named after exposes[loans]" in caplog.text


def _apply_old(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: Any,
    *,
    dry_run: bool = False,
    contract: Optional[Dict[str, Any]] = None,
    applied: Optional[Dict[str, Any]] = None,
    kind: str = "",
) -> Any:
    """``(exit code, the dbt commands)`` of a run in an old project. ``answer`` is what
    ``dbt ls`` returns or raises, ``applied`` the contract that the run hands over, and ``kind``
    the type in its profile."""
    contract = contract or _contract(_build("loans_model", ["loans"]))
    project = tmp_path / "dbt"
    _old_project(project, contract)
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    started: List[Any] = []

    def run(command: List[str], **options: Any) -> Any:
        started.append((command, options))
        if command[1] != "ls":
            return subprocess.CompletedProcess(command, 0, "", "")
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(command, *answer)

    monkeypatch.setattr(runner, "resolve_dbt_profiles_dir", lambda *a, **k: (project, None))
    monkeypatch.setattr(runner, "_configured_dbt_command_prefix", lambda: ["dbt"])
    monkeypatch.setattr(runner.subprocess, "run", run)
    if kind:
        profile = {"target": "dev", "outputs": {"dev": {"type": kind}}}
        name = yaml.safe_load((project / "dbt_project.yml").read_text("utf-8"))["profile"]
        _put(project, "profiles.yml", yaml.safe_dump({name: profile}))
    build = (applied or contract)["builds"][0]
    code = runner.execute_dbt_build(
        build, project, tmp_path, dry_run=dry_run, delay=0, contract=applied
    )
    return code, started


def _line(relation: str) -> str:
    return json.dumps(_listed("loans", relation))


def _in_schema(contract: Dict[str, Any], schema: str) -> Dict[str, Any]:
    changed = json.loads(json.dumps(contract))
    changed["exposes"][0]["binding"]["location"]["schema"] = schema
    return changed


@pytest.mark.parametrize("built, code", [("LENDING", 0), ("DEV", 1)])
def test_apply_judges_the_contract_with_its_overlay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, built: str, code: int
) -> None:
    """The file beside the project says ``DEV``; the overlay of the run says ``LENDING``."""
    contract = _contract(_build("loans_model", ["loans"]))
    answer = (0, _line(f"SHELF_DB.{built}.LOAN_EVENTS"), "")
    done, started = _apply_old(
        tmp_path, monkeypatch, answer, contract=_in_schema(contract, "DEV"), applied=contract
    )
    assert done == code and len(started) == 2 - code


@pytest.mark.parametrize(
    "engine, kind, asked",
    [
        ("dbt-snowflake", "duckdb", False),
        ("dbt", "snowflake", True),
        ("dbt-snowflake", "{{ env_var('KIND') }}", True),
    ],
)
def test_the_profile_of_the_run_says_which_warehouse_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str, kind: str, asked: bool
) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    applied = json.loads(json.dumps(contract))
    applied["builds"][0]["engine"] = engine
    applied["builds"][0]["execution"] = {"runtime": {"platform": "local"}}
    answer = (0, _line("SHELF_DB.LENDING.LOAN_EVENTS"), "")
    code, started = _apply_old(
        tmp_path, monkeypatch, answer, contract=contract, applied=applied, kind=kind
    )
    assert code == 0
    assert [command[1] for command, _ in started] == (["ls", "build"] if asked else ["build"])


@pytest.mark.parametrize("grants", ["row filter", "accessPolicy"])
def test_apply_stops_before_dbt_builds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, grants: str
) -> None:
    contract = _contract(_build("loans_model", ["loans"]))
    if grants == "accessPolicy":
        contract["exposes"][0].pop("policy")
        grant = {"principal": "role:LIBRARIAN", "permissions": ["read"]}
        contract["accessPolicy"] = {"grants": [grant]}
    contract["builds"][0]["properties"] = {"select": "loans", "vars": {"day": "monday"}}
    monkeypatch.setenv("DBT_QUIET", "true")
    monkeypatch.setenv("DBT_ENGINE_UPLOAD_TO_ARTIFACTS_INGEST_API", "true")
    answer = (0, f"10:00:00  Running with dbt\n{_line('SHELF_DB.PUBLIC.LOANS')}\n", "")
    code, started = _apply_old(tmp_path, monkeypatch, answer, contract=contract)
    assert code == 1
    [(command, options)] = started
    assert command[:4] == ["dbt", "ls", "--output", "json"]
    assert options["env"]["DBT_QUIET"] == "false"
    assert not any(
        options["env"].get(f"DBT_{name}UPLOAD_TO_ARTIFACTS_INGEST_API", "false") != "false"
        for name in ("", "ENGINE_")
    )
    assert command[command.index("--select") + 1] == "loans"
    assert command[command.index("--vars") + 1] == '{"day": "monday"}'
    assert options["cwd"] == tmp_path and options["timeout"] >= 300
    said = " ".join("".join(capsys.readouterr()).split())
    assert "dbt builds models/marts/loans.sql as SHELF_DB.PUBLIC.LOANS, without them" in said
    assert "fluid generate transformation --build-index 0 -o" in said


@pytest.mark.parametrize(
    "answer",
    [
        (0, _line("SHELF_DB.LENDING.LOAN_EVENTS"), ""),
        (0, "\x1b[0m10:00:00  " + _line("SHELF_DB.LENDING.LOAN_EVENTS") + "\x1b[0m", ""),
        (0, json.dumps({"info": {"msg": _line("SHELF_DB.LENDING.LOAN_EVENTS")}}), ""),
        (0, "10:00:00  No nodes selected!\n", ""),
        (0, "", "Finished 'list' with 1 warning\n"),
        (0, "", "Finished '\x1b[1mlist\x1b[0m' with 1 warning\n"),
        (0, json.dumps({"resource_type": "seed", "original_file_path": "seeds/a.csv"}), ""),
    ],
    ids=[
        "the declared table",
        "in colours",
        "in a JSON log",
        "nothing",
        "nothing, dbt 2",
        "nothing, dbt 2 in colours",
        "seeds",
    ],
)
def test_apply_goes_on_when_dbt_builds_no_other_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Any
) -> None:
    code, started = _apply_old(tmp_path, monkeypatch, answer)
    assert code == 0
    assert [command[1] for command, _ in started] == ["ls", "build"]


@pytest.mark.parametrize(
    "answer, why",
    [
        ((2, "Running\n\x1b[31mError in x\x1b[0m", "a\nb\nc"), "(exit code 2): Error in x a b c"),
        ((1, "one\ntwo\nthree\nfour", ""), "(exit code 1): two three four"),
        ((0, "something else", ""), "(exit code 0): something else"),
        ((0, "", "Selected nodes\n{x\nFinished 'list'"), "(exit code 0): Selected nodes {x Fin"),
        (subprocess.TimeoutExpired("dbt", 300), "within 300 seconds (more time: FLUID_DBT_PROBE"),
        (FileNotFoundError("dbt"), "dbt did not start (FileNotFoundError)"),
    ],
    ids=["error", "other words", "no answer", "unread nodes", "too long", "not there"],
)
def test_apply_stops_when_dbt_does_not_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    answer: Any,
    why: str,
) -> None:
    monkeypatch.delenv("FLUID_DBT_PROBE_SECONDS", raising=False)
    code, started = _apply_old(tmp_path, monkeypatch, answer)
    assert (code, len(started)) == (1, 1)
    assert why in " ".join("".join(capsys.readouterr()).split())


def test_a_dry_run_starts_no_dbt_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    code, started = _apply_old(tmp_path, monkeypatch, (0, "", ""), dry_run=True)
    assert (code, started) == (0, [])
    assert "do not show that it builds SHELF_DB.LENDING.LOAN_EVENTS" in caplog.text


@pytest.mark.parametrize("crash", [RecursionError, NotImplementedError, KeyError])
def test_a_crash_of_the_check_stops_no_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    crash: Any,
) -> None:
    def broken(*args: Any) -> None:
        raise crash("x")

    monkeypatch.setattr(_old_project_module, "refuse_old_project", broken)
    code, started = _apply_old(tmp_path, monkeypatch, (0, "", ""))
    assert code == 0 and [command[1] for command, _ in started] == ["build"]
    assert "dbt_table_names_not_checked" in caplog.text


@pytest.mark.skipif(
    importlib.util.find_spec("dbt") is None
    or importlib.util.find_spec("dbt.adapters") is None
    or importlib.util.find_spec("dbt.adapters.snowflake") is None,
    reason="needs dbt-snowflake",
)
@pytest.mark.parametrize(
    "schema, code, compute",
    [
        ("LENDING", 0, None),
        ("PUBLIC", 1, None),
        ("LENDING", 0, BuildCompute("loans_model", "dbt", "SMALL_WH", "a compute class")),
    ],
    ids=["the-table", "another-table", "warehouse-of-the-build"],
)
def test_a_real_dbt_says_which_table_it_builds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schema: str,
    code: int,
    compute: Optional[BuildCompute],
) -> None:
    """dbt lists its models without a connection: the account does not exist. The profile takes
    the warehouse from the environment, where the build's own compute class puts it."""
    contract = _contract(_build("loans_model", ["loan_events"]))
    contract["exposes"][0]["exposeId"] = "loan_events"
    project = tmp_path / "dbt"
    _into(project, contract, 0)
    for path in (project / "models").rglob("*.*"):
        path.unlink()
    for path in (project / "macros").iterdir():
        path.unlink()
    (project / "packages.yml").unlink(missing_ok=True)
    _put(project, "models/marts/loan_events.sql", "select 1 as loan_id")
    profile = (project / "profiles.yml").read_text(encoding="utf-8")
    _put(project, "profiles.yml", profile.replace("LENDING", schema))
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    for name in ("ACCOUNT", "USER", "PASSWORD", "ROLE", "WAREHOUSE"):
        monkeypatch.setenv(f"SNOWFLAKE_{name}", "nobody")
    if compute is not None:
        monkeypatch.delenv("SNOWFLAKE_WAREHOUSE")
    monkeypatch.setenv("SNOWFLAKE_DATABASE", "SHELF_DB")
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    monkeypatch.setenv("DBT_EXECUTABLE", str(Path(sys.executable).with_name("dbt")))
    for name in ("DBT_PROFILES_DIR", "DBT_PROFILE", "DBT_TARGET"):
        monkeypatch.delenv(name, raising=False)
    real = subprocess.run
    built: List[Any] = []

    def run(command: List[str], **options: Any) -> Any:
        if "build" not in command:
            return real(command, **options)
        built.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(runner.subprocess, "run", run)
    build = contract["builds"][0]
    assert runner.execute_dbt_build(build, project, tmp_path, delay=0, compute=compute) == code
    assert len(built) == 1 - code
