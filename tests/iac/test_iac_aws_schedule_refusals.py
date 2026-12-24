# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An AWS contract that asks AWS to run the product on a schedule or event is refused.

Forge deploys nothing on AWS that runs a product's builds, so a schedule or trigger aimed at
AWS used to deploy a Lambda that only logged, under roles nothing created. Now the planner
refuses it, in the one place ``fluid plan``, ``fluid generate iac`` and ``fluid apply``
all read, and the IaC emitters name a planned op that lacks a field instead of dropping it.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build._errors import AwsScheduleRunsNoBuildError, FluidUserError
from fluid_build.cli import generate_iac
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.cli._common import CLIError
from fluid_build.iac import build_module, get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.providers.aws.plan.schedule import SchedulePlanner
from fluid_build.providers.aws.provider import AwsProvider

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ACCOUNT = "123456789012"
REGION = "us-east-1"
SCHEDULER_RESOURCES = {"aws_lambda_function", "aws_scheduler_schedule", "aws_lambda_permission"}
GOLDEN = Path(__file__).parent / "golden" / "aws_complete_lambda_schedule_ops.json"


def _contract(**orchestration: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "sales.orders_daily",
        "name": "Orders",
        "metadata": {"layer": "Silver", "owner": {"team": "data", "email": "d@example.com"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": "aws",
                    "format": "parquet",
                    "location": {
                        "bucket": "offline-orders",
                        "path": "orders/",
                        "database": "sales",
                        "table": "orders",
                        "region": REGION,
                    },
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
    }
    if orchestration:
        contract["orchestration"] = orchestration
    return contract


_SCHEDULE = "cron(0 6 * * ? *)"
_TRIGGERS = [{"type": "s3", "bucket": "landing", "prefix": "in/"}]


@pytest.fixture(autouse=True)
def _account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)


def _plan(contract: Dict[str, Any]) -> list:
    return SchedulePlanner(ACCOUNT, REGION).plan_schedule_actions(contract)


def _args(contract: Dict[str, Any], tmp_path: Path) -> argparse.Namespace:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return argparse.Namespace(
        contract=str(path), provider="auto", out=str(tmp_path / "out"), env=None
    )


class TestThePlannerRefuses:
    @pytest.mark.parametrize(
        "orchestration",
        [
            {"engine": "none", "schedule": _SCHEDULE},
            {"engine": "", "schedule": _SCHEDULE},
            {"schedule": _SCHEDULE},
            {"engine": None, "schedule": _SCHEDULE},
            {"engine": "step-functions", "schedule": _SCHEDULE},
            {"engine": "step-functions"},
            {"engine": "none", "triggers": _TRIGGERS},
            {"triggers": _TRIGGERS},
            {"engine": "airflow", "schedule": _SCHEDULE, "triggers": _TRIGGERS},
            {"engine": "dagster", "triggers": _TRIGGERS},
            {"engine": "prefect", "triggers": _TRIGGERS},
            {"engine": "kubeflow", "triggers": _TRIGGERS},
            {"engine": "custom", "triggers": _TRIGGERS},
        ],
    )
    def test_the_planner_refuses_with_a_stable_code(self, orchestration):
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan(_contract(**orchestration))
        assert excinfo.value.code == "AwsScheduleRunsNoBuildError"
        assert isinstance(excinfo.value, FluidUserError)

    @pytest.mark.parametrize("engine", [None, "none", "step-functions", "eventbridge"])
    def test_the_text_names_the_field_the_engine_as_written_and_the_fix(self, engine):
        orchestration: Dict[str, Any] = {"schedule": _SCHEDULE, "triggers": _TRIGGERS}
        if engine is not None:
            orchestration["engine"] = engine
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan(_contract(**orchestration))
        error = excinfo.value
        text = " ".join([error.what, error.why, error.fix])
        assert "orchestration.triggers" in text
        assert f"orchestration.engine: {engine or 'unset'}" in text
        assert "fluid generate schedule" in text
        assert "dagster or prefect" in text and "--scheduler airflow" in text
        assert "fluid apply --mode amend-and-build" in text
        assert "forge deploys nothing on AWS that runs a product's builds" in error.what

    def test_the_schedule_field_is_named_when_it_is_the_one_refused(self):
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan(_contract(engine="none", schedule=_SCHEDULE))
        assert "orchestration.schedule" in excinfo.value.what
        assert "orchestration.triggers" not in excinfo.value.what

    def test_step_functions_is_named_as_the_engine(self):
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan(_contract(engine="step-functions"))
        assert "orchestration.engine: step-functions" in excinfo.value.what

    @pytest.mark.parametrize("engine", ["dagster", "prefect", "kubeflow", "custom"])
    def test_an_engine_with_its_own_scheduler_plans_nothing_on_aws(self, engine, caplog):
        with caplog.at_level(logging.INFO):
            assert _plan(_contract(engine=engine, schedule="0 6 * * *")) == []
        lines = [r for r in caplog.records if "no AWS schedule resources planned" in r.getMessage()]
        assert len(lines) == 1 and engine in lines[0].getMessage()

    @pytest.mark.parametrize("engine", ["airflow", "mwaa"])
    def test_airflow_still_plans_the_mwaa_environment(self, engine):
        (action,) = _plan(_contract(engine=engine, schedule="0 6 * * *"))
        assert action["op"] == "mwaa.ensure_environment"

    def test_no_schedule_and_no_triggers_plans_nothing(self):
        assert _plan(_contract(engine="none")) == []


class TestAnEngineValueIsShownAsText:
    """The engine is contract text: its control characters are spelled, never sent to the
    terminal (``fluid generate iac`` reads a contract no schema check has passed)."""

    def test_control_characters_in_the_engine_are_spelled(self) -> None:
        engine = "none\x1b]0;title\x07\x1b[2J"
        planner = SchedulePlanner(account_id="123456789012", region="eu-central-1")

        with pytest.raises(AwsScheduleRunsNoBuildError) as refused:
            planner.plan_schedule_actions(_contract(engine=engine, schedule=_SCHEDULE))

        for shown in (refused.value.render(color=False), str(refused.value)):
            assert "\x1b" not in shown and "\x07" not in shown
        assert "\\x1b" in refused.value.what


class TestEveryEntryPointShowsTheSameRefusal:
    CONTRACT = _contract(engine="none", schedule=_SCHEDULE)
    #: An engine that ``fluid plan``'s own schedule step looks at; the schema has it not.
    STEP_FUNCTIONS = _contract(engine="step-functions", schedule=_SCHEDULE)

    def _message_from_the_provider(self, contract: Any = None) -> AwsScheduleRunsNoBuildError:
        provider = AwsProvider(account_id=ACCOUNT, region=REGION, logger=logging.getLogger("t"))
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            provider.plan(contract or self.CONTRACT)
        return excinfo.value

    def test_fluid_plan(self):
        from fluid_build.cli.plan import _plan_schedule_actions

        expected = self._message_from_the_provider(self.STEP_FUNCTIONS)
        args = argparse.Namespace(project=ACCOUNT, region=REGION)
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan_schedule_actions(self.STEP_FUNCTIONS, args, logging.getLogger("t"))
        assert excinfo.value.as_json() == expected.as_json()

    def test_fluid_generate_iac(self, tmp_path):
        expected = self._message_from_the_provider()
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            generate_iac.run(_args(self.CONTRACT, tmp_path), logging.getLogger("t"))
        assert excinfo.value.as_json() == expected.as_json()
        assert not (tmp_path / "out" / "main.tf.json").exists()

    def test_fluid_apply(self):
        expected = self._message_from_the_provider()
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            emit_module(get_iac_plugin("aws"), self.CONTRACT, None, logging.getLogger("t"))
        assert excinfo.value.as_json() == expected.as_json()

    def test_the_three_messages_are_one_text(self, tmp_path):
        texts = []
        provider = AwsProvider(account_id=ACCOUNT, region=REGION, logger=logging.getLogger("t"))
        for call in (
            lambda: provider.plan(self.CONTRACT),
            lambda: generate_iac.run(_args(self.CONTRACT, tmp_path), logging.getLogger("t")),
            lambda: emit_module(get_iac_plugin("aws"), self.CONTRACT, None, logging.getLogger("t")),
        ):
            with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
                call()
            texts.append(excinfo.value.render(color=False))
        assert len(set(texts)) == 1

    @pytest.mark.parametrize(
        "orchestration",
        [
            {"engine": "none", "schedule": _SCHEDULE},
            {"schedule": _SCHEDULE},
            {"engine": "none", "triggers": _TRIGGERS},
        ],
        ids=["none", "unset", "triggers"],
    )
    def test_generate_iac_and_the_apply_path_refuse_other_shapes(self, orchestration, tmp_path):
        contract = _contract(**orchestration)
        with pytest.raises(AwsScheduleRunsNoBuildError):
            emit_module(get_iac_plugin("aws"), contract, None, logging.getLogger("t"))
        if "engine" in orchestration:
            with pytest.raises(AwsScheduleRunsNoBuildError):
                generate_iac.run(_args(contract, tmp_path), logging.getLogger("t"))
            return
        # The schema asks for an engine, and the command checks it first.
        with pytest.raises(CLIError) as invalid:
            generate_iac.run(_args(contract, tmp_path), logging.getLogger("t"))
        assert "'engine' is a required property" in str(invalid.value.context["errors"])

    @pytest.mark.parametrize("engine", ["step-functions", "stepfunctions"])
    def test_an_engine_the_schema_has_not_is_refused_by_its_field(self, engine, tmp_path):
        with pytest.raises(CLIError) as invalid:
            contract = _contract(engine=engine, schedule=_SCHEDULE)
            generate_iac.run(_args(contract, tmp_path), logging.getLogger("t"))
        assert invalid.value.event == "generate_iac_contract_invalid"
        assert "orchestration.engine" in str(invalid.value.context["errors"])

    def test_fluid_plan_does_not_warn_and_return_nothing(self):
        """The refusal was once caught in cli/plan.py as ``schedule_planner_failed``."""
        from fluid_build.cli.plan import _plan_schedule_actions

        args = argparse.Namespace(project=ACCOUNT, region=REGION)
        with pytest.raises(FluidUserError):
            _plan_schedule_actions(self.STEP_FUNCTIONS, args, logging.getLogger("t"))


class TestAnEngineWithItsOwnSchedulerPlansNoAwsScheduleResources:
    @pytest.mark.parametrize("engine", ["dagster", "prefect", "kubeflow", "custom"])
    def test_generate_iac_emits_no_lambda_schedule_or_permission(self, engine, tmp_path):
        contract = _contract(engine=engine, schedule="0 6 * * *")
        assert generate_iac.run(_args(contract, tmp_path), logging.getLogger("t")) == 0
        module = json.loads((tmp_path / "out" / "main.tf.json").read_text(encoding="utf-8"))
        assert not SCHEDULER_RESOURCES & set(module["resource"])

    def test_airflow_is_still_refused_by_the_emitter(self, tmp_path):
        contract = _contract(engine="airflow", schedule="0 6 * * *")
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(_args(contract, tmp_path), logging.getLogger("t"))
        assert excinfo.value.context["kind"] == "mwaa-environment-not-emitted"


_ARN = "arn:aws:lambda:us-east-1:123456789012:function:fn-x"
_ROLE = "arn:aws:iam::123456789012:role/r"
_CODE = {"ZipFile": "def handler(e, c):\n    return 1\n"}


class TestAnEmitterNamesAMissingField:
    @pytest.mark.parametrize(
        ("action", "missing"),
        [
            ({"op": "lambda.ensure_function", "role": _ROLE, "code": _CODE}, ["function_name"]),
            ({"op": "lambda.ensure_function", "function_name": "f", "code": _CODE}, ["role"]),
            ({"op": "lambda.ensure_function", "function_name": "f", "role": _ROLE}, ["code"]),
            ({"op": "lambda.ensure_function", "function_name": "f", "role": _ROLE, "code": {}}, []),
            (
                {"op": "lambda.add_permission", "function_name": "f"},
                ["statement_id", "principal"],
            ),
            ({"op": "lambda.add_permission", "statement_id": "s", "principal": "p"}, ["function"]),
            (
                {"op": "lambda.create_event_source_mapping", "function_name": "f"},
                ["event_source_arn"],
            ),
            (
                {"op": "lambda.create_event_source_mapping", "event_source_arn": "arn"},
                ["function_name"],
            ),
            (
                {"op": "eventbridge.ensure_schedule", "schedule_name": "s"},
                ["schedule_expression", "target.arn", "target.role_arn"],
            ),
            (
                {
                    "op": "eventbridge.ensure_schedule",
                    "schedule_expression": "rate(1 hour)",
                    "target": {"arn": _ARN, "role_arn": _ROLE},
                },
                ["schedule_name"],
            ),
            ({"op": "eventbridge.ensure_rule"}, ["rule_name"]),
            (
                {"op": "eventbridge.ensure_rule", "rule_name": "r", "targets": [{"id": "1"}]},
                ["targets[].arn"],
            ),
            (
                {"op": "eventbridge.ensure_rule", "rule_name": "r", "targets": [{"arn": _ARN}]},
                ["targets[].id"],
            ),
            ({"op": "s3.ensure_notification", "bucket": "b"}, ["lambda_function_arn"]),
            ({"op": "s3.ensure_notification", "lambda_function_arn": _ARN}, ["bucket"]),
        ],
    )
    def test_the_op_and_the_missing_fields_are_named(self, action, missing):
        # `lambda.ensure_function` with an empty code map lacks its source; the rest lack a name.
        if action["op"] == "lambda.ensure_function" and not missing:
            missing = ["code.ZipFile"]
        if action["op"] == "lambda.ensure_function" and missing == ["code"]:
            missing = ["code.ZipFile"]
        if action["op"] == "lambda.add_permission" and missing == ["function"]:
            missing = ["function_name"]
        with pytest.raises(UnsupportedBindingError) as excinfo:
            get_iac_plugin("aws").emit(_contract(), [action])
        error = excinfo.value
        assert error.kind == "aws-op-missing-fields"
        assert action["op"] in str(error)
        for name in missing:
            assert name in str(error)
        assert error.remediation


class TestACompleteOpEmitsExactlyAsBefore:
    ACTIONS = [
        {
            "op": "lambda.ensure_function",
            "function_name": "fn-x",
            "runtime": "python3.11",
            "handler": "index.handler",
            "role": "arn:aws:iam::123456789012:role/exec",
            "code": _CODE,
            "timeout": 30,
            "memory_size": 128,
            "environment": {"A": "1"},
            "tags": {"k": "v"},
        },
        {
            "op": "lambda.add_permission",
            "function_name": "fn-x",
            "statement_id": "AllowX",
            "action": "lambda:InvokeFunction",
            "principal": "events.amazonaws.com",
            "source_arn": "arn:aws:events:us-east-1:1:rule/r",
        },
        {
            "op": "lambda.create_event_source_mapping",
            "function_name": "fn-x",
            "event_source_arn": "arn:aws:sqs:us-east-1:1:q",
            "starting_position": "LATEST",
            "batch_size": 10,
            "maximum_batching_window_in_seconds": 5,
            "parallelization_factor": 2,
        },
        {
            "op": "eventbridge.ensure_schedule",
            "schedule_name": "s",
            "schedule_expression": "rate(1 hour)",
            "timezone": "UTC",
            "state": "ENABLED",
            "description": "d",
            "flexible_time_window": {"mode": "OFF"},
            "target": {"arn": _ARN, "role_arn": "arn:aws:iam::1:role/r", "input": "{}"},
        },
        {
            "op": "eventbridge.ensure_rule",
            "rule_name": "r",
            "event_pattern": '{"source":["aws.s3"]}',
            "state": "ENABLED",
            "description": "d",
            "targets": [{"id": "1", "arn": _ARN}],
        },
        {
            "op": "s3.ensure_notification",
            "bucket": "b",
            "lambda_function_arn": _ARN,
            "events": ["s3:ObjectCreated:*"],
            "filter": {"prefix": "in/", "suffix": ".csv"},
        },
    ]

    def test_the_module_matches_the_one_emitted_before_the_emitters_raised(self):
        contract = {"id": "analytics.orders", "name": "Orders", "exposes": []}
        module = json.loads(build_module(get_iac_plugin("aws"), contract, actions=self.ACTIONS))
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        assert {"resource": module["resource"], "data": module["data"]} == golden


class TestFluidPlanRefusesWhatValidationAccepts:
    """A contract the schema accepts (engine none or airflow) reaches the refusal through
    `fluid plan`'s module check, which ends the plan as `generate iac` and `apply` end."""

    @pytest.mark.parametrize(
        "orchestration",
        [
            {"engine": "none", "schedule": _SCHEDULE},
            {"engine": "none", "triggers": _TRIGGERS},
            {"engine": "airflow", "triggers": _TRIGGERS},
        ],
        ids=["none-schedule", "none-triggers", "airflow-triggers"],
    )
    def test_the_plan_stops_with_the_refusal(self, orchestration, tmp_path, monkeypatch):
        from fluid_build.cli import build_parser

        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
        monkeypatch.setenv("AWS_REGION", REGION)
        monkeypatch.chdir(tmp_path)
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(**orchestration), sort_keys=False))
        args = build_parser().parse_args(["plan", str(path)])

        with pytest.raises(AwsScheduleRunsNoBuildError):
            args.func(args, logging.getLogger("t"))
        assert not list(tmp_path.rglob("plan.json"))


class TestFluidPlanRefusesWhereApplyWouldRun:
    """A placeholder elsewhere in the contract, or a bundle planned outside the checkout it was
    made in, leaves parts of the plan unchecked; not this refusal, which no variable and no
    checkout changes."""

    @staticmethod
    def _plan(path: Path) -> None:
        from fluid_build.cli import build_parser

        args = build_parser().parse_args(["plan", str(path)])
        args.func(args, logging.getLogger("t"))

    def test_an_unset_placeholder_elsewhere_does_not_soften_it(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
        monkeypatch.setenv("AWS_REGION", REGION)
        monkeypatch.delenv("UNSET_ORDERS_BUCKET", raising=False)
        monkeypatch.chdir(tmp_path)
        text = yaml.safe_dump(_contract(engine="none", schedule=_SCHEDULE), sort_keys=False)
        assert "offline-orders" in text
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(text.replace("offline-orders", "'{{ env.UNSET_ORDERS_BUCKET }}'"))

        with pytest.raises(AwsScheduleRunsNoBuildError):
            self._plan(path)
        assert not list(tmp_path.rglob("plan.json"))

    def test_a_bundle_planned_outside_its_checkout_is_refused(self, tmp_path, monkeypatch):
        from fluid_build.cli import build_parser

        monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)
        monkeypatch.setenv("AWS_REGION", REGION)
        made, elsewhere = tmp_path / "made", tmp_path / "elsewhere"
        made.mkdir()
        elsewhere.mkdir()
        path = made / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(engine="none", schedule=_SCHEDULE)))
        monkeypatch.chdir(made)
        args = build_parser().parse_args(
            ["bundle", str(path), "--format", "tgz", "--out", str(made / "product.tgz")]
        )
        assert args.func(args, logging.getLogger("t")) in (0, None)
        (elsewhere / "product.tgz").write_bytes((made / "product.tgz").read_bytes())
        monkeypatch.chdir(elsewhere)

        with pytest.raises(AwsScheduleRunsNoBuildError):
            self._plan(elsewhere / "product.tgz")
        assert not list(elsewhere.rglob("plan.json"))


class TestTheTextFitsWhatWasRefused:
    def test_a_triggers_refusal_says_to_remove_them(self):
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan(_contract(engine="airflow", schedule=_SCHEDULE, triggers=_TRIGGERS))
        fix = excinfo.value.fix
        assert "Remove orchestration.triggers" in fix
        assert "set orchestration.engine" not in fix

    def test_an_engine_refused_by_name_is_named_once(self):
        with pytest.raises(AwsScheduleRunsNoBuildError) as excinfo:
            _plan(_contract(engine="step-functions"))
        assert excinfo.value.what.count("orchestration.engine: step-functions") == 1


class TestOnlyWhatAwsPlansNeedsTheAccount:
    def test_a_schedule_another_engine_runs_needs_no_account(self, monkeypatch):
        from fluid_build.providers.aws.util.config import AwsAccountUnresolvedError
        from fluid_build.providers.base import ProviderError

        monkeypatch.setattr(
            "fluid_build.providers.aws.util.config.resolve_account_and_region",
            lambda account_id=None, region=None: (None, REGION),
        )
        provider = AwsProvider(region=REGION)
        with pytest.raises(ProviderError) as excinfo:
            provider.plan(_contract(engine="dagster", schedule=_SCHEDULE))
        assert not isinstance(excinfo.value, AwsAccountUnresolvedError)

    def test_an_engine_written_with_spaces_or_capitals_is_read_as_named(self):
        actions = _plan(_contract(engine=" Airflow ", schedule=_SCHEDULE))
        assert [action["op"] for action in actions] == ["mwaa.ensure_environment"]
