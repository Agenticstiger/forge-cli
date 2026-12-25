# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The AWS resources a planner action declares, applied with real OpenTofu against moto: a
Lambda function with inline code, a Step Functions state machine, an EventBridge schedule and
a Glue job.

Each one is created with the action's settings, plans no change right after, and is gone after the
destroy. ``tofu validate`` shows none of the three: what a service gives back beside what forge
wrote (a default, an order, a hash of the code) shows only in a second plan. moto runs none of
them; ``test_iac_aws_localstack_e2e.py`` creates them on LocalStack every week.

Skipped unless ``tofu`` is on PATH and moto's ``server`` extra is installed;
``iac-tests.yml`` Stage 1 installs both and fails if this file only skipped.
"""

from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple
from unittest import mock

import pytest

from fluid_build.iac import build_module, get_iac_plugin, runner
from tests.iac.conftest import (
    eventbridge_schedule_action,
    glue_job_action,
    lambda_inline_action,
    sfn_state_machine_action,
)
from tests.iac.test_iac_lakeformation_tags_moto import (  # noqa: F401 - two are fixtures
    REGION,
    _have_moto_server,
    _provider_override,
    moto_endpoint,
    tofu_env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.aws,
    pytest.mark.provider,
    pytest.mark.skipif(
        runner.tofu_path() is None or not _have_moto_server(),
        reason="needs `tofu` on PATH + moto server extra (pip install 'moto[server]')",
    ),
]

ACCOUNT = "123456789012"  # moto's own: it looks a Lambda function's role up in its account
_CONTRACT = {"id": "garden.jobs", "name": "Garden jobs", "exposes": []}
_SERVICES = ("sts", "iam", "s3", "glue", "lambda", "stepfunctions", "scheduler")


def _role_arn(kind: str) -> str:
    return f"arn:aws:iam::{ACCOUNT}:role/garden-{kind}"


@pytest.fixture(autouse=True)
def _answers_what_the_provider_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two Step Functions calls moto has not, and which the provider repeats for minutes: at each
    plan, whether the definition is valid, and after each read, which versions were published.
    forge publishes none."""
    from moto.core.responses import ActionResult
    from moto.stepfunctions.responses import StepFunctionResponse

    answers = {
        "validate_state_machine_definition": {"result": "OK", "diagnostics": []},
        "list_state_machine_versions": {"stateMachineVersions": []},
    }
    for name, answer in answers.items():
        monkeypatch.setattr(
            StepFunctionResponse,
            name,
            lambda _self, answer=answer: ActionResult(answer),
            raising=False,
        )


@pytest.fixture(autouse=True)
def _names_no_execution_class(monkeypatch: pytest.MonkeyPatch) -> None:
    """moto says ``STANDARD`` for a Glue job that names no execution class. AWS says nothing: the
    provider's acceptance tests, which are written for AWS, expect an empty one."""
    from moto.glue.models import FakeJob

    made, takes = FakeJob.__init__, inspect.signature(FakeJob.__init__)

    def make(self: Any, *args: Any, **kwargs: Any) -> None:
        made(self, *args, **kwargs)
        self.execution_class = takes.bind(self, *args, **kwargs).arguments["execution_class"]

    monkeypatch.setattr(FakeJob, "__init__", make)


class Planned(NamedTuple):
    """One action, the resource it becomes, and how AWS is asked for it."""

    action: Dict[str, Any]
    kind: str
    service: str
    names: Callable[[Any], List[str]]
    holds: Callable[[Any], None]


def _lambda_holds(client: Any) -> None:
    function = client.get_function(FunctionName="garden-water")["Configuration"]
    assert (function["Runtime"], function["Handler"]) == ("python3.11", "index.handler")
    assert (function["Timeout"], function["MemorySize"]) == (30, 128)
    assert function["Environment"]["Variables"] == {"FLUID_TEST": "1"}
    assert function["CodeSize"] > 0


def _state_machine_holds(client: Any) -> None:
    (machine,) = client.list_state_machines()["stateMachines"]
    found = client.describe_state_machine(stateMachineArn=machine["stateMachineArn"])
    assert found["type"] == "STANDARD"
    assert json.loads(found["definition"])["StartAt"] == "Done"


def _schedule_holds(client: Any) -> None:
    schedule = client.get_schedule(Name="garden-hourly")
    assert (schedule["ScheduleExpression"], schedule["State"]) == ("rate(1 hour)", "ENABLED")
    assert schedule["ScheduleExpressionTimezone"] == "UTC"
    assert schedule["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert schedule["Target"]["Arn"].endswith(":function:fluid-target")
    assert json.loads(schedule["Target"]["Input"]) == {"x": 1}


def _glue_job_holds(client: Any) -> None:
    job = client.get_job(JobName="garden-etl")["Job"]
    assert job["Command"]["Name"] == "glueetl"
    assert job["Command"]["ScriptLocation"] == "s3://fluid-mesh-scripts/etl.py"
    assert (job["GlueVersion"], job["WorkerType"], job["NumberOfWorkers"]) == ("4.0", "G.1X", 2)
    assert job["DefaultArguments"]["--enable-metrics"] == "true"
    assert (job["Role"], job["Timeout"]) == (_role_arn("etl"), 60)


PLANNED = {
    "lambda": Planned(
        lambda_inline_action("garden-water", role=_role_arn("lambda")),
        "aws_lambda_function",
        "lambda",
        lambda client: [each["FunctionName"] for each in client.list_functions()["Functions"]],
        _lambda_holds,
    ),
    "step-functions": Planned(
        sfn_state_machine_action("garden-steps", role=_role_arn("steps")),
        "aws_sfn_state_machine",
        "stepfunctions",
        lambda client: [each["name"] for each in client.list_state_machines()["stateMachines"]],
        _state_machine_holds,
    ),
    "schedule": Planned(
        eventbridge_schedule_action("garden-hourly", role=_role_arn("schedule")),
        "aws_scheduler_schedule",
        "scheduler",
        lambda client: [each["Name"] for each in client.list_schedules()["Schedules"]],
        _schedule_holds,
    ),
    "glue-job": Planned(
        glue_job_action("garden-etl", role=_role_arn("etl")),
        "aws_glue_job",
        "glue",
        lambda client: [each["Name"] for each in client.get_jobs()["Jobs"]],
        _glue_job_holds,
    ),
}


def _boto(service: str, endpoint: str) -> Any:
    import boto3

    return boto3.client(
        service,
        endpoint_url=endpoint,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",  # noqa: S106  # pragma: allowlist secret - moto dummy
        region_name=REGION,
    )


def _emit(action: Dict[str, Any], workdir: Path, endpoint: str) -> Dict[str, Any]:
    with mock.patch.dict(os.environ, {"AWS_ENDPOINT_URL": endpoint}):
        text = build_module(get_iac_plugin("aws"), _CONTRACT, actions=[action])
    override = _provider_override(endpoint)
    provider = override["provider"]["aws"]
    provider["endpoints"] = dict.fromkeys(_SERVICES, endpoint)
    # Asked of moto's STS, as of AWS's. The block forge emits for an emulator turns this off, and
    # then the provider asks for a Glue job's tags at an ARN with no account, reads none and
    # plans to write them again at each plan. On AWS forge emits no such block.
    provider["skip_requesting_account_id"] = False
    (workdir / "main.tf.json").write_text(text, encoding="utf-8")
    (workdir / "provider_override.tf.json").write_text(json.dumps(override), encoding="utf-8")
    module: Dict[str, Any] = json.loads(text)
    return module


def _role(action: Dict[str, Any], endpoint: str) -> None:
    """Create the role the action names: the contract names one that exists, and Lambda refuses
    a function whose role does not."""
    arn = action.get("role") or action.get("role_arn") or action["target"]["role_arn"]
    _boto("iam", endpoint).create_role(
        RoleName=arn.rsplit("/", 1)[1], AssumeRolePolicyDocument=json.dumps({"Statement": []})
    )


@pytest.mark.parametrize("planned", PLANNED.values(), ids=PLANNED)
def test_a_planned_resource_is_applied_plans_no_change_and_is_destroyed(
    planned: Planned,
    moto_endpoint: str,  # noqa: F811 - the fixture
    tofu_env: Dict[str, str],  # noqa: F811 - the fixture
    tmp_path: Path,
) -> None:
    workdir, client = str(tmp_path), _boto(planned.service, moto_endpoint)
    _role(planned.action, moto_endpoint)
    module = _emit(planned.action, tmp_path, moto_endpoint)
    assert set(module["resource"]) == {planned.kind}

    init = runner.tofu_init(workdir, env=tofu_env)
    assert init.ok, init.stderr or init.stdout
    plan = runner.tofu_plan(workdir, env=tofu_env)
    assert plan.ok, plan.stderr or plan.stdout
    applied = runner.tofu_apply(workdir, env=tofu_env)
    assert applied.ok, applied.stderr or applied.stdout
    assert runner.change_summary(applied)["add"] == 1
    assert len(planned.names(client)) == 1
    planned.holds(client)

    again = runner.tofu_plan(workdir, env=tofu_env)
    assert again.ok, again.stderr or again.stdout
    summary = runner.change_summary(again)
    assert [summary[each] for each in ("add", "change", "remove")] == [0, 0, 0], again.stdout

    destroyed = runner.tofu_destroy(workdir, env=tofu_env)
    assert destroyed.ok, destroyed.stderr or destroyed.stdout
    assert runner.change_summary(destroyed)["remove"] == 1
    assert planned.names(client) == []
