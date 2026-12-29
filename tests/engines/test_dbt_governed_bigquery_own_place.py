# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The SQL of a model may not name another table than the governed BigQuery table it fills.

dbt takes the names of a ``config()`` in the SQL before those that forge writes. ``fluid
generate transformation`` refuses what the text shows, and before a build dbt itself says which
table each model builds."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build._gcp_project import TOFU_PROJECT_ENV
from fluid_build.engines.base import Severity, TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._old_project import UntiedModelError, refuse_old_project
from fluid_build.engines.dbt._own_place import place_keys

pytestmark = pytest.mark.unit

_SQL = "select 'a' as loan_id, true as mine"
_READER = {"principal": "group:clerks@library.example", "name": "mine", "where": "mine = true"}
_MASK = {"principal": "group:clerks@library.example", "columns": ["loan_id"], "access": "deny"}


def _contract(
    sql: str = _SQL,
    *,
    stages: bool = False,
    authz: Optional[Dict[str, Any]] = None,
    project: Optional[str] = "library-prod",
) -> Dict[str, Any]:
    location = {"dataset": "lending", "table": "loans_curated"}
    if project:
        location["project"] = project
    properties: Dict[str, Any] = {"sql": sql}
    if stages:
        last = {"name": "final", "outputs": ["loans"], "properties": {"sql": sql}}
        properties = {"stages": [{"name": "stg_raw", "properties": {"sql": _SQL}}, last]}
    return {
        "fluidVersion": "0.7.7",
        "id": "library.loans",
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "gcp", "format": "bigquery_table", "location": location},
                "contract": {
                    "schema": [
                        {"name": "loan_id", "type": "string"},
                        {"name": "mine", "type": "boolean"},
                    ]
                },
                "policy": {"authz": {"rowFilters": [_READER]} if authz is None else authz},
            }
        ],
        "builds": [
            {
                "id": "loans",
                "engine": "dbt-bigquery",
                "pattern": "multi-stage" if stages else "embedded-logic",
                "outputs": ["loans"],
                "properties": properties,
            }
        ],
    }


@pytest.mark.parametrize(
    ("sql", "keys"),
    [
        ("select 1", ()),
        ("{{ config(alias='x') }}", ("alias",)),
        ("{{ config({'alias': 'x'}) }}", ("alias",)),
        ('{{ config(**{"schema": "x"}) }}', ("schema",)),
        ("{{ config(**settings) }}", ()),
        ("{{ config(**dict(alias='x')) }}", ("alias",)),
        ("{{ config(alias='x') }}{% for i in [1] %}{% continue %}{% endfor %}", ("alias",)),
        ("{{ config(alias='x') }}{% for i in [1] %}{% break %}{% endfor %}", ("alias",)),
        ("{{ " + "1+" * 5000 + "1 }}", ()),
        ("{%- do config(database = 'x') -%}", ("database",)),
        (
            "{{ config(tags=['a,b'], dataset='x') }} {{ config(project='y') }}",
            ("dataset", "project"),
        ),
        ("{{ config(post_hook=\"{{ log('a') }}\", alias='x') }}", ("alias",)),
        ("{{ config(labels={'project': 'x'}, meta={'schema': 1}) }}", ()),
        ("{{ config(partition_by={'field': 'day', 'data_type': 'date'}) }}", ()),
        ("{{ config(materialized='alias=x', schema_change=1) }}", ()),
        ("{# {{ config(alias='x') }} #} select config.get('alias')", ()),
        ("{{ config.set('alias', 'x') }} {{ config.get('schema', 1) }}", ("alias",)),
        ("-- never set config(alias='x') here", ()),
        ("select 'config(project=abc)' as hint", ()),
        ("{% raw %}{{ config(alias='x') }}{% endraw %}", ()),
        ("-- {{ config(alias='x') }}", ("alias",)),
        ("{{ config(" + "{" * 3000, ()),
        ("{{ config(" + "**{" * 3000, ()),
        ("{{ " + "config( " * 4000, ()),
    ],
)
def test_the_settings_that_name_a_table_are_read_from_the_sql(sql: str, keys: Any) -> None:
    assert place_keys(sql) == keys


def _errors(contract: Dict[str, Any]) -> List[str]:
    found = DbtEngine().validate(contract, contract["builds"][0])
    return [issue.message for issue in found if issue.severity is Severity.ERROR]


@pytest.mark.parametrize("stages", [False, True], ids=["embedded", "stage"])
@pytest.mark.parametrize("authz", [None, {"columnRestrictions": [_MASK]}], ids=["rows", "columns"])
@pytest.mark.parametrize("key", ["alias", "schema", "dataset", "database", "project"])
def test_generate_refuses_sql_that_names_another_table(
    key: str, authz: Optional[Dict[str, Any]], stages: bool
) -> None:
    sql = "{{ config(KEY='elsewhere') }} ".replace("KEY", key) + _SQL
    contract = _contract(sql, stages=stages, authz=authz)
    [said] = _errors(contract)
    assert "exposes[loans]" in said and f"sets {key} in config()" in said
    with pytest.raises(ValueError, match="the contract names the table") as refused:
        DbtEngine().generate(contract, contract["builds"][0])
    assert str(refused.value) == said


def test_sql_that_names_no_table_is_left_alone() -> None:
    contract = _contract("{{ config(labels={'project': 'x'}) }} " + _SQL)
    assert _errors(contract) == []
    assert DbtEngine().generate(contract, contract["builds"][0])


def test_a_table_without_policies_may_have_its_own_names() -> None:
    contract = _contract("{{ config(alias='elsewhere') }} " + _SQL, authz={})
    assert _errors(contract) == []
    assert DbtEngine().generate(contract, contract["builds"][0])


def test_generate_reads_the_sql_that_does_not_stand_in_the_contract() -> None:
    contract = _contract()
    contract["builds"][0].update(pattern="hybrid-reference", properties={"model": "loans"})
    stage = {"name": "loans", "outputs": ["loans"], "sql": "{{ config(alias='x') }} " + _SQL}
    intent = TransformationIntent(stages=[stage])
    with pytest.raises(ValueError, match="sets alias in config"):
        DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)


def _generated(contract: Dict[str, Any], folder: Path) -> Path:
    for path, text in DbtEngine().generate(contract, contract["builds"][0]).items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")
    return folder


def _run(contract: Dict[str, Any], folder: Path, relation: str, kind: str = "table") -> None:
    listed = {
        "resource_type": "model",
        "name": "loans",
        "relation_name": relation,
        "original_file_path": "models/marts/loans.sql",
        "config": {"materialized": kind},
    }
    refuse_old_project(contract, contract["builds"][0], folder, lambda: [listed])


def _environment(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for name in (*TOFU_PROJECT_ENV, "GCP_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("project", ["library-prod", None], ids=["named", "from-the-environment"])
def test_a_model_that_dbt_builds_as_the_declared_table_goes_on(
    project: Optional[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = "library-dev" if project else "library-prod"  # a named project wins
    _environment(monkeypatch, GOOGLE_CLOUD_PROJECT=named)
    contract = _contract(project=project)
    _run(contract, _generated(contract, tmp_path), "`library-prod`.`lending`.`loans_curated`")


def test_without_a_project_in_the_binding_the_one_of_the_module_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _environment(monkeypatch, GOOGLE_CLOUD_PROJECT="library-prod", GCP_PROJECT="library-dev")
    contract = _contract(project=None)
    folder = _generated(contract, tmp_path)
    with pytest.raises(UntiedModelError, match="library-prod.lending.loans_curated"):
        _run(contract, folder, "`library-dev`.`lending`.`loans_curated`")
    monkeypatch.setenv("GOOGLE_PROJECT", "library-dev")  # OpenTofu reads this one first
    _run(contract, folder, "`library-dev`.`lending`.`loans_curated`")


def test_a_project_that_nothing_names_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _environment(monkeypatch, GCP_PROJECT="library-dev")
    contract = _contract(project=None)
    with pytest.raises(UntiedModelError, match="Set binding.location.project"):
        _run(contract, _generated(contract, tmp_path), "`library-dev`.`lending`.`loans_curated`")


@pytest.mark.parametrize("key, value", [("alias", "loans_curated"), ("project", "library-prod")])
def test_sql_that_repeats_the_declared_name_or_project_is_right(key: str, value: str) -> None:
    contract = _contract(
        "{{ config(KEY='VALUE') }} ".replace("KEY", key).replace("VALUE", value) + _SQL
    )
    assert _errors(contract) == []
    assert DbtEngine().generate(contract, contract["builds"][0])


def test_sql_that_repeats_the_dataset_is_refused() -> None:
    """dbt builds in <dataset of the profile>_<dataset of the SQL>."""
    [said] = _errors(_contract("{{ config(dataset='lending') }} " + _SQL))
    assert "sets dataset in config()" in said


@pytest.mark.parametrize("stage", ["prepare_loans", "raw_loans", "final"])
def test_a_governed_table_is_generated_as_a_table_whatever_its_stage_is_named(stage: str) -> None:
    contract = _contract(stages=True)
    contract["builds"][0]["properties"]["stages"][-1]["name"] = stage
    files = DbtEngine().generate(contract, contract["builds"][0])
    [model] = [text for path, text in files.items() if path.endswith("/loans.sql")]
    assert "materialized='table'" in model


def test_a_placeholder_that_is_not_set_is_said(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(project="{{ env.LIBRARY_PROJECT_NOT_SET }}")
    folder = _generated(_contract(), tmp_path)
    refuse_old_project(contract, contract["builds"][0], folder, lambda: pytest.fail("asked"))
    assert "placeholder that is not set" in caplog.text


@pytest.mark.parametrize(
    "stages", [5, [{"name": "a", "outputs": 5}], [{"name": "it's raw"}]], ids=repr
)
def test_validate_does_not_raise_on_stages_of_another_shape(stages: Any) -> None:
    contract = _contract(stages=True)
    contract["builds"][0]["properties"]["stages"] = stages
    assert _errors(contract) == []


def test_a_build_for_another_warehouse_is_not_judged() -> None:
    contract = _contract("{{ config(alias='elsewhere') }} " + _SQL)
    contract["builds"][0]["engine"] = "dbt-duckdb"
    assert not any("in config()" in message for message in _errors(contract))


@pytest.mark.parametrize("layout", ["dimensional", "data_vault_2"])
def test_generate_reads_the_sql_of_a_model_that_is_named_after_the_table(layout: str) -> None:
    contract = _contract()
    contract["builds"][0].update(pattern="hybrid-reference", properties={"model": "loans"})
    mart = {"name": "loans_curated", "outputs": ["loans_curated"]}
    mart["sql"] = "{{ config(alias='elsewhere') }} " + _SQL
    intent = TransformationIntent(stages=[mart], data_modeling_technique=layout)
    with pytest.raises(ValueError, match="sets alias in config"):
        DbtEngine().generate(contract, contract["builds"][0], transformation_intent=intent)


@pytest.mark.parametrize(
    "relation",
    [
        "`library-prod`.`lending`.`loans_copy`",
        "`library-prod`.`lending`.`LOANS_CURATED`",
        "`library-prod`.`lending_scratch`.`loans_curated`",
        "`library-dev`.`lending`.`loans_curated`",
    ],
    ids=["alias", "case", "dataset", "project"],
)
def test_a_model_that_dbt_builds_elsewhere_stops_the_run(relation: str, tmp_path: Path) -> None:
    contract = _contract()
    with pytest.raises(UntiedModelError, match="out of its config") as stopped:
        _run(contract, _generated(contract, tmp_path), relation)
    said = str(stopped.value)
    assert "library-prod.lending.loans_curated" in said and relation.replace("`", "") in said
    assert "a build each, with a repository of its own and its dataset" in str(stopped.value)


def test_a_view_in_the_place_of_the_table_stops_the_run(tmp_path: Path) -> None:
    contract = _contract()
    with pytest.raises(UntiedModelError, match="as a view.*Build the model as a table"):
        table = "`library-prod`.`lending`.`loans_curated`"
        _run(contract, _generated(contract, tmp_path), table, kind="view")


def test_dbt_is_not_asked_for_a_table_without_policies(tmp_path: Path) -> None:
    contract = _contract(authz={})
    folder = _generated(contract, tmp_path)
    build = contract["builds"][0]
    refuse_old_project(contract, build, folder, lambda: pytest.fail("dbt was asked"))
