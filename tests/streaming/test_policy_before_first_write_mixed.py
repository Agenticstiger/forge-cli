# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A mixed apply asks the policy about both halves before the managed job is deployed."""

from __future__ import annotations

import copy
import json
from unittest.mock import patch

import pytest

from fluid_build._errors import SovereigntyViolationError
from fluid_build.cli import build_parser, main
from fluid_build.cli._common import CLIError
from fluid_build.cli.apply import run as apply
from fluid_build.forge.core.plan_digest import inject_digests
from fluid_build.iac.placement import check_module_placement

from .test_placement import ALSO, EKS, HERE, LOG, THERE, _deployment, _source, placed  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("in_a_scratch_directory")]


@pytest.fixture
def halves(mixed, placed):  # noqa: F811
    """A managed job, and two AWS tables in two allowed regions: their module goes where the
    shell says."""
    mixed["sovereignty"] = {**placed["sovereignty"], "dataResidency": False}
    mixed["exposes"][0] = copy.deepcopy(placed["exposes"][0])
    _deployment(mixed)["context"] = EKS.format(HERE)
    location = {"database": "library", "bucket": "library-shelves"}
    mixed["exposes"][1]["binding"] = {
        "platform": "aws",
        "format": "parquet",
        "location": {**location, "table": "alarms", "path": "alarms/", "region": HERE},
    }
    other = copy.deepcopy(mixed["exposes"][1])
    other["exposeId"] = "alarms_too"
    other["binding"]["location"].update(table="alarms_too", path="too/", region=ALSO)
    mixed["exposes"].append(other)
    return mixed


def _run(contract, folder, *flags):
    return _run_file(_source(contract, folder), *flags)


def _run_file(path, *flags):
    """What ran, in order, and the refusal. The engine asks as the real one does."""
    ran = []

    def engine(args, logger, contract=None, **_how):
        ran.append("module")
        for finding in check_module_placement(contract, "aws"):
            logger.warning(finding)
        return 0

    with (
        patch("fluid_build.cli.apply._run_apply_hooks_for_source", return_value=0),
        patch("fluid_build.cli._default_bucket.check_default_bucket"),
        patch(
            "fluid_build.streaming.runtime.reconcile",
            side_effect=lambda *a, **k: ran.append("job deployed") or [],
        ),
        patch("fluid_build.cli._apply_opentofu_engine.apply_via_opentofu", side_effect=engine),
    ):
        args = ["apply", str(path), "--yes", *flags]
        try:
            assert apply(build_parser().parse_args(args), LOG) == 0
        except SovereigntyViolationError as exc:
            return exc, ran
    return None, ran


def test_the_shells_region_of_the_other_half(halves, tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_REGION", THERE)
    refused, ran = _run(halves, tmp_path)
    assert ran == []
    assert "the module's region (AWS_REGION)" in refused.what
    assert refused.fix.startswith("Set AWS_REGION to a region the policy allows")
    monkeypatch.setenv("AWS_REGION", HERE)
    assert _run(halves, tmp_path) == (None, ["job deployed", "module"])


def test_advisory_says_each_finding_once(halves, tmp_path, monkeypatch, caplog):
    halves["sovereignty"]["enforcementMode"] = "advisory"
    monkeypatch.setenv("AWS_REGION", THERE)
    assert _run(halves, tmp_path) == (None, ["job deployed", "module"])
    said = [r.getMessage() for r in caplog.records if " sovereignty (" in r.getMessage()]
    assert len([line for line in said if "the module's region" in line]) == 1
    assert len(said) == len(set(said))


def test_a_region_nobody_can_read_stops_the_job_under_strict(halves, tmp_path, monkeypatch):
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("fluid_build.iac.target_identity.aws_profile_region", lambda env: "")
    refused, ran = _run(halves, tmp_path)
    assert ran == [] and refused.fix.startswith("Set AWS_REGION")
    halves["sovereignty"]["enforcementMode"] = "advisory"
    assert _run(halves, tmp_path) == (None, ["job deployed", "module"])


def test_the_managed_build_alone_does_not_ask_about_the_other_half(halves, tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_REGION", THERE)
    flags = ("--mode", "amend-and-build", "--build-id", "ingest-orders")
    assert _run(halves, tmp_path, *flags) == (None, ["job deployed"])


def test_a_saved_plan_for_a_blocked_region_stops_the_job(halves, tmp_path, monkeypatch):
    """The plan was made in another shell; this one's region is allowed."""
    monkeypatch.setenv("AWS_REGION", HERE)
    source, out = _source(halves, tmp_path), tmp_path / "plan.json"
    with patch("fluid_build.cli._default_bucket.check_default_bucket"):
        assert main(["plan", str(source), "--out", str(out)]) == 0
    plan = json.loads(out.read_text())
    plan.pop("planDigest")
    record = {"planFile": "plan.tfplan", "sha256": "sha256:00", "provider": "aws"}

    def saved(region):
        target = {"identity": {"region": region} if region else {}, "unread": {}}
        plan["opentofuPlan"] = {**record, "target": target}
        out.write_text(json.dumps(inject_digests(plan, force=True)))
        return out

    refused, ran = _run_file(saved(THERE))
    assert ran == [] and f"the saved plan's region: Region '{THERE}'" in refused.what
    refused, ran = _run_file(saved(None))
    assert ran == [] and "the saved plan names no region" in refused.what
    assert _run_file(saved(HERE)) == (None, ["job deployed", "module"])


class TestWhatTheExposesDoNotTell:
    """The module of the other half is built once in memory before the job is deployed."""

    @pytest.fixture
    def beside(self, mixed, placed, monkeypatch):  # noqa: F811
        monkeypatch.setenv("AWS_ACCOUNT_ID", "111122223333")
        mixed["sovereignty"] = {**placed["sovereignty"], "dataResidency": False}
        mixed["exposes"][0] = copy.deepcopy(placed["exposes"][0])
        _deployment(mixed)["context"] = EKS.format(HERE)
        return mixed

    def test_a_module_without_an_expose_on_its_cloud(self, beside, tmp_path, monkeypatch):
        beside["exposes"][1]["binding"] = {
            "platform": "kafka",
            "format": "kafka_topic",
            "location": {"topic": "alarms", "host": "kafka:9092"},
        }
        beside["builds"] = [b for b in beside["builds"] if b["id"] != "alarms-daily"]
        beside["governance"] = {"lakeFormation": {"tagDefinitions": {"team": ["library"]}}}
        containers = {"lfTagVocabulary": "isolated", "cluster": "shared"}
        beside["packaging"] = {"mode": "shared", "pool": "library", "containers": containers}
        monkeypatch.setenv("AWS_REGION", THERE)
        refused, ran = _run(beside, tmp_path, "--provider", "aws")
        assert ran == [] and "the module's region (AWS_REGION)" in refused.what
        monkeypatch.setenv("AWS_REGION", HERE)
        assert _run(beside, tmp_path, "--provider", "aws") == (None, ["job deployed", "module"])

    @pytest.mark.parametrize("cloud", ["aws", "snowflake", "databricks"])
    def test_the_planner_of_a_first_expose_on_another_cloud(self, beside, tmp_path, cloud):
        from fluid_build.providers.base import ProviderError

        fines = {"project": "library-prod", "dataset": "library", "table": "fines"}
        beside["exposes"].insert(
            0,
            {
                "exposeId": "fines",
                "kind": "table",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {**fines, "region": "us-east1"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            },
        )
        alarms = beside["exposes"][2]
        location, fmt = {
            "aws": ({"bucket": "library-shelves", "path": "alarms/"}, "parquet"),
            "snowflake": ({"account": "library", "schema": "S"}, "snowflake_table"),
            "databricks": ({"schema": "core"}, "delta_table"),
        }[cloud]
        location.update(database="library", table="alarms", region=HERE)
        alarms["binding"] = {"platform": cloud, "format": fmt, "location": location}
        ran = []
        with (
            patch("fluid_build.cli._default_bucket.check_default_bucket"),
            patch("fluid_build.cli.apply._run_apply_hooks_for_source", return_value=0),
            patch(
                "fluid_build.streaming.runtime.reconcile",
                side_effect=lambda *a, **k: ran.append("job deployed") or [],
            ),
            patch(
                "fluid_build.cli._apply_opentofu_engine.apply_via_opentofu",
                side_effect=lambda *a, **k: ran.append("module") or 0,
            ),
            pytest.raises((ProviderError, SovereigntyViolationError, CLIError), match="us-east1"),
        ):
            args = ["apply", str(_source(beside, tmp_path)), "--yes", "--provider", cloud]
            apply(build_parser().parse_args(args), LOG)
        assert ran == []


def test_the_managed_half_is_asked_before_the_default_bucket(halves, tmp_path, monkeypatch):
    monkeypatch.setenv("AWS_REGION", HERE)
    halves["exposes"][0]["binding"]["location"]["region"] = THERE
    with patch("fluid_build.cli.apply._ask_whose_default_bucket") as asked:
        refused, ran = _run(halves, tmp_path)
    assert "orders" in refused.what and ran == []
    asked.assert_not_called()
