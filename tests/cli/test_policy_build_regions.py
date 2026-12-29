# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A region that a build names itself is asked of the sovereignty policy like the place of an
expose: the engine takes it before the binding."""

from __future__ import annotations

import datetime
import logging
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
import yaml

from fluid_build._build_region import VIEW_KEY, build_places, build_views
from fluid_build._errors import SovereigntyViolationError
from fluid_build.build_runners.dbt.profiles import (
    _build_generated_dbt_profile,
    bigquery_of_the_run,
)
from fluid_build.cli import build_parser, main
from fluid_build.cli.apply import run as apply
from fluid_build.cli.plan import _policy_engine_verdict
from fluid_build.engines.dbt.profiles import generate_profiles
from fluid_build.policy.sovereignty import may_show_region, placement_view, validate_sovereignty

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.policy_build_regions")
AWS, GCP, THERE = "eu-west-1", "europe-west1", "us-east-1"
FIELD = "execution.runtime.resources"
VARIABLES = (
    *("FLUID_PROVIDER", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_ACCOUNT_ID", "GCP_REGION"),
    *("REDSHIFT_HOST", "REDSHIFT_REGION", "REDSHIFT_USE_IAM", "REDSHIFT_IAM_PROFILE"),
    *("REDSHIFT_SERVERLESS_WORKGROUP", "REDSHIFT_CLUSTER_ID", "DBT_PROFILES_DIR", "PLACE"),
)


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_REGION", AWS)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.chdir(tmp_path)


def _expose(name: str, cloud: str, region: Optional[str]) -> Dict[str, Any]:
    location: Dict[str, Any] = {
        "aws": {"bucket": "library-shelves", "path": f"{name}/", "database": "library"},
        "gcp": {"project": "library-prod", "dataset": "library"},
    }[cloud]
    location["table"] = name
    if region:
        location["region"] = region
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {
            "platform": cloud,
            "format": {"aws": "parquet", "gcp": "bigquery_table"}[cloud],
            "location": location,
        },
        "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
    }


def _dbt(name: str, platform: str, **resources: Any) -> Dict[str, Any]:
    runtime: Dict[str, Any] = {"platform": platform}
    if resources:
        runtime["resources"] = resources
    return {
        "id": f"model-{name}",
        "engine": "dbt",
        "pattern": "hybrid-reference",
        "properties": {"model": name},
        "execution": {"runtime": runtime},
        "outputs": [name],
    }


def _load(name: str, engine: str, **settings: Any) -> Dict[str, Any]:
    return {
        "id": f"load-{name}",
        "engine": engine,
        "pattern": "acquisition",
        "properties": {
            "source": {"kind": "postgres", "mode": "full_refresh"},
            engine: settings,
        },
        "outputs": [name],
    }


def _contract(
    exposes: List[Dict[str, Any]], builds: List[Dict[str, Any]], **policy: Any
) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library", "email": "a@library.test"}},
        "sovereignty": {
            "allowedRegions": [AWS, GCP],
            "enforcementMode": "strict",
            **policy,
        },
        "builds": builds,
        "exposes": exposes,
    }


def _fines(*, location: Optional[str] = "us-east1", region: str = GCP, **policy: Any):
    given = {"location": location} if location else {}
    return _contract([_expose("fines", "gcp", region)], [_dbt("fines", "gcp", **given)], **policy)


def _apply(contract: Dict[str, Any], folder: Any, *flags: str):
    """The refusal, if any, and what started, in order. Nothing real starts."""
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    ran: List[str] = []

    def seen(name: str):
        return lambda *a, **k: ran.append(name) or 0

    engine = "fluid_build.cli._apply_opentofu_engine"
    with (
        patch("fluid_build.cli.apply._run_apply_hooks", side_effect=seen("hooks")),
        patch("fluid_build.cli.apply._run_apply_hooks_for_source", side_effect=seen("hooks")),
        patch(f"{engine}.apply_via_opentofu", side_effect=seen("tofu")),
        patch("fluid_build.build_runners.run_builds_from_args", side_effect=seen("builds")),
        patch("fluid_build.cli._default_bucket.check_default_bucket"),
        patch(f"{engine}.after_builds"),
    ):
        try:
            assert apply(build_parser().parse_args(["apply", str(path), "--yes", *flags]), LOG) == 0
        except SovereigntyViolationError as exc:
            return exc, ran
    return None, ran


BUILD = ("--mode", "amend-and-build")
BUILD_MODES = [BUILD, ("--mode", "replace-and-build", "--allow-data-loss")]


class TestApply:
    @pytest.mark.parametrize("more", [(), ("--dry-run",)], ids=["real", "dry-run"])
    @pytest.mark.parametrize("flags", BUILD_MODES, ids=["amend", "replace"])
    def test_a_blocked_place_is_refused_before_the_first_hook(self, tmp_path, flags, more):
        refused, ran = _apply(_fines(), tmp_path, *flags, *more)
        assert ran == []
        assert f"{FIELD}.location of build model-fines: Region 'us-east1'" in refused.what
        assert refused.what.startswith("Build placement refused")
        assert refused.fix == (
            f"Set {FIELD}.location of build model-fines to a region the policy allows. "
            "Or change the policy."
        )

    def test_a_denied_region_is_refused_under_advisory_too(self, tmp_path):
        policy = {"enforcementMode": "advisory", "deniedRegions": ["us-east1"]}
        refused, ran = _apply(_fines(**policy), tmp_path, *BUILD)
        assert ran == [] and "explicitly denied" in refused.what

    def test_advisory_says_it_once_and_builds(self, tmp_path, caplog):
        with caplog.at_level(logging.WARNING):
            refused, ran = _apply(_fines(enforcementMode="advisory"), tmp_path, *BUILD)
        said = [r.getMessage() for r in caplog.records if "of build model-fines" in r.getMessage()]
        assert refused is None and "builds" in ran
        assert all(line.startswith("build sovereignty (warning): ") for line in said)
        assert ["not in allowed regions" in line for line in said] == [True, False]
        assert "Cross-border" in said[1]

    @pytest.mark.parametrize("location", [GCP, "EUROPE-WEST1", None])
    def test_the_region_of_the_output_or_none_runs_as_before(self, tmp_path, caplog, location):
        with caplog.at_level(logging.WARNING):
            refused, ran = _apply(_fines(location=location), tmp_path, *BUILD)
        assert refused is None and "builds" in ran
        assert not [r for r in caplog.records if "sovereignty" in r.getMessage()]

    def test_the_same_blocked_region_is_said_once(self, tmp_path):
        refused, _ran = _apply(_fines(region="us-east1"), tmp_path, *BUILD)
        assert refused.what.count("us-east1") == 1 and "of build" not in refused.what

    def test_a_blocked_expose_beside_it_keeps_its_own_way_on(self, tmp_path):
        contract = _fines()
        contract["exposes"].append(_expose("loans", "gcp", "us-west1"))
        contract["builds"].append(_dbt("loans", "gcp"))
        refused, _ran = _apply(contract, tmp_path, *BUILD)
        assert "loans: Region 'us-west1'" in refused.what and "of build model-fines" in refused.what
        assert f"Set {FIELD}.location of build model-fines" in refused.fix
        assert "Set binding.location.region on" in refused.fix

    def test_only_a_build_that_runs_is_asked_about(self, tmp_path):
        contract = _contract(
            [_expose("loans", "gcp", GCP), _expose("fines", "gcp", GCP)],
            [_dbt("loans", "gcp"), _dbt("fines", "gcp", location="us-east1")],
        )
        refused, ran = _apply(contract, tmp_path, *BUILD, "--build-id", "model-loans")
        assert refused is None and "builds" in ran
        refused, ran = _apply(contract, tmp_path, *BUILD, "--build-id", "model-fines")
        assert ran == [] and "of build model-fines" in refused.what
        refused, ran = _apply(contract, tmp_path)  # no build mode: no build starts
        assert refused is None and "tofu" in ran

    def test_a_build_without_an_id_is_asked_about_by_its_place(self, tmp_path):
        contract = _fines()
        contract["builds"].insert(0, {**_dbt("fines", "gcp")})
        for build in contract["builds"]:
            del build["id"]
        refused, ran = _apply(contract, tmp_path, *BUILD)
        assert ran == [] and f"{FIELD}.location of build builds[1]: Region" in refused.what

    def test_a_variable_both_name_is_said_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PLACE", "us-east1")
        text = "${PLACE}"
        refused, _ran = _apply(_fines(location=text, region=text), tmp_path, *BUILD)
        assert "of build" not in refused.what

    def test_on_two_clouds_where_no_module_makes_the_dataset(self, tmp_path):
        contract = _contract(
            [_expose("loans", "aws", AWS), _expose("fines", "gcp", GCP)],
            [_dbt("loans", "athena", region=AWS), _dbt("fines", "gcp", location="us-east1")],
        )
        refused, ran = _apply(contract, tmp_path, *BUILD)
        assert ran == [] and "of build model-fines" in refused.what

    @pytest.mark.parametrize("text", ["{{ env.PLACE }}", "${PLACE}", "{{ env_var('PLACE') }}"])
    def test_a_variable_is_asked_by_its_value(self, tmp_path, monkeypatch, text):
        monkeypatch.setenv("PLACE", GCP)
        assert _apply(_fines(location=text), tmp_path, *BUILD)[0] is None
        monkeypatch.setenv("PLACE", "us-east1")
        assert "'us-east1'" in _apply(_fines(location=text), tmp_path, *BUILD)[0].what

    def test_a_variable_that_is_not_set_is_refused_like_that_of_an_expose(self):
        said = [
            _policy_engine_verdict(contract)[2][0].split("] ", 1)[1]
            for contract in (
                _fines(location="{{ env.PLACE }}"),
                _fines(location=None, region="{{ env.PLACE }}"),
            )
        ]
        assert "a variable it names was not read" in said[0] and said[0] == said[1]

    def test_strict_refuses_a_region_nobody_can_place(self, tmp_path):
        policy = {"allowedRegions": [], "jurisdiction": "EU"}
        refused, ran = _apply(_fines(location="europe-north99", **policy), tmp_path, *BUILD)
        assert ran == [] and "does not match required jurisdiction: EU" in refused.what
        valid, messages = validate_sovereignty(_fines(location="europe-north99", **policy))
        assert not valid and any(m.startswith("❌") for m in messages)

    def test_a_contract_without_a_policy_is_not_asked(self, tmp_path):
        contract = _fines()
        del contract["sovereignty"]
        assert _apply(contract, tmp_path, *BUILD)[0] is None


class TestAVariableTheEngineTakes:
    """Where the build names nothing, the engine takes the region of the shell."""

    def _loans(self, platform: str = "athena", **resources: Any) -> Dict[str, Any]:
        return _contract([_expose("loans", "aws", AWS)], [_dbt("loans", platform, **resources)])

    @pytest.mark.parametrize("platform", ["athena", "glue"])
    def test_it_is_asked_about_and_its_value_not_shown(self, tmp_path, monkeypatch, platform):
        assert _apply(self._loans(platform), tmp_path, *BUILD)[0] is None
        monkeypatch.setenv("AWS_REGION", THERE)
        refused, ran = _apply(self._loans(platform), tmp_path, *BUILD)
        assert ran == [] and "AWS_REGION of build model-loans" in refused.what
        assert THERE not in refused.what
        assert "names no region, so it takes AWS_REGION" in refused.fix
        assert _apply(self._loans(platform, region=AWS), tmp_path, *BUILD)[0] is None

    def test_a_profile_forge_does_not_write_is_not_guessed_at(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        (tmp_path / "dbt_project.yml").write_text("name: library\n", encoding="utf-8")
        assert _apply(self._loans(), tmp_path, *BUILD)[0] is not None
        (tmp_path / "profiles.yml").write_text("library: {}\n", encoding="utf-8")
        assert _apply(self._loans(), tmp_path, *BUILD)[0] is None
        named, _ran = _apply(self._loans(region=THERE), tmp_path, *BUILD)
        assert "of build model-loans" in named.what
        (tmp_path / "profiles.yml").unlink()
        monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path))
        assert _apply(self._loans(), tmp_path, *BUILD)[0] is None

    def test_bigquery_takes_its_own_where_no_table_names_a_region(self, tmp_path, monkeypatch):
        policy = {"enforcementMode": "advisory", "deniedRegions": ["us-central1"]}
        monkeypatch.setenv("GCP_REGION", "us-central1")
        contract = _fines(location=None, **policy)
        assert _apply(contract, tmp_path, *BUILD)[0] is None  # dbt runs where the table is
        del contract["exposes"][0]["binding"]["location"]["region"]
        refused, ran = _apply(contract, tmp_path, *BUILD)
        assert ran == [] and "GCP_REGION of build model-fines" in refused.what
        assert "execution.runtime.resources.location of the build" in refused.fix

    def test_the_default_of_bigquery_where_nothing_names_a_location(self, tmp_path):
        policy = {"enforcementMode": "advisory", "deniedRegions": ["US"]}
        contract = _fines(location=None, **policy)
        assert _apply(contract, tmp_path, *BUILD)[0] is None
        del contract["exposes"][0]["binding"]["location"]["region"]
        assert bigquery_of_the_run(contract["builds"][0], contract, "location") == "US"
        refused, ran = _apply(contract, tmp_path, *BUILD)
        assert ran == []
        assert "BigQuery's default location of build model-fines: Region 'US'" in refused.what
        assert "Nothing names a location for build model-fines" in refused.fix

    def test_not_where_another_table_of_the_dataset_names_one(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GCP_REGION", "us-central1")
        policy = {"enforcementMode": "advisory", "deniedRegions": ["us-central1"]}
        contract = _fines(location=None, **policy)
        del contract["exposes"][0]["binding"]["location"]["region"]
        contract["exposes"].insert(0, _expose("loans", "gcp", GCP))
        assert bigquery_of_the_run(contract["builds"][0], contract, "location") == GCP
        assert _apply(contract, tmp_path, *BUILD)[0] is None

    def test_validate_leaves_the_shell_alone(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        assert validate_sovereignty(self._loans()) == (True, [])

    def test_the_variable_the_module_takes_too_is_said_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        contract = self._loans()
        del contract["exposes"][0]["binding"]["location"]["region"]
        refused, _ran = _apply(contract, tmp_path, *BUILD)
        assert "of build" not in refused.what


def _places(contract: Dict[str, Any], **which: Any) -> Dict[str, str]:
    return {p.setting: p.region for p in build_places(contract, {}, known=may_show_region, **which)}


class TestEachField:
    @pytest.mark.parametrize(
        ("platform", "key"), [("athena", "region"), ("athena", "region_name"), ("glue", "region")]
    )
    def test_dbt_on_aws(self, platform, key):
        contract = _contract(
            [_expose("loans", "aws", AWS)], [_dbt("loans", platform, **{key: THERE})]
        )
        assert _places(contract) == {f"{FIELD}.{key}": THERE}

    def test_the_platform_decides_whatever_the_engine_is_called(self):
        build = {**_dbt("loans", "athena", region=THERE), "engine": "dbt-bigquery"}
        contract = _contract([_expose("loans", "aws", AWS)], [build])
        [profile] = _build_generated_dbt_profile(build, {}, contract=contract).values()
        assert profile["outputs"]["dev"]["region_name"] == THERE
        assert _places(contract) == {f"{FIELD}.region": THERE}

    def test_without_a_platform_only_a_generated_bigquery_project_reads_it(self):
        exposes = [_expose("loans", "aws", AWS)]
        for engine, key, said in (
            ("dbt-bigquery", "location", {f"{FIELD}.location": THERE}),
            ("dbt-athena", "region", {}),  # dbt gets a DuckDB profile
        ):
            build = {**_dbt("loans", "local", **{key: THERE}), "engine": engine}
            assert _places(_contract(exposes, [build])) == said

    def _undeclared(self, engine: str = "dbt", **build: Any) -> Dict[str, Any]:
        contract = _fines()
        contract["builds"][0].update(engine=engine, **build)
        del contract["builds"][0]["execution"]["runtime"]["platform"]
        return contract

    @pytest.mark.parametrize("engine", ["dbt", "dbt-core"])
    def test_without_a_platform_the_outputs_make_it_a_bigquery_project(self, tmp_path, engine):
        contract = self._undeclared(engine)
        [build] = contract["builds"]
        profile = yaml.safe_load(generate_profiles(contract, build))
        [output] = [o for p in profile.values() if "outputs" in p for o in p["outputs"].values()][
            :1
        ]
        assert output["type"] == "bigquery" and "us-east1" in output["location"]
        assert _places(contract) == {f"{FIELD}.location": "us-east1"}
        assert not validate_sovereignty(contract)[0]
        assert _policy_engine_verdict(contract)[0]
        refused, ran = _apply(contract, tmp_path, *BUILD)
        assert ran == [] and f"{FIELD}.location of build model-fines" in refused.what
        build["execution"]["runtime"]["resources"]["location"] = GCP
        assert _apply(contract, tmp_path, *BUILD)[0] is None

    def test_without_a_platform_no_variable_is_asked_about(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GCP_REGION", "us-central1")
        contract = self._undeclared()
        del contract["builds"][0]["execution"]["runtime"]["resources"]
        assert _places(contract, by_variables=True) == {}

    def test_a_build_that_makes_no_bigquery_project_is_left_alone(self):
        assert _places(self._undeclared("dbt-snowflake")) == {}
        on_disk = self._undeclared()
        on_disk["builds"][0]["execution"]["runtime"]["platform"] = "local"
        assert _places(on_disk) == {}  # dbt gets a DuckDB profile
        on_aws = self._undeclared()
        on_aws["exposes"] = [_expose("fines", "aws", AWS)]
        assert _places(on_aws) == {}

    @pytest.mark.parametrize("engine", ["dbt", "dbt-bigquery"])
    def test_inline_sql_runs_on_this_machine_whatever_its_engine_is_called(self, engine):
        inline = {"pattern": "embedded-logic", "properties": {"sql": "SELECT 1 AS loan_id"}}
        assert _places(self._undeclared(engine, **inline)) == {}

    @pytest.mark.parametrize("which", [{"workgroup": "library"}, {"cluster_id": "library"}])
    def test_redshift_where_its_host_is_looked_up_in_the_region(self, monkeypatch, which):
        contract = _contract(
            [_expose("loans", "aws", AWS)], [_dbt("loans", "redshift", region=THERE, **which)]
        )
        assert _places(contract) == {}  # signs in with a password: the region is not used
        monkeypatch.setenv("REDSHIFT_USE_IAM", "1")
        assert _places(contract) == {f"{FIELD}.region": THERE}
        monkeypatch.setenv("REDSHIFT_HOST", "library.example.test")
        assert _places(contract) == {}

    @pytest.mark.parametrize(
        ("engine", "block", "key"),
        [
            ("meltano", "target_config", "location"),
            ("airbyte", "destination_config", "dataset_location"),
        ],
    )
    def test_the_dataset_a_loader_makes(self, tmp_path, engine, block, key):
        build = _load("fines", engine, **{block: {key: THERE}})
        contract = _contract([_expose("fines", "gcp", GCP)], [build])
        said = f"properties.{engine}.{block}.{key}"
        assert _places(contract) == {said: THERE}
        refused, ran = _apply(contract, tmp_path, *BUILD)
        assert ran == [] and f"{said} of build load-fines: Region '{THERE}'" in refused.what

    def test_a_location_of_another_target_is_left_alone(self):
        build = _load("loans", "meltano", target_config={"location": "shelves/loans"})
        assert _places(_contract([_expose("loans", "aws", AWS)], [build])) == {}

    def test_a_spelling_only_the_sdk_reads_is_compared_as_the_region_it_is(self):
        contract = _contract(
            [_expose("loans", "aws", AWS)],
            [_dbt("loans", "athena", region="fips-us-east-1")],
            allowedRegions=[],
            deniedRegions=[THERE],
        )
        valid, messages = validate_sovereignty(contract)
        assert not valid and "explicitly denied" in messages[0]

    def test_the_view_holds_the_names_and_nothing_else(self):
        settings = {"target_config": {"location": THERE, "credentials_path": "x"}}
        contract = _contract(
            [_expose("fines", "gcp", GCP), _expose("loans", "aws", AWS)],
            [_load("fines", "meltano", **settings), _dbt("loans", "athena", s3_data_dir="x")],
        )
        view = placement_view(contract)
        assert view[VIEW_KEY] == build_views(contract)
        assert "credentials_path" not in str(view) and "s3_data_dir" not in str(view)


class TestTheRunnerReadsTheSame:
    """The place asked about is the one in the profile that dbt gets."""

    @pytest.mark.parametrize(
        ("platform", "key", "resources"),
        [
            ("athena", "region_name", {"region": THERE}),
            ("athena", "region_name", {"region_name": THERE}),
            ("athena", "region_name", {}),
            ("glue", "region", {"region": THERE}),
            ("glue", "region", {}),
            ("redshift", "region", {"region": THERE, "workgroup": "l", "account_id": "1"}),
            ("redshift", "region", {"workgroup": "l", "account_id": "1"}),
            ("redshift", "region", {"cluster_id": "l"}),
        ],
    )
    def test_on_aws(self, monkeypatch, platform, key, resources):
        monkeypatch.setenv("AWS_REGION", "ap-south-1")
        monkeypatch.setenv("REDSHIFT_USE_IAM", "1")
        build = _dbt("loans", platform, **resources)
        contract = _contract([_expose("loans", "aws", AWS)], [build])
        [profile] = _build_generated_dbt_profile(build, {}, contract=contract).values()
        [output] = profile["outputs"].values()
        [asked] = _places(contract, by_variables=True).values()
        assert output[key] == asked
        if "account_id" in resources:
            assert asked in output["host"]

    def test_on_bigquery(self):
        contract = _fines()
        [asked] = _places(contract).values()
        assert bigquery_of_the_run(contract["builds"][0], contract, "location") == asked

    def test_a_value_that_is_no_text_is_written_as_before(self):
        build = _dbt("loans", "athena", region=123)
        [profile] = _build_generated_dbt_profile(build, {}, contract={}).values()
        assert profile["outputs"]["dev"]["region_name"] == 123


@pytest.mark.parametrize(
    "broken",
    [
        {"exposes": 5},
        {"builds": 5},
        {"builds": [None, {"engine": "dbt", "execution": {"runtime": {"resources": [1]}}}]},
        {"builds": [{"engine": "airbyte", "properties": None}, {"engine": 5}]},
        {"builds": [{"engine": "dbt", "pattern": 5, "properties": 5, "outputs": 5}]},
        {"builds": [{"engine": "dbt"}], "exposes": 5},
        {"builds": [{"engine": "dbt"}], "exposes": [None, {"binding": 5}, {"binding": {}}]},
    ],
)
def test_a_contract_the_schema_refuses_raises_nothing_here(broken):
    _policy_engine_verdict(_fines(location=datetime.date(2026, 1, 1)))
    build_views({**_fines(), **broken})


class TestTheCommandsBefore:
    def _run(self, command: str, contract: Dict[str, Any], folder: Any) -> int:
        path = folder / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        try:
            return int(main([command, str(path)]) or 0)
        except SystemExit as exc:
            return int(exc.code or 0)

    @pytest.mark.parametrize("command", ["validate", "plan"])
    def test_they_refuse_it_too_and_name_the_field(self, tmp_path, capsys, command):
        assert self._run(command, _fines(location=None), tmp_path) == 0
        capsys.readouterr()
        assert self._run(command, _fines(), tmp_path) == 1
        out, err = capsys.readouterr()
        assert f"{FIELD}.location of build model-fines" in " ".join((out + err).split())

    @pytest.mark.parametrize("text", ["{{ env.PLACE }}", "${PLACE}", "{{ env_var('PLACE') }}"])
    def test_plan_asks_about_a_variable_by_its_value(self, tmp_path, monkeypatch, capsys, text):
        monkeypatch.setenv("PLACE", GCP)
        assert self._run("plan", _fines(location=text), tmp_path) == 0
        monkeypatch.setenv("PLACE", "us-east1")
        assert self._run("plan", _fines(location=text), tmp_path) == 1
        capsys.readouterr()
        assert self._run("plan", _fines(location=text, enforcementMode="advisory"), tmp_path) == 0
        assert "(us-east1) not in" in " ".join(capsys.readouterr().out.split())

    def test_plan_says_a_value_from_the_environment(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("PLACE", "us-east1")
        contract = _fines(location="{{ env.PLACE }}", enforcementMode="advisory")
        assert self._run("plan", contract, tmp_path) == 0
        said = " ".join(capsys.readouterr().out.split())
        assert "of build model-fines] Region '{{ env.PLACE }}' (us-east1) not in" in said
