# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply`` asks the sovereignty policy before the first thing is written, about
everything the run writes: also where it builds no module."""

from __future__ import annotations

import copy
import logging
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import yaml

from fluid_build._errors import SovereigntyViolationError
from fluid_build.cli import build_parser, main
from fluid_build.cli._run_placement import builds_that_run, written_by_builds, written_here
from fluid_build.cli.apply import run as apply
from fluid_build.iac.placement import refuse_blocked_run
from fluid_build.policy.sovereignty import unplaced_bucket_warnings

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.policy_before_first_write")
HERE, THERE = "eu-west-1", "us-east-1"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for name in ("FLUID_PROVIDER", "AWS_DEFAULT_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_REGION", HERE)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.chdir(tmp_path)


def _expose(name: str, platform: str, region: Optional[str], path: str = "") -> Dict[str, Any]:
    location: Dict[str, Any] = {
        "aws": {"bucket": "library-shelves", "path": f"{name}/", "database": "library"},
        "gcp": {"project": "library-prod", "dataset": "library", "table": name},
        "local": {"path": path},
    }[platform]
    if platform == "aws":
        location["table"] = name
    if region:
        location["region"] = region
    fmt = {"aws": "parquet", "gcp": "bigquery_table", "local": "parquet"}[platform]
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": platform, "format": fmt, "location": location},
        "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
    }


def _build(name: str) -> Dict[str, Any]:
    return {
        "id": f"load-{name}",
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": "SELECT 1 AS loan_id"},
        "outputs": [name],
    }


def _contract(*exposes: Dict[str, Any], **policy: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library", "email": "a@library.test"}},
        "sovereignty": {
            "allowedRegions": [HERE, "europe-west1"],
            "enforcementMode": "strict",
            **policy,
        },
        "builds": [_build(e["exposeId"]) for e in exposes],
        "exposes": list(exposes),
    }


def _apply(contract: Dict[str, Any], folder: Any, *flags: str):
    """The refusal, if any, and what started, in order. Nothing real starts."""
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    ran: List[str] = []

    def seen(name: str):
        return lambda *a, **k: ran.append(name) or 0

    with (
        patch("fluid_build.cli.apply._run_apply_hooks", side_effect=seen("hooks")),
        patch("fluid_build.cli.apply._run_apply_hooks_for_source", side_effect=seen("hooks")),
        patch(
            "fluid_build.cli._apply_opentofu_engine.apply_via_opentofu", side_effect=seen("tofu")
        ),
        patch("fluid_build.build_runners.run_builds_from_args", side_effect=seen("builds")),
        patch("fluid_build.cli.apply._run_simple_apply", side_effect=seen("native")),
        patch("fluid_build.cli._default_bucket.check_default_bucket"),
        patch("fluid_build.cli._spark_apply.reconcile_only", side_effect=seen("reconcile")),
        patch("fluid_build.cli._spark_apply.maintain_only", side_effect=seen("maintain")),
        patch("fluid_build.cli._apply_opentofu_engine.after_builds"),
    ):
        try:
            assert apply(build_parser().parse_args(["apply", str(path), "--yes", *flags]), LOG) == 0
        except SovereigntyViolationError as exc:
            return exc, ran
    return None, ran


BUILD_MODES = [
    ("--mode", "amend-and-build"),
    ("--mode", "replace-and-build", "--allow-data-loss"),
]


class TestBuildModeOnTwoClouds:
    """No module is built without ``--provider``; with it, one cloud's alone."""

    @pytest.mark.parametrize("flags", BUILD_MODES, ids=["amend", "replace"])
    @pytest.mark.parametrize("cloud", [(), ("--provider", "aws")], ids=["no-provider", "aws"])
    def test_a_blocked_expose_a_build_writes_is_refused_before_any_build(
        self, tmp_path, flags, cloud
    ):
        contract = _contract(_expose("loans", "aws", HERE), _expose("fines", "gcp", "us-east1"))
        refused, ran = _apply(contract, tmp_path, *flags, *cloud)
        assert ran == [], ran
        assert "fines" in refused.what

    @pytest.mark.parametrize("flags", BUILD_MODES, ids=["amend", "replace"])
    def test_allowed_ones_run_as_before(self, tmp_path, flags):
        contract = _contract(_expose("loans", "aws", HERE), _expose("fines", "gcp", "europe-west1"))
        refused, ran = _apply(contract, tmp_path, *flags)
        assert refused is None and "builds" in ran


PLACE = "s3://garden-store/out/beds.parquet"
BUILD = ("--mode", "amend-and-build")


class TestLocalExposeInABucket:
    @pytest.fixture(autouse=True)
    def _place(self, monkeypatch):
        """No endpoint: S3 is AWS. Every runner is replaced, and nothing may look a host up."""
        monkeypatch.setenv("BEDS_PLACE", PLACE)
        monkeypatch.setattr("socket.getaddrinfo", lambda *a, **k: pytest.fail("a host look-up"))
        for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"):
            monkeypatch.delenv(name, raising=False)

    def _beds(self, path: str = PLACE, region: Optional[str] = None, **policy: Any):
        return _contract(_expose("beds", "local", region, path), **policy)

    @pytest.mark.parametrize("path", [PLACE, "{{ env.BEDS_PLACE }}"], ids=["written", "variable"])
    @pytest.mark.parametrize("region", [None, THERE], ids=["no-region", "blocked-region"])
    @pytest.mark.parametrize("flags", [BUILD, (*BUILD, "--dry-run")], ids=["apply", "dry-run"])
    def test_apply_refuses_before_the_build(self, tmp_path, path, region, flags):
        refused, ran = _apply(self._beds(path, region), tmp_path, *flags)
        assert ran == [], ran
        assert "beds" in refused.what
        assert refused.fix.startswith("Set binding.location.region on each expose above")

    def test_validate_refuses_a_blocked_region(self, tmp_path):
        assert self._run("validate", self._beds(region=THERE), tmp_path) == 1

    @pytest.mark.parametrize("command", ["validate", "plan"])
    @pytest.mark.parametrize("path", [PLACE, "{{ env.BEDS_PLACE }}"], ids=["written", "variable"])
    @pytest.mark.parametrize("mode,then", [("strict", "refuses"), ("advisory", "reports")])
    def test_the_commands_before_it_warn_once(self, tmp_path, capsys, command, path, mode, then):
        contract = self._beds(path, enforcementMode=mode)
        assert self._run(command, contract, tmp_path) == 0
        printed = capsys.readouterr()
        shown = " ".join((printed.out + printed.err).split())
        assert shown.count(f"fluid apply {then} it unless") == 1, shown
        assert "Set binding.location.region to the region of the bucket" in shown

    @pytest.mark.parametrize("mode", ["strict", "advisory", "audit", None])
    @pytest.mark.parametrize("store", [None, "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"])
    def test_strict_validate_stops_only_where_apply_would(
        self, tmp_path, monkeypatch, capsys, mode, store
    ):
        contract = self._beds(enforcementMode=mode)
        del contract["metadata"]["owner"]["email"]  # a placeholder is a warning of its own
        if mode is None:  # the schema's default is strict
            del contract["sovereignty"]["enforcementMode"]
        if store:
            monkeypatch.setenv(store, "http://127.0.0.1:9")
        stops = mode in (None, "strict") and store is None
        assert self._run("validate", contract, tmp_path, "--strict") == int(stops)
        shown = " ".join("".join(capsys.readouterr()).split())
        assert ("= 1. ⚠️ [beds] The s3:// location" in shown) == stops, shown
        assert ("= 1. ℹ️ [beds] The s3:// location" in shown) != stops, shown
        refused, _ran = _apply(contract, tmp_path, *BUILD)
        assert (refused is not None) == stops

    def _run(self, command: str, contract: Dict[str, Any], folder: Any, *flags: str) -> int:
        source = folder / "contract.fluid.yaml"
        source.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        extra = ["--out", str(folder / "plan.json")] if command == "plan" else []
        return main([command, str(source), *extra, *flags])

    def test_only_a_platform_without_regions_gets_this_warning(self):
        """On ``aws`` the missing region is the policy's own finding."""
        contract = self._beds()
        assert len(unplaced_bucket_warnings(contract)) == 1
        contract["exposes"][0]["binding"]["platform"] = "aws"
        assert unplaced_bucket_warnings(contract) == []

    @pytest.mark.parametrize("name", ["AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3"])
    def test_a_store_of_the_operators_own_needs_no_region(self, tmp_path, monkeypatch, name):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
        assert _apply(self._beds(), tmp_path, *BUILD) == (None, ["builds"])
        refused, ran = _apply(self._beds(region=THERE), tmp_path, *BUILD)
        assert "beds" in refused.what and ran == []

    @pytest.mark.parametrize(
        "url", ["https://s3.us-east-1.amazonaws.com", "store.library.test", "http://a@127.0.0.1:9"]
    )
    def test_an_endpoint_that_is_aws_or_is_ignored_is_no_store_of_ones_own(
        self, tmp_path, monkeypatch, url
    ):
        monkeypatch.setenv("AWS_ENDPOINT_URL", url)
        refused, ran = _apply(self._beds(), tmp_path, *BUILD)
        assert "beds" in refused.what and ran == []

    def test_advisory_says_it_once_and_builds(self, tmp_path, caplog):
        contract = self._beds(enforcementMode="advisory")
        assert _apply(contract, tmp_path, *BUILD) == (None, ["builds"])
        said = [r.getMessage() for r in caplog.records if "beds: Binding" in r.getMessage()]
        assert len(said) == 1


@pytest.mark.parametrize("flags", [("--mode", "amend-and-build"), ()], ids=["build", "amend"])
@pytest.mark.parametrize(
    "path,region", [("out/beds.parquet", None), ("s3://garden-store/out/beds.parquet", HERE)]
)
def test_a_local_path_and_an_allowed_region_run_as_before(tmp_path, path, region, flags):
    refused, ran = _apply(_contract(_expose("beds", "local", region, path)), tmp_path, *flags)
    assert refused is None and ran


class TestAModeThatOnlyStartsJobs:
    @pytest.fixture
    def spark(self, monkeypatch) -> Dict[str, Any]:
        from fluid_build.streaming.policy import HOST_ALLOWLIST_ENV
        from tests.spark.conftest import CONTRACT

        monkeypatch.setenv(HOST_ALLOWLIST_ENV, "msk.example,example.internal")
        contract = copy.deepcopy(CONTRACT)
        contract["sovereignty"] = {"allowedRegions": ["eu-north-1"], "enforcementMode": "strict"}
        return contract

    def test_reconcile_refuses_before_a_stream_is_started(self, tmp_path, spark):
        refused, ran = _apply(spark, tmp_path, "--mode", "reconcile")
        assert ran == [], ran
        assert spark["exposes"][0]["exposeId"] in refused.what

    def test_reconcile_of_an_allowed_stream_runs(self, tmp_path, spark):
        spark["sovereignty"]["allowedRegions"] = [
            e["binding"]["location"]["region"] for e in spark["exposes"]
        ]
        assert _apply(spark, tmp_path, "--mode", "reconcile") == (None, ["hooks", "reconcile"])

    @pytest.mark.parametrize("maintained", [True, False])
    def test_maintain_says_it_once_and_runs(self, tmp_path, spark, caplog, maintained):
        """A refusal would also keep the expired data that the maintenance removes."""
        if maintained:
            spark["exposes"][0]["iceberg"] = {
                **(spark["exposes"][0].get("iceberg") or {}),
                "maintenance": {"schedule": "0 3 * * *", "compaction": {}},
            }
        with patch("fluid_build.cli.apply._gate_contract_for_apply"):
            refused, ran = _apply(spark, tmp_path, "--mode", "maintain")
        assert (refused, ran) == (None, ["hooks", "maintain"])
        said = [r.getMessage() for r in caplog.records if "sovereignty policy" in r.getMessage()]
        assert len(said) == int(maintained), said
        assert all("--mode maintain runs all the same" in line for line in said)


class TestWhatIsAsked:
    def _said(self, caplog) -> List[str]:
        return [r.getMessage() for r in caplog.records if " sovereignty (" in r.getMessage()]

    def test_advisory_says_a_place_outside_the_module_once_and_runs(self, tmp_path, caplog):
        contract = _contract(
            _expose("loans", "aws", HERE),
            _expose("fines", "gcp", "us-east1"),
            enforcementMode="advisory",
            dataResidency=False,
        )
        flags = ("--mode", "amend-and-build", "--provider", "aws")
        assert _apply(contract, tmp_path, *flags) == (None, ["hooks", "tofu", "builds"])
        (line,) = self._said(caplog)
        assert line.startswith("gcp sovereignty (warning): fines: Region 'us-east1'")

    def test_a_denied_region_is_refused_under_advisory_too(self, tmp_path):
        contract = _contract(
            _expose("loans", "aws", HERE),
            _expose("fines", "gcp", "us-east1"),
            enforcementMode="advisory",
            deniedRegions=["us-east1"],
        )
        refused, ran = _apply(contract, tmp_path, "--mode", "amend-and-build")
        assert "explicitly denied" in refused.what and ran == []

    def test_build_id_asks_about_that_build_alone(self, tmp_path):
        contract = _contract(_expose("loans", "aws", HERE), _expose("fines", "gcp", "us-east1"))
        flags = ("--mode", "amend-and-build", "--build-id")
        assert _apply(contract, tmp_path, *flags, "load-loans") == (None, ["builds"])
        refused, ran = _apply(contract, tmp_path, *flags, "load-fines")
        assert "fines" in refused.what and ran == []

    def test_an_expose_on_another_cloud_that_nothing_writes_is_not_asked(self, tmp_path):
        contract = _contract(_expose("loans", "aws", HERE), _expose("fines", "gcp", "us-east1"))
        assert _apply(contract, tmp_path, "--provider", "aws") == (None, ["hooks", "tofu"])

    def test_places_on_two_clouds_are_refused_in_one_message(self, tmp_path):
        contract = _contract(_expose("loans", "aws", THERE), _expose("fines", "gcp", "us-east1"))
        refused, ran = _apply(contract, tmp_path, "--mode", "amend-and-build")
        assert ran == []
        assert refused.what.startswith("Data placement refused by the sovereignty policy: loans:")
        assert "; fines: Region 'us-east1'" in refused.what
        assert refused.why.endswith("this is where the apply would write.")
        assert refused.fix.startswith("Set binding.location.region on each expose above to a")

    def test_a_border_between_the_clouds_is_seen(self, tmp_path):
        contract = _contract(
            _expose("loans", "aws", HERE), _expose("fines", "gcp", "us-east1"), allowedRegions=[]
        )
        refused, ran = _apply(contract, tmp_path, "--mode", "amend-and-build")
        assert "fines: Cross-border" in refused.what and ran == []

    def test_a_region_from_the_environment_is_asked_by_its_value(self, tmp_path, monkeypatch):
        fines = _expose("fines", "gcp", "{{ env.FINES_PLACE }}")
        contract = _contract(_expose("loans", "aws", HERE), fines)
        monkeypatch.setenv("FINES_PLACE", "us-east1")
        refused, ran = _apply(contract, tmp_path, "--mode", "amend-and-build")
        assert "'us-east1'" in refused.what and ran == []
        monkeypatch.setenv("FINES_PLACE", "europe-west1")
        assert _apply(contract, tmp_path, "--mode", "amend-and-build") == (None, ["builds"])

    def test_a_contract_without_a_policy_is_not_asked(self, tmp_path):
        contract = _contract(_expose("loans", "aws", THERE), _expose("fines", "gcp", "us-east1"))
        del contract["sovereignty"]
        assert _apply(contract, tmp_path, "--mode", "amend-and-build") == (None, ["builds"])

    def test_an_expose_that_a_job_outside_forge_writes_is_not_asked(self, tmp_path):
        """The build loop passes such a build over."""
        contract = _contract(_expose("loans", "aws", HERE), _expose("fines", "gcp", "us-east1"))
        contract["builds"][1]["engine"] = "flink"
        assert _apply(contract, tmp_path, *BUILD) == (None, ["builds"])

    def test_a_topic_that_something_else_writes_is_not_asked(self, tmp_path):
        topic = _expose("events", "aws", THERE)
        topic.update(kind="topic", producer={"kind": "external"})
        topic["binding"].update(format="kafka_topic", location={"topic": "e", "region": THERE})
        contract = _contract(topic, _expose("loans", "local", None, "out/loans.parquet"))
        contract["builds"] = [_build("loans")]
        assert _apply(contract, tmp_path) == (None, ["hooks", "native"])

    def test_a_border_is_said_though_the_module_has_one_of_its_own(self):
        contract = _contract(
            _expose("loans", "aws", HERE),
            _expose("returns", "aws", THERE),
            _expose("fines", "gcp", "asia-southeast1"),
            allowedRegions=[],
            enforcementMode="advisory",
        )
        said = refuse_blocked_run(contract, module="aws", written={"fines"})
        assert [line for line in said if "fines: Cross-border" in line], said

    @pytest.mark.parametrize("first", ["gcp", "aws"])
    def test_a_border_between_the_clouds_is_said_whichever_comes_first(self, first):
        """The planner of the first expose sees the places of its own cloud alone."""
        exposes = [_expose("fines", "gcp", "us-east1"), _expose("loans", "aws", HERE)]
        contract = _contract(
            *(exposes if first == "gcp" else reversed(exposes)),
            allowedRegions=[],
            enforcementMode="advisory",
        )
        (line,) = refuse_blocked_run(contract, module="aws", written={"fines"})
        assert "fines: Cross-border" in line

    def test_a_stream_that_no_build_run_starts_is_asked_in_a_build_mode(self):
        """A Spark stream with a continuous trigger is a job alone: no build runner takes it."""
        from tests.spark.conftest import CONTRACT

        contract = copy.deepcopy(CONTRACT)
        contract["builds"][0]["execution"] = {"trigger": {"type": "continuous"}}
        written = {contract["exposes"][0]["exposeId"]}
        assert builds_that_run(contract) == []
        assert written_by_builds(contract) == written

    def test_a_spark_job_beside_an_outside_build_of_the_same_expose_is_asked(self):
        contract = _contract(_expose("loans", "local", THERE, "out/loans.parquet"))
        contract["builds"][0]["engine"] = "flink"
        assert written_here(contract) == frozenset()
        with patch("fluid_build.cli._run_placement.written_by_jobs", return_value={"loans"}):
            assert written_here(contract) == {"loans"}
