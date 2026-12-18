# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""AWS names are bounded and valid, and a planner that ran and refused is loud.

A name derived from a contract id (a dotted id such as ``gold.hr.employee_360_v1``, or a
long one) goes through ``bounded_aws_name``. A plan its validator refuses must stop
``fluid generate iac`` and ``fluid apply``, which share ``native_actions``, rather than
leave a module without the resource.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import logging
import re
import sys
import types
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import generate_iac
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.cli._common import CLIError
from fluid_build.providers._plan_validation import PlanValidationError
from fluid_build.providers.aws.plan.schedule import SchedulePlanner
from fluid_build.providers.aws.util.config import AwsAccountUnresolvedError
from fluid_build.providers.aws.util.names import (
    EVENTBRIDGE_RULE_NAME,
    LAMBDA_FUNCTION_NAME,
    LAMBDA_STATEMENT_ID,
    MWAA_ENVIRONMENT_NAME,
    SCHEDULER_SCHEDULE_NAME,
    STATE_MACHINE_NAME,
    bounded_aws_name,
)
from fluid_build.providers.base import ProviderError

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ACCOUNT = "123456789012"
REGION = "us-east-1"
DOTTED = "sales.orders_daily"
LONG = "gold.finance." + "quarterly_revenue_recognition_" * 4 + "v1"

_LAMBDA_NAME = re.compile(r"[a-zA-Z0-9\-_]{1,64}")
_STATEMENT_ID = re.compile(r"[a-zA-Z0-9\-_]{1,100}")
_SCHEDULE_NAME = re.compile(r"[a-zA-Z0-9\-_.]{1,64}")


def _contract(contract_id: str = DOTTED, **orchestration: Any) -> Dict[str, Any]:
    """An AWS contract; it carries an orchestration block only when one is given."""
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": contract_id,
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
                        "bucket": "offline-lake",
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
        contract["orchestration"] = {"schedule": "cron(0 6 * * ? *)", **orchestration}
    return contract


def _args(contract: Dict[str, Any], tmp_path: Path) -> argparse.Namespace:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return argparse.Namespace(
        contract=str(path), provider="auto", out=str(tmp_path / "out"), env=None
    )


@pytest.fixture(autouse=True)
def _account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCOUNT_ID", ACCOUNT)


class TestBoundedAwsName:
    @staticmethod
    def _digest(raw: str) -> str:
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]

    def test_a_name_the_rule_accepts_is_returned_as_written(self):
        # Nothing already deployed under such a name is renamed.
        assert bounded_aws_name("fluid-workflow-sales_orders", LAMBDA_FUNCTION_NAME) == (
            "fluid-workflow-sales_orders"
        )

    def test_a_name_that_was_sanitised_ends_in_the_hash_of_the_raw_name(self):
        raw = "fluid-workflow-sales.orders"
        assert bounded_aws_name(raw, LAMBDA_FUNCTION_NAME) == (
            f"fluid-workflow-sales-orders-{self._digest(raw)}"
        )

    def test_two_ids_that_sanitise_alike_do_not_collide(self):
        dotted = bounded_aws_name("fluid-workflow-a.b", LAMBDA_FUNCTION_NAME)
        dashed = bounded_aws_name("fluid-workflow-a-b", LAMBDA_FUNCTION_NAME)
        assert dashed == "fluid-workflow-a-b"
        assert dotted != dashed

    def test_each_service_keeps_the_characters_it_allows(self):
        raw = "fluid-x.y_z"
        assert bounded_aws_name(raw, SCHEDULER_SCHEDULE_NAME) == raw  # `.` is legal here
        assert bounded_aws_name(raw, EVENTBRIDGE_RULE_NAME) == raw
        assert bounded_aws_name(raw, LAMBDA_FUNCTION_NAME) == f"fluid-x-y_z-{self._digest(raw)}"
        assert bounded_aws_name("a:b/c d", STATE_MACHINE_NAME) == (
            f"a-b-c-d-{self._digest('a:b/c d')}"
        )
        assert bounded_aws_name("mwaa-a.b", MWAA_ENVIRONMENT_NAME) == (
            f"mwaa-a-b-{self._digest('mwaa-a.b')}"
        )

    @pytest.mark.parametrize(
        "rule",
        [
            LAMBDA_FUNCTION_NAME,
            LAMBDA_STATEMENT_ID,
            SCHEDULER_SCHEDULE_NAME,
            EVENTBRIDGE_RULE_NAME,
            MWAA_ENVIRONMENT_NAME,
            STATE_MACHINE_NAME,
        ],
    )
    def test_a_long_name_is_cut_to_the_limit_deterministically(self, rule):
        limit = rule[1]
        raw = "fluid-workflow-" + "x" * 300
        name = bounded_aws_name(raw, rule)
        assert len(name) == limit
        assert bounded_aws_name(raw, rule) == name

    def test_two_long_names_sharing_a_prefix_do_not_collide(self):
        a = bounded_aws_name("fluid-workflow-" + "x" * 80 + "-a", LAMBDA_FUNCTION_NAME)
        b = bounded_aws_name("fluid-workflow-" + "x" * 80 + "-b", LAMBDA_FUNCTION_NAME)
        assert len(a) == len(b) == 64
        assert a != b


class TestEveryMwaaNameStartsWithALetter:
    """MWAA requires a leading letter; the name carries the literal ``mwaa-`` prefix, which
    survives both the replacement and the cut, whatever the id starts with."""

    HOSTILE = "9 weird/id:" + "v" * 120

    def test_a_name_built_from_a_hostile_id(self):
        actions = SchedulePlanner(ACCOUNT, REGION).plan_schedule_actions(
            _contract(self.HOSTILE, engine="mwaa")
        )
        env = [a["environment_name"] for a in actions if "environment_name" in a]
        # MWAA: a letter first, then letters, digits, ``-`` and ``_``, up to 80.
        assert env and all(re.fullmatch(r"[a-zA-Z][0-9a-zA-Z\-_]{0,79}", n) for n in env)


class _Refuses:
    """A stand-in native provider whose ``plan`` raises ``exc``."""

    def __init__(self, exc: BaseException):
        self._exc = exc

    def plan(self, contract, **_):
        raise self._exc


@pytest.fixture
def planner_raises(monkeypatch: pytest.MonkeyPatch):
    def install(exc: BaseException) -> None:
        monkeypatch.setattr("fluid_build.cli._common.build_provider", lambda *a, **k: _Refuses(exc))

    return install


class TestAPlannerThatRanAndRefusedIsLoud:
    def test_a_plan_validation_failure_stops_native_actions(self, planner_raises):
        planner_raises(PlanValidationError("Plan validation failed:\nAction 1: bad name"))
        with pytest.raises(PlanValidationError):
            generate_iac.native_actions(_contract(), logging.getLogger("t"), offline=True)

    def test_it_is_recognised_through_the_cause_chain(self, planner_raises):
        try:
            raise PlanValidationError("nope")
        except PlanValidationError as inner:
            try:
                raise RuntimeError("wrapped") from inner
            except RuntimeError as outer:
                assert generate_iac._is_plan_validation_refusal(outer) is True

    def test_the_message_is_not_what_is_matched(self):
        assert (
            generate_iac._is_plan_validation_refusal(ProviderError("Plan validation failed: ..."))
            is False
        )

    def test_generate_iac_exits_non_zero(self, planner_raises, tmp_path):
        planner_raises(PlanValidationError("Plan validation failed:\nAction 1: bad name"))
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(_args(_contract(), tmp_path), logging.getLogger("t"))
        assert excinfo.value.event == "generate_iac_failed"
        assert "Plan validation failed" in excinfo.value.context["error"]
        assert not (tmp_path / "out" / "main.tf.json").exists()

    def test_the_apply_native_path_raises(self, planner_raises):
        planner_raises(PlanValidationError("Plan validation failed:\nAction 1: bad name"))
        with pytest.raises(PlanValidationError):
            emit_module(object(), _contract(), object(), logging.getLogger("t"))

    def test_a_real_planner_refusal_stops_generate_iac(self, tmp_path):
        contract = _contract()
        contract["exposes"][0]["binding"]["location"]["bucket"] = "Not_A_Bucket"
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(_args(contract, tmp_path), logging.getLogger("t"))
        assert excinfo.value.event == "generate_iac_failed"
        assert "Plan validation failed" in excinfo.value.context["error"]

    def test_a_sovereignty_refusal_still_propagates(self, planner_raises):
        from fluid_build.cli._errors import SovereigntyViolationError

        planner_raises(
            SovereigntyViolationError.for_connector(connector="aws:us-east-1", jurisdiction="EU")
        )
        with pytest.raises(SovereigntyViolationError):
            generate_iac.native_actions(_contract(), logging.getLogger("t"), offline=True)

    @pytest.mark.parametrize("exc", [ImportError("no boto3"), RuntimeError("no credentials")])
    def test_a_planner_that_could_not_run_is_still_best_effort(self, planner_raises, exc):
        planner_raises(exc)
        assert generate_iac.native_actions(_contract(), logging.getLogger("t")) == []


class TestEveryPlanningFailureIsARefusalNotADrop:
    def test_an_orchestration_task_the_planner_rejects_stops_generate_iac(self, tmp_path):
        contract = _contract(
            engine="airflow",
            tasks=[
                {"taskId": "a", "type": "provider_action", "action": "gcp.bq.run", "params": {}}
            ],
        )
        with pytest.raises(CLIError) as excinfo:
            generate_iac.run(_args(contract, tmp_path), logging.getLogger("t"))
        assert excinfo.value.event == "generate_iac_failed"
        assert "Orchestration planning failed" in excinfo.value.context["error"]

    def test_a_schedule_planner_failure_is_a_plan_validation_error(self, monkeypatch):
        from fluid_build.providers.aws.provider import AwsProvider

        def boom(*args, **kwargs):
            raise ValueError("bad schedule")

        monkeypatch.setattr("fluid_build.providers.aws.plan.schedule.plan_schedule_actions", boom)
        provider = AwsProvider(account_id=ACCOUNT, region=REGION)
        with pytest.raises(PlanValidationError, match="Schedule planning failed"):
            provider._plan_schedule(_contract(engine="mwaa"))


class TestS3BucketNames:
    @pytest.fixture
    def validate(self):
        from fluid_build.providers.aws.util.validation import ResourceValidator

        return ResourceValidator(ACCOUNT, REGION).validate_s3_bucket_name

    @pytest.mark.parametrize(
        "bucket", ["acme.orders.lake", "my-bucket.v2", "a1b", "data.2026-lake", "x" * 63]
    )
    def test_a_name_s3_allows_is_accepted(self, validate, bucket):
        assert validate(bucket) == (True, None)

    @pytest.mark.parametrize(
        "bucket",
        [
            "a..b",
            "a.-b",
            "a-.b",
            ".abc",
            "abc.",
            "-abc",
            "192.168.0.1",
            "Upper.case",
            "has_underscore",
            "ab",
            "x" * 64,
            "xn--bucket",
        ],
    )
    def test_a_name_s3_refuses_is_refused(self, validate, bucket):
        assert validate(bucket)[0] is False

    def test_generate_iac_accepts_a_dotted_bucket(self, tmp_path):
        contract = _contract()
        contract["exposes"][0]["binding"]["location"]["bucket"] = "acme.orders.lake"
        assert generate_iac.run(_args(contract, tmp_path), logging.getLogger("t")) == 0


class TestTheUnresolvedAccountMessage:
    @staticmethod
    def _provider_without_account(monkeypatch):
        from fluid_build.providers.aws.provider import AwsProvider

        monkeypatch.setattr(
            "fluid_build.providers.aws.util.config.resolve_account_and_region",
            lambda account_id=None, region=None: (None, REGION),
        )
        return AwsProvider(region=REGION)

    def test_missing_boto3_is_named_with_the_install_command(self, monkeypatch):
        provider = self._provider_without_account(monkeypatch)
        monkeypatch.setattr("fluid_build.providers.aws.util.config._boto3_missing", lambda: True)
        with pytest.raises(AwsAccountUnresolvedError) as excinfo:
            provider.plan(_contract(engine="airflow"))
        message = str(excinfo.value)
        assert "boto3 is not installed" in message
        assert "pip install 'data-product-forge[aws]'" in message
        assert "AWS_ACCOUNT_ID" in message

    def test_with_boto3_present_it_points_at_credentials(self, monkeypatch):
        provider = self._provider_without_account(monkeypatch)
        monkeypatch.setattr("fluid_build.providers.aws.util.config._boto3_missing", lambda: False)
        with pytest.raises(AwsAccountUnresolvedError) as excinfo:
            provider.plan(_contract(engine="airflow"))
        message = str(excinfo.value)
        assert "sts:GetCallerIdentity" in message
        assert "boto3" not in message

    def test_a_contract_without_orchestration_still_applies_its_exposes(self, monkeypatch):
        """Nothing in it needs the native plan, and tofu resolves the account itself,
        so the planner only reports that it could not run, as on main."""
        provider = self._provider_without_account(monkeypatch)
        contract = _contract()
        with pytest.raises(ProviderError) as excinfo:
            provider.plan(contract)
        assert not isinstance(excinfo.value, AwsAccountUnresolvedError)
        monkeypatch.setattr("fluid_build.cli._common.build_provider", lambda *a, **k: provider)
        assert generate_iac.native_actions(contract, logging.getLogger("t")) == []

    def test_sovereignty_is_checked_before_the_account(self, monkeypatch):
        provider = self._provider_without_account(monkeypatch)
        contract = _contract()
        contract["sovereignty"] = {
            "jurisdiction": "EU",
            "allowedRegions": ["eu-central-1"],
            "enforcementMode": "strict",
        }
        monkeypatch.setattr("fluid_build.cli._common.build_provider", lambda *a, **k: provider)
        with pytest.raises(Exception) as excinfo:
            generate_iac.native_actions(contract, logging.getLogger("t"))
        assert generate_iac._is_sovereignty_refusal(excinfo.value)
