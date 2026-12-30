# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Before a dbt run: a name that holds a variable is compared with the value dbt gets, and a
filled-in model of a table with grants or policies that no build names is warned about."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

import pytest

from fluid_build.build_runners.dbt import runner
from fluid_build.engines.dbt._old_project import UntiedModelError, refuse_old_project
from tests.engines import test_dbt_governed_bigquery_own_place as bigquery
from tests.engines import test_dbt_snowflake_names_per_build as snowflake
from tests.iac import test_iac_databricks_dbt_names as databricks

pytestmark = pytest.mark.unit

_SCHEMA = "models/marts/schema.yml"
_UNNAMED = "no build names that expose in its outputs"


def _filled(project: Path, contract: Dict[str, Any], *models: str) -> None:
    snowflake._into(project, contract, 0)
    for model in models:
        snowflake._put(project, f"models/marts/{model}.sql", snowflake.FILLED)


class TestANameWithAVariable:
    """The project is generated from ``database: "{{ env.SHELF }}"``; the contract that is
    applied names ``SHELF_DB``, as an overlay may."""

    @staticmethod
    def _run(
        project: Path,
        environ: Mapping[str, str],
        models: Callable[[], List[Any]],
        written: Optional[str] = None,
    ) -> None:
        applied = snowflake._contract(snowflake._build("loans_model", ["loans"]))
        contract = copy.deepcopy(applied)
        contract["exposes"][0]["binding"]["location"]["database"] = "{{ env.SHELF }}"
        _filled(project, contract, "loans")
        if written:
            text = (project / _SCHEMA).read_text(encoding="utf-8")
            assert "'{{ env_var(''SHELF'') }}'" in text
            text = text.replace("'{{ env_var(''SHELF'') }}'", f'"{written}"')
            snowflake._put(project, _SCHEMA, text)
        refuse_old_project(applied, applied["builds"][0], project, models, environ=lambda: environ)

    @pytest.mark.parametrize(
        "environ, written",
        [
            ({"SHELF": "SHELF_DB"}, None),
            ({"SHELF": "SHELF_DB"}, "{{ env_var('SHELF', 'DEV_DB') }}"),
            ({}, "{{ env_var('SHELF', 'SHELF_DB') }}"),
            ({"SHELF": "SHELF"}, "{{ env_var('SHELF') }}_DB"),
        ],
        ids=["value", "value before default", "default", "text beside it"],
    )
    def test_the_declared_value_costs_no_question(
        self, tmp_path: Path, environ: Dict[str, str], written: Optional[str]
    ) -> None:
        self._run(tmp_path, environ, snowflake._not_asked, written)

    @pytest.mark.parametrize(
        "environ, written",
        [
            ({"SHELF": "DEV_DB"}, None),
            ({"SHELF": "DEV_DB"}, "{{ env_var('SHELF', 'SHELF_DB') }}"),
            ({"SHELF": ""}, "{{ env_var('SHELF', 'SHELF_DB') }}"),
            ({}, None),
            ({}, "{{ target.database }}"),
        ],
        ids=["value", "value before default", "empty value", "not set", "another template"],
    )
    def test_another_value_or_none_is_asked_of_dbt(
        self, tmp_path: Path, environ: Dict[str, str], written: Optional[str]
    ) -> None:
        listed = [snowflake._listed("loans", "DEV_DB.LENDING.LOAN_EVENTS")]
        with pytest.raises(UntiedModelError, match="as DEV_DB.LENDING.LOAN_EVENTS, without them"):
            self._run(tmp_path, environ, lambda: listed, written)
        listed = [snowflake._listed("loans", "SHELF_DB.LENDING.LOAN_EVENTS")]
        self._run(tmp_path, environ, lambda: listed, written)

    def test_the_run_reads_what_dbt_gets(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A container is handed the variables of dbt and of the adapters, not every one."""
        monkeypatch.setenv("SHELF", "SHELF_DB")
        monkeypatch.setenv("DBT_SHELF", "SHELF_DB")
        monkeypatch.delenv("FLUID_DBT_FORWARD_ENV", raising=False)
        build = snowflake._build("loans_model", ["loans"])
        for how, seen in (("host", True), ("container", False)):
            launch = runner._DbtLaunch(how, executable="dbt", adapter="snowflake")
            monkeypatch.setattr(runner, "_dbt_launch", lambda _build, found=launch: found)
            env = runner._env_of_dbt(build)
            assert ("SHELF" in env, env.get("DBT_SHELF")) == (seen, "SHELF_DB")


class TestATableThatNoBuildNames:
    @staticmethod
    def _snowflake(project: Path, *models: str) -> Dict[str, Any]:
        contract = snowflake._contract(snowflake._build("loans_model", None))
        _filled(project, contract, "loans", *models)
        contract["builds"][0]["outputs"] = ["loans"]
        contract["exposes"][1]["binding"]["location"]["schema"] = "ARCHIVE"
        return contract

    def test_its_filled_in_model_is_named_and_the_run_goes_on(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        contract = self._snowflake(tmp_path, "returns")
        refuse_old_project(contract, contract["builds"][0], tmp_path, snowflake._not_asked)
        assert caplog.text.count(_UNNAMED) == 1
        assert "exposes[returns], the Snowflake table SHELF_DB.ARCHIVE.RETURN_EVENTS" in caplog.text

    @pytest.mark.parametrize(
        "other",
        [
            {"id": "load", "engine": "python"},
            {"id": "load", "engine": "python", "outputs": []},
            {"id": "load", "engine": "duckdb", "pattern": "acquisition"},
            {"id": "load", "engine": "dbt-snowflake", "repository": "./other"},
        ],
        ids=["python", "empty outputs", "acquisition", "another folder"],
    )
    def test_a_build_that_does_not_say_what_it_writes_does_not_silence_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, other: Dict[str, Any]
    ) -> None:
        contract = self._snowflake(tmp_path, "returns")
        contract["builds"].append(other)
        refuse_old_project(contract, contract["builds"][0], tmp_path, snowflake._not_asked)
        assert caplog.text.count(_UNNAMED) == 1

    @pytest.mark.parametrize(
        "why", ["not filled in", "no policy", "files show it", "named", "another build's"]
    )
    def test_nothing_is_said_without_a_doubt(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, why: str
    ) -> None:
        contract = self._snowflake(tmp_path, *(() if why == "not filled in" else ("returns",)))
        returns = contract["exposes"][1]
        listed = [snowflake._listed("returns", "SHELF_DB.ARCHIVE.RETURN_EVENTS")]
        if why == "no policy":
            del returns["policy"]
        elif why == "files show it":
            returns["binding"]["location"]["schema"] = "LENDING"
        elif why == "named":
            contract["builds"][0]["outputs"].append("returns")
        elif why == "another build's":
            other = snowflake._build("returns_model", ["returns"])
            contract["builds"].append({**other, "repository": "./returns"})
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)
        assert _UNNAMED not in caplog.text

    def test_a_named_expose_like_a_version_of_it_is_not_taken_for_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        contract = self._snowflake(tmp_path)
        contract["exposes"][0]["exposeId"] = "returns_v2"
        contract["builds"][0]["outputs"] = ["returns_v2"]
        snowflake._put(tmp_path, "models/marts/returns_v2.sql", snowflake.FILLED)
        listed = [snowflake._listed("returns_v2", "SHELF_DB.LENDING.LOAN_EVENTS")]
        refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)
        assert _UNNAMED not in caplog.text

    def test_a_malformed_one_does_not_keep_the_run_from_being_stopped(self, tmp_path: Path) -> None:
        contract = bigquery._contract()
        _filled(tmp_path, contract, "loans")
        other = {**copy.deepcopy(contract["exposes"][0]), "exposeId": "members"}
        other["binding"]["location"] = "lending.members"
        contract["exposes"].append(other)
        contract["builds"][0]["outputs"] = ["loans"]
        listed = [snowflake._listed("loans", "`library-prod`.`lending`.`copy`")]
        with pytest.raises(UntiedModelError, match="without them"):
            refuse_old_project(contract, contract["builds"][0], tmp_path, lambda: listed)

    def test_on_databricks_and_bigquery(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        contract = databricks._contract(
            databricks._expose("loans", "loans"),
            databricks._expose("members", "members", authz=databricks.FILTER),
        )
        _filled(tmp_path / "one", contract, "loans", "members")
        contract["builds"][0]["outputs"] = ["loans"]
        refuse_old_project(contract, contract["builds"][0], tmp_path / "one", snowflake._not_asked)
        assert "exposes[members], the Databricks table library.lending.members" in caplog.text

        contract = bigquery._contract()
        _filled(tmp_path / "two", contract, "loans")
        contract["exposes"].append({"exposeId": "notes", "kind": "file"})
        contract["builds"][0]["outputs"] = ["notes"]
        refuse_old_project(contract, contract["builds"][0], tmp_path / "two", snowflake._not_asked)
        assert "the BigQuery table library-prod.lending.loans_curated" in caplog.text
        assert caplog.text.count(_UNNAMED) == 2
