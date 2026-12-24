# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A module is not written for a region the contract's sovereignty policy blocks.

``fluid generate iac`` and ``fluid apply`` refuse a contract with one expose in a blocked region,
as ``fluid validate`` and ``fluid plan`` do.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build._errors import SovereigntyViolationError
from fluid_build.cli import _apply_opentofu_engine, _diff_state, generate_iac, main, plan
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.cli._common import CLIError
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.placement import check_module_placement, refuse_blocked_placements
from fluid_build.providers.aws.util.config import resolve_account_and_region

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.placement")
HERE, THERE = "eu-west-1", "us-east-1"


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("FLUID_PROVIDER", "AWS_DEFAULT_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_REGION", HERE)
    monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


def _expose(name: str, region: Optional[str], platform: str = "aws") -> Dict[str, Any]:
    location = {"bucket": "library-shelves", "path": f"{name}/", "database": "library"}
    location = {**location, "table": name}
    if platform == "gcp":
        location = {"project": "library-prod", "dataset": "library", "table": name}
    if platform == "snowflake":
        location = {"account": "library", "database": "LIBRARY", "schema": "S", "table": name}
    if platform == "databricks":
        location = {"database": "library", "schema": "core", "table": name}
    if region:
        location["region"] = region
    formats = {"gcp": "bigquery_table", "snowflake": "snowflake_table", "databricks": "delta_table"}
    fmt = formats.get(platform, "parquet")
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": platform, "format": fmt, "location": location},
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }


def _contract(*exposes: Dict[str, Any], mode: str = "strict", **policy: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.library.loans_v1",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "sovereignty": {
            "jurisdiction": "EU",
            "allowedRegions": [HERE, "eu-central-1"],
            "enforcementMode": mode,
            **policy,
        },
        "exposes": list(exposes),
    }


def _write(contract: Dict[str, Any], folder: Path) -> Path:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def _generate(contract: Dict[str, Any], folder: Path, provider: str = "auto") -> Path:
    path, out = _write(contract, folder), folder / "out"
    args = argparse.Namespace(contract=str(path), provider=provider, out=str(out), env=None)
    assert generate_iac.run(args, LOG) == 0
    return out / "main.tf.json"


def _apply_module(contract: Dict[str, Any], cloud: str = "aws", **how: Any) -> Dict[str, Any]:
    module, _actions = emit_module(get_iac_plugin(cloud), contract, None, LOG, **how)
    return json.loads(module)


class TestStrict:
    @pytest.mark.parametrize("first", [HERE, None], ids=["first-allowed", "first-unnamed"])
    def test_a_second_expose_in_a_blocked_region_gets_no_module(self, tmp_path, first):
        contract = _contract(_expose("loans", first), _expose("fines", THERE))
        with pytest.raises(SovereigntyViolationError, match=rf"fines: Region '{THERE}'") as refused:
            _generate(contract, tmp_path)
        assert not (tmp_path / "out").exists()
        assert "Set binding.location.region on every aws expose" in refused.value.fix
        with pytest.raises(SovereigntyViolationError):
            _apply_module(contract)

    def test_an_expose_that_names_no_region_is_refused(self, tmp_path):
        """The shell's region is an allowed one here: another shell would apply elsewhere."""
        with pytest.raises(SovereigntyViolationError, match="loans: Binding declares no region"):
            _generate(_contract(_expose("loans", None)), tmp_path)

    def test_aws_is_checked_when_another_cloud_comes_first(self, tmp_path):
        """The AWS planner does not run then, and its check was the only one."""
        contract = _contract(_expose("loans", "europe-west1", "gcp"), _expose("fines", THERE))
        contract["sovereignty"]["allowedRegions"].append("europe-west1")
        with pytest.raises(SovereigntyViolationError, match="fines"):
            _generate(contract, tmp_path, provider="aws")
        with pytest.raises(SovereigntyViolationError, match="fines"):
            _apply_module(contract)
        assert "google_bigquery_table" in _apply_module(contract, "gcp")["resource"]

    @pytest.mark.parametrize("platform", ["aws", "glue"])
    def test_an_aws_service_as_the_platform_is_aws(self, platform):
        fines = _expose("fines", THERE)
        fines["binding"]["platform"] = platform
        with pytest.raises(SovereigntyViolationError, match="fines"):
            _apply_module(_contract(_expose("loans", HERE), fines))

    def test_the_shells_region_counts_when_the_bindings_name_several(self, monkeypatch):
        """One provider block has one region, so with two named the module goes to the shell's."""
        contract = _contract(_expose("loans", HERE), _expose("fines", "eu-central-1"))
        assert _apply_module(contract)["resource"]
        monkeypatch.setenv("AWS_REGION", THERE)
        with pytest.raises(SovereigntyViolationError, match=r"the module's region \(AWS_REGION\)"):
            _apply_module(contract)

    def test_of_two_region_variables_the_one_the_apply_uses_is_checked(self, monkeypatch):
        contract = _contract(_expose("loans", HERE), _expose("fines", "eu-central-1"))
        monkeypatch.setenv("AWS_DEFAULT_REGION", THERE)
        assert _apply_module(contract)["resource"]
        monkeypatch.setenv("AWS_REGION", THERE)
        monkeypatch.setenv("AWS_DEFAULT_REGION", HERE)
        with pytest.raises(SovereigntyViolationError) as refused:
            _apply_module(contract)
        assert "AWS_REGION, which wins over AWS_DEFAULT_REGION" in str(refused.value)
        assert THERE not in str(refused.value) and "its value is not shown" in str(refused.value)

    def test_the_profiles_region_counts_when_no_variable_is_set(self, monkeypatch):
        monkeypatch.delenv("AWS_REGION")
        monkeypatch.setattr("fluid_build.iac.target_identity.aws_profile_region", lambda env: THERE)
        with pytest.raises(SovereigntyViolationError, match="the AWS profile's"):
            _apply_module(_contract(_expose("loans", HERE), _expose("fines", "eu-central-1")))

    def test_the_shells_region_does_not_count_when_the_module_pins_one(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        contract = _contract(_expose("loans", HERE), _expose("fines", HERE))
        assert _apply_module(contract)["provider"]["aws"]["region"] == HERE


class TestARegionNobodyCanRead:
    def _nowhere(self, monkeypatch) -> None:
        monkeypatch.delenv("AWS_REGION")
        monkeypatch.setattr("fluid_build.iac.target_identity.aws_profile_region", lambda env: "")

    def test_it_is_said(self, monkeypatch):
        """The provider may still find one, such as a machine's own."""
        self._nowhere(monkeypatch)
        contract = _contract(_expose("loans", HERE), _expose("fines", "eu-central-1"))
        (line,) = check_module_placement(contract, "aws")
        assert "was not checked" in line and "AWS_REGION" in line

    def test_a_module_that_names_its_region_needs_none(self, monkeypatch):
        self._nowhere(monkeypatch)
        contract = _contract(_expose("loans", HERE), _expose("fines", HERE))
        assert check_module_placement(contract, "aws") == []


def test_a_name_cannot_break_a_log_line():
    name = "loans\x1b]0;owned\x07\nERROR forged"
    contract = _contract(_expose("fines", HERE), _expose(name, THERE), mode="advisory")
    lines = check_module_placement(contract, "aws")
    assert lines and all(line.isprintable() for line in lines)


class TestTheOtherClouds:
    @pytest.mark.parametrize("region", ["AWS_US_WEST_2", "us-west-2", None])
    def test_snowflake_asks_about_each_expose(self, tmp_path, region):
        contract = _contract(
            _expose("loans", HERE, "snowflake"), _expose("fines", region, "snowflake")
        )
        said = "Binding declares no region" if region is None else r"Region 'us-west-2'"
        with pytest.raises(SovereigntyViolationError, match=f"fines: {said}"):
            _generate(contract, tmp_path)
        assert not (tmp_path / "out").exists()

    def test_a_snowflake_region_may_be_written_either_way(self):
        exposes = _expose("loans", "AWS_EU_WEST_1", "snowflake"), _expose(
            "fines", HERE, "snowflake"
        )
        assert refuse_blocked_placements(_contract(*exposes), "snowflake") == []

    def test_gcp_asks_about_each_expose_of_a_shared_dataset(self, tmp_path):
        """The dataset is one resource, in the first expose's location."""
        fines = _expose("fines", "us-central1", "gcp")
        policy = {"allowedRegions": ["europe-west1"]}
        contract = _contract(_expose("loans", "europe-west1", "gcp"), fines, **policy)
        with pytest.raises(SovereigntyViolationError, match="GCP placement refused .* fines: "):
            _generate(contract, tmp_path, "gcp")
        fines["binding"]["format"] = "bigquery_view"  # not in the schema: behind the command
        with pytest.raises(SovereigntyViolationError, match="GCP placement refused .* fines: "):
            _apply_module(contract, "gcp")

    def test_databricks_is_left_to_its_emitter(self, monkeypatch):
        """It asks about each expose, and refuses as early."""
        monkeypatch.setenv("DATABRICKS_HOST", "https://dbc-1.cloud.databricks.com")
        monkeypatch.setenv("DATABRICKS_WAREHOUSE_ID", "wh1")
        contract = _contract(_expose("loans", "us-east1", "databricks"))
        refusal = "Databricks placement refused by the sovereignty policy: loans: "
        assert check_module_placement(contract, "databricks") == []
        with pytest.raises(SovereigntyViolationError, match=refusal):
            _apply_module(contract, "databricks")
        with pytest.raises(SovereigntyViolationError, match=refusal):
            refuse_blocked_placements(contract, "databricks")  # what diff asks

    def test_a_snowflake_region_id_in_the_policy_is_named(self):
        policy = {"allowedRegions": ["AWS_EU_CENTRAL_1"]}
        contract = _contract(_expose("loans", "AWS_US_WEST_2", "snowflake"), **policy)
        with pytest.raises(SovereigntyViolationError) as refused:
            _apply_module(contract, "snowflake")
        assert "allows AWS_EU_CENTRAL_1;" in refused.value.why
        assert "the region the account is in" in refused.value.fix

    def test_an_expose_without_a_region_elsewhere_is_not_refused(self):
        topic = _expose("loans", None, "kafka")
        assert refuse_blocked_placements(_contract(topic), "kafka") == []


class TestTheMode:
    @pytest.mark.parametrize("mode", ["advisory", "audit"])
    def test_it_is_said_once_and_the_module_is_written(self, tmp_path, caplog, mode):
        contract = _contract(_expose("loans", HERE), _expose("fines", THERE), mode=mode)
        for build in (lambda: _generate(contract, tmp_path), lambda: _apply_module(contract)):
            caplog.clear()
            assert build()
            said = [r.getMessage() for r in caplog.records if "not in allowed" in r.getMessage()]
            assert len(said) == 1 and said[0].startswith("aws sovereignty (")

    def test_a_second_build_of_the_same_module_says_nothing(self, caplog):
        contract = _contract(_expose("loans", HERE), _expose("fines", THERE), mode="advisory")
        _apply_module(contract, check_placement=False)
        assert "aws sovereignty" not in caplog.text

    def test_a_denied_region_is_refused_in_every_mode(self):
        fines = _expose("fines", THERE)
        contract = _contract(_expose("loans", HERE), fines, mode="audit", deniedRegions=[THERE])
        with pytest.raises(SovereigntyViolationError, match="explicitly denied"):
            _apply_module(contract)


class TestWhatStillWorks:
    def test_a_contract_without_a_policy_is_not_checked(self, tmp_path):
        contract = _contract(_expose("loans", None), _expose("fines", THERE))
        del contract["sovereignty"]
        assert _generate(contract, tmp_path).exists()

    def test_an_expose_in_a_blocked_region_can_be_taken_down(self, monkeypatch):
        """It goes by leaving the contract, and only what is left is checked."""
        loans, fines = _expose("loans", HERE), _expose("fines", THERE)
        with pytest.raises(SovereigntyViolationError):
            _apply_module(_contract(loans, fines))
        assert _apply_module(_contract(loans))["resource"]
        monkeypatch.setenv("AWS_REGION", THERE)
        last = _contract(_expose("shelves", "europe-west1", "gcp"))
        assert refuse_blocked_placements(last, "aws") == []

    def test_plan_without_its_check_still_writes_the_plan(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        path = _write(_contract(_expose("loans", HERE), _expose("fines", THERE)), tmp_path)
        out = tmp_path / "plan.json"
        assert main(["plan", str(path), "--out", str(out)]) != 0 and not out.exists()
        assert main(["plan", str(path), "--no-check-sovereignty", "--out", str(out)]) == 0
        assert out.exists()


def test_plan_reports_the_other_refusals_when_its_sovereignty_check_is_off():
    """Two Snowflake regions are refused whatever the policy says, and plan says so."""
    exposes = [_expose("loans", HERE, "snowflake"), _expose("fines", THERE, "snowflake")]
    args = argparse.Namespace(contract=None, provider=None)
    with pytest.raises(CLIError) as refused:
        plan._check_apply_emitter(_contract(*exposes), args, LOG)
    assert refused.value.event == "unsupported_binding"


def test_the_state_check_of_verify_does_not_ask_the_policy(tmp_path, monkeypatch):
    """``fluid verify --state-drift`` reads what is deployed, wherever that is."""
    asked = []

    def emit(*args: Any, **how: Any) -> Any:
        asked.append(how)
        raise CLIError(1, "stop_here", {})

    monkeypatch.setattr("fluid_build.cli._apply_opentofu_engine.emit_module", emit)
    target = argparse.Namespace(workdir=tmp_path, location="state")
    contract = _contract(_expose("loans", HERE), _expose("fines", THERE))
    _diff_state._plan_and_classify(get_iac_plugin("aws"), contract, target, LOG)
    assert asked == [{"check_placement": False}]
    assert _apply_module(contract, check_placement=False)["resource"]


def test_diff_says_what_does_not_refuse(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    contract = _contract(_expose("loans", HERE), _expose("fines", THERE), mode="advisory")
    path = _write(contract, tmp_path)
    assert main(["diff", str(path), "--no-live", "--out", str(tmp_path / "diff.json")]) == 0
    shown = capsys.readouterr()
    assert (shown.out + shown.err).count("not in allowed regions list") == 1


def test_diff_refuses_what_apply_refuses(tmp_path, monkeypatch):
    """As ``fluid diff`` does on GCP: its plan checks the policy first."""
    monkeypatch.chdir(tmp_path)
    path = _write(_contract(_expose("loans", HERE), _expose("fines", THERE)), tmp_path)
    assert main(["diff", str(path), "--no-live", "--out", str(tmp_path / "diff.json")]) != 0
    path = _write(_contract(_expose("loans", HERE), _expose("fines", "{{ env.SHELF }}")), tmp_path)
    monkeypatch.setenv("SHELF", THERE)
    assert main(["diff", str(path), "--no-live", "--out", str(tmp_path / "diff.json")]) != 0
    monkeypatch.setenv("SHELF", "eu-central-1")
    assert main(["diff", str(path), "--no-live", "--out", str(tmp_path / "diff.json")]) == 0


class TestTheRegionOfTheShell:
    """Two allowed regions pin none, so the module goes where the shell says."""

    def _contract(self, **how: Any) -> Dict[str, Any]:
        return _contract(_expose("loans", HERE), _expose("fines", "eu-central-1"), **how)

    def test_the_fix_names_the_variable_and_leaves_the_contract_alone(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        with pytest.raises(SovereigntyViolationError) as refused:
            refuse_blocked_placements(self._contract(), "aws")
        assert refused.value.fix.startswith("Set AWS_REGION to a region the policy allows")
        assert "binding.location.region" not in refused.value.fix

    def test_the_fix_names_both_when_an_expose_is_refused_too(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        contract = _contract(_expose("loans", HERE), _expose("fines", THERE))
        with pytest.raises(SovereigntyViolationError) as refused:
            refuse_blocked_placements(contract, "aws")
        assert "AWS_REGION" in refused.value.fix and "binding.location.region" in refused.value.fix

    def test_an_advisory_policy_says_it_and_a_denied_region_is_refused(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", THERE)
        lines = refuse_blocked_placements(self._contract(mode="advisory"), "aws")
        assert any("AWS_REGION" in line for line in lines)
        with pytest.raises(SovereigntyViolationError, match="AWS_REGION"):
            refuse_blocked_placements(self._contract(mode="advisory", deniedRegions=[THERE]), "aws")

    def test_diff_refuses_it(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("AWS_REGION", THERE)
        path = _write(self._contract(), tmp_path)
        assert main(["diff", str(path), "--no-live", "--out", str(tmp_path / "diff.json")]) != 0
        shown = capsys.readouterr()
        assert "AWS_REGION" in shown.out + shown.err

    @pytest.mark.parametrize(
        "first, second, used",
        [(HERE, THERE, HERE), ("", THERE, THERE), (HERE, "", HERE), ("", "", "us-east-1")],
    )
    def test_the_planner_reads_the_variables_in_the_same_order(
        self, monkeypatch, first, second, used
    ):
        monkeypatch.setenv("AWS_REGION", first)
        monkeypatch.setenv("AWS_DEFAULT_REGION", second)
        assert resolve_account_and_region("123456789012", None) == ("123456789012", used)


@pytest.mark.parametrize("mode", ["strict", "advisory"])
@pytest.mark.parametrize("where", ["loans", "fines", "allowedRegions", "jurisdiction"])
def test_a_value_from_the_environment_is_not_shown(tmp_path, monkeypatch, capsys, mode, where):
    """A variable can hold anything; only a region the tables know is one to show."""
    monkeypatch.setenv("SHELF", "shelf-seventeen")
    contract = _contract(_expose("loans", HERE), _expose("fines", HERE), mode=mode)
    for expose in contract["exposes"]:
        if expose["exposeId"] == where:
            expose["binding"]["location"]["region"] = "{{ env.SHELF }}"
    if where == "allowedRegions":
        contract["sovereignty"]["allowedRegions"] = ["{{ env.SHELF }}"]
    if where == "jurisdiction":
        contract["sovereignty"]["jurisdiction"] = "{{ env.SHELF }}"
    path = _write(contract, tmp_path)
    code = main(["generate", "iac", str(path), "--out", str(tmp_path / "out")])
    shown = capsys.readouterr()
    assert "shelf-seventeen" not in shown.out + shown.err
    assert mode != "strict" or code == 1


@pytest.mark.parametrize("cloud", ["aws", "snowflake"])
@pytest.mark.parametrize(
    "field, value, said",
    [
        ("enforcementMode", "shelf-seventeen", "enforcementMode is not one of strict"),
        ("jurisdiction", ["shelf-seventeen"], "jurisdiction is not a text"),
        ("allowedRegions", "shelf-seventeen", "allowedRegions is not a list of regions"),
        ("deniedRegions", [["shelf-seventeen"]], "deniedRegions is not a list of regions"),
    ],
)
def test_a_policy_that_cannot_be_read_is_refused_by_field(cloud, field, value, said):
    contract = _contract(_expose("loans", HERE, cloud), **{field: value})
    with pytest.raises(SovereigntyViolationError, match=said) as refused:
        _apply_module(contract, cloud)
    assert "shelf-seventeen" not in str(refused.value)


@pytest.mark.parametrize("cloud", ["aws", "snowflake"])
def test_an_empty_list_field_is_no_list(cloud):
    contract = _contract(_expose("loans", HERE, cloud), deniedRegions=None, allowedRegions=None)
    assert _apply_module(contract, cloud)["resource"]


def test_a_saved_plan_leaves_the_policy_to_plan_and_to_its_apply(monkeypatch, tmp_path):
    asked = []

    def opened(*args: Any, **how: Any) -> Any:
        asked.append(how)
        raise CLIError(1, "stop_here", {})

    monkeypatch.setattr(_apply_opentofu_engine, "_open_engine", opened)
    args = argparse.Namespace()
    with pytest.raises(CLIError):
        _apply_opentofu_engine._plan_with_opentofu(args, LOG, {}, tmp_path / "plan.json")
    assert asked == [{"check_placement": False}]


def test_entries_the_tables_do_not_know_are_counted():
    policy = {"allowedRegions": ["shelf-seventeen", HERE, "shelf-eighteen"]}
    contract = _contract(_expose("loans", THERE), **policy)
    with pytest.raises(SovereigntyViolationError) as refused:
        refuse_blocked_placements(contract, "aws")
    assert f"allows {HERE}, 2 more the region tables do not know" in refused.value.why
