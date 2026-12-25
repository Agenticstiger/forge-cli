# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The dbt model forge generates for a Snowflake table builds the table the module declares.

The OpenTofu module declares ``location.database.location.schema.location.table`` and puts
grants and policies on it. dbt builds a relation named after the model, in the profile's
database and schema. So a model takes the declared database and schema as config and the
declared table as its alias, and forge writes a ``generate_schema_name`` macro so the schema
is used as written. The module quotes every name and dbt does not, so a governed table whose
name is not upper case is refused.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set

import pytest
import yaml

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._capabilities import LEGACY, MODERN
from fluid_build.engines.dbt.schema_yml import generate_schema_yml, refuse_unaliased_governed

pytestmark = pytest.mark.unit

LIBRARIAN = "role:LIBRARIAN"
MACRO = "macros/fluid_generate_schema_name.sql"
GUARD = "macros/fluid_check_declared_relation.sql"
HOOK = "{{ fluid_check_declared_relation(this) }}"


def _contract(
    *,
    table: str = "LOAN_EVENTS",
    schema: str = "LENDING",
    database: str = "SHELF_DB",
    version: Optional[str] = None,
    governed: bool = True,
    expose_id: str = "loans",
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": database, "schema": schema, "table": table},
        },
        "contract": {"schema": [{"name": "loan_id", "type": "string", "required": True}]},
    }
    if governed:
        expose["policy"] = {
            "authz": {"rowFilters": [{"principal": LIBRARIAN, "name": "mine", "where": "TRUE"}]}
        }
    if version:
        expose["contract"]["version"] = version
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "shelf.loans",
        "name": "Shelf loans",
        "metadata": {"owner": {"team": "shelf"}},
        "exposes": [expose],
        "builds": [
            {
                "id": "loans_model",
                "engine": "dbt-snowflake",
                "pattern": "hybrid-reference",
                "outputs": [expose_id],
                "properties": {"model": expose_id},
            }
        ],
    }


def _model(contract: Dict[str, Any], **options: Any) -> Dict[str, Any]:
    out = generate_schema_yml(contract, adapter="snowflake", **options)
    return yaml.safe_load(out["models/marts/schema.yml"])["models"][0]


def test_an_unversioned_model_builds_the_declared_table_where_it_is_declared() -> None:
    out = generate_schema_yml(_contract(), adapter="snowflake")
    model = yaml.safe_load(out["models/marts/schema.yml"])["models"][0]
    assert model["config"]["database"] == "SHELF_DB"
    assert model["config"]["schema"] == "LENDING"
    assert model["config"]["alias"] == "LOAN_EVENTS"
    assert model["config"]["pre_hook"] == [HOOK]
    assert "generate_schema_name" in out[MACRO]
    assert "custom_schema_name | trim" in out[MACRO]
    assert "macro fluid_check_declared_relation(relation)" in out[GUARD]


def test_the_schema_macro_names_only_the_pinned_models() -> None:
    """Only the models forge pins build in their schema as written; any other node, a test's
    store-failures table included, keeps dbt's ``<target schema>_<schema>``."""
    contract = _contract()
    ungoverned = json.loads(json.dumps(contract["exposes"][0]))
    ungoverned.update(exposeId="loan_notes")
    ungoverned.pop("policy")
    ungoverned["binding"]["location"]["table"] = "loan_notes"  # not addressable: not pinned
    contract["exposes"].append(ungoverned)
    macro = generate_schema_yml(contract, adapter="snowflake")[MACRO]
    assert "{%- set pinned = ['loans'] -%}" in macro
    assert "adapter.dispatch('generate_schema_name', 'dbt')(custom_schema_name, node)" in macro
    assert "default__generate_schema_name" not in macro
    assert "node.resource_type == 'model'" in macro


def test_a_table_named_after_the_model_still_takes_its_alias() -> None:
    """The identifier never depends on a quoting setting: ``LOANS`` is written, not left to
    the model's own name."""
    config = _model(_contract(table="LOANS"))["config"]
    assert config["alias"] == "LOANS"
    assert (config["database"], config["schema"]) == ("SHELF_DB", "LENDING")


def test_a_versioned_model_pins_only_its_latest_version() -> None:
    """The latest version is the declared table; an older one keeps dbt's own names, out of
    the declared schema."""
    model = _model(_contract(version="1"), capabilities=MODERN)
    pins = {"database": "SHELF_DB", "schema": "LENDING", "alias": "LOAN_EVENTS"}
    assert model["versions"] == [{"v": "1", "config": pins}]
    # dbt renders a version's config as it parses; the model's hook when it runs.
    assert model["config"]["pre_hook"] == [HOOK]
    assert model["config"]["latest_version_pointer"] == {"enabled": False}
    assert not {"database", "schema", "alias"} & set(model["config"])


def test_the_pointer_view_is_turned_off_only_where_dbt_has_one() -> None:
    legacy = _model(_contract(version="1"), capabilities=LEGACY)
    assert "latest_version_pointer" not in legacy.get("config", {})
    assert legacy["versions"][-1]["config"]["alias"] == "LOAN_EVENTS"


def test_a_templated_table_takes_dbt_s_env_var() -> None:
    model = _model(_contract(table="{{ env.LOANS_TABLE }}"))
    assert model["config"]["alias"] == "{{ env_var('LOANS_TABLE') }}"


def test_a_templated_database_and_schema_take_dbt_s_env_var() -> None:
    """A placeholder is filled in when dbt runs; the run-time check sees the value."""
    config = _model(_contract(database="{{ env.SHELF_DB }}", schema="LEND_{{ env.SHELF_ENV }}"))[
        "config"
    ]
    assert config["database"] == "{{ env_var('SHELF_DB') }}"
    assert config["schema"] == "LEND_{{ env_var('SHELF_ENV') }}"
    assert config["pre_hook"] == [HOOK]


def test_a_dollar_inside_a_snowflake_name_is_part_of_the_name() -> None:
    """``$`` is a name character on Snowflake, not a placeholder; the module and dbt both write
    it as it is."""
    config = _model(_contract(database="SHELF$DB", schema="LEND$EU", table="RAW$EVENTS"))["config"]
    assert (config["database"], config["schema"], config["alias"]) == (
        "SHELF$DB",
        "LEND$EU",
        "RAW$EVENTS",
    )
    beside = _model(_contract(table="RAW${{ env.SHELF_ENV }}"))["config"]["alias"]
    assert beside == "RAW${{ env_var('SHELF_ENV') }}"


@pytest.mark.parametrize(
    ("database", "why"),
    [("{{ env.SHELF-DB }}", "not a plain variable name"), ("{{ env.SHELF_TOKEN }}", "credential")],
)
def test_a_placeholder_dbt_cannot_read_safely_is_refused_for_a_governed_table(
    database: str, why: str
) -> None:
    """Refused where forge writes the schema.yml, and where a layout's model is pinned through
    dbt_project.yml: a governed table is never left unpinned."""
    with pytest.raises(ValueError, match=why):
        _model(_contract(database=database))
    with pytest.raises(ValueError, match=why):
        _layout_files(_contract(database=database))


@pytest.mark.parametrize(
    ("name", "problem"),
    [("$LOANS", "does not start with a letter"), ("${LOANS}", "characters other than")],
)
def test_a_shell_placeholder_in_a_governed_name_is_refused_by_the_name_rule(
    name: str, problem: str
) -> None:
    with pytest.raises(ValueError, match=f"is a different object.*{re.escape(problem)}"):
        _model(_contract(table=name))


def test_an_expose_id_that_is_not_text_is_read_as_text() -> None:
    contract = _contract(expose_id="loans")
    contract["exposes"][0]["exposeId"] = 5
    model = yaml.safe_load(
        generate_schema_yml(contract, adapter="snowflake")["models/marts/schema.yml"]
    )["models"][0]
    assert model["name"] == "5"
    assert model["config"]["alias"] == "LOAN_EVENTS"


def test_a_table_another_build_writes_is_neither_pinned_nor_refused() -> None:
    """An ingestion build writes ``loan_notes``; generating the dbt build's project neither
    refuses that governed table for having no model, nor pins a model to it."""
    contract = _contract()
    notes = json.loads(json.dumps(contract["exposes"][0]))
    notes.update(exposeId="loan_notes")
    notes["binding"]["location"]["table"] = "LOAN_NOTES"
    contract["exposes"].append(notes)
    contract["builds"].append({"id": "notes_load", "engine": "sql", "outputs": ["loan_notes"]})
    dbt_build = contract["builds"][0]
    out = generate_schema_yml(
        contract, adapter="snowflake", emitted_models={"loans"}, build=dbt_build
    )
    models = {m["name"]: m for m in yaml.safe_load(out["models/marts/schema.yml"])["models"]}
    assert models["loans"]["config"]["alias"] == "LOAN_EVENTS"
    assert not {"database", "schema", "alias", "pre_hook"} & set(models["loan_notes"]["config"])
    assert "{%- set pinned = ['loans'] -%}" in out[MACRO]
    with pytest.raises(ValueError, match="no model named 'loan_notes'"):
        generate_schema_yml(contract, adapter="snowflake", emitted_models={"loans"})


@pytest.mark.parametrize(
    ("part", "options"),
    [
        ("table", {"table": "loan_events"}),
        ("schema", {"schema": "Lending"}),
        ("database", {"database": "shelf_db"}),
    ],
)
def test_a_governed_name_that_is_not_upper_case_is_refused(
    part: str, options: Dict[str, str]
) -> None:
    with pytest.raises(ValueError, match=f"governed Snowflake table.*location.{part}.*lower-case"):
        _model(_contract(**options))


@pytest.mark.parametrize(
    ("name", "problem"),
    [("LOAN-EVENTS", "characters other than"), ("1LOANS", "does not start with a letter")],
)
def test_a_governed_name_dbt_cannot_write_unquoted_is_refused_with_the_rule(
    name: str, problem: str
) -> None:
    expected = f"location.table '{name}' is a different object.*{problem}.*starting with a letter"
    with pytest.raises(ValueError, match=expected):
        _model(_contract(table=name))


@pytest.mark.parametrize("options", [{"table": "loan_events"}, {"schema": "lending"}])
def test_an_ungoverned_name_that_is_not_upper_case_keeps_dbt_s_names_and_warns(
    options: Dict[str, str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        out = generate_schema_yml(_contract(governed=False, **options), adapter="snowflake")
    model = yaml.safe_load(out["models/marts/schema.yml"])["models"][0]
    assert not {"database", "schema", "alias"} & set(model.get("config", {}))
    assert MACRO not in out
    assert "dbt_snowflake_relation_unaddressable" in caplog.text


def test_a_governed_table_no_generated_model_is_named_after_is_refused() -> None:
    emitted: Set[str] = {"loans_model"}
    with pytest.raises(ValueError, match="governed Snowflake table.*no model named 'loans'"):
        generate_schema_yml(_contract(), adapter="snowflake", emitted_models=emitted)


def test_an_ungoverned_table_no_generated_model_is_named_after_only_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        generate_schema_yml(
            _contract(governed=False), adapter="snowflake", emitted_models={"loans_model"}
        )
    assert "dbt_schema_yml_model_missing" in caplog.text


def test_a_layout_that_owns_its_schema_must_name_a_model_after_the_table() -> None:
    contract = _contract()
    with pytest.raises(ValueError, match="governed Snowflake table.*LOAN_EVENTS"):
        refuse_unaliased_governed(contract, adapter="snowflake", emitted_models={"loans"})
    refuse_unaliased_governed(contract, adapter="snowflake", emitted_models={"loan_events"})
    refuse_unaliased_governed(
        _contract(governed=False), adapter="snowflake", emitted_models={"loans"}
    )


@pytest.mark.parametrize(
    ("part", "options"),
    [("table", {"table": "loan_events"}), ("database", {"database": "shelf_db"})],
)
def test_a_layout_refuses_a_governed_name_that_is_another_object_unquoted(
    part: str, options: Dict[str, str]
) -> None:
    """A modelling layout's model is named after the table, and dbt writes that name unquoted:
    a governed table the module creates quoted in lower case is another table to dbt."""
    with pytest.raises(ValueError, match=f"location.{part} .* is a different object"):
        refuse_unaliased_governed(
            _contract(**options), adapter="snowflake", emitted_models={"loan_events"}
        )
    refuse_unaliased_governed(
        _contract(governed=False, **options), adapter="snowflake", emitted_models={"loan_events"}
    )


def test_a_modelling_layout_is_refused_through_the_engine() -> None:
    contract = _contract()
    intent = TransformationIntent(data_modeling_technique="dimensional")
    with pytest.raises(ValueError, match="governed Snowflake table"):
        DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)


def _multi_stage(stage_name: str, output: str = "loans") -> Dict[str, Any]:
    contract = _contract()
    contract["builds"] = [
        {
            "id": "loans_build",
            "pattern": "multi-stage",
            "engine": "dbt",
            "outputs": ["loans"],
            "execution": {"runtime": {"platform": "snowflake"}},
            "properties": {
                "stages": [
                    {
                        "name": stage_name,
                        "outputs": [output],
                        "properties": {"sql": "SELECT 7 AS LOAN_ID"},
                    }
                ]
            },
        }
    ]
    return contract


def _model_file(files: Dict[str, str], name: str) -> str:
    (text,) = [body for path, body in files.items() if path.endswith(f"/{name}.sql")]
    return text


def test_a_stage_named_like_a_view_still_builds_the_declared_table_as_a_table() -> None:
    """``prepare_withdrawals`` reads as a staging stage, which is a view; as a view of the
    declared table's name, dbt would drop the table, with its grants and policies."""
    contract = _multi_stage("prepare_withdrawals")
    files = DbtEngine().generate(contract, contract["builds"][0])
    assert "materialized='table'" in _model_file(files, "loans")


def test_a_stage_for_a_table_dbt_cannot_address_keeps_its_layer_s_view() -> None:
    """An ungoverned table with a lower-case name is not pinned, so its view is no threat."""
    contract = _multi_stage("prepare_withdrawals")
    contract["exposes"][0].pop("policy")
    contract["exposes"][0]["binding"]["location"]["table"] = "loan_events"
    files = DbtEngine().generate(contract, contract["builds"][0])
    assert "materialized='view'" in _model_file(files, "loans")


def test_a_stage_that_builds_no_declared_table_keeps_its_layer_s_view() -> None:
    contract = _multi_stage("prepare_withdrawals", output="loan_stage")
    contract["exposes"][0].pop("policy")  # its table is then built by no model, with a warning
    files = DbtEngine().generate(contract, contract["builds"][0])
    assert "materialized='view'" in _model_file(files, "loan_stage")


def _layout_files(contract: Dict[str, Any], **options: Any) -> Dict[str, str]:
    intent = TransformationIntent(
        data_modeling_technique="dimensional",
        stages=[{"name": "loan_events", "sql": "select 1 as loan_id", "layer": "marts"}],
    )
    return DbtEngine().generate(
        contract, contract["builds"][0], transformation_intent=intent, **options
    )


def test_a_layout_model_named_after_the_table_is_pinned_through_the_project_file() -> None:
    files = _layout_files(_contract())
    project = yaml.safe_load(files["dbt_project.yml"])
    pins = project["models"][project["name"]]["marts"]["loan_events"]
    assert pins == {
        "+database": "SHELF_DB",
        "+schema": "LENDING",
        "+alias": "LOAN_EVENTS",
        "+pre-hook": [HOOK],
    }
    assert "{%- set pinned = ['loan_events'] -%}" in files[MACRO]
    assert GUARD in files


def _guard_raises(
    database: Any, schema: Any, identifier: Any, *, execute: bool = True
) -> Optional[str]:
    jinja2 = pytest.importorskip("jinja2")
    macro = generate_schema_yml(_contract(), adapter="snowflake")[GUARD]
    raised: List[str] = []

    def raise_compiler_error(message: str) -> None:
        raised.append(message)
        raise RuntimeError(message)

    relation = SimpleNamespace(database=database, schema=schema, identifier=identifier)
    template = jinja2.Environment().from_string(
        macro + "{{ fluid_check_declared_relation(relation) }}"
    )
    try:
        template.render(
            relation=relation,
            execute=execute,
            modules=SimpleNamespace(re=re),
            exceptions=SimpleNamespace(raise_compiler_error=raise_compiler_error),
        )
    except RuntimeError:
        pass
    return raised[0] if raised else None


def test_the_run_time_check_waits_until_dbt_runs() -> None:
    """While dbt parses a model with Jinja in it, the relation has the model's name, no alias."""
    assert _guard_raises("TOWN", "LENDING", "hub_books", execute=False) is None
    assert _guard_raises("TOWN", "LENDING", "hub_books") is not None


def _schema_name(schema: Optional[str], node: Any) -> str:
    jinja2 = pytest.importorskip("jinja2")
    macro = generate_schema_yml(_contract(), adapter="snowflake")[MACRO]

    def raise_compiler_error(message: str) -> None:
        raise RuntimeError(message)

    def dispatch(name: str, namespace: str) -> Any:
        return lambda custom, node: f"DISPATCHED:{custom}"

    template = jinja2.Environment().from_string(macro + "{{ generate_schema_name(schema, node) }}")
    return template.render(
        schema=schema,
        node=node,
        modules=SimpleNamespace(re=re),
        exceptions=SimpleNamespace(raise_compiler_error=raise_compiler_error),
        adapter=SimpleNamespace(dispatch=dispatch),
    ).strip()


def test_the_schema_macro_stops_a_pinned_schema_dbt_fills_in_as_another_object() -> None:
    """dbt reads the macro when it parses the project, before it creates a schema: a pinned
    model's schema that a placeholder fills in lower case stops the run there."""
    pinned = SimpleNamespace(resource_type="model", name="loans")
    assert _schema_name("LENDING", pinned) == "LENDING"
    with pytest.raises(RuntimeError, match="The schema of model loans, as dbt fills it in"):
        _schema_name("lending", pinned)
    other = SimpleNamespace(resource_type="model", name="shelf_notes")
    assert _schema_name("lending", other) == "DISPATCHED:lending"
    test_node = SimpleNamespace(resource_type="test", name="loans")
    assert _schema_name("dbt_test__audit", test_node) == "DISPATCHED:dbt_test__audit"


def test_the_run_time_check_passes_names_snowflake_reads_one_way() -> None:
    assert _guard_raises("SHELF_DB", "LENDING", "LOAN_EVENTS") is None
    assert _guard_raises("_SHELF", "LEND_2", "RAW$EVENTS") is None


@pytest.mark.parametrize(
    ("relation", "part"),
    [
        (("shelf_db", "LENDING", "LOAN_EVENTS"), "database"),
        (("SHELF_DB", "Lending", "LOAN_EVENTS"), "schema"),
        (("SHELF_DB", "LENDING", "1LOANS"), "table"),
        (("SHELF_DB", "LENDING", None), "table"),
    ],
)
def test_the_run_time_check_stops_a_name_as_filled_in_without_showing_it(
    relation: Any, part: str
) -> None:
    message = _guard_raises(*relation)
    assert message is not None and message.startswith(f"The {part} of this model's relation")
    assert "upper-case letters, digits, _ and $, starting with a letter or _" in message
    assert not any(value and value in message for value in relation if value != part)


def _dbt() -> Optional[str]:
    override = os.environ.get("FLUID_TEST_DBT")
    if override and Path(override).is_file():
        return override
    found = shutil.which("dbt")
    if found:
        return found
    sibling = Path(sys.executable).parent / "dbt"
    return str(sibling) if sibling.is_file() else None


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.parametrize("version", [None, "1"], ids=["unversioned", "versioned"])
def test_dbt_parse_names_the_relation_after_the_declared_table(
    tmp_path: Path, version: Optional[str]
) -> None:
    """The real dbt, with the Snowflake adapter: the model's relation is the declared
    ``database.schema.table``, not the profile's database and schema. A model of the project's
    own with a schema config, and each test (whose store-failures schema is
    ``dbt_test__audit``), keep dbt's own ``<target schema>_<schema>``."""
    contract = _contract(version=version)
    project = tmp_path / "dbt_project"
    files = DbtEngine().generate(contract, contract["builds"][0], output_dir=project)
    files["models/staging/shelf_notes.sql"] = (
        "{{ config(schema='STAGING') }}\nselect 1 as note_id\n"
    )
    nodes = _dbt_parse(project, files)
    (loans,) = [n for n in nodes.values() if n["resource_type"] == "model" and n["name"] == "loans"]
    assert loans["relation_name"].replace('"', "") == "SHELF_DB.LENDING.LOAN_EVENTS"
    assert loans["config"]["materialized"] == "table"
    assert [hook["sql"] for hook in loans["config"]["pre-hook"]] == [HOOK]
    own = [n for n in nodes.values() if n["name"] == "shelf_notes"]
    assert [(n["database"], n["schema"]) for n in own] == [("PROFILE_DB", "PUBLIC_STAGING")]
    assert own[0]["config"]["pre-hook"] == []
    tests = [n for n in nodes.values() if n["resource_type"] == "test"]
    assert tests, "the generated project declares tests on the model"
    assert {n["schema"] for n in tests} == {"PUBLIC_dbt_test__audit"}


@pytest.mark.integration
@pytest.mark.slow
def test_dbt_parse_builds_a_layout_model_in_the_declared_table(tmp_path: Path) -> None:
    """The real dbt: a modelling layout's model named after the declared table is built in that
    table, through the project file's pins."""
    project = tmp_path / "dbt_project"
    nodes = _dbt_parse(project, _layout_files(_contract(), output_dir=project))
    (model,) = [n for n in nodes.values() if n["name"] == "loan_events"]
    assert model["relation_name"].replace('"', "") == "SHELF_DB.LENDING.LOAN_EVENTS"
    assert [hook["sql"] for hook in model["config"]["pre-hook"]] == [HOOK]


@pytest.mark.integration
@pytest.mark.slow
def test_dbt_parse_builds_a_templated_relation_where_its_variables_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real dbt: a pinned model leaves the profile's database out, so a development run is
    kept apart by the variables the declared names read."""
    contract = _contract(database="{{ env.SHELF_DB }}", schema="{{ env.SHELF_SCHEMA }}")
    project = tmp_path / "dbt_project"
    files = DbtEngine().generate(contract, contract["builds"][0], output_dir=project)
    monkeypatch.setenv("SHELF_DB", "SHELF_DEV")
    monkeypatch.setenv("SHELF_SCHEMA", "LENDING_DEV")
    nodes = _dbt_parse(project, files)
    (loans,) = [n for n in nodes.values() if n["resource_type"] == "model" and n["name"] == "loans"]
    assert loans["relation_name"].replace('"', "") == "SHELF_DEV.LENDING_DEV.LOAN_EVENTS"


def _dbt_parse(project: Path, files: Dict[str, str]) -> Dict[str, Any]:
    """Write ``files`` as a project, parse it with the real dbt and dbt-snowflake against a
    profile in ``PROFILE_DB.PUBLIC``, and return the manifest's nodes."""
    dbt = _dbt()
    if dbt is None:
        pytest.skip("dbt CLI not available")
    for rel_path, content in files.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    name = yaml.safe_load((project / "dbt_project.yml").read_text())["profile"]
    output = {
        "type": "snowflake",
        "account": "dummy-account",
        "user": "dummy",
        "database": "PROFILE_DB",
        "schema": "PUBLIC",
        "warehouse": "W",
    }
    profile = {name: {"target": "dev", "outputs": {"dev": output}}}
    (project / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    result = subprocess.run(
        [dbt, "parse", "--project-dir", str(project), "--profiles-dir", str(project)],
        capture_output=True,
        text=True,
        check=False,
        cwd=project,
        timeout=300,
    )
    if "Could not find adapter type snowflake" in result.stdout + result.stderr:
        pytest.skip("dbt-snowflake not installed")
    assert result.returncode == 0, f"dbt parse failed:\n{result.stdout}\n{result.stderr}"
    nodes: Dict[str, Any] = json.loads((project / "target" / "manifest.json").read_text())["nodes"]
    return nodes
