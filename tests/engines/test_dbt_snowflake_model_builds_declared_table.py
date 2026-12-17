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
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Set

import pytest
import yaml

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._capabilities import LEGACY, MODERN
from fluid_build.engines.dbt.schema_yml import generate_schema_yml, refuse_unaliased_governed

pytestmark = pytest.mark.unit

LIBRARIAN = "role:LIBRARIAN"
MACRO = "macros/fluid_generate_schema_name.sql"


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
    assert "generate_schema_name" in out[MACRO]
    assert "custom_schema_name | trim" in out[MACRO]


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
    assert "{{ default__generate_schema_name(custom_schema_name, node) }}" in macro
    assert "node.resource_type == 'model'" in macro


def test_a_table_named_after_the_model_needs_no_alias() -> None:
    config = _model(_contract(table="LOANS"))["config"]
    assert "alias" not in config
    assert (config["database"], config["schema"]) == ("SHELF_DB", "LENDING")


def test_a_versioned_model_aliases_its_latest_version() -> None:
    model = _model(_contract(version="1"), capabilities=MODERN)
    assert model["versions"] == [{"v": "1", "config": {"alias": "LOAN_EVENTS"}}]
    assert model["config"]["latest_version_pointer"] == {"enabled": False}
    assert model["config"]["database"] == "SHELF_DB"


def test_the_pointer_view_is_turned_off_only_where_dbt_has_one() -> None:
    legacy = _model(_contract(version="1"), capabilities=LEGACY)
    assert "latest_version_pointer" not in legacy["config"]
    assert legacy["versions"][-1]["config"] == {"alias": "LOAN_EVENTS"}


def test_a_templated_table_takes_dbt_s_env_var() -> None:
    model = _model(_contract(table="{{ env.LOANS_TABLE }}"))
    assert model["config"]["alias"] == "{{ env_var('LOANS_TABLE') }}"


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
    dbt = _dbt()
    if dbt is None:
        pytest.skip("dbt CLI not available")
    contract = _contract(version=version)
    project = tmp_path / "dbt_project"
    files = DbtEngine().generate(contract, contract["builds"][0], output_dir=project)
    files["models/staging/shelf_notes.sql"] = (
        "{{ config(schema='STAGING') }}\nselect 1 as note_id\n"
    )
    for rel_path, content in files.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    name = yaml.safe_load((project / "dbt_project.yml").read_text())["profile"]
    output = {
        "type": "snowflake",
        "account": "dummy-account",
        "user": "dummy",
        "password": "dummy",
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
    nodes = json.loads((project / "target" / "manifest.json").read_text())["nodes"]
    relations = [
        n["relation_name"]
        for n in nodes.values()
        if n["resource_type"] == "model" and n["name"] == "loans"
    ]
    assert [r.replace('"', "") for r in relations] == ["SHELF_DB.LENDING.LOAN_EVENTS"]
    own = [n for n in nodes.values() if n["name"] == "shelf_notes"]
    assert [(n["database"], n["schema"]) for n in own] == [("PROFILE_DB", "PUBLIC_STAGING")]
    tests = [n for n in nodes.values() if n["resource_type"] == "test"]
    assert tests, "the generated project declares tests on the model"
    assert {n["schema"] for n in tests} == {"PUBLIC_dbt_test__audit"}
