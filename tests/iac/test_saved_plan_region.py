# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply plan.json`` asks the sovereignty policy about the region the saved plan is for.

Nearly every test applies the plan from a shell in an allowed region, so the apply's own contract
and shell say nothing.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build._errors import SovereigntyViolationError
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD
from fluid_build.iac import runner, target_identity
from fluid_build.iac.placement import (
    check_module_placement,
    refuse_blocked_placements,
    refuse_blocked_plan_region,
    shell_region_findings,
)
from fluid_build.iac.providers.aws import named_region_codes, recorded_regions

from ._tofu_moto import have_moto_server, moto_endpoint
from .test_iac_tofu_saved_plan import (  # noqa: F401 - offline_tofu is a fixture
    _args,
    _plan,
    _rebind,
    _state_inputs,
    _StubPlugin,
    offline_tofu,
)

pytestmark = pytest.mark.unit

_LOG = logging.getLogger("test.iac.saved_plan_region")
HERE, ALSO, THERE = "eu-west-1", "eu-central-1", "us-east-1"


def _expose(name: str, region: Optional[str]) -> Dict[str, Any]:
    location = {"database": "library", "table": name, "bucket": "library-shelves"}
    location["path"] = f"{name}/"
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {
            "platform": "aws",
            "format": "parquet",
            "location": {**location, **({"region": region} if region else {})},
        },
        "contract": {"schema": [{"name": "loan_id", "type": "string"}]},
    }


def _contract(mode: str = "strict", second: str = ALSO, **policy: Any) -> Dict[str, Any]:
    """Two exposes in two allowed regions: the module pins none and goes where the shell says. A
    transfer across a border is a finding of its own, so it is off."""
    policy = {"dataResidency": False, "enforcementMode": mode, **policy}
    return {
        "id": "p1",
        "name": "Library loans",
        "description": "v1",
        "sovereignty": {"allowedRegions": [HERE, ALSO], **policy},
        "exposes": [_expose("loans", HERE), _expose("fines", second)],
    }


@pytest.fixture
def shell(offline_tofu, monkeypatch):  # noqa: F811
    """A plug-in that reads regions as the AWS one does, and a way to move the shell."""

    class _Plugin(_StubPlugin):
        def recorded_regions(self, resources):
            return recorded_regions(resources)

    monkeypatch.setattr(engine, "get_iac_plugin", lambda provider: _Plugin())
    monkeypatch.setattr(target_identity, "aws_profile_region", lambda env: "")
    for name in ("AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)

    class _Shell:
        root = offline_tofu

        def go(self, region: Optional[str]) -> None:
            if region:
                monkeypatch.setenv("AWS_REGION", region)
            else:
                monkeypatch.delenv("AWS_REGION", raising=False)

        def plan_from(self, region: Optional[str], contract: Dict[str, Any]) -> Path:
            self.go(region)
            out = _plan(self.root, contract)
            self.go(HERE)
            return out

        def plan_names(self, region: Optional[str], actions: Optional[List[str]] = None) -> None:
            """What ``tofu show -json`` says of the plan's one resource."""
            real = runner.tofu_show_plan

            def shown(*args: Any, **how: Any) -> Any:
                plan = real(*args, **how)
                for change in plan["resource_changes"]:
                    if region:
                        change["change"]["after"]["region"] = region
                    if actions:
                        change["change"]["actions"] = actions
                return plan

            monkeypatch.setattr(runner, "tofu_show_plan", shown)

        def apply(self, out: Path, **how: Any) -> int:
            return engine.apply_via_opentofu(_args(str(out), **how), _LOG)

    return _Shell()


def _said(caplog) -> List[str]:
    """The lines about the plan's region that the policy logged."""
    lines = [record.getMessage() for record in caplog.records]
    return [x for x in lines if x.startswith("aws sovereignty (") and "the saved plan" in x]


class TestTheRecordedRegion:
    @pytest.mark.parametrize("skip", [False, True], ids=["compared", "not-compared"])
    @pytest.mark.parametrize("dry", [False, True], ids=["apply", "dry-run"])
    def test_a_blocked_one_is_refused_before_init(self, shell, monkeypatch, skip, dry):
        out = shell.plan_from(THERE, _contract())
        monkeypatch.setattr(runner, "tofu_init", lambda *a, **k: pytest.fail("tofu init ran"))
        with pytest.raises(SovereigntyViolationError) as refused:
            shell.apply(out, no_verify_plan_binding=skip, dry_run=dry)
        assert f"the saved plan's region: Region '{THERE}' not in allowed" in refused.value.what
        assert refused.value.fix.startswith("Make the plan again")
        assert "such as an IAM role" in refused.value.fix
        # Not that the resources would be created there: from another shell OpenTofu stops.
        assert refused.value.why.endswith("this is the region the saved plan names.")
        assert _state_inputs(shell.root) == []

    def test_an_allowed_one_is_applied(self, shell, caplog):
        out = shell.plan_from(HERE, _contract())
        assert shell.apply(out) == 0
        assert _state_inputs(shell.root) == ["v1"] and _said(caplog) == []

    def test_advisory_says_it_once_and_goes_on(self, shell, caplog):
        out = shell.plan_from(THERE, _contract("advisory"))
        shell.plan_names(THERE)
        assert shell.apply(out, no_verify_plan_binding=True) == 0
        (line,) = _said(caplog)
        assert line.startswith("aws sovereignty (warning): the saved plan's region:")

    def test_a_denied_one_is_refused_under_advisory_too(self, shell):
        out = shell.plan_from(THERE, _contract("advisory", deniedRegions=[THERE]))
        with pytest.raises(SovereigntyViolationError, match="explicitly denied"):
            shell.apply(out, no_verify_plan_binding=True)

    def test_a_contract_without_a_policy_is_not_asked(self, shell):
        contract = _contract()
        del contract["sovereignty"]
        assert shell.apply(shell.plan_from(THERE, contract), no_verify_plan_binding=True) == 0


class TestThePlanItself:
    def test_an_edited_record_does_not_hide_a_blocked_region(self, shell):
        out = shell.plan_from(THERE, _contract())
        _rebind(out, lambda record: record["target"]["identity"].update(region=HERE))
        shell.plan_names(THERE)
        with pytest.raises(SovereigntyViolationError, match="the saved plan's region"):
            shell.apply(out, no_verify_plan_binding=True)
        assert _state_inputs(shell.root) == []

    def test_no_readable_record_is_an_unread_region(self, shell):
        out = shell.plan_from(THERE, _contract())
        _rebind(out, lambda record: record.pop("target"))
        with pytest.raises(SovereigntyViolationError, match="names no region"):
            shell.apply(out, no_verify_plan_binding=True)


class TestARegionThePlanCouldNotRead:
    @pytest.mark.parametrize("skip", [False, True], ids=["compared", "not-compared"])
    def test_strict_refuses_when_the_plan_names_none(self, shell, skip):
        out = shell.plan_from(None, _contract())
        assert "region" in json.loads(out.read_text())[TOFU_PLAN_FIELD]["target"]["unread"]
        with pytest.raises(SovereigntyViolationError, match="the saved plan names no region"):
            shell.apply(out, no_verify_plan_binding=skip)
        assert _state_inputs(shell.root) == []

    @pytest.mark.parametrize("mode", ["advisory", "audit"])
    def test_the_other_modes_say_it_once(self, shell, caplog, mode):
        assert shell.apply(shell.plan_from(None, _contract(mode))) == 0
        (line,) = _said(caplog)
        assert "was not checked" in line

    def test_the_plans_own_resources_answer_for_it(self, shell, caplog):
        out = shell.plan_from(None, _contract())
        shell.plan_names(ALSO)
        assert shell.apply(out) == 0 and _said(caplog) == []

    def test_a_blocked_region_of_the_plans_own_resources_is_refused(self, shell):
        out = shell.plan_from(None, _contract())
        shell.plan_names(THERE)
        with pytest.raises(SovereigntyViolationError, match=rf"region: Region '{THERE}'"):
            shell.apply(out)

    def test_a_region_the_plug_in_does_not_know_is_asked_about_too(self, shell):
        out = shell.plan_from(HERE, _contract())
        shell.plan_names("eu-shelf")
        with pytest.raises(SovereigntyViolationError, match="the saved plan's region"):
            shell.apply(out)

    def test_a_plan_that_only_deletes_puts_nothing_anywhere(self, shell):
        out = shell.plan_from(None, _contract())
        shell.plan_names(None, actions=["delete"])
        assert shell.apply(out, allow_data_loss=True) == 0

    def test_a_module_that_names_its_region_needs_none(self):
        sovereign = _contract(second="eusc-de-east-1")
        sovereign["exposes"][0]["binding"]["location"]["region"] = "eusc-de-east-1"
        assert refuse_blocked_plan_region(sovereign, "aws", (), unread=True) == []
        assert refuse_blocked_plan_region(_contract(second=HERE), "aws", (), unread=True) == []


def test_a_refused_plan_leaves_the_state_where_it_is(shell, monkeypatch):
    out = shell.plan_from(None, _contract())
    shell.plan_names(THERE)
    for name in ("reconcile_state_key", "_refuse_stale_before_hooks", "_enforce_access"):
        monkeypatch.setattr(engine, name, lambda *a, _n=name, **k: pytest.fail(f"{_n} ran"))
    with pytest.raises(SovereigntyViolationError):
        shell.apply(out)


def test_the_policy_is_asked_before_the_state_is_moved(shell, monkeypatch):
    """The order of the apply of a saved plan: it is read, the policy is asked, and only then is
    the state moved, looked at and changed."""
    out = shell.plan_from(HERE, _contract())
    ran: List[str] = []

    def record(owner: Any, name: str) -> None:
        real = getattr(owner, name)

        def seen(*args: Any, **how: Any) -> Any:
            ran.append(name)
            return real(*args, **how)

        monkeypatch.setattr(owner, name, seen)

    record(runner, "tofu_show_plan")
    record(runner, "tofu_apply")
    for name in (
        "refuse_blocked_plan_region",
        "_refuse_blocked_plan",
        "reconcile_state_key",
        "_refuse_stale_before_hooks",
        "_enforce_access",
    ):
        record(engine, name)
    shell.plan_names(ALSO)
    assert shell.apply(out) == 0
    before_init, *after = ran
    assert before_init == "refuse_blocked_plan_region"  # the recorded region
    assert after[:6] == [
        "tofu_show_plan",
        "_refuse_blocked_plan",  # the recorded ones are not asked about again
        "reconcile_state_key",
        "_refuse_stale_before_hooks",
        "_enforce_access",
        "tofu_apply",
    ]


class TestThePolicyAlone:
    @pytest.fixture(autouse=True)
    def _no_region_of_this_machine(self, monkeypatch):
        """Neither its variables nor its AWS profile."""
        monkeypatch.setattr(target_identity, "aws_profile_region", lambda env: "")
        for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize("key", ["deniedRegions", "allowedRegions", "jurisdiction"])
    def test_a_policy_with_a_variable_nobody_filled_in_is_refused(self, key):
        """A name that looks like a credential never is, and then meets no region."""
        variable = "{{ env.REGION_TOKEN }}"
        contract = _contract(**{key: variable if key == "jurisdiction" else [variable]})
        with pytest.raises(SovereigntyViolationError, match=f"{key} names a variable"):
            refuse_blocked_placements(contract, "aws")
        with pytest.raises(SovereigntyViolationError, match=f"{key} names a variable"):
            refuse_blocked_plan_region(contract, "aws", [HERE])

    def test_the_cloud_whose_emitter_checks_each_expose_refuses_it_too(self):
        contract = _contract(deniedRegions=["{{ env.REGION_TOKEN }}"])
        for expose in contract["exposes"]:
            expose["binding"]["platform"] = "databricks"
        with pytest.raises(SovereigntyViolationError, match="deniedRegions names a variable"):
            check_module_placement(contract, "databricks")
        contract["sovereignty"]["deniedRegions"] = [THERE]
        assert check_module_placement(contract, "databricks") == []

    def test_a_fips_spelling_is_no_region_a_module_names(self):
        contract = _contract(second=f"fips-{THERE}")
        assert named_region_codes(contract) == [HERE]

    def test_a_transfer_across_a_border_shows_beside_the_exposes(self):
        contract = _contract(allowedRegions=[], dataResidency=True)
        with pytest.raises(SovereigntyViolationError, match="Cross-border"):
            refuse_blocked_plan_region(contract, "aws", [THERE])

    def test_an_expose_is_not_reported_as_the_plans(self):
        contract = _contract("advisory", second=THERE)
        assert refuse_blocked_plan_region(contract, "aws", [THERE]) == []

    def test_a_region_the_tables_do_not_know_is_not_shown(self):
        with pytest.raises(SovereigntyViolationError) as refused:
            refuse_blocked_plan_region(_contract(), "aws", ["shelf-seventeen"])
        assert "shelf-seventeen" not in str(refused.value)

    @pytest.mark.parametrize("cloud", ["gcp", "snowflake", None])
    def test_another_cloud_places_each_resource_itself(self, cloud):
        assert refuse_blocked_plan_region(_contract(), cloud, [THERE], unread=True) == []


class TestPlanSaysIt:
    def test_a_blocked_region_of_the_shell(self, shell, capsys, caplog):
        shell.plan_from(THERE, _contract())
        shown = " ".join(capsys.readouterr().out.split())
        assert "the module's region (AWS_REGION)" in shown
        assert "fluid apply refuses this plan" in shown
        assert "plan_tofu_sovereignty_shell_region" in caplog.text
        shell.plan_from(THERE, _contract("advisory"))
        shown = " ".join(capsys.readouterr().out.split())
        assert "the module's region (AWS_REGION)" in shown and "refuses" not in shown

    def test_nothing_when_it_is_allowed_or_the_module_names_one(self, shell, capsys):
        shell.plan_from(HERE, _contract())
        shell.plan_from(THERE, _contract(second=HERE))
        assert "sovereignty" not in capsys.readouterr().out

    def test_one_nobody_can_read(self, monkeypatch):
        monkeypatch.delenv("AWS_REGION", raising=False)
        monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
        monkeypatch.setattr(target_identity, "aws_profile_region", lambda env: "")
        (line,) = shell_region_findings(_contract(), "aws")
        assert "was not checked" in line


@pytest.fixture
def emulator(monkeypatch, tmp_path):
    if runner.tofu_path() is None or not have_moto_server():
        pytest.skip("needs `tofu` on PATH + moto server extra (pip install 'moto[server]')")
    for endpoint in moto_endpoint():
        for name in (
            "AWS_PROFILE",
            "AWS_REGION",
            "AWS_DEFAULT_REGION",
            "AWS_SESSION_TOKEN",
            "FLUID_PROVIDER",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("FLUID_STATE_BACKEND", "")
        monkeypatch.setenv("AWS_ENDPOINT_URL", endpoint)
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")  # pragma: allowlist secret
        monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        monkeypatch.chdir(tmp_path)
        workdir = tmp_path / ".fluid" / "iac" / "aws" / "p1"
        workdir.mkdir(parents=True)
        # Merged into the provider block the plug-in emits. The region stands for one that only
        # the provider reads, such as a machine's own.
        settings = dict.fromkeys(
            (
                "skip_credentials_validation",
                "skip_metadata_api_check",
                "skip_requesting_account_id",
                "s3_use_path_style",
            ),
            True,
        )
        (workdir / "provider_override.tf.json").write_text(
            json.dumps({"provider": {"aws": {**settings, "region": THERE}}}), encoding="utf-8"
        )
        yield endpoint


def _databases(endpoint: str, region: str) -> List[str]:
    import boto3

    glue = boto3.client(
        "glue",
        endpoint_url=endpoint,
        region_name=region,
        aws_access_key_id="testing",
        aws_secret_access_key="testing",  # pragma: allowlist secret
    )
    return [database["Name"] for database in glue.get_databases()["DatabaseList"]]


@pytest.mark.integration
def test_a_region_only_the_provider_reads_is_asked_about(emulator, tmp_path, caplog):
    """The real AWS provider: neither the plan nor the apply can read a region, and the resources
    land in a blocked one. The planned resources name it."""
    strict = _plan(tmp_path, _contract())
    assert "region" in json.loads(strict.read_text())[TOFU_PLAN_FIELD]["target"]["unread"]
    with pytest.raises(SovereigntyViolationError, match=rf"plan's region: Region '{THERE}' not in"):
        engine.apply_via_opentofu(_args(str(strict)), _LOG)
    assert _databases(emulator, THERE) == _databases(emulator, HERE) == []

    advisory = _plan(tmp_path, _contract("advisory"))
    caplog.clear()
    assert engine.apply_via_opentofu(_args(str(advisory)), _LOG) == 0
    assert _databases(emulator, THERE) == ["library"] and _databases(emulator, HERE) == []
    assert len(_said(caplog)) == 1


@pytest.mark.integration
def test_a_plan_from_another_shell_is_refused_before_anything_is_created(
    emulator, tmp_path, monkeypatch
):
    monkeypatch.setenv("AWS_REGION", THERE)
    out = _plan(tmp_path, _contract())
    monkeypatch.setenv("AWS_REGION", HERE)
    _rebind(out, lambda record: record["target"]["identity"].update(region=HERE))
    with pytest.raises(SovereigntyViolationError, match=rf"plan's region: Region '{THERE}' not in"):
        engine.apply_via_opentofu(_args(str(out), no_verify_plan_binding=True), _LOG)
    assert _databases(emulator, THERE) == _databases(emulator, HERE) == []
