# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which Databricks model gets the name of its declared table.

None gets a name that another expose has in another catalog or schema: dbt can build a model in more
than one place, and there it would replace the rows of the other table at every full build. Any
other name is given only where the generated profile names the place of the table. A model without
it keeps its own name, and a warning says why."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import pytest
import yaml

from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._capabilities import MODERN
from fluid_build.engines.dbt._relations import relations_of

pytestmark = pytest.mark.unit


def _expose(expose_id: str, catalog: str, schema: str) -> Dict[str, Any]:
    location = {"database": catalog, "schema": schema, "table": "loans"}
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": "databricks", "format": "delta_table", "location": location},
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }


def _contract(
    *,
    landed: str = "raw_loans",
    landed_first: bool = True,
    outputs: bool = True,
    repository: Optional[str] = None,
) -> Dict[str, Any]:
    """A load build fills a table in landing.bronze, and a dbt build library.silver.loans."""
    exposes = [_expose("landed", "landing", "bronze"), _expose("curated", "library", "silver")]
    exposes[0]["binding"]["location"]["table"] = landed
    load: Dict[str, Any] = {"id": "load", "engine": "python", "properties": {"model": "load.py"}}
    dbt: Dict[str, Any] = {
        "id": "curated",
        "engine": "dbt-databricks",
        "pattern": "embedded-logic",
        "properties": {"sql": "select 1 as loan_id"},
    }
    if outputs:
        load["outputs"], dbt["outputs"] = ["landed"], ["curated"]
    if repository:
        load["repository"] = dbt["repository"] = repository
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": exposes if landed_first else exposes[::-1],
        "builds": [load, dbt],
    }


def _built(contract: Dict[str, Any]) -> Tuple[Optional[str], ...]:
    [relation] = relations_of(DbtEngine().generate(contract, contract["builds"][-1])).values()
    return relation.database, relation.schema, relation.name


def _resources(contract: Dict[str, Any], catalog: str, schema: str) -> Dict[str, Any]:
    resources = {"catalog": catalog, "schema": schema}
    contract["builds"][-1]["execution"] = {"runtime": {"resources": resources}}
    return contract


# ── One table name in two places ──────────────────────────────────────────


@pytest.mark.parametrize("repository", [None, "./dbt"])
@pytest.mark.parametrize("outputs", [True, False])
@pytest.mark.parametrize("landed_first", [True, False])
def test_a_name_that_another_expose_has_elsewhere_is_given_to_no_model(
    landed_first: bool, outputs: bool, repository: Optional[str], caplog: pytest.LogCaptureFixture
) -> None:
    contract = _contract(
        landed="Loans", landed_first=landed_first, outputs=outputs, repository=repository
    )
    assert _built(contract)[2] == "curated"
    assert _built(_resources(contract, "library", "silver")) == ("library", "silver", "curated")
    assert "exposes[landed] declares a table of the same name in landing.bronze" in caplog.text
    assert "Give one of the two tables another name" in caplog.text


@pytest.mark.parametrize("missing", ["database", "schema"])
def test_a_part_that_one_of_the_two_does_not_name_is_another_place(missing: str) -> None:
    contract = _contract(landed="loans")
    contract["exposes"][0]["binding"]["location"].update(database="library", schema="silver")
    del contract["exposes"][1]["binding"]["location"][missing]
    assert _built(contract) == ("library", "silver", "curated")


def test_an_expose_without_a_table_has_the_name_of_its_id() -> None:
    """dbt builds ``loans`` for it. It is not renamed itself, as it names no table."""
    contract = _contract(landed_first=False)
    contract["exposes"][1]["exposeId"] = "loans"
    contract["builds"][0]["outputs"] = ["loans"]
    del contract["exposes"][1]["binding"]["location"]["table"]
    assert _built(contract) == ("library", "silver", "curated")


def test_an_expose_that_is_no_table_has_no_table_name() -> None:
    contract = _contract(landed_first=False)
    files = {"platform": "databricks", "format": "parquet", "location": {"path": "/exports/loans"}}
    contract["exposes"].append({"exposeId": "loans", "kind": "file", "binding": files})
    assert _built(contract) == ("library", "silver", "loans")


def test_two_exposes_with_one_table_keep_its_name() -> None:
    contract = _contract(landed="loans")
    contract["exposes"][0]["binding"]["location"].update(database="Library", schema="silver")
    assert _built(contract)[1:] == ("silver", "loans")


# ── Any other name ────────────────────────────────────────────────────────


def test_a_model_keeps_its_own_name_in_another_schema(caplog: pytest.LogCaptureFixture) -> None:
    """The profile names the place of the first expose. ``loans`` could be anybody's there."""
    assert _built(_contract()) == ("landing", "bronze", "curated")
    assert "names landing.bronze, and the table is in library.silver" in caplog.text


def test_a_model_gets_the_declared_name_in_the_declared_place() -> None:
    assert _built(_contract(landed_first=False)) == ("library", "silver", "loans")
    assert _built(_resources(_contract(), "library", "silver")) == ("library", "silver", "loans")
    assert _built(_resources(_contract(), "Library", "SILVER"))[2] == "loans"


def test_resources_that_name_another_place_withhold_the_name() -> None:
    contract = _resources(_contract(landed_first=False), "library", "trial")
    assert _built(contract) == ("library", "trial", "curated")


def test_a_versioned_model_gets_no_view_of_its_own_name_there() -> None:
    contract = _contract()
    contract["exposes"][1]["contract"]["version"] = "1"
    files = DbtEngine().generate(contract, contract["builds"][-1], capabilities=MODERN)
    entries = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    [entry] = [entry for entry in entries if entry["name"] == "curated"]
    assert entry["config"]["latest_version_pointer"] == {"enabled": False}
    assert relations_of(files)["curated"].name == "curated_v1"


def test_a_place_that_only_the_environment_names_is_not_judged() -> None:
    contract = _contract()
    for expose in contract["exposes"]:
        del expose["binding"]["location"]["database"], expose["binding"]["location"]["schema"]
    assert _built(contract)[2] == "loans"


@pytest.mark.parametrize(
    ("first", "second", "name"),
    [
        ("{{ env.LIBRARY_RAW }}", "{{ env.LIBRARY_MART }}", "curated"),
        ("{{ env.LIBRARY }}", "{{ env.Library }}", "curated"),
        ("{{ env.LIBRARY }}", "silver", "curated"),
        ("{{ env.LIBRARY }}", "{{env_var('LIBRARY')}}", "loans"),
        ("{{ env_var('LIBRARY', 'bronze') }}", "{{ env_var('LIBRARY', 'silver') }}", "curated"),
        ("{{ env_var('LIBRARY', 'silver') }}", "{{env_var('LIBRARY','silver')}}", "loans"),
        ("{{ env.LIBRARY }}", "{{ env_var('LIBRARY', 'silver') }}", "curated"),
        ("Silver", "silver", "loans"),
    ],
)
def test_two_names_are_one_place_only_when_they_are_written_alike(
    first: str, second: str, name: str
) -> None:
    contract = _contract()
    for expose, schema in zip(contract["exposes"], (first, second), strict=True):
        expose["binding"]["location"].update(database="library", schema=schema)
    assert _built(contract)[2] == name


def test_a_model_with_a_name_of_its_own_stays_where_it_was(tmp_path: Path) -> None:
    """``members`` is no table of this build, and in silver it is one of the load. A second run
    into the same folder changes nothing."""
    contract = _contract()
    feed = _expose("feed", "library", "silver")
    feed["binding"]["location"]["table"] = "members"
    contract["exposes"].append(feed)
    contract["builds"][0]["outputs"].append("feed")
    sql = {"sql": "select 1 as loan_id"}
    stages = [{"name": n, "outputs": [n], "properties": sql} for n in ("members", "curated")]
    contract["builds"][-1].update(pattern="multi-stage", properties={"stages": stages})
    built = {"members": ("bronze", "members"), "curated": ("bronze", "curated")}
    assert _project(contract, tmp_path, [1]) == built
    assert _project(contract, tmp_path, [1]) == built


def test_a_versioned_expose_without_a_table_keeps_the_view_of_its_name() -> None:
    contract = _contract()
    contract["exposes"][1]["contract"]["version"] = "1"
    del contract["exposes"][1]["binding"]["location"]["table"]
    files = DbtEngine().generate(contract, contract["builds"][-1], capabilities=MODERN)
    assert "latest_version_pointer" not in files["models/marts/schema.yml"]


# ── Several dbt builds in one project ─────────────────────────────────────


def _project(contract: Dict[str, Any], folder: Path, order: Sequence[int]) -> Dict[str, Any]:
    """The table of each model when the dbt builds at ``order`` are generated into ``folder``."""
    for index in order:
        build = contract["builds"][index]
        for path, text in DbtEngine().generate(contract, build, output_dir=folder).items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text, encoding="utf-8")
    files = {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in folder.rglob("*")
        if path.is_file()
    }
    return {name: (r.schema, r.name) for name, r in relations_of(files).items()}


@pytest.mark.parametrize("repository", [None, "./dbt"])
@pytest.mark.parametrize("order", [(1, 2), (2, 1)])
def test_a_shared_project_takes_no_table_of_another_build(
    order: Sequence[int], repository: Optional[str], tmp_path: Path
) -> None:
    """The profile names bronze, where ``loans`` is the table of the load."""
    contract = _contract(repository=repository)
    members = _expose("members", "landing", "bronze")
    members["binding"]["location"]["table"] = "members_out"
    contract["exposes"].append(members)
    more = {**contract["builds"][1], "id": "members", "outputs": ["members"]}
    contract["builds"].append(more)
    built = _project(contract, tmp_path, order)
    assert built == {"curated": ("bronze", "curated"), "members": ("bronze", "members_out")}


def test_without_outputs_the_model_keeps_its_own_name_too() -> None:
    assert _built(_contract(outputs=False)) == ("landing", "bronze", "curated")


def test_the_file_of_a_build_that_does_not_write_the_expose_is_not_the_writer_s(
    tmp_path: Path,
) -> None:
    """``curated`` is written by a dbt build of another project. The model of that name in this
    folder is that of the build ``curated``, which writes nothing of the contract."""
    contract = _contract(landed_first=False)
    [_load, curated] = contract["builds"]
    writer = {**curated, "id": "writer", "repository": "./other"}
    more = {**curated, "id": "more", "repository": "./dbt", "outputs": []}
    curated.update(repository="./dbt", outputs=[])
    contract["builds"] += [writer, more]
    built = _project(contract, tmp_path, [1, 3])
    assert built["curated"] == ("silver", "curated")
