# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a module or a saved plan holds is asked about whatever the contract's exposes name."""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build._errors import SovereigntyViolationError
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._apply_opentofu_engine import emit_module
from fluid_build.forge.core.plan_digest import TOFU_PLAN_FIELD, inject_digests
from fluid_build.iac import get_iac_plugin, runner
from fluid_build.iac.placement import region_not_read

from .test_iac_aws_schema_registry import kafka_expose, make
from .test_iac_tofu_saved_plan import (  # noqa: F401 - offline_tofu is a fixture
    _args,
    _state_inputs,
    _StubPlugin,
    offline_tofu,
)
from .test_saved_plan_region import HERE, THERE, _contract, shell  # noqa: F401

pytestmark = pytest.mark.unit

_LOG = logging.getLogger("test.iac.policy_before_first_write")


class TestARegistryAlone:
    """Kafka exposes with a Glue registry: an AWS module without an AWS expose."""

    def _made(self, region: str = "") -> Dict[str, Any]:
        contract = make()
        contract["exposes"] = [kafka_expose()]
        if region:
            contract["exposes"][0]["binding"]["location"]["region"] = region
        contract["sovereignty"] = {
            "jurisdiction": "EU",
            "allowedRegions": [HERE],
            "enforcementMode": "strict",
        }
        return contract

    @pytest.mark.parametrize("named", ["", HERE], ids=["no-region", "region-on-the-topic"])
    def test_the_shells_blocked_region_is_refused(self, monkeypatch, named):
        monkeypatch.setenv("AWS_REGION", THERE)
        contract = self._made(named)
        with pytest.raises(SovereigntyViolationError, match="the module's region") as refused:
            emit_module(get_iac_plugin("aws"), contract, None, _LOG)
        assert refused.value.fix.startswith("Set AWS_REGION to a region the policy allows")

    def test_generate_iac_writes_no_module(self, monkeypatch, tmp_path):
        from fluid_build.cli import generate_iac

        monkeypatch.setenv("AWS_REGION", THERE)
        contract, out = self._made(), tmp_path / "out"
        contract["metadata"] = {"layer": "Silver", "owner": {"team": "commerce"}}
        source = tmp_path / "contract.fluid.yaml"
        source.write_text(yaml.safe_dump(contract), encoding="utf-8")
        args = argparse.Namespace(contract=str(source), provider="aws", out=str(out), env=None)
        with pytest.raises(SovereigntyViolationError, match="the module's region"):
            generate_iac.run(args, _LOG)
        assert not out.exists()

    def test_a_module_that_holds_nothing_is_not_asked(self, monkeypatch):
        """The last AWS expose is gone and Kafka topics are left: the apply only removes."""
        monkeypatch.setenv("AWS_REGION", THERE)
        contract = self._made()
        del contract["exposes"][0]["binding"]["properties"]
        module, _ = emit_module(get_iac_plugin("aws"), contract, None, _LOG)
        assert not json.loads(module).get("resource")

    def test_advisory_says_it_once(self, monkeypatch, caplog):
        monkeypatch.setenv("AWS_REGION", THERE)
        contract = self._made()
        contract["sovereignty"].update(enforcementMode="advisory", dataResidency=False)
        del contract["sovereignty"]["jurisdiction"]
        emit_module(get_iac_plugin("aws"), contract, None, _LOG)
        assert len([r for r in caplog.records if "the module's region" in r.getMessage()]) == 1

    def test_an_allowed_one_is_emitted(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", HERE)
        module, _ = emit_module(get_iac_plugin("aws"), self._made(), None, _LOG)
        assert "aws_glue_schema" in json.loads(module)["resource"]


@pytest.fixture
def cloud(offline_tofu, monkeypatch):  # noqa: F811
    """A saved plan of one dataset (or its like) on ``name``, and its apply."""
    monkeypatch.setenv("GOOGLE_PROJECT", "library-prod")
    monkeypatch.setenv("SNOWFLAKE_ORGANIZATION_NAME", "LIBRARY")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT_NAME", "MAIN")
    monkeypatch.setenv("DATABRICKS_HOST", "https://library.example.test")

    class _Cloud:
        def __init__(self, name: str, allowed: str, blocked: str) -> None:
            self.name, self.allowed, self.blocked = name, allowed, blocked
            plugin = _StubPlugin()
            plugin.name = name
            monkeypatch.setattr(engine, "get_iac_plugin", lambda provider: plugin)

        def contract(self, mode: str = "strict") -> Dict[str, Any]:
            location = {"project": "library-prod", "dataset": "library", "table": "loans"}
            if self.name != "gcp":
                location = {"database": "LIBRARY", "schema": "S", "table": "LOANS"}
            location["region"] = "{{ env.LOANS_PLACE }}"
            return {
                "id": "p1",
                "description": "v1",
                "sovereignty": {"allowedRegions": [self.allowed], "enforcementMode": mode},
                "exposes": [
                    {
                        "exposeId": "loans",
                        "kind": "table",
                        "binding": {"platform": self.name, "location": location},
                    }
                ],
            }

        def plan(self, mode: str = "strict", without: str = "") -> Any:
            monkeypatch.setenv("LOANS_PLACE", self.blocked)
            contract, out = self.contract(mode), offline_tofu / "plan.json"
            args = _args("c.fluid.yaml", provider=self.name)
            record = engine.plan_with_opentofu(args, _LOG, contract, str(out))
            if without:
                del record[without]
            plan = {"contract": contract, "actions": [], TOFU_PLAN_FIELD: record}
            out.write_text(json.dumps(inject_digests(plan)), encoding="utf-8")
            return out

        def names(self, after: Dict[str, Any], actions: List[str]) -> None:
            real = runner.tofu_show_plan

            def shown(*args: Any, **how: Any) -> Any:
                plan = real(*args, **how)
                for change in plan["resource_changes"]:
                    change["type"] = "google_bigquery_dataset"
                    change["change"]["after"].update(after)
                    change["change"]["actions"] = actions
                return plan

            monkeypatch.setattr(runner, "tofu_show_plan", shown)

        def apply(self, out: Any, **how: Any) -> int:
            monkeypatch.setenv("LOANS_PLACE", self.allowed)
            return engine.apply_via_opentofu(_args(str(out), provider=self.name, **how), _LOG)

    return _Cloud


def _said(caplog) -> List[str]:
    lines = [record.getMessage() for record in caplog.records]
    return [line for line in lines if " sovereignty (" in line and "plan" in line]


class TestASavedPlanOnAnotherCloud:
    @pytest.mark.parametrize("without", ["", "places"], ids=["recorded", "older-plan"])
    def test_a_dataset_planned_in_a_blocked_location(self, cloud, without):
        """``older-plan``: its record says nothing, and the plan's own resources do."""
        gcp = cloud("gcp", "europe-west1", "us-east1")
        out = gcp.plan(without=without)
        gcp.names({"location": "us-east1"}, ["create"])
        with pytest.raises(
            SovereigntyViolationError, match="plan's region: Region 'us-east1'"
        ) as no:
            gcp.apply(out)
        assert no.value.fix.startswith("Make the plan again with binding.location.region of every")

    def test_a_plan_that_only_deletes_there_is_applied(self, cloud):
        gcp = cloud("gcp", "europe-west1", "us-east1")
        out = gcp.plan(without="places")
        gcp.names({"location": "us-east1"}, ["delete"])
        assert gcp.apply(out, allow_data_loss=True) == 0

    def test_advisory_says_each_finding_once(self, cloud, caplog):
        gcp = cloud("gcp", "europe-west1", "us-east1")
        out = gcp.plan("advisory")
        gcp.names({"location": "us-east1"}, ["create"])
        assert gcp.apply(out) == 0
        region, border = _said(caplog)
        assert "Region 'us-east1' not in allowed" in region and "Cross-border" in border

    def test_a_multi_region_in_another_case_is_the_same_place(self, cloud):
        gcp = cloud("gcp", "eu", "eu")
        out = gcp.plan()
        gcp.names({"location": "EU"}, ["update"])
        assert gcp.apply(out) == 0

    @pytest.mark.parametrize("name", ["snowflake", "databricks"])
    def test_a_region_the_plan_was_made_for(self, cloud, name):
        other = cloud(name, HERE, THERE)
        out = other.plan()
        with pytest.raises(SovereigntyViolationError, match=THERE):
            other.apply(out)

    @pytest.mark.parametrize("name", ["snowflake", "databricks"])
    def test_an_older_plan_says_that_it_was_not_checked(self, cloud, name, caplog):
        other = cloud(name, HERE, THERE)
        out = other.plan(without="places")
        assert other.apply(out) == 0
        (line,) = _said(caplog)
        assert "does not say which region it was made for" in line

    def test_a_region_the_tables_do_not_know_is_not_written_down(self, cloud):
        other = cloud("snowflake", HERE, "shelf-seventeen")
        out = other.plan()
        assert "shelf-seventeen" not in out.read_text()
        with pytest.raises(SovereigntyViolationError, match="tables do not know") as refused:
            other.apply(out)
        assert "shelf-seventeen" not in str(refused.value)

    def test_one_the_operator_allows_by_name_still_applies(self, cloud):
        other = cloud("snowflake", "shelf-seventeen", "shelf-seventeen")
        assert other.apply(other.plan()) == 0


class TestTheRecordAlone:
    @pytest.mark.parametrize("name", ["aws", "gcp", "snowflake", "databricks"])
    @pytest.mark.parametrize("other", ["denied", "outside"])
    def test_an_unknown_region_does_not_hide_the_one_beside_it(self, name, other):
        exposes = [
            {"exposeId": e, "binding": {"platform": name, "location": {"region": HERE}}}
            for e in ("loans", "fines")
        ]
        policy = {"deniedRegions": [THERE]} if other == "denied" else {"allowedRegions": [HERE]}
        policy.update(enforcementMode="advisory", dataResidency=False)
        contract = {"sovereignty": policy, "exposes": exposes}
        record = {"places": {"loans": THERE, "fines": None}}
        if other == "denied":
            with pytest.raises(SovereigntyViolationError, match="explicitly denied"):
                engine.refuse_blocked_record(contract, name, record)
            return
        unknown, outside = engine.refuse_blocked_record(contract, name, record)
        assert "tables do not know" in unknown and f"Region '{THERE}'" in outside

    @pytest.mark.parametrize("places", [None, [], {"loans": 5}], ids=["null", "list", "number"])
    def test_places_nobody_can_read_are_said(self, places):
        contract = {"sovereignty": {"allowedRegions": [HERE]}, "exposes": []}
        (line,) = engine.refuse_blocked_record(contract, "snowflake", {"places": places})
        assert "does not say which region it was made for" in line

    def test_one_unreadable_place_does_not_hide_a_denied_one(self):
        policy = {"deniedRegions": [THERE], "enforcementMode": "advisory"}
        binding = {"platform": "snowflake", "location": {"region": HERE}}
        contract = {
            "sovereignty": policy,
            "exposes": [{"exposeId": "loans", "binding": binding}],
        }
        with pytest.raises(SovereigntyViolationError, match="explicitly denied"):
            engine.refuse_blocked_record(contract, "snowflake", {"places": {"a": THERE, "b": 5}})

    def test_a_registry_alone_is_said_under_advisory(
        self, shell, monkeypatch, caplog
    ):  # noqa: F811
        """The module holds no AWS expose, so the plan's region is asked about on its own."""
        monkeypatch.setattr(engine, "_verify_registry_at_apply", lambda *a, **k: None)
        contract = TestARegistryAlone()._made()
        contract.update(id="p1", description="v1")
        contract["sovereignty"] = {
            "allowedRegions": [HERE],
            "enforcementMode": "advisory",
            "dataResidency": False,
        }
        out = shell.plan_from(THERE, contract)
        shell.plan_names(THERE)
        caplog.clear()
        assert shell.apply(out, no_verify_plan_binding=True) == 0
        (line,) = _said(caplog)
        assert f"the saved plan's region: Region '{THERE}'" in line


class TestADirectApply:
    """No saved plan, and only the AWS provider can read the region, such as a machine's own."""

    def _apply(self, shell, planned, mode="strict", region=None, **how):  # noqa: F811
        shell.go(region)
        shell.plan_names(planned)
        args = _args("c.fluid.yaml", **how)
        return engine.apply_via_opentofu(args, _LOG, contract=_contract(mode))

    @pytest.mark.parametrize("dry", [False, True], ids=["apply", "dry-run"])
    def test_a_blocked_one_is_refused_before_tofu_apply(self, shell, dry):  # noqa: F811
        with pytest.raises(SovereigntyViolationError) as refused:
            self._apply(shell, THERE, dry_run=dry)
        assert f"the region in the plan of this apply: Region '{THERE}'" in refused.value.what
        assert refused.value.fix.startswith("Set AWS_REGION")
        assert _state_inputs(shell.root) == []

    def test_an_allowed_one_is_applied(self, shell):  # noqa: F811
        assert self._apply(shell, HERE) == 0

    def test_advisory_says_it_once(self, shell, caplog):  # noqa: F811
        assert self._apply(shell, THERE, "advisory") == 0
        assert len(_said(caplog)) == 1

    def test_a_region_the_shell_sets_was_asked_already(self, shell):  # noqa: F811
        assert not region_not_read(_contract(), "aws")
        assert self._apply(shell, HERE, region=HERE) == 0

    def test_a_plan_nobody_can_read_back_is_refused(self, shell, monkeypatch, caplog):  # noqa: F811
        monkeypatch.setattr(runner, "tofu_show_plan", lambda *a, **k: None)
        shell.go(None)
        args = _args("c.fluid.yaml")
        with pytest.raises(SovereigntyViolationError, match="could not be read back"):
            engine.apply_via_opentofu(args, _LOG, contract=_contract())
        assert _state_inputs(shell.root) == []
        assert engine.apply_via_opentofu(args, _LOG, contract=_contract("advisory")) == 0
        assert len(_said(caplog)) == 1

    def test_a_plan_that_creates_only_what_is_in_no_region_is_applied(self, shell):  # noqa: F811
        assert self._apply(shell, None) == 0
