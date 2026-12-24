# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake task and an AWS schedule are read whichever expose comes first in the contract.
Offline: no account is asked."""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build._errors import AwsScheduleRunsNoBuildError
from fluid_build.cli import generate_iac, main
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.governance_validation import check_planner

pytestmark = [pytest.mark.unit]

LOG = logging.getLogger("test.two_clouds_asked_for")

_BINDINGS: Dict[str, Dict[str, Any]] = {
    "gcp": {
        "format": "bigquery_table",
        "location": {
            "project": "library-1",
            "dataset": "library",
            "table": "loans",
            "region": "europe-west1",
        },
    },
    "aws": {
        "format": "parquet",
        "location": {
            "bucket": "library-loans",
            "path": "loans/",
            "database": "library",
            "table": "loans",
            "region": "eu-west-1",
        },
    },
    "snowflake": {
        "format": "snowflake_table",
        "location": {
            "account": "library-main",
            "database": "SHELF_DB",
            "schema": "LENDING",
            "table": "LOANS",
        },
    },
}
_TASKS = {
    "engine": "none",
    "tasks": [{"name": "ROLLUP", "sql": "SELECT 1", "schedule": "USING CRON 0 6 * * * UTC"}],
}
_SCHEDULE = {"engine": "none", "schedule": "0 6 * * *"}


def _expose(name: str, cloud: str, **location: str) -> Dict[str, Any]:
    binding = _BINDINGS[cloud]
    return {
        "exposeId": name,
        "kind": "table",
        "version": "1.0.0",
        "binding": {
            "platform": cloud,
            "format": binding["format"],
            "location": {**binding["location"], **location},
        },
        "contract": {"schema": [{"name": "id", "type": "integer"}]},
    }


def _contract(*exposes: Dict[str, Any], orchestration: Any = None) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "exposes": list(exposes),
    }
    if orchestration:
        contract["orchestration"] = orchestration
    return contract


def _on(*clouds: str, orchestration: Any = None) -> Dict[str, Any]:
    return _contract(*(_expose(f"on_{c}", c) for c in clouds), orchestration=orchestration)


@pytest.fixture(autouse=True)
def _accounts_in_the_environment(monkeypatch, tmp_path):
    for name, value in {
        "AWS_ACCOUNT_ID": "111122223333",
        "SNOWFLAKE_ACCOUNT": "library-main",
        "SNOWFLAKE_DATABASE": "SHELF_DB",
        "SNOWFLAKE_SCHEMA": "LENDING",
        "SNOWFLAKE_WAREHOUSE": "LIBRARY_WH",
        "GOOGLE_CLOUD_PROJECT": "library-1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)


def _run(tmp_path: Path, capsys: Any, contract: Dict[str, Any], *argv: str) -> tuple:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    code = main([str(path) if arg == "CONTRACT" else arg for arg in argv])
    out = capsys.readouterr()
    return code, " ".join((out.out + out.err).split())


@pytest.fixture
def asked(monkeypatch) -> List[tuple]:
    """``(provider, account, region)`` of each provider that is built to plan."""
    seen: List[tuple] = []

    class Native:
        def __init__(self, name: str) -> None:
            self.name = name

        def plan(self, _contract: Any) -> list:
            return [{"op": self.name}]

    def _build(name, account, region, _logger):
        seen.append((name, account, region))
        return Native(name)

    monkeypatch.setattr("fluid_build.cli._common.build_provider", _build)
    return seen


ORDERS = [("snowflake", "gcp"), ("gcp", "snowflake")]


def _vectors() -> Dict[str, Any]:
    """An expose on a platform that no provider plans."""
    expose = _expose("vectors", "snowflake")
    location = {"database": "library", "schema": "public", "table": "loan_vectors"}
    expose["binding"] = {"platform": "pgvector", "format": "pgvector_table", "location": location}
    return expose


class TestASnowflakeTask:
    @pytest.mark.parametrize("clouds", ORDERS, ids="-".join)
    def test_is_in_the_module_in_either_order(self, clouds):
        contract = _on(*clouds, orchestration=_TASKS)
        module, _actions = emit_module(get_iac_plugin("snowflake"), contract, None, LOG)
        (task,) = json.loads(module)["resource"]["snowflake_task"].values()
        assert task["name"] == "ROLLUP" and task["started"] is True

    def test_is_there_behind_a_platform_that_nothing_plans(self, tmp_path, capsys):
        """One cloud, so ``--provider`` is not needed, and the task is named as well."""
        exposes = (_vectors(), _expose("loans", "snowflake"))
        contract = _contract(*exposes, orchestration=_TASKS)
        module, _actions = emit_module(get_iac_plugin("snowflake"), contract, None, LOG)
        assert "snowflake_task" in json.loads(module)["resource"]
        code, shown = _run(tmp_path, capsys, contract, "plan", "CONTRACT", "--out", "p.json")
        assert code == 0 and "the Snowflake task ROLLUP is part of this plan" in shown, shown

    def test_is_there_with_aws_first_and_no_aws_account(self, monkeypatch):
        """AWS plans nothing for the module, so ``apply`` does not ask it for the account."""
        monkeypatch.delenv("AWS_ACCOUNT_ID")

        monkeypatch.setitem(sys.modules, "boto3", None)  # nothing here can look one up
        contract = _on("aws", "snowflake", orchestration=_TASKS)
        module, _actions = emit_module(get_iac_plugin("snowflake"), contract, None, LOG)
        assert "snowflake_task" in json.loads(module)["resource"]

    @pytest.mark.parametrize("clouds", ORDERS, ids="-".join)
    def test_plan_names_the_one_an_earlier_release_left_out(self, tmp_path, capsys, clouds):
        argv = ("plan", "CONTRACT", "--provider", "snowflake", "--out", str(tmp_path / "p.json"))
        code, shown = _run(tmp_path, capsys, _on(*clouds, orchestration=_TASKS), *argv)
        assert code == 0, shown
        assert ("because the contract's first expose is on another platform" in shown) is (
            clouds[0] == "gcp"
        )
        assert ("the Snowflake task ROLLUP is part of this plan" in shown) is (clouds[0] == "gcp")

    @pytest.mark.parametrize("clouds", ORDERS, ids="-".join)
    def test_is_not_in_the_other_cloud_s_module(self, clouds, capsys):
        contract = _on(*clouds, orchestration=_TASKS)
        module, _actions = emit_module(get_iac_plugin("gcp"), contract, None, LOG)
        assert "snowflake_task" not in module


class TestAnAwsSchedule:
    @pytest.mark.parametrize("clouds", [("aws", "gcp"), ("gcp", "aws")], ids="-".join)
    def test_is_checked_in_either_order(self, tmp_path, capsys, clouds):
        contract = _on(*clouds, orchestration=_SCHEDULE)
        with pytest.raises(AwsScheduleRunsNoBuildError):
            emit_module(get_iac_plugin("aws"), contract, None, LOG)
        for argv in (
            ("generate", "iac", "CONTRACT", "--provider", "aws", "--out", "out"),
            ("plan", "CONTRACT", "--provider", "aws", "--out", "out"),
        ):
            code, shown = _run(tmp_path, capsys, contract, *argv)
            assert code == 1 and "orchestration.schedule" in shown, shown
            assert not (tmp_path / "out").exists()


class TestWhoPlans:
    @pytest.mark.parametrize(
        "clouds,target,planned",
        [
            (("gcp", "aws"), "aws", ["gcp", "aws"]),
            (("aws", "gcp"), "gcp", ["aws", "gcp"]),
            (("gcp", "snowflake"), "snowflake", ["gcp", "snowflake"]),
            (("gcp", "aws"), "gcp", ["gcp"]),
            (("aws",), "aws", ["aws"]),
            # A companion's module has no planner of its own, and no target means the contract's.
            (("gcp", "aws"), "kafka", ["gcp"]),
            (("gcp", "aws"), None, ["gcp"]),
            (("gcp", "aws"), "snowflake", ["gcp"]),
        ],
    )
    def test_is_the_first_cloud_and_then_the_one_asked_for(self, asked, clouds, target, planned):
        """The module gets the last one's actions."""
        actions = generate_iac.native_actions(_on(*clouds), LOG, offline=True, target=target)
        assert [name for name, *_ in asked] == planned
        assert actions == [{"op": planned[-1]}]

    @pytest.mark.parametrize("cloud", ["gcp", "aws"])
    def test_an_aws_schedule_is_checked_for_the_other_module_too(self, cloud):
        contract = _on("aws", "gcp", orchestration=_SCHEDULE)
        with pytest.raises(AwsScheduleRunsNoBuildError):
            emit_module(get_iac_plugin(cloud), contract, None, LOG)

    @pytest.mark.parametrize(
        "cloud,first,second",
        [
            ("aws", {"region": "eu-west-1"}, {"region": "eu-central-1"}),
            (
                "gcp",
                {"project": "library-1", "region": "europe-west1"},
                {"project": "library-2", "region": "europe-west3"},
            ),
        ],
    )
    def test_two_exposes_on_it_plan_as_without_the_other_cloud(self, asked, cloud, first, second):
        """The account and region of its first expose, as on a contract with that cloud only."""
        own = [_expose("one", cloud, **first), _expose("two", cloud, **second)]
        other = _expose("other", "snowflake")
        for exposes in (own, [other, *own]):
            generate_iac.native_actions(_contract(*exposes), LOG, offline=True, target=cloud)
        alone, _other_cloud, beside = asked
        assert alone == beside == (cloud, first.get("project"), first["region"])

    def test_validate_runs_the_planner_of_every_cloud_named(self, monkeypatch):
        def _raise(*_a, **_k):
            raise KeyError("x")

        monkeypatch.setattr("fluid_build.providers.snowflake.plan.planner.plan_actions", _raise)
        check_planner(_on("gcp", "aws"), "snowflake")
        with pytest.raises(KeyError):
            check_planner(_on("gcp", "snowflake"), "snowflake")
