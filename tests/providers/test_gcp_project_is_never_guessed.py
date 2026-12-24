# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Google Cloud project comes from the command, the contract or the environment, never from
the credentials. ``google.auth`` is a stand-in here whose credentials belong to a project of
their own; no test reaches a network."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build._gcp_project import PROJECT_ENV, TOFU_PROJECT_ENV, project_of_the_exposes
from fluid_build.providers._plan_validation import PlannerUnavailableError

pytestmark = [pytest.mark.unit, pytest.mark.provider]

LOG = logging.getLogger("test.gcp_project")
OF_THE_CREDENTIALS = "somebodys-own-project"


@pytest.fixture(autouse=True)
def looked_up(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """No setting names a project; the credentials have one. Holds each look at them."""
    for name in (*PROJECT_ENV, "FLUID_PROVIDER", "FLUID_REGION", "GOOGLE_CLOUD_REGION"):
        monkeypatch.delenv(name, raising=False)
    seen: List[str] = []
    google, auth = ModuleType("google"), ModuleType("google.auth")
    google.__path__ = []  # type: ignore[attr-defined]
    google.auth = auth  # type: ignore[attr-defined]

    def default(*_args: Any, **_kwargs: Any) -> tuple:
        seen.append("default")
        return object(), OF_THE_CREDENTIALS

    auth.default = default  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.auth", auth)
    transport = ModuleType("google.auth.transport")
    requests = ModuleType("google.auth.transport.requests")
    auth.__path__, transport.__path__ = [], []  # type: ignore[attr-defined]
    requests.Request = object  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google.auth.transport", transport)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", requests)
    return seen


#: A Cloud Run service on a schedule: what the planner adds, in the project it is given.
_RUN = {
    "execution": {
        "trigger": {
            "type": "schedule",
            "cron": "0 6 * * *",
            "properties": {"image": "europe-west1-docker.pkg.dev/library/run/loans:1"},
        }
    }
}


def _expose(name: str, project: Optional[str], platform: str = "gcp") -> Dict[str, Any]:
    location = {"dataset": "library", "table": name, "region": "europe-west1"}
    if project:
        location["project"] = project
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": platform, "format": "bigquery_table", "location": location},
        "contract": {"schema": [{"name": "id", "type": "STRING"}]},
    }


def _contract(*exposes: Dict[str, Any], **more: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "silver.library.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": list(exposes),
        **more,
    }


class TestWhatNamesTheProject:
    def test_the_credentials_do_not(self, looked_up):
        from fluid_build.providers.gcp.util.config import resolve_project_and_region

        with pytest.raises(ValueError, match="The project of your credentials is not used"):
            resolve_project_and_region(None, None)
        assert looked_up == []

    @pytest.mark.parametrize("name", PROJECT_ENV)
    def test_each_variable_does(self, monkeypatch, name):
        from fluid_build.providers.gcp.util.config import resolve_project_and_region

        monkeypatch.setenv(name, "library-prod")
        assert resolve_project_and_region(None, None) == ("library-prod", "us-central1")
        assert resolve_project_and_region("library-test", "europe-west1") == (
            "library-test",
            "europe-west1",
        )

    def test_the_order_is_the_one_of_opentofu_and_then_fluid_project(self, monkeypatch):
        from fluid_build.providers.gcp.util.config import resolve_project_and_region

        for name in PROJECT_ENV:
            monkeypatch.setenv(name, name.lower())
        for name in PROJECT_ENV:
            assert resolve_project_and_region()[0] == name.lower()
            monkeypatch.setenv(name, "")  # empty is not set

        assert PROJECT_ENV == (*TOFU_PROJECT_ENV, "FLUID_PROJECT")

    def test_opentofu_and_the_load_do_not_read_fluid_project(self, monkeypatch):
        from fluid_build.build_runners._bigquery_load import bigquery_load_target
        from fluid_build.iac.target_identity import target_identity

        monkeypatch.setenv("FLUID_PROJECT", "library-prod")
        expose = _expose("loans", None)
        identity, unread = target_identity("gcp", {}, {"FLUID_PROJECT": "library-prod"})
        assert "project" not in identity and "FLUID_PROJECT" not in unread["project"]
        assert not bigquery_load_target(expose["binding"], expose).get("project")

    @pytest.mark.parametrize(
        ("projects", "agreed"),
        [
            (["a-lib", "a-lib"], "a-lib"),
            (["a-lib", None], "a-lib"),
            (["a-lib", "b-lib"], None),
            ([None], None),
            (["{{ env.PROJECT }}"], None),
        ],
    )
    def test_the_exposes_do_when_they_agree(self, projects, agreed):
        exposes = [_expose(f"t{i}", project) for i, project in enumerate(projects)]
        exposes.append(_expose("elsewhere", "c-lib", platform="snowflake"))
        assert project_of_the_exposes(_contract(*exposes)) == agreed

    @pytest.mark.parametrize("exposes", [None, "text", [None, {"binding": "x"}, {}]])
    def test_a_malformed_contract_names_none(self, exposes):
        assert project_of_the_exposes({"exposes": exposes}) is None


class TestACommandWithoutAProject:
    def test_policy_apply_reports_the_bindings(self, tmp_path: Path, capsys, looked_up):
        from fluid_build.cli.policy_apply import run

        binding = {
            "provider": "gcp",
            "resource_type": "bigquery.dataset",
            "dataset": "library",
            "principal": "group:readers@library.example",
            "roles": ["roles/bigquery.dataViewer"],
        }
        path = tmp_path / "bindings.json"
        path.write_text(json.dumps({"bindings": [binding], "warnings": []}), encoding="utf-8")
        args = argparse.Namespace(bindings=str(path), mode="enforce", provider=None, project=None)

        assert run(args, LOG) == 0
        assert "no bindings were applied by this command" in " ".join(
            capsys.readouterr().out.split()
        )
        assert looked_up == []

    def test_the_planner_takes_the_one_the_exposes_name(self, looked_up):
        from fluid_build.providers.gcp.provider import GcpProvider

        actions = GcpProvider(logger=LOG).plan(_contract(_expose("loans", "library-prod"), **_RUN))

        (service,) = [a for a in actions if a["op"] == "run.ensure_service"]
        assert service["project"] == "library-prod"
        assert OF_THE_CREDENTIALS not in json.dumps(actions)
        assert looked_up == []

    def test_the_planner_stops_when_nothing_names_one(self, looked_up):
        from fluid_build.providers.gcp.provider import GcpProvider

        with pytest.raises(PlannerUnavailableError, match="binding.location.project"):
            GcpProvider(logger=LOG).plan(_contract(_expose("loans", None)))
        assert looked_up == []

    @pytest.mark.parametrize("given", ["flag", "variable"])
    def test_a_setting_comes_before_the_exposes(self, monkeypatch, given):
        from fluid_build.providers.gcp.provider import GcpProvider

        if given == "variable":
            monkeypatch.setenv("GOOGLE_PROJECT", "library-test")
        provider = GcpProvider(project="library-test" if given == "flag" else None, logger=LOG)
        actions = provider.plan(_contract(_expose("loans", "library-prod"), **_RUN))

        (service,) = [a for a in actions if a["op"] == "run.ensure_service"]
        assert service["project"] == "library-test"

    def test_diff_stops_when_nothing_names_one(self, tmp_path: Path, capsys, looked_up):
        from fluid_build.cli import main

        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(_expose("loans", None))), encoding="utf-8")
        code = main(["diff", str(path), "--state", str(tmp_path / "none.json")])

        shown = " ".join(str(part) for part in capsys.readouterr())
        assert code != 0 and "GCP project is not set" in " ".join(shown.split()), shown
        assert looked_up == []

    def test_validate_plans_with_a_placeholder(self, tmp_path: Path, capsys, looked_up):
        from fluid_build.cli import main

        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(_expose("loans", None))), encoding="utf-8")

        assert main(["validate", str(path)]) == 0, capsys.readouterr()
        assert looked_up == []

    def test_the_sovereignty_check_of_plan_runs_without_one(self, looked_up):
        from fluid_build.providers.gcp.provider import GcpProvider

        contract = _contract(
            _expose("loans", None),
            sovereignty={"jurisdiction": "US", "enforcementMode": "strict"},
        )
        found = GcpProvider(logger=LOG).validate_sovereignty(contract)
        assert found and any("europe-west1" in line for line in found), found
        assert looked_up == []

    def test_generate_iac_leaves_it_to_opentofu(self, tmp_path: Path, looked_up):
        """The module names no project, and OpenTofu reads its own settings, as before."""
        from fluid_build.cli import generate_iac

        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(_expose("loans", None))), encoding="utf-8")
        args = argparse.Namespace(
            contract=str(path), provider="auto", out=str(tmp_path / "out"), env=None,
            validate=False, shadow=False, allow_empty=False,
        )  # fmt: skip

        assert generate_iac.run(args, LOG) == 0
        module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
        (table,) = module["resource"]["google_bigquery_table"].values()
        assert "project" not in table
        assert OF_THE_CREDENTIALS not in json.dumps(module)
        assert looked_up == []

    @pytest.mark.parametrize(("target", "said"), [("gcp", True), (None, True), ("aws", False)])
    def test_a_trigger_that_is_left_out_is_said(self, caplog, looked_up, target, said):
        from fluid_build.cli.generate_iac import native_actions

        contract = _contract(_expose("loans", None), **_RUN)
        with caplog.at_level(logging.WARNING, logger=LOG.name):
            assert native_actions(contract, LOG, offline=True, target=target) == []
            assert native_actions(_contract(_expose("loans", None)), LOG, target="gcp") == []
        warned = [r.getMessage() for r in caplog.records if "execution.trigger" in r.getMessage()]
        assert len(warned) == (1 if said else 0), warned
        assert all("GCP project is not set" in message for message in warned)
        assert looked_up == []

    def test_an_import_reads_the_variables_of_opentofu(self, monkeypatch):
        from fluid_build.iac import get_iac_plugin

        monkeypatch.setenv("GCLOUD_PROJECT", "library-prod")
        monkeypatch.setenv("CLOUDSDK_CORE_PROJECT", "library-test")
        blocks = get_iac_plugin("gcp").discover_imports(_contract(_expose("loans", None)))
        assert blocks and all("library-prod" in block.id for block in blocks), blocks

    @pytest.mark.parametrize("engine", ["airflow", "dagster", "prefect"])
    def test_an_exported_pipeline_runs_in_the_exposes_project(self, tmp_path, looked_up, engine):
        from fluid_build.providers.gcp.provider import GcpProvider

        task = {
            "taskId": "make",
            "type": "provider_action",
            "action": "gcp.pubsub.create_topic",
            "params": {"topic": "loans"},
        }
        contract = _contract(
            _expose("loans", "library-prod"),
            orchestration={"engine": engine, "schedule": "0 6 * * *", "tasks": [task]},
        )
        written = GcpProvider(logger=LOG).export(contract, engine=engine, output_dir=str(tmp_path))
        code = Path(written).read_text(encoding="utf-8")
        assert "library-prod" in code and OF_THE_CREDENTIALS not in code

        contract["exposes"] = [_expose("loans", None)]
        with pytest.raises(PlannerUnavailableError):
            GcpProvider(logger=LOG).export(contract, engine=engine, output_dir=str(tmp_path))
        assert looked_up == []

    def test_generate_schedule_does_not_write_the_one_of_the_credentials(self, looked_up):
        from fluid_build.schedulers.airflow._config import resolve_provider_config

        config = resolve_provider_config("gcp", _contract(_expose("loans", None)))
        assert not config.get("project") and config["region"] == "us-central1"
        config = resolve_provider_config("gcp", _contract(_expose("loans", "library-prod")))
        assert config["project"] == "library-prod"
        assert looked_up == []

    def test_the_auth_report_says_that_none_is_set(self, monkeypatch):
        """It still shows the project of the credentials, as theirs."""
        from fluid_build.providers.gcp.util import auth

        monkeypatch.setattr(auth, "_check_gcloud_available", lambda: False)
        monkeypatch.setattr(auth, "_is_workload_identity", lambda: False)
        report = auth.get_auth_report(None, None)

        assert "resolved_project" not in report
        assert report["adc_project"] == OF_THE_CREDENTIALS
        assert "not specified" in report["config_error"]
        assert set(PROJECT_ENV) <= set(report["environment"])
