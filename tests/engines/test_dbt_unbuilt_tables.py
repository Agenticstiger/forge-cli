# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid generate transformation`` says which declared BigQuery table no dbt model builds."""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.engines.dbt import DbtEngine

pytestmark = pytest.mark.unit

_SQL = "select loan_id, day from raw.raw_loans"


def _contract(sql: str = _SQL, table: Optional[str] = "loans_curated", **build: Any) -> Any:
    location: Dict[str, Any] = {"project": "library-prod", "dataset": "lending"}
    if table:
        location["table"] = table
    columns = [{"name": "loan_id", "type": "string"}, {"name": "day", "type": "date"}]
    job = {"id": "loans", "engine": "dbt-bigquery", "pattern": "embedded-logic"}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "gcp", "format": "bigquery_table", "location": location},
                "contract": {"schema": columns},
            }
        ],
        "builds": [{**job, "properties": {"sql": sql}, **build}],
    }


def _said(
    contract: Dict[str, Any], caplog: pytest.LogCaptureFixture, folder: Optional[Path] = None
) -> List[str]:
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        DbtEngine().generate(contract, contract["builds"][-1], output_dir=folder)
    return [m for m in caplog.messages if m.startswith("dbt_bigquery_table_not_built")]


@pytest.mark.parametrize(
    ("build", "filled"),
    [
        ({}, "the model 'loans' fills library-prod.lending.loans."),
        ({"id": "job"}, "the model 'job' fills library-prod.lending.job."),
        (
            {"id": "job", "pattern": "hybrid-reference", "properties": {"model": "loans"}},
            "the model 'loans' fills library-prod.lending.loans.",
        ),
    ],
    ids=["embedded", "named-after-the-build", "hybrid"],
)
def test_a_table_that_no_model_builds_is_named(
    build: Dict[str, Any], filled: str, caplog: pytest.LogCaptureFixture
) -> None:
    [said] = _said(_contract(**build), caplog)
    assert "exposes[loans]" in said and "library-prod.lending.loans_curated" in said
    assert "no dbt model of this project builds it" in said and filled in said
    assert said.endswith("The declared table stays as it is.")


def test_a_view_fills_no_table(caplog: pytest.LogCaptureFixture) -> None:
    [said] = _said(_contract("{{ config(materialized='view') }} " + _SQL), caplog)
    assert "no dbt model of this project builds it. The declared" in said


def _with(contract: Dict[str, Any], **build: Any) -> Dict[str, Any]:
    contract["builds"].insert(0, {"id": "ingest", "engine": "python", "properties": {}, **build})
    return contract


def _external(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["exposes"][0]["producer"] = {"kind": "external"}
    return contract


@pytest.mark.parametrize(
    "contract",
    [
        _contract(table="loans"),
        _contract(table=None),
        _contract(table="{{ env.LOANS_TABLE }}"),
        _contract("{{ config(alias='loans_curated') }} " + _SQL),
        _contract(id="loans_curated", outputs=["loans"]),
        _with(_contract(), outputs=["loans"]),
        _with(_contract()),
        _with(_contract(outputs=["loans"]), outputs=["loans"]),
        _external(_contract()),
        _contract("select * from `library-prod.lending.loans_curated`", id="job"),
    ],
    ids=[
        "equal",
        "no-table",
        "placeholder",
        "alias",
        "model-of-that-name",
        "another-build-writes-it",
        "nobody-says",
        "both-write-it",
        "outside-producer",
        "a-source-of-the-model",
    ],
)
def test_nothing_is_said_where_a_model_or_something_else_fills_it(
    contract: Dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    assert _said(contract, caplog) == []


def test_an_alias_in_a_file_of_the_author_counts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    folder = tmp_path / "models" / "own"
    folder.mkdir(parents=True)
    (folder / "clean.sql").write_text("select 1", encoding="utf-8")
    entry = "models: [{name: clean, config: {alias: loans_curated}}]"
    (folder / "_own.yml").write_text(entry, encoding="utf-8")
    assert _said(_contract(), caplog, tmp_path) == []


def test_another_warehouse_and_a_model_on_disk(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    own = tmp_path / "models" / "marts" / "loans_curated.sql"
    own.parent.mkdir(parents=True)
    own.write_text("select 1", encoding="utf-8")
    assert _said(_contract(), caplog, tmp_path) == []
    contract = _contract(engine="dbt-snowflake")
    place = {"database": "LIB", "schema": "LENDING", "table": "LOANS_CURATED"}
    binding = {"platform": "snowflake", "format": "snowflake_table", "location": place}
    contract["exposes"][0]["binding"] = binding
    assert _said(contract, caplog) == []


def test_validate_gives_the_same_sentence_as_a_note(caplog: pytest.LogCaptureFixture) -> None:
    from fluid_build.cli.validate import _dbt_table_notes
    from fluid_build.schema_manager import ValidationResult

    contract = _contract()
    result = ValidationResult(is_valid=True, schema_version=None)
    _dbt_table_notes(result, contract)
    assert result.is_valid and not result.warnings
    assert [f"dbt_bigquery_table_not_built: {note}" for note in result.notes] == _said(
        contract, caplog
    )


def test_where_the_environment_names_the_project_it_is_a_may(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two projects in one build: the profile leaves the choice to the environment."""
    contract = _contract(table="loans")
    other = copy.deepcopy(contract["exposes"][0])
    other["exposeId"] = "archive"
    other["binding"]["location"].update(project="library-archive", table="archive")
    contract["exposes"].append(other)
    contract["builds"][0]["outputs"] = ["loans", "archive"]
    said = _said(contract, caplog)
    assert any("exposes[loans]" in line and "It may be that no dbt model" in line for line in said)


def test_validate_leaves_out_none_of_two_sentences_on_one_table(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two exposes declare one table. Another build names the first, so two builds may write it,
    and only this build names the second, so it may be that no model builds it."""
    from fluid_build.engines.dbt._table_writers import contract_lines

    contract = _contract(table="loans", outputs=["loans", "members", "archive"])
    for expose_id, change in (
        ("members", {}),
        ("archive", {"project": "library-archive", "table": "archive"}),
    ):
        twin = copy.deepcopy(contract["exposes"][0])
        twin["exposeId"] = expose_id
        twin["binding"]["location"].update(change)
        contract["exposes"].append(twin)
    _with(contract, outputs=["loans"])
    caplog.clear()
    DbtEngine().generate(contract, contract["builds"][-1])
    heard = [m.partition(": ")[2] for m in caplog.messages if m.startswith("dbt_")]
    lines = list(contract_lines(contract, contract["builds"][-1]).values())
    assert [line for line in heard if line in lines] == lines
    assert any("may write the same table" in line for line in lines)
    assert any("exposes[members]" in line and "It may be" in line for line in lines)
