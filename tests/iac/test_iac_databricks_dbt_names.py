# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt build that would write the rows of a Databricks table somewhere else is refused.

The row filter and the column masks are on ``binding.location``. dbt writes every model into one
catalog and schema, under the model's alias or name. What the contract tells is refused by
``generate`` and ``validate``; before a build on this machine dbt itself is asked."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.build_runners.dbt import runner
from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._old_project import UntiedModelError, refuse_old_project
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import databricks as dbx
from fluid_build.iac.source import contract_source

pytestmark = [pytest.mark.unit, pytest.mark.databricks]

READERS = "group:readers@library.example"
FILTER = {"rowFilters": [{"principal": READERS, "where": "loan_id IS NOT NULL"}]}
MASK = {
    "columnRestrictions": [
        {"principal": READERS, "columns": ["loan_id"], "access": "mask", "mask": "last_four"}
    ]
}


def _expose(
    expose_id: str,
    table: str,
    *,
    schema: str = "lending",
    authz: Optional[Dict[str, Any]] = None,
    version: Optional[str] = None,
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"database": "library", "schema": schema, "table": table},
            "principals": {READERS: "readers"},
        },
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }
    if authz:
        expose["policy"] = {"authz": {"readers": [READERS], **authz}}
    if version:
        expose["contract"]["version"] = version
    return expose


def _contract(*exposes: Dict[str, Any], job: bool = False, **build: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": list(exposes),
        "builds": [
            {
                "id": "loans_model",
                "engine": "dbt-databricks",
                "pattern": "hybrid-reference",
                "repository": "dbt",
                "outputs": [each["exposeId"] for each in exposes],
                "properties": {"model": exposes[0]["exposeId"]},
                "execution": {"runtime": {"platform": "databricks" if job else "local"}},
                **build,
            }
        ],
    }


def _errors(contract: Dict[str, Any], folder: Path) -> List[str]:
    """What ``fluid validate`` reports for the contract in ``folder``."""
    with contract_source(folder / "contract.fluid.yaml"):
        return dbx.validate_databricks_binding(contract, {dbx.WAREHOUSE_ENV: "abc123"})[0]


def _generate(contract: Dict[str, Any], folder: Path, index: int = 0, **options: Any) -> Path:
    project = folder / "dbt"
    build = contract["builds"][index]
    files = DbtEngine().generate(contract, build, output_dir=project, **options)
    _write(files, project)
    return project


def _write(files: Dict[str, str], project: Path) -> None:
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text, encoding="utf-8")


def _said_by_generate(contract: Dict[str, Any], index: int = 0) -> List[str]:
    issues = DbtEngine().validate(contract, contract["builds"][index])
    return [issue.message for issue in issues if issue.severity.value == "error"]


# ── a table with a row filter or a column mask ─────────────────────────────


@pytest.mark.parametrize("authz", [FILTER, MASK], ids=["row-filter", "column-mask"])
def test_generate_refuses_a_protected_table_whose_name_dbt_cannot_take(
    authz: Dict[str, Any], tmp_path: Path
) -> None:
    contract = _contract(_expose("loans", "{{ env.LOANS_TABLE }}", authz=authz))
    with pytest.raises(
        ValueError, match="row filter or a column mask.*Write binding.location.table plainly"
    ):
        _generate(contract, tmp_path)
    contract = _contract(_expose("loans", "loan_events", authz=authz))
    schema = _generate(contract, tmp_path) / "models/marts/schema.yml"
    [model] = yaml.safe_load(schema.read_text(encoding="utf-8"))["models"]
    assert model["config"]["alias"] == "loan_events"


def test_generate_refuses_a_protected_table_that_another_model_builds(tmp_path: Path) -> None:
    contract = _contract(_expose("loans", "loan_events", authz=FILTER))
    _write({"models/core/loan_events.sql": "select 1 as loan_id"}, tmp_path / "dbt")
    with pytest.raises(ValueError, match="uses that name.*Rename one of them"):
        _generate(contract, tmp_path)


def test_generate_refuses_a_protected_table_that_a_layout_does_not_build(tmp_path: Path) -> None:
    intent = TransformationIntent(data_modeling_technique="dimensional")
    contract = _contract(_expose("loans", "loan_events", authz=FILTER))
    with pytest.raises(ValueError, match="modelling layout"):
        _generate(contract, tmp_path, transformation_intent=intent)


@pytest.mark.parametrize("job", [False, True], ids=["on-this-machine", "databricks-job"])
def test_validate_says_that_the_name_of_a_protected_table_must_be_plain(
    job: bool, tmp_path: Path
) -> None:
    templated = _expose("loans", "{{ env.LOANS_TABLE }}", authz=FILTER)
    contract = _contract(templated, job=job)
    said = [error for error in _errors(contract, tmp_path) if "no dbt model that name" in error]
    assert len(said) == 1 and "Write binding.location.table plainly" in said[0]
    del templated["policy"]
    assert not [e for e in _errors(contract, tmp_path) if "no dbt model that name" in e]


def test_validate_leaves_the_names_of_its_author_s_project_to_it(tmp_path: Path) -> None:
    contract = _contract(_expose("loans", "{{ env.LOANS_TABLE }}", authz=FILTER))
    _write({"dbt_project.yml": "name: library"}, tmp_path / "dbt")
    assert _errors(contract, tmp_path) == []
    contract["builds"][0]["repository"] = "https://github.com/library/loans?tag=v1"
    assert _errors(contract, tmp_path) == []


# ── one build, one catalog and schema ──────────────────────────────────────


def _two_schemas(**options: Any) -> Dict[str, Any]:
    return _contract(
        _expose("loans", "loans"), _expose("members", "members", schema="archive"), **options
    )


@pytest.mark.parametrize("job", [False, True], ids=["on-this-machine", "databricks-job"])
def test_generate_refuses_a_build_that_writes_two_schemas(job: bool, tmp_path: Path) -> None:
    contract = _two_schemas(job=job)
    [said] = _said_by_generate(contract)
    assert "library.archive, library.lending; dbt runs in one catalog and schema" in said
    assert ("a repository of its own" in said) is not job
    if job:  # validate says the same of a job
        assert said in _errors(contract, tmp_path)


def test_generate_does_not_compare_a_templated_schema() -> None:
    contract = _two_schemas()
    contract["exposes"][1]["binding"]["location"]["schema"] = "{{ env.ARCHIVE }}"
    assert _said_by_generate(contract) == []


def test_generate_keeps_a_build_that_dbt_runs_on_duckdb() -> None:
    assert _said_by_generate(_two_schemas(engine="dbt")) == []


def _one_build_for_each_schema(**options: Any) -> Dict[str, Any]:
    contract = _two_schemas(**options)
    first = contract["builds"][0]
    first.update(outputs=["loans"], repository="one")
    contract["builds"].append(
        {**first, "id": "members_model", "outputs": ["members"], "repository": "two"}
    )
    return contract


def _named_in_resources(build: Dict[str, Any], schema: str) -> None:
    runtime = {**build["execution"]["runtime"]}
    runtime["resources"] = {"catalog": "library", "schema": schema}
    build["execution"] = {"runtime": runtime}


def test_a_build_for_each_schema_that_names_it_gets_it_in_its_profile(tmp_path: Path) -> None:
    """What the refusal says to do."""
    contract = _one_build_for_each_schema()
    _named_in_resources(contract["builds"][1], "archive")
    assert _errors(contract, tmp_path) == []
    for index, schema in enumerate(["lending", "archive"]):
        assert _said_by_generate(contract, index) == []
        files = DbtEngine().generate(contract, contract["builds"][index])
        [profile] = yaml.safe_load(files["profiles.yml"]).values()
        assert {each["schema"] for each in profile["outputs"].values()} == {schema}


@pytest.mark.parametrize("authz", [FILTER, MASK], ids=["row-filter", "column-mask"])
def test_generate_refuses_a_protected_table_in_another_schema_than_the_profile_s(
    authz: Dict[str, Any],
) -> None:
    """The profile has the schema of the first expose, so dbt would write the rows there."""
    contract = _one_build_for_each_schema()
    archived = contract["exposes"][1]
    archived["binding"]["location"]["table"] = "members_kept"
    second = contract["builds"][1]
    assert DbtEngine().generate(contract, second)  # a warning for a table without protection
    archived["policy"] = {"authz": {"readers": [READERS], **authz}}
    with pytest.raises(ValueError, match="execution.runtime.resources of the build") as refused:
        DbtEngine().generate(contract, second)
    assert "names library.lending, and the table is in library.archive" in str(refused.value)
    assert DbtEngine().generate(contract, contract["builds"][0])  # it is not that build's
    _named_in_resources(second, "archive")
    files = DbtEngine().generate(contract, second)
    [model] = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    assert model["config"]["alias"] == "members_kept"


@pytest.mark.parametrize("order", [(1, 0), (0, 1, 0)], ids=str)
@pytest.mark.parametrize("repositories", [("one", "two"), ("one", "one"), None], ids=str)
def test_a_build_that_does_not_write_the_protected_table_is_not_refused(
    repositories: Any, order: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The model of the other build is in the folder, and the profile is that of this one."""
    contract = _one_build_for_each_schema()
    first, second = contract["builds"]
    for build, repository in zip((first, second), repositories or (None, None), strict=True):
        build["repository"] = repository
        if repository is None:
            del build["repository"]
    archived = contract["exposes"][1]
    archived["binding"]["location"]["table"] = "members_kept"
    archived["policy"] = {"authz": {"readers": [READERS], **FILTER}}
    _named_in_resources(second, "archive")
    for index in order:
        project = _generate(contract, tmp_path, index)
    models = yaml.safe_load((project / "models/marts/schema.yml").read_text("utf-8"))["models"]
    assert {model["name"]: model["config"].get("alias") for model in models} == {
        "loans": None,
        "members": None,
    }
    [said] = {r.getMessage() for r in caplog.records if "not_aliased" in r.getMessage()}
    assert "to a table without them" in said and "take it out of this folder" in said
    caplog.clear()
    del archived["policy"]
    _generate(contract, tmp_path, 0)
    [said] = [r.getMessage() for r in caplog.records if "not_aliased" in r.getMessage()]
    assert "row filter" not in said


def test_generate_refuses_a_protected_table_whose_name_another_schema_has_too() -> None:
    """A job or another target can build the model where the name is another build's table."""
    contract = _one_build_for_each_schema()
    archived = contract["exposes"][1]
    archived["binding"]["location"]["table"] = "loans"
    archived["policy"] = {"authz": {"readers": [READERS], **FILTER}}
    _named_in_resources(contract["builds"][1], "archive")
    with pytest.raises(ValueError, match="Give one of the two tables another name"):
        DbtEngine().generate(contract, contract["builds"][1])


def test_a_model_with_the_name_of_its_table_stops_in_the_first_schema(tmp_path: Path) -> None:
    """It needs no alias, so generate says nothing and dbt is asked before the run."""
    contract = _one_build_for_each_schema()
    contract["exposes"][1]["policy"] = {"authz": {"readers": [READERS], **FILTER}}
    contract["builds"].reverse()
    project = _filled(contract, tmp_path)
    with pytest.raises(UntiedModelError) as stopped:
        _judged(contract, project, _listed("members", "`library`.`lending`.`members`"))
    assert "Make that library.archive for build 'members_model'" in str(stopped.value)
    assert "execution.runtime.resources of the build" in str(stopped.value)
    _judged(contract, project, _listed("members", "`library`.`archive`.`members`"))


@pytest.mark.parametrize("ids", [True, False], ids=["with-ids", "without-ids"])
def test_two_builds_with_one_repository_share_its_profile(ids: bool, tmp_path: Path) -> None:
    contract = _two_schemas()
    first = contract["builds"][0]
    first["outputs"] = ["loans"]
    contract["builds"].append(
        {**first, "id": "members_model", "outputs": ["members"], "repository": "./dbt"}
    )
    if not ids:
        for build in contract["builds"]:
            del build["id"]
    for index in (0, 1):
        project = _generate(contract, tmp_path, index)
        [profile] = yaml.safe_load((project / "profiles.yml").read_text("utf-8")).values()
        assert profile["outputs"]["dev"]["schema"] == "lending"


# ── a build on this machine: dbt says which tables it builds ───────────────

FILLED = "{{ config(materialized='table') }}\n\nselect 'a' as loan_id\n"


def _filled(contract: Dict[str, Any], folder: Path, index: int = 0) -> Path:
    project = _generate(contract, folder, index)
    for path in (project / "models/marts").glob("*.sql"):
        path.write_text(FILLED, encoding="utf-8")
    return project


def _listed(name: str, relation: str, **config: Any) -> Dict[str, Any]:
    """A model as ``dbt ls --output json`` shows it."""
    return {
        "resource_type": "model",
        "name": name,
        "original_file_path": f"models/marts/{name}.sql",
        "relation_name": relation,
        "config": {"materialized": "table", **config},
    }


def _judged(contract: Dict[str, Any], project: Path, *listed: Dict[str, Any]) -> None:
    refuse_old_project(contract, contract["builds"][0], project, lambda: list(listed))


@pytest.mark.parametrize(
    "relation",
    [
        "`library`.`lending`.`loan_events`",
        "Library.Lending.Loan_Events",
        "`library`.lending.`LOAN_EVENTS`",
    ],
)
def test_a_model_that_dbt_builds_as_the_protected_table_goes_on(
    relation: str, tmp_path: Path
) -> None:
    contract = _contract(_expose("loans", "Loan_Events", authz=FILTER))
    _judged(contract, _filled(contract, tmp_path), _listed("loans", relation))


@pytest.mark.parametrize("authz", [FILTER, MASK], ids=["row-filter", "column-mask"])
@pytest.mark.parametrize(
    "relation",
    [
        "`library`.`lending`.`loans`",
        "`library`.`scratch`.`loan_events`",
        "`dev`.`lending`.`loan_events`",
    ],
)
def test_a_model_that_dbt_builds_elsewhere_stops_the_run(
    relation: str, authz: Dict[str, Any], tmp_path: Path
) -> None:
    contract = _contract(_expose("loans", "loan_events", authz=authz))
    project = _filled(contract, tmp_path)
    with pytest.raises(UntiedModelError) as stopped:
        _judged(contract, project, _listed("loans", relation))
    said = str(stopped.value)
    assert "the Databricks table library.lending.loan_events, which has a row filter or a" in said
    assert relation.replace("`", "") in said
    other_place = "`library`.`lending`" not in relation
    assert ("Make that library.lending for build 'loans_model'" in said) is other_place
    assert ("--build-index 0" in said) is not other_place
    del contract["exposes"][0]["policy"]
    _judged(contract, project, _listed("loans", relation))


@pytest.mark.parametrize("kind", ["view", "materialized_view", "streaming_table"])
def test_a_model_that_takes_the_place_of_the_protected_table_stops_the_run(
    kind: str, tmp_path: Path
) -> None:
    contract = _contract(_expose("loans", "loans", authz=FILTER))
    model = _listed("loans", "`library`.`lending`.`loans`", materialized=kind)
    with pytest.raises(UntiedModelError, match=f"as a {kind}, which takes the place"):
        _judged(contract, _filled(contract, tmp_path), model)


@pytest.mark.parametrize("name", ["loans_validated", "loans_v2", "loans_view"])
def test_embedded_sql_named_after_the_table_goes_on(name: str, tmp_path: Path) -> None:
    contract = _contract(
        _expose("loans", name, authz=FILTER),
        id=name,
        pattern="embedded-logic",
        properties={"sql": "select 'a' as loan_id"},
    )
    project = _generate(contract, tmp_path)
    assert (project / f"models/marts/{name}.sql").is_file()
    _judged(contract, project, _listed(name, f"`library`.`lending`.`{name}`"))


def test_the_protected_table_of_another_build_in_the_folder_is_judged_too(tmp_path: Path) -> None:
    contract = _contract(
        _expose("loans", "loans"), _expose("members", "members", schema="archive", authz=FILTER)
    )
    first = contract["builds"][0]
    first["outputs"] = ["loans"]
    contract["builds"].append({**first, "id": "members_model", "outputs": ["members"]})
    _filled(contract, tmp_path)
    project = _filled(contract, tmp_path, 1)
    both = [_listed(name, f"`library`.`lending`.`{name}`") for name in ("loans", "members")]
    with pytest.raises(UntiedModelError, match="library.archive.members"):
        _judged(contract, project, *both)
    _judged(contract, project, both[0])  # the run does not select the other


def test_an_expose_named_like_a_version_of_another_is_not_judged_as_it(tmp_path: Path) -> None:
    contract = _contract(
        _expose("orders", "orders", authz=FILTER), _expose("orders_v2", "orders_v2", authz=FILTER)
    )
    project = _filled(contract, tmp_path)
    second = _listed("orders_v2", "`library`.`lending`.`orders_v2`")
    _judged(contract, project, second)
    _judged(contract, project, _listed("orders", "`library`.`lending`.`orders`"), second)
    with pytest.raises(UntiedModelError, match=r"exposes\[orders_v2\]"):
        _judged(contract, project, _listed("orders_v2", "`library`.`lending`.`x`"))


@pytest.mark.parametrize("why", ["own project", "duckdb", "empty model", "not protected"])
def test_dbt_is_not_asked_where_there_is_nothing_to_protect(why: str, tmp_path: Path) -> None:
    contract = _contract(_expose("loans", "loan_events", authz=FILTER))
    project = _filled(contract, tmp_path)
    if why == "own project":
        _write({"dbt_project.yml": "name: library"}, project)
    elif why == "duckdb":
        contract["builds"][0]["engine"] = "dbt"
    elif why == "empty model":
        _generate(contract, tmp_path)
    else:
        del contract["exposes"][0]["policy"]
    build = contract["builds"][0]
    refuse_old_project(contract, build, project, lambda: pytest.fail("dbt was asked"))


def test_the_profile_of_the_run_says_whether_it_is_databricks(tmp_path: Path) -> None:
    contract = _contract(_expose("loans", "loan_events", authz=FILTER), engine="dbt")
    project, build = _filled(contract, tmp_path), contract["builds"][0]
    listed = [_listed("loans", "`library`.`lending`.`loans`")]
    refuse_old_project(contract, build, project, lambda: listed)  # DuckDB
    with pytest.raises(UntiedModelError, match="Set the engine of build 'loans_model' to dbt-data"):
        refuse_old_project(contract, build, project, lambda: listed, adapter="databricks")
    build["engine"] = "dbt-databricks"
    with pytest.raises(UntiedModelError, match="without them. Keep the SQL"):
        refuse_old_project(contract, build, project, lambda: listed)
    refuse_old_project(contract, build, project, lambda: listed, adapter="duckdb")


@pytest.mark.parametrize(
    ("answer", "built"),
    [
        ((0, json.dumps(_listed("loans", "`library`.`lending`.`loan_events`")), ""), True),
        ((0, json.dumps(_listed("loans", "`library`.`lending`.`loans`")), ""), False),
        ((2, "Compilation Error", ""), False),
    ],
    ids=["the-table", "another", "no-answer"],
)
def test_apply_asks_dbt_before_it_builds(
    answer: Any, built: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(_expose("loans", "loan_events", authz=FILTER))
    project = _filled(contract, tmp_path)
    # The file has neither the schema nor the filter of the run: its overlay brings both.
    beside = _contract(_expose("loans", "loan_events", schema="lending_dev"))
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(beside), encoding="utf-8")
    started: List[str] = []

    def run(command: List[str], **_options: Any) -> Any:
        started.append(command[1])
        done = answer if command[1] == "ls" else (0, "", "")
        return subprocess.CompletedProcess(command, *done)

    monkeypatch.setattr(runner, "resolve_dbt_profiles_dir", lambda *a, **k: (project, None))
    monkeypatch.setattr(runner, "_configured_dbt_command_prefix", lambda: ["dbt"])
    monkeypatch.setattr(runner.subprocess, "run", run)
    build = contract["builds"][0]
    code = runner.execute_dbt_build(build, project, tmp_path, delay=0, contract=contract)
    assert (code == 0) is built
    assert started == (["ls", "build"] if built else ["ls"])


# ── a Databricks job: forge reads the schema.yml that it wrote ─────────────


def _job(table: str, **options: Any) -> Dict[str, Any]:
    return _contract(_expose("loans", table, authz=FILTER, **options), job=True)


def _told(contract: Dict[str, Any], folder: Path) -> List[str]:
    """What is said of the name; the test names no other fault of the job."""
    return [error for error in _errors(contract, folder) if "not the alias" in error]


def _without_alias(project: Path, table: str) -> None:
    path = project / "models/marts/schema.yml"
    text = path.read_text(encoding="utf-8")
    assert f"alias: {table}" in text
    path.write_text(text.replace(f"alias: {table}", "tags: []"), encoding="utf-8")


def test_a_job_whose_project_lacks_the_alias_is_refused(tmp_path: Path) -> None:
    contract = _job("loan_events")
    project = _filled(contract, tmp_path)
    assert _told(contract, tmp_path) == []
    _without_alias(project, "loan_events")
    [error] = _told(contract, tmp_path)
    assert "library.lending.loan_events" in error and "generate the project again" in error
    assert "schema.yml gives models/marts/loans.sql the name loans, not the alias loan_ev" in error
    assert "give the model the alias loan_events in a config() of its own" in error
    with contract_source(tmp_path / "contract.fluid.yaml"), pytest.MonkeyPatch.context() as env:
        env.setenv(dbx.WAREHOUSE_ENV, "abc123")
        with pytest.raises(
            UnsupportedBindingError, match="the name loans, not the alias loan_events"
        ):
            dbx.DatabricksIacPlugin().emit(contract)
    del contract["exposes"][0]["policy"]
    assert _told(contract, tmp_path) == []


def test_a_job_whose_project_has_the_alias_of_a_former_name_is_refused(tmp_path: Path) -> None:
    contract = _job("loan_events")
    _filled(contract, tmp_path)
    contract["exposes"][0]["binding"]["location"]["table"] = "loans"
    [error] = _told(contract, tmp_path)
    assert "the name loan_events, not the alias loans" in error


def test_a_job_with_a_versioned_model_is_judged_by_the_name_of_the_version(tmp_path: Path) -> None:
    contract = _job("loans", version="1.0")
    project = _filled(contract, tmp_path)
    assert _told(contract, tmp_path) == []
    _without_alias(project, "loans")
    [error] = _told(contract, tmp_path)
    assert "the name loans_v1_0, not the alias loans" in error
    contract["exposes"][0]["binding"]["location"]["table"] = "loans_v1_0"
    assert _told(contract, tmp_path) == []


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("models/marts/loans.sql", "{{ config(alias='loan_events') }} select 'a' as loan_id"),
        ("models/core/Loan_Events.sql", FILLED),
        ("models/core/final.sql", "{{ config(alias='loan_events') }} select 'a' as loan_id"),
        ("macros/names.sql", "{% macro generate_alias_name(a, n) %}x{% endmacro %}"),
        ("snapshots/history.sql", "{% snapshot loan_events %}{% endsnapshot %}"),
        ("dbt_project.yml", "name: library\nprofile: library\n"),
        ("models/marts/schema.yml", "models: ["),
        ("models/marts/schema.yml", "version: 2\nmodels:\n  - name: members\n"),
        ("models/marts/schema.yml", ""),
    ],
    ids=[
        "alias-in-sql",
        "model-named-after-it",
        "another-model",
        "macro",
        "snapshot",
        "own-project",
        "broken-yaml",
    ]
    + ["entry-elsewhere", "empty-schema"],
)
def test_a_job_is_kept_where_something_else_may_name_the_table(
    path: str, text: str, tmp_path: Path
) -> None:
    contract = _job("loan_events")
    project = _filled(contract, tmp_path)
    _without_alias(project, "loan_events")
    _write({path: text}, project)
    assert _told(contract, tmp_path) == []


def test_a_job_is_kept_where_dbt_project_yml_may_name_the_table(tmp_path: Path) -> None:
    contract = _job("loan_events")
    project = _filled(contract, tmp_path)
    _without_alias(project, "loan_events")
    assert len(_told(contract, tmp_path)) == 1
    settings = project / "dbt_project.yml"
    text = settings.read_text(encoding="utf-8").replace(
        "models:\n", "models:\n  loans:\n    marts: {loans: {+alias: loan_events}}\n"
    )
    settings.write_text(text, encoding="utf-8")
    assert "+alias" in text and _told(contract, tmp_path) == []
    settings.write_text(text.replace("{loans: {+alias: loan_events}}", "{}"), encoding="utf-8")
    (project / "models/marts/schema.yml").unlink()
    assert _told(contract, tmp_path) == []


def test_the_file_of_a_version_may_name_the_table_too(tmp_path: Path) -> None:
    contract = _job("loan_events", version="2")
    project = _filled(contract, tmp_path)
    _without_alias(project, "loan_events")
    (project / "models/marts/loans.sql").rename(project / "models/marts/Loans_V2.sql")
    [error] = _told(contract, tmp_path)
    assert "gives models/marts/Loans_V2.sql the name loans_v2" in error
    _write({"models/marts/Loans_V2.sql": "{{ config(alias='loan_events') }} select 1"}, project)
    assert _told(contract, tmp_path) == []


def test_a_job_with_embedded_sql_named_after_the_table_is_kept(tmp_path: Path) -> None:
    contract = _job("loans_v2")
    contract["builds"][0].update(
        id="loans_v2", pattern="embedded-logic", properties={"sql": "select 'a' as loan_id"}
    )
    _generate(contract, tmp_path)
    assert _told(contract, tmp_path) == []
