# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A generated dbt project builds the Databricks table that the binding declares.

dbt names a relation after its model, and forge names the model after the expose. The grants,
the tags and the checks are on ``binding.location.table``, so where the two names differ the
model takes the declared table as its alias.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.engines.base import TransformationIntent
from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._capabilities import LEGACY, MODERN
from fluid_build.engines.dbt.schema_yml import generate_schema_yml
from fluid_build.iac.providers.databricks_retention import resolve_model

pytestmark = [pytest.mark.unit, pytest.mark.databricks]


def _expose(expose_id: str, table: str, *, version: Optional[str] = None) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "schema": [{"name": "loan_id", "type": "string", "required": True}],
    }
    if version:
        contract["version"] = version
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "databricks",
            "format": "delta_table",
            "location": {"database": "library", "schema": "lending", "table": table},
        },
        "contract": contract,
    }


def _contract(
    table: str = "loan_events",
    *,
    version: Optional[str] = None,
    job: bool = False,
    others: Any = (),
) -> Dict[str, Any]:
    exposes = [_expose("loans", table, version=version), *others]
    build: Dict[str, Any] = {
        "id": "loans_model",
        "engine": "dbt-databricks",
        "pattern": "hybrid-reference",
        "outputs": [each["exposeId"] for each in exposes],
        "properties": {"model": "loans"},
    }
    if job:
        build["execution"] = {"runtime": {"platform": "databricks"}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": exposes,
        "builds": [build],
    }


def _models(contract: Dict[str, Any], **options: Any) -> List[Dict[str, Any]]:
    options = {"adapter": "databricks", "build": contract["builds"][0], **options}
    return yaml.safe_load(generate_schema_yml(contract, **options)["models/marts/schema.yml"])[
        "models"
    ]


def _alias(contract: Dict[str, Any], **options: Any) -> Any:
    return _models(contract, **options)[0]["config"].get("alias")


def _write(files: Dict[str, str], project: Path) -> None:
    for rel_path, content in files.items():
        target = project / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def test_the_model_takes_the_declared_table_as_its_alias() -> None:
    assert _alias(_contract()) == "loan_events"


@pytest.mark.parametrize("table", ["loans", "LOANS"])
def test_a_table_named_as_the_model_needs_no_alias(table: str) -> None:
    """Unity Catalog reads a name without regard to case, and stores it in lower case."""
    assert _alias(_contract(table)) is None


def test_the_alias_is_written_as_unity_catalog_stores_it() -> None:
    assert _alias(_contract("Loan_Events")) == "loan_events"


@pytest.mark.parametrize("table", ["loans", "loan_events"])
def test_the_latest_version_builds_the_declared_table(table: str) -> None:
    [model] = _models(_contract(table, version="1"), capabilities=MODERN)
    assert model["versions"] == [{"v": "1", "config": {"alias": table}}]
    assert model["config"]["latest_version_pointer"] == {"enabled": False}
    [model] = _models(_contract(table, version="1"), capabilities=LEGACY)
    assert "latest_version_pointer" not in model["config"]


@pytest.mark.parametrize("job", [False, True], ids=["on-this-machine", "databricks-job"])
@pytest.mark.parametrize(
    "table", ["{{ env.LOANS_TABLE }}", "loans_{{ env.STAGE }}", "${LOANS_TABLE}", "loans'x"]
)
def test_a_name_that_is_not_plain_is_warned_about(table: str, job: bool, caplog: Any) -> None:
    """dbt would stop the whole project at an ``env_var`` that is not set, as in a job."""
    with caplog.at_level(logging.WARNING):
        assert _alias(_contract(table, job=job)) is None
    assert "exposes[loans]" in caplog.text and "not a plain one" in caplog.text
    assert table in caplog.text  # as the contract has it: a variable's name has a case


def _aliases(contract: Dict[str, Any], **options: Any) -> Dict[str, Any]:
    return {m["name"]: m["config"].get("alias") for m in _models(contract, **options)}


def test_two_tables_of_one_name_keep_the_names_of_their_models(caplog: Any) -> None:
    """One dbt run writes to one schema, where two models cannot build one name."""
    other = _expose("members", "Loan_Events")
    other["binding"]["location"]["schema"] = "archive"
    with caplog.at_level(logging.WARNING):
        assert _aliases(_contract(others=[other])) == {"loans": None, "members": None}
    assert "exposes[loans]" in caplog.text and "exposes[members]" in caplog.text
    assert caplog.text.count("another expose") == 2


def test_a_name_that_its_own_model_gives_up_is_free(caplog: Any) -> None:
    contract = _contract("members", others=[_expose("members", "loans")])
    with caplog.at_level(logging.WARNING):
        assert _aliases(contract) == {"loans": "members", "members": "loans"}
    assert not caplog.text


def test_a_model_that_keeps_its_name_keeps_it_from_the_others(caplog: Any) -> None:
    """``members`` cannot take ``shelf``, so it builds ``members``, which ``loans`` wanted."""
    contract = _contract("members", others=[_expose("members", "shelf")])
    with caplog.at_level(logging.WARNING):
        found = _aliases(contract, emitted_models={"loans", "members", "shelf"})
    assert found == {"loans": None, "members": None}


def test_a_model_of_the_run_named_after_the_table_keeps_building_it(caplog: Any) -> None:
    with caplog.at_level(logging.WARNING):
        assert _alias(_contract(), emitted_models={"loans", "Loan_Events"}) is None
    assert "another expose, model, seed or snapshot" in caplog.text
    assert _alias(_contract(), emitted_models={"loans", "members"}) == "loan_events"


def test_an_expose_without_a_model_is_warned_about(caplog: Any) -> None:
    with caplog.at_level(logging.WARNING):
        assert _alias(_contract(), emitted_models={"loans_model"}) is None
    assert "no model named after the expose" in caplog.text


def test_only_a_databricks_table_of_this_project_is_aliased() -> None:
    contract = _contract(others=[_expose("members", "member_list")])
    assert _aliases(contract, elsewhere={"members"}) == {"loans": "loan_events"}
    contract["exposes"][0]["binding"]["platform"] = "local"
    assert _aliases(contract) == {"loans": None, "members": "member_list"}
    assert _alias(_contract(), adapter="duckdb") is None


def _generate(contract: Dict[str, Any], project: Path, index: int = 0, **options: Any) -> None:
    build = contract["builds"][index]
    _write(DbtEngine().generate(contract, build, output_dir=project, **options), project)


def _written(project: Path) -> Dict[str, Any]:
    text = (project / "models/marts/schema.yml").read_text(encoding="utf-8")
    return {m["name"]: m["config"].get("alias") for m in yaml.safe_load(text)["models"]}


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("models/marts/loan_events.sql", "select 1 as loan_id"),
        ("models/core/fct_loans.sql", "{{ config(alias='Loan_Events') }} select 1 as loan_id"),
        ("models/core/loan_events.py", "def model(dbt, session): ..."),
        ("seeds/loan_events.csv", "loan_id"),
        ("snapshots/history.sql", "{%- snapshot loan_events %}{% endsnapshot %}"),
        ("snapshots/loans.sql", "{% snapshot loan_events %}{% endsnapshot %}"),
        ("snapshots/history.yml", "snapshots:\n  - name: loan_events\n    relation: ref('x')"),
        ("models/core/a.py", "def model(dbt, s):\n    dbt.config(alias='loan_events')"),
        ("models/core/b.sql", '{% if true %}{{ config(alias="loan_events") }}{% endif %}'),
        (
            "models/core/_core.yml",
            "models:\n  - name: fct_loans\n    config: {alias: loan_events}",
        ),
    ],
)
def test_an_authors_file_that_builds_the_table_keeps_building_it(
    path: str, text: str, tmp_path: Path, caplog: Any
) -> None:
    _write({path: text}, tmp_path)
    with caplog.at_level(logging.WARNING):
        _generate(_contract(), tmp_path)
    assert _written(tmp_path) == {"loans": None}
    assert "another expose, model, seed or snapshot" in caplog.text


def test_a_file_that_only_reads_the_table_is_no_model_of_it(tmp_path: Path) -> None:
    _write({"models/core/report.sql": "select * from loan_events as l"}, tmp_path)
    _generate(_contract(), tmp_path)
    assert _written(tmp_path) == {"loans": "loan_events"}


def test_a_version_with_dots_is_read_as_dbt_names_it() -> None:
    """dbt builds version 1.0.0 of ``loans`` as ``loans_v1_0_0``."""
    contract = _contract("a b", version="1.0.0", others=[_expose("members", "loans_v1_0_0")])
    assert _aliases(contract) == {"loans": None, "members": None}


def test_a_second_build_in_the_folder_keeps_the_first_one_s_alias(tmp_path: Path) -> None:
    contract = _contract(others=[_expose("members", "member_list")])
    first = contract["builds"][0]
    first["outputs"] = ["loans"]
    contract["builds"].append(
        {**first, "id": "m", "outputs": ["members"], "properties": {"model": "members"}}
    )
    _generate(contract, tmp_path)
    assert _written(tmp_path) == {"loans": "loan_events"}
    _generate(contract, tmp_path, 1)
    assert _written(tmp_path) == {"loans": "loan_events", "members": "member_list"}
    _generate(contract, tmp_path)  # once more, over the files of both
    assert _written(tmp_path) == {"loans": "loan_events", "members": "member_list"}


def test_a_modelling_layout_warns_of_a_table_it_has_no_model_for(
    tmp_path: Path, caplog: Any
) -> None:
    intent = TransformationIntent(data_modeling_technique="dimensional")
    with caplog.at_level(logging.WARNING):
        _generate(_contract(), tmp_path, transformation_intent=intent)
    assert "exposes[loans]" in caplog.text and "modelling layout" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _generate(_contract("loans"), tmp_path, transformation_intent=intent)
    assert "modelling layout" not in caplog.text


def test_forge_finds_the_model_of_the_table_in_the_project_it_wrote(tmp_path: Path) -> None:
    contract = _contract()
    _generate(contract, tmp_path)
    assert resolve_model(tmp_path, "loan_events").name == "loans"


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.parametrize(
    ("table", "version", "relation"),
    [
        ("loan_events", None, "loan_events"),
        ("loans", "1", "loans"),
        ("loan_events", "1", "loan_events"),
    ],
    ids=["other-name", "versioned", "versioned-other-name"],
)
def test_dbt_parse_names_the_relation_after_the_declared_table(
    tmp_path: Path, table: str, version: Optional[str], relation: str
) -> None:
    """The real dbt, with a DuckDB profile: dbt-core resolves an alias alike on every adapter."""
    dbt = shutil.which("dbt") or str(Path(sys.executable).parent / "dbt")
    if not Path(dbt).is_file():
        pytest.skip("dbt CLI not available")
    contract = _contract(table, version=version)
    _generate(contract, tmp_path)
    name = yaml.safe_load((tmp_path / "dbt_project.yml").read_text(encoding="utf-8"))["profile"]
    profile = {name: {"target": "dev", "outputs": {"dev": {"type": "duckdb", "path": ":memory:"}}}}
    (tmp_path / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")
    result = subprocess.run(
        [dbt, "parse", "--project-dir", str(tmp_path), "--profiles-dir", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        timeout=300,
    )
    if "Could not find adapter type duckdb" in result.stdout + result.stderr:
        pytest.skip("dbt-duckdb not installed")
    assert result.returncode == 0, f"dbt parse failed:\n{result.stdout}\n{result.stderr}"
    manifest = json.loads((tmp_path / "target" / "manifest.json").read_text(encoding="utf-8"))
    assert [n["alias"] for n in manifest["nodes"].values() if n["name"] == "loans"] == [relation]
