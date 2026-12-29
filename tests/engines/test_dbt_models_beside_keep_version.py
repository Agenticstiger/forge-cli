# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A model that another dbt build put into the folder keeps the version of the expose it is named
after, whoever writes that expose.

dbt builds a versioned model as ``loans_v1``. Without its entry in ``schema.yml`` it builds
``loans``, which can be the table that a load fills."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Sequence

import pytest
import yaml

from fluid_build.engines.dbt import DbtEngine
from fluid_build.engines.dbt._relations import relations_of

pytestmark = pytest.mark.unit

_PLACES: Dict[str, Any] = {
    "snowflake": ("snowflake_table", {"database": "LIB", "schema": "LENDING"}, "dbt-snowflake"),
    "databricks": ("delta_table", {"database": "lib", "schema": "lending"}, "dbt-databricks"),
    "gcp": ("bigquery_table", {"project": "library-prod", "dataset": "lending"}, "dbt-bigquery"),
}
_SQL = {"sql": "select 1 as loan_id"}


def _contract(
    platform: str, *, stage: bool = False, table: str = "loans", version: Optional[str] = "1"
) -> Dict[str, Any]:
    """A load fills ``loans``. A dbt build has a model of that name and writes ``members``, and
    another one writes ``fees``."""
    fmt, place, engine = _PLACES[platform]
    exposes = []
    for name in ("loans", "members", "fees"):
        location = {**place, "table": table if name == "loans" else name}
        binding = {"platform": platform, "format": fmt, "location": location}
        schema = {"schema": [{"name": "loan_id", "type": "string"}]}
        exposes.append({"exposeId": name, "kind": "table", "binding": binding, "contract": schema})
    if version:
        exposes[0]["contract"]["version"] = version
    first: Dict[str, Any] = {"id": "loans", "pattern": "embedded-logic", "properties": _SQL}
    if stage:
        stages = [{"name": "loans", "outputs": ["loans"], "properties": _SQL}]
        first = {"id": "job", "pattern": "multi-stage", "properties": {"stages": stages}}
    fees = {"id": "fees", "pattern": "embedded-logic", "properties": _SQL}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": exposes,
        "builds": [
            {
                "id": "load",
                "engine": "python",
                "properties": {"model": "l.py"},
                "outputs": ["loans"],
            },
            {**first, "engine": engine, "outputs": ["members"]},
            {**fees, "engine": engine, "outputs": ["fees"]},
        ],
    }


def _project(contract: Dict[str, Any], folder: Path, order: Sequence[int]) -> Dict[str, str]:
    """The files of ``folder`` after the dbt builds at ``order`` are generated into it."""
    for index in order:
        build = contract["builds"][index]
        for path, text in DbtEngine().generate(contract, build, output_dir=folder).items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text, encoding="utf-8")
    return {
        path.relative_to(folder).as_posix(): path.read_text(encoding="utf-8")
        for path in folder.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("order", [(1,), (1, 2), (2, 1), (1, 2, 2)], ids=str)
@pytest.mark.parametrize("stage", [False, True], ids=["build", "stage"])
@pytest.mark.parametrize("platform", list(_PLACES))
def test_the_model_of_another_build_keeps_its_version(
    platform: str, stage: bool, order: Sequence[int], tmp_path: Path
) -> None:
    files = _project(_contract(platform, stage=stage), tmp_path, order)
    assert relations_of(files)["loans"].name == "loans_v1"


@pytest.mark.parametrize("platform", list(_PLACES))
def test_it_does_not_get_the_name_of_the_table(platform: str, tmp_path: Path) -> None:
    contract = _contract(platform, table="loans_curated", version=None)
    files = _project(contract, tmp_path, (1, 2))
    assert relations_of(files)["loans"].name == "loans"
    assert "loans" in [
        m["name"] for m in yaml.safe_load(files["models/marts/schema.yml"])["models"]
    ]


@pytest.mark.parametrize("load", [False, True], ids=["nobody", "a load"])
@pytest.mark.parametrize("version", [None, "1"], ids=["plain", "versioned"])
@pytest.mark.parametrize("platform", list(_PLACES))
def test_its_table_is_the_same_whichever_build_ran_last(
    platform: str, version: Optional[str], load: bool, tmp_path: Path
) -> None:
    """Where no build names ``loans``, the model of that name can have the name of the declared
    table, and with it the row filter. Generating another build must not take it away. On
    Snowflake a build may have no model of such a table that it does not write."""
    contract = _contract(platform, stage=True, table="loans_curated", version=version)
    row_filter = {"principal": "group:clerks@library.example", "name": "mine", "where": "true"}
    if platform != "snowflake":
        contract["exposes"][0]["policy"] = {"authz": {"rowFilters": [row_filter]}}
    if not load:
        contract["builds"][0]["outputs"] = ["fees"]
    names = [
        relations_of(_project(contract, tmp_path, (order,)))["loans"].name for order in (1, 2, 1)
    ]
    assert len(set(names)) == 1, names
    if load or platform == "snowflake":
        assert names[0] == ("loans_v1" if version else "loans")
    else:
        assert names[0] == "loans_curated"


def test_an_expose_without_a_model_in_the_folder_has_no_entry(tmp_path: Path) -> None:
    files = _project(_contract("snowflake"), tmp_path, (2,))
    models = yaml.safe_load(files["models/marts/schema.yml"])["models"]
    assert [model["name"] for model in models] == ["fees"]
