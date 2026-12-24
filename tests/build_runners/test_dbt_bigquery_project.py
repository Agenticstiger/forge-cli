# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt builds in the BigQuery project that OpenTofu creates the tables in."""

from __future__ import annotations

import argparse
import logging
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build._gcp_project import PROJECT_ENV, TOFU_PROJECT_ENV
from fluid_build.build_runners.base import run_builds_from_args
from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt.profiles import DbtProfileError, _build_generated_dbt_profile
from fluid_build.util.env_templates import EnvTemplateError

pytestmark = [pytest.mark.unit]


@pytest.fixture(autouse=True)
def _no_project(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (*PROJECT_ENV, "GCP_PROJECT"):
        monkeypatch.delenv(name, raising=False)


def _contract(*projects: str) -> Dict[str, Any]:
    """An expose on BigQuery for each of ``projects``."""
    return {
        "exposes": [
            {
                "exposeId": f"loans_{index}",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {"project": project, "dataset": "library", "table": "loans"},
                },
            }
            for index, project in enumerate(projects)
        ]
    }


def _project(
    contract: Optional[Dict[str, Any]] = None, outputs: Optional[List[str]] = None, **resources: Any
) -> str:
    runtime = {"platform": "bigquery", "resources": {"dataset": "library", **resources}}
    build: Dict[str, Any] = {"id": "loans", "execution": {"runtime": runtime}, "properties": {}}
    build["outputs"] = outputs or []
    profile = _build_generated_dbt_profile(build, {"profile": "library"}, contract=contract)
    assert profile is not None
    return profile["library"]["outputs"]["dev"]["project"]


@pytest.mark.parametrize(
    ("first", "then"), list(zip(PROJECT_ENV, (*PROJECT_ENV[1:], "GCP_PROJECT"), strict=True))
)
def test_the_order_is_opentofu_s_and_gcp_project_comes_last(monkeypatch, first, then):
    monkeypatch.setenv(then, "library-dev")
    assert _project() == "library-dev"
    monkeypatch.setenv(first, "library-prod")
    assert _project() == "library-prod"


@pytest.mark.parametrize("name", TOFU_PROJECT_ENV)
def test_gcp_project_does_not_hide_what_opentofu_reads(monkeypatch, name):
    monkeypatch.setenv("GCP_PROJECT", "library-dev")
    monkeypatch.setenv(name, "library-prod")
    assert _project() == "library-prod"


def test_the_build_s_own_comes_first(monkeypatch):
    monkeypatch.setenv("GOOGLE_PROJECT", "library-dev")
    assert _project(_contract("library-test"), project="library-prod") == "library-prod"


def test_the_tables_name_it_before_the_environment(monkeypatch):
    monkeypatch.setenv("GOOGLE_PROJECT", "library-dev")
    monkeypatch.setenv("LIBRARY_PROJECT", "library-prod")
    assert _project(_contract("library-prod", "library-prod")) == "library-prod"
    assert _project(_contract("{{ env.LIBRARY_PROJECT }}")) == "library-prod"
    assert _project(_contract("library-prod", "library-test")) == "library-dev"  # in several


def test_a_table_without_a_project_is_in_the_environment_s(monkeypatch):
    """A bucket of the contract that names one does not say where the table is."""
    monkeypatch.setenv("GOOGLE_PROJECT", "library-prod")
    monkeypatch.setenv("GCP_PROJECT", "library-dev")
    contract = _contract("", "library-files")
    contract["exposes"][1]["binding"]["format"] = "gcs_bucket"
    assert _project(contract) == "library-prod"
    assert _project(_contract("", "library-prod")) == "library-prod"


def test_a_binding_whose_variable_is_not_set_is_refused(monkeypatch):
    monkeypatch.setenv("GOOGLE_PROJECT", "library-dev")
    with pytest.raises(EnvTemplateError, match="LIBRARY_PROJECT"):
        _project(_contract("{{ env.LIBRARY_PROJECT }}"))


def test_only_the_tables_of_the_build_count(monkeypatch):
    contract = _contract("library-prod", "library-test")
    assert _project(contract, outputs=["loans_1"]) == "library-test"
    with pytest.raises(DbtProfileError, match=r"several projects \(library-prod, library-test\)"):
        _project(contract)


def test_fluid_apply_hands_over_the_contract(tmp_path, monkeypatch):
    seen: Dict[str, Any] = {}

    def profiles_dir(*_args: Any, run: Any, **_kwargs: Any) -> Any:
        seen["project"] = run.contract["exposes"][0]["binding"]["location"]["project"]
        raise DbtProfileError(what="stop", why="here", fix="", doc="")

    monkeypatch.setattr(runner, "resolve_dbt_profiles_dir", profiles_dir)
    (tmp_path / "dbt_project.yml").write_text("name: library\nprofile: library\n")
    runtime = {"platform": "bigquery", "resources": {}}
    build = {
        "id": "loans",
        "engine": "dbt-bigquery",
        "repository": "./",
        "execution": {"runtime": runtime, "trigger": {"type": "manual"}},
    }
    contract = {"id": "library", "builds": [build], **_contract("library-prod")}
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path),
        build_id=None,
        dry_run=False,
        delay=0,
        no_output=True,
        fail_fast=False,
        env=None,
        sample_rows=None,
    )
    assert run_builds_from_args(args, logging.getLogger("test.dbt_project")) != 0
    assert seen == {"project": "library-prod"}


def test_without_one_the_profile_is_refused():
    with pytest.raises(DbtProfileError) as stopped:
        _project()
    said = str(stopped.value)
    assert "build 'loans': nothing names the BigQuery project" in said
    assert "GOOGLE_PROJECT" in str(stopped.value.fix) and "GCP_PROJECT" in str(stopped.value.fix)
