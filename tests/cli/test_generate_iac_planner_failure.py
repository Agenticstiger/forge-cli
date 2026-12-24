# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An AWS planner that fails on the contract stops the command.

``fluid generate iac`` and ``fluid apply`` refuse, from the AWS planner's actions, what the
OpenTofu engine does not create. With no actions there was nothing to refuse: a bucket
written as a list stopped the planner, the module was written without the declared view,
and the command exited 0.
"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import sys
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import generate_iac, main
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.governance_validation import aws_plan_errors, validate_governance
from fluid_build.iac.provider_match import binds_cloud, first_bound_cloud
from fluid_build.providers._plan_validation import (
    PlannerFailedError,
    PlannerUnavailableError,
    PlanValidationError,
)

pytestmark = pytest.mark.unit

LOG = logging.getLogger("t")


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def _expose(expose_id: str = "loans", **binding: Any) -> Dict[str, Any]:
    location = {
        "bucket": "library-shelves",
        "path": f"{expose_id}/",
        "database": "library",
        "table": expose_id,
        "region": "us-east-1",
    }
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": "aws", "format": "parquet", "location": location, **binding},
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": list(exposes) or [_expose()],
    }


def _with_a_list_for_a_bucket() -> Dict[str, Any]:
    """A view apply refuses, beside a bucket the planner cannot read."""
    view = _expose("overdue", query="SELECT loan_id FROM loans")
    view["kind"] = "view"
    table = _expose()
    table["binding"]["location"]["bucket"] = ["library-shelves"]
    return _contract(table, view)


def _generate(contract: Dict[str, Any], tmp_path: Path) -> int:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    args = argparse.Namespace(
        contract=str(path), provider="auto", out=str(tmp_path / "out"), env=None
    )
    return generate_iac.run(args, LOG)


def _planner_that_raises(monkeypatch: pytest.MonkeyPatch, exc: Exception) -> None:
    class Native:
        def plan(self, contract: Any) -> list:
            raise exc

    monkeypatch.setattr("fluid_build.cli._common.build_provider", lambda *a, **k: Native())


class TestGenerateIac:
    def test_a_contract_the_planner_cannot_read_writes_no_module(self, tmp_path):
        with pytest.raises(CLIError) as stopped:
            _generate(_with_a_list_for_a_bucket(), tmp_path)
        assert stopped.value.exit_code == 1
        # The schema names the field; the planner, which never runs, only its error's class.
        assert stopped.value.event == "generate_iac_contract_invalid"
        errors = stopped.value.context["errors"]
        assert any(e.startswith("exposes[0].binding.location.bucket: ") for e in errors)
        assert not (tmp_path / "out" / "main.tf.json").exists()
        with pytest.raises(PlannerFailedError) as failed:
            generate_iac.native_actions(_with_a_list_for_a_bucket(), LOG, offline=True)
        text = str(failed.value)
        assert "silver.library.loans_v1 could not be planned for AWS (TypeError)" in text
        assert "fluid validate" in text

    def test_a_contract_the_planner_reads_still_gets_its_module(self, tmp_path):
        assert _generate(_contract(), tmp_path) == 0
        assert (tmp_path / "out" / "main.tf.json").exists()

    def test_a_contract_with_no_id_is_told_to_add_one(self, tmp_path):
        contract = _contract()
        del contract["id"]
        with pytest.raises(CLIError) as stopped:
            _generate(contract, tmp_path)
        assert stopped.value.context["errors"] == ["root: 'id' is a required property"]
        with pytest.raises(PlannerFailedError, match="Add an `id` to the contract"):
            generate_iac.native_actions(contract, LOG, offline=True)

    def test_the_planners_text_is_not_repeated(self, monkeypatch, tmp_path, capsys):
        """A planner's exception can quote a contract value, a secret among them."""
        value = "AKIA" + "Q" * 16

        def broken(*args: Any, **kwargs: Any) -> list:
            raise ValueError(f"cannot read {value} of shelf-seventeen")

        monkeypatch.setattr("fluid_build.providers.aws.provider.plan_actions", broken)
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(), sort_keys=False), encoding="utf-8")
        assert main(["generate", "iac", str(path), "--out", str(tmp_path / "out")]) == 1
        shown = capsys.readouterr()
        assert value not in shown.out + shown.err
        with pytest.raises(PlannerFailedError) as stopped:
            generate_iac.native_actions(_contract(), LOG, offline=True)
        assert value not in str(stopped.value) and "shelf-seventeen" not in str(stopped.value)

    def test_an_unknown_iceberg_catalog_keeps_the_emitters_own_refusal(self, tmp_path):
        expose = _expose(format="iceberg")
        expose["binding"]["location"]["catalog"] = "glu"
        with pytest.raises(CLIError) as stopped:
            _generate(_contract(expose), tmp_path)
        assert stopped.value.event == "unsupported_binding"
        assert stopped.value.context["kind"] == "unknown-iceberg-catalog"


class TestNativeActions:
    @pytest.mark.parametrize(
        "exc", [KeyError("path"), RuntimeError("no credentials"), ImportError("no module")]
    )
    def test_any_planner_error_stops_an_aws_contract(self, monkeypatch, exc):
        _planner_that_raises(monkeypatch, exc)
        with pytest.raises(PlannerFailedError, match=type(exc).__name__) as stopped:
            generate_iac.native_actions(_contract(), LOG, offline=True)
        assert stopped.value.__cause__ is exc

    def test_only_a_missing_account_is_the_planner_being_unavailable(self, monkeypatch):
        from fluid_build.providers.aws.provider import AwsProvider

        monkeypatch.delenv("AWS_ACCOUNT_ID")
        monkeypatch.setattr(
            "fluid_build.providers.aws.util.config.resolve_account_and_region",
            lambda account_id=None, region=None: (None, "us-east-1"),
        )
        with pytest.raises(PlannerUnavailableError, match="native AWS plan skipped"):
            AwsProvider(region="us-east-1", logger=LOG).plan(_contract())

    def test_apply_stops_the_same_way(self, monkeypatch):
        _planner_that_raises(monkeypatch, KeyError("path"))
        with pytest.raises(PlannerFailedError):
            emit_module(object(), _contract(), None, LOG)

    def test_an_expose_without_a_binding_does_not_hide_the_aws_one(self):
        contract = _contract({"exposeId": "empty", "binding": None}, _expose())
        with pytest.raises(PlannerFailedError):
            generate_iac.native_actions(contract, LOG, offline=True)

    @pytest.mark.parametrize("platform", [["aws"], {"a": 1}, 5, True])
    def test_a_platform_that_is_not_text_does_not_hide_the_aws_one(self, platform):
        contract = _contract(_expose("odd", platform=platform), _expose())
        with pytest.raises(PlannerFailedError):
            generate_iac.native_actions(contract, LOG, offline=True)

    def test_an_account_that_did_not_resolve_is_still_best_effort(self, monkeypatch):
        _planner_that_raises(monkeypatch, PlannerUnavailableError("no account"))
        assert generate_iac.native_actions(_contract(), LOG) == []

    @pytest.mark.parametrize(
        "exc", [ImportError("no module"), CLIError(2, "provider_blocked_by_policy", {})]
    )
    def test_a_provider_that_is_not_there_is_still_best_effort(self, monkeypatch, exc):
        def build(*args: Any, **kwargs: Any) -> Any:
            raise exc

        monkeypatch.setattr("fluid_build.cli._common.build_provider", build)
        assert generate_iac.native_actions(_contract(), LOG) == []

    @pytest.mark.parametrize("location", [{"project": "library"}, None], ids=["read", "unread"])
    def test_with_another_cloud_first_aws_plans_only_when_asked_for(self, monkeypatch, location):
        _planner_that_raises(monkeypatch, KeyError("path"))
        contract = _contract(_expose(platform="gcp", location=location), _expose("fines"))
        assert generate_iac.native_actions(contract, LOG, target="kafka") == []
        with pytest.raises(PlannerFailedError, match="could not be planned for AWS"):
            generate_iac.native_actions(contract, LOG, target="aws")

    @pytest.mark.parametrize("platform", ["glue", "athena", "s3", "Glue", "redshift"])
    def test_an_aws_service_as_the_platform_is_planned_as_aws(self, monkeypatch, platform):
        """The emitter reads each as AWS, so the planner and its refusals must too."""
        asked = []

        class Native:
            def plan(self, contract: Any) -> list:
                return []

        monkeypatch.setattr(
            "fluid_build.cli._common.build_provider",
            lambda name, *a: asked.append(name) or Native(),
        )
        generate_iac.native_actions(_contract(_expose(platform=platform)), LOG, offline=True)
        assert asked == ["aws"]

    def test_a_sovereignty_refusal_holds_for_an_aws_service_as_the_platform(self):
        contract = _contract(_expose(platform="glue"))
        contract["sovereignty"] = {
            "jurisdiction": "EU",
            "allowedRegions": ["eu-west-1"],
            "enforcementMode": "strict",
        }
        with pytest.raises(Exception) as refused:
            generate_iac.native_actions(contract, LOG, offline=True)
        assert generate_iac._is_sovereignty_refusal(refused.value)


class TestAContractTheSchemaAccepts:
    """``orchestration.tasks`` is open in the schema, so its shapes reach the planner."""

    @staticmethod
    def _with_tasks(*tasks: Any) -> Dict[str, Any]:
        return {**_contract(), "orchestration": {"engine": "dagster", "tasks": list(tasks)}}

    def test_tasks_that_are_names_alone_plan_nothing_and_still_generate(self, tmp_path):
        contract = self._with_tasks("load", "publish")
        assert _generate(contract, tmp_path) == 0
        assert aws_plan_errors(contract) == []

    @pytest.mark.parametrize("nest", [lambda t: {"load": t}, lambda t: [[t]]], ids=["map", "list"])
    def test_a_task_in_another_shape_is_refused_not_left_out(self, tmp_path, nest):
        task = {"taskId": "t", "type": "provider_action", "action": "aws.glue.ensure_job"}
        contract = {**_contract(), "orchestration": {"engine": "dagster", "tasks": nest(task)}}
        with pytest.raises(CLIError) as stopped:
            _generate(contract, tmp_path)
        assert "orchestration.tasks" in stopped.value.context["error"]
        assert not (tmp_path / "out" / "main.tf.json").exists()

    def _unplannable(self) -> Dict[str, Any]:
        bucket = {"bucket": 20261222}
        return self._with_tasks(
            {
                "taskId": "t",
                "type": "provider_action",
                "action": "aws.s3.ensure_bucket",
                "params": bucket,
            }
        )

    def test_validate_reports_what_generate_iac_stops_on(self, tmp_path, capsys):
        with pytest.raises(CLIError, match="generate_iac_failed"):
            _generate(self._unplannable(), tmp_path)
        assert main(["validate", str(tmp_path / "contract.fluid.yaml"), "--format", "json"]) == 1
        assert "The AWS plan check stopped with TypeError" in capsys.readouterr().out

    def test_fluid_plan_refuses_it_and_writes_no_plan(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(self._unplannable(), sort_keys=False), encoding="utf-8")
        out = tmp_path / "plan.json"
        assert main(["plan", str(path), "--out", str(out)]) != 0
        assert "could not be planned for AWS" in " ".join(capsys.readouterr().out.split())
        assert not out.exists()


class TestAnotherCloudAskedFor:
    """AWS comes first and cannot be planned; ``--provider gcp`` gets GCP's own answer, on
    each command that builds a module."""

    @staticmethod
    def _contract() -> Dict[str, Any]:
        location = {"project": "library-prod", "dataset": "library", "table": "fines"}
        location["region"] = "europe-west1"
        fines = _expose("fines", platform="gcp", format="bigquery_table", location=location)
        contract = TestAContractTheSchemaAccepts()._unplannable()
        contract["exposes"].append(fines)
        return contract

    def _run(self, tmp_path: Path, monkeypatch: Any, *argv: str) -> int:
        monkeypatch.chdir(tmp_path)
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(self._contract(), sort_keys=False), encoding="utf-8")
        return main([argv[0], *argv[1:-2], str(path), *argv[-2:]])

    @pytest.mark.parametrize(("cloud", "code"), [("gcp", 0), ("aws", 1)])
    def test_generate_iac(self, tmp_path, monkeypatch, cloud, code):
        out = tmp_path / "out"
        argv = ("generate", "iac", "--provider", cloud, "--out", str(out))
        assert self._run(tmp_path, monkeypatch, *argv) == code
        assert (out / "main.tf.json").exists() is (code == 0)
        if code == 0:
            module = json.loads((out / "main.tf.json").read_text(encoding="utf-8"))
            assert all(kind.startswith(("google_", "terraform_")) for kind in module["resource"])

    @pytest.mark.parametrize(("cloud", "written"), [("gcp", True), ("aws", False)])
    def test_plan(self, tmp_path, monkeypatch, cloud, written):
        out = tmp_path / "plan.json"
        code = self._run(tmp_path, monkeypatch, "plan", "--provider", cloud, "--out", str(out))
        assert (code == 0) is written
        assert out.exists() is written

    @pytest.mark.parametrize("command", [("generate", "iac"), ("plan",)], ids=" ".join)
    def test_the_command_line_takes_the_name_as_listed_only(self, tmp_path, monkeypatch, command):
        out = tmp_path / "out"
        assert self._run(tmp_path, monkeypatch, *command, "--provider", "AWS", "--out", str(out))
        assert not out.exists()

    @pytest.mark.parametrize("cloud", ["aws", "AWS"])
    def test_a_caller_may_write_the_name_in_any_case(self, tmp_path, monkeypatch, cloud):
        """The plugin is found whatever the case, so the planner's failure stops both. No
        expose names a cloud here: ``--provider`` picks the plugin, the environment the planner.
        """
        monkeypatch.setenv("FLUID_PROVIDER", "aws")
        # The schema refuses such a contract first; this is what lies behind it.
        monkeypatch.setattr(
            "fluid_build.cli.plan._gate_contract_for_plan_or_apply", lambda *_a, **_k: None
        )
        contract = TestAContractTheSchemaAccepts()._unplannable()
        contract["exposes"][0]["binding"] = {"location": {"path": "loans/"}}
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        out = tmp_path / "out"
        args = argparse.Namespace(contract=str(path), provider=cloud, out=str(out), env=None)
        with pytest.raises(CLIError, match="generate_iac_failed") as stopped:
            generate_iac.run(args, LOG)
        assert "could not be planned for AWS" in stopped.value.context["error"]
        assert not out.exists()

    @pytest.mark.parametrize("tasks", ["load", [None]], ids=["one-name", "empty-entry"])
    def test_a_refused_task_is_refused_for_every_cloud(self, tasks):
        contract = {**self._contract(), "orchestration": {"engine": "dagster", "tasks": tasks}}
        for cloud in ("gcp", "aws"):
            with pytest.raises(PlanValidationError, match="orchestration.tasks"):
                emit_module(get_iac_plugin(cloud), contract, None, LOG)

    def test_apply(self):
        """``fluid apply`` and ``fluid diff`` build their module with ``emit_module``."""
        module, actions = emit_module(get_iac_plugin("gcp"), self._contract(), None, LOG)
        assert actions and all(action["op"].startswith("bq.") for action in actions)
        assert "google_bigquery_table" in json.loads(module)["resource"]
        with pytest.raises(PlannerFailedError):
            emit_module(get_iac_plugin("aws"), self._contract(), None, LOG)


class TestValidate:
    def _validate(
        self, contract: Dict[str, Any], tmp_path: Path, capsys: Any, *flags: str
    ) -> tuple:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        code = main(["validate", str(path), "--format", "json", *flags])
        return code, json.loads(capsys.readouterr().out)

    def _broken_planner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(*args: Any, **kwargs: Any) -> list:
            raise KeyError("a-value-from-the-contract")

        monkeypatch.setattr("fluid_build.providers.aws.plan.planner.plan_actions", broken)

    def test_a_check_that_did_not_run_is_an_error(self, tmp_path, monkeypatch, capsys):
        assert self._validate(_contract(), tmp_path, capsys)[0] == 0
        self._broken_planner(monkeypatch)
        code, report = self._validate(_contract(), tmp_path, capsys)
        assert code == 1
        (issue,) = [i for i in report["issues"] if i["severity"] == "error"]
        assert issue["code"] == "ERR_CONTRACT_CHECK_FAILED"
        assert "The AWS plan check stopped with KeyError" in issue["message"]
        assert "a-value-from-the-contract" not in json.dumps(report)

    def test_validate_reports_what_apply_would_leave_out(self, tmp_path, monkeypatch, capsys):
        op = "athena.create_view"
        monkeypatch.setattr(
            "fluid_build.iac.governance_validation.aws_plan_errors",
            lambda contract: [f"exposes[loans]: the AWS plan lists {op}"],
        )
        code, report = self._validate(_contract(), tmp_path, capsys)
        assert code == 1
        (issue,) = [i for i in report["issues"] if i["severity"] == "error"]
        assert op in issue["message"] and issue["pointer"] == "/exposes/0"

    def test_what_is_outside_the_contract_never_fails_it(self, tmp_path, monkeypatch, capsys):
        """No boto3, no account, no credentials, no network: a valid contract stays valid."""
        for name in [m for m in sys.modules if m.split(".")[0] in ("boto3", "botocore")]:
            monkeypatch.delitem(sys.modules, name)
        monkeypatch.setitem(sys.modules, "boto3", None)
        monkeypatch.setitem(sys.modules, "botocore", None)
        for name in ("AWS_ACCOUNT_ID", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_REGION"):
            monkeypatch.delenv(name, raising=False)

        def no_network(*args: Any, **kwargs: Any) -> Any:
            raise OSError("the network was used")

        monkeypatch.setattr(socket, "getaddrinfo", no_network)
        monkeypatch.setattr(socket.socket, "connect", no_network)
        assert aws_plan_errors(_contract()) == []
        code, report = self._validate(_contract(), tmp_path, capsys)
        assert code == 0
        assert [i for i in report.get("issues", []) if i["severity"] == "error"] == []

    def test_a_sovereignty_refusal_does_not_hide_a_check_that_did_not_run(self, monkeypatch):
        def broken(*args: Any, **kwargs: Any) -> list:
            raise KeyError("params")

        monkeypatch.setattr("fluid_build.providers.aws.provider.plan_actions", broken)
        policy = {"jurisdiction": "EU", "allowedRegions": ["eu-west-1"]}
        with pytest.raises(KeyError):
            aws_plan_errors({**_contract(), "sovereignty": policy})

    def test_schema_errors_are_the_fix_when_there_are_any(self, tmp_path, capsys):
        code, report = self._validate(_with_a_list_for_a_bucket(), tmp_path, capsys)
        assert code == 1
        assert "plan check stopped" not in json.dumps(report)

    def test_the_governance_findings_stand_beside_it(self, monkeypatch):
        self._broken_planner(monkeypatch)
        validate_governance(_contract())
        with pytest.raises(KeyError):
            aws_plan_errors(_contract())

    def test_an_unknown_iceberg_catalog_is_left_to_the_iceberg_check(self):
        expose = _expose(format="iceberg")
        expose["binding"]["location"]["catalog"] = "glu"
        assert aws_plan_errors(_contract(expose)) == []


@pytest.mark.parametrize(
    "exposes", [None, "aws", {"a": 1}, 3, [None], [{"binding": ["aws"]}], [{"binding": {}}]]
)
def test_binds_cloud_reads_any_shape(exposes):
    assert binds_cloud({"exposes": exposes}, "aws") is False


def test_first_bound_cloud_is_the_one_that_would_have_planned():
    gcp, aws = {"binding": {"platform": "gcp"}}, {"binding": {"platform": "glue"}}
    assert first_bound_cloud({"exposes": [None, {"binding": None}, aws, gcp]}) == "aws"
    assert first_bound_cloud({"exposes": [{"binding": {}}, gcp, aws]}) == "gcp"
    assert first_bound_cloud({"exposes": "aws"}) == ""
