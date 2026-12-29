# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A table that Redshift Serverless keeps gets no Glue database and no Glue table
(``iac/providers/aws_redshift.py``), everywhere forge decides whether there is one."""

from __future__ import annotations

import copy
import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
import yaml

from fluid_build.cli import _diff_live
from fluid_build.cli.contract_validation import ContractValidator, ValidationReport
from fluid_build.iac import get_iac_plugin
from fluid_build.iac.governance_validation import aws_access_warnings, validate_governance
from fluid_build.iac.module import build_module
from fluid_build.iac.providers import aws_redshift
from fluid_build.iac.providers.aws import glue_tables
from fluid_build.policy.compiler import compile_policy
from fluid_build.providers.aws.plan.planner import plan_actions

_LOG = logging.getLogger("test.iac.aws.redshift")
EXAMPLE = Path(__file__).parents[2] / "examples/aws-redshift-kinesis-streaming/contract.fluid.yaml"
DATABASE = "aws_glue_catalog_database.garden_reads_harvest"
TABLE = "aws_glue_catalog_table.garden_reads_harvest_beds"


def _expose(expose_id: str = "beds", fmt: str = "parquet", **location: Any) -> Dict[str, Any]:
    place = {"database": "harvest", "schema": "public", "table": expose_id, "region": "eu-west-1"}
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {"platform": "aws", "format": fmt, "location": {**place, **location}},
        "contract": {"schema": [{"name": "id", "type": "bigint", "required": True}]},
    }


def _contract(*exposes: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    served = _expose(namespace="garden-ns", workgroup="garden-wg")
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.reads",
        "name": "Garden reads",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [served, *exposes],
        **extra,
    }


def _declared(contract: Dict[str, Any]) -> List[str]:
    resources = get_iac_plugin("aws").emit(contract)
    return sorted(f"{kind}.{name}" for kind, named in resources.items() for name in named)


def _in_glue(contract: Dict[str, Any]) -> List[str]:
    return [address for address in _declared(contract) if address.startswith("aws_glue_catalog_")]


def _removed(contract: Dict[str, Any]) -> List[str]:
    document = json.loads(build_module(get_iac_plugin("aws"), contract))
    blocks = document.get("removed") or []
    assert all(block["lifecycle"] == {"destroy": False} for block in blocks)
    return sorted(block["from"] for block in blocks)


class TestTheModule:
    def test_the_compute_is_declared_and_no_glue_entry(self) -> None:
        declared = _declared(_contract())
        assert _in_glue(_contract()) == []
        assert {address.split(".")[0] for address in declared} >= {
            "aws_redshiftserverless_namespace",
            "aws_redshiftserverless_workgroup",
        }

    def test_the_example_has_none_for_its_warehouse(self) -> None:
        contract = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
        assert _in_glue(contract) == []

    def test_an_earlier_state_forgets_both_and_destroys_neither(self) -> None:
        assert _removed(_contract()) == [DATABASE, TABLE]

    def test_a_database_another_table_uses_stays(self) -> None:
        contract = _contract(_expose("seeds", bucket="garden-lake", path="seeds/"))
        assert DATABASE in _in_glue(contract)
        assert _removed(contract) == [TABLE]

    def test_a_shared_database_was_never_in_the_state(self) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"]["packaging"] = {
            "mode": "isolated",
            "pool": "allotment",
            "containers": {"database": "shared"},
        }
        assert aws_redshift.former_addresses(contract) == [TABLE]

    def test_no_import_is_looked_for(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AWS_ACCOUNT_ID", "123456789012")
        plugin = get_iac_plugin("aws")
        found = [block.to for block in plugin.discover_imports(_contract())]
        assert found and not [address for address in found if "glue" in address]
        assert plugin.adoptable_tables(_contract()) == {}
        assert list(glue_tables(_contract())) == []


def _location(**changes: Any) -> Callable[[Dict[str, Any]], None]:
    return lambda contract: contract["exposes"][0]["binding"]["location"].update(changes)


def _binding(**changes: Any) -> Callable[[Dict[str, Any]], None]:
    return lambda contract: contract["exposes"][0]["binding"].update(changes)


def _build(**build: Any) -> Callable[[Dict[str, Any]], None]:
    return lambda contract: contract.update(builds=[{"id": "load", **build}])


def _partition_keys(contract: Dict[str, Any]) -> None:
    exposure = contract["exposes"][0]
    exposure["contract"]["schema"].append({"name": "planted", "type": "date"})
    exposure["binding"]["location"]["partitionBy"] = ["planted"]


def _external_schema(contract: Dict[str, Any]) -> None:
    contract["exposes"].append(
        _expose("spectrum", external_schema="lake", glue_database="harvest", database=None)
    )


READER = {"principal": "arn:aws:iam::123456789012:role/reader", "permissions": ["SELECT"]}
GRANTS = {"lakeFormation": {"grants": [READER]}}


@pytest.mark.parametrize(
    "change",
    [
        _location(namespace=None),
        _location(workgroup=None),
        _location(bucket="garden-lake"),
        _location(bucket="{{ env.GARDEN_BUCKET }}"),
        _location(path="beds/"),
        _partition_keys,
        _binding(format="iceberg"),
        _binding(governance=GRANTS),
        _external_schema,
        _build(engine="python"),
        _build(engine="glue"),
        _build(engine="dbt", execution={"runtime": {"platform": "athena"}}),
        _build(engine="python", outputs=["beds_model"]),
    ],
    ids=[
        "an Athena workgroup",
        "a namespace alone",
        "a bucket",
        "a bucket still to fill in",
        "a path",
        "partition keys",
        "Iceberg",
        "Lake Formation",
        "an external schema over the database",
        "a Python build",
        "a Glue build",
        "dbt on Athena",
        "a build whose outputs name no expose",
    ],
)
def test_a_contract_that_means_the_glue_table_is_as_before(
    change: Callable[[Dict[str, Any]], None],
) -> None:
    contract = _contract()
    change(contract)
    assert not aws_redshift.keeps_table(contract, contract["exposes"][0])
    assert aws_redshift.former_addresses(contract) == []
    declared = _in_glue(contract)
    assert DATABASE in declared and TABLE in declared


@pytest.mark.parametrize(
    "change",
    [
        _build(engine="dbt", execution={"runtime": {"platform": "redshift"}}),
        _build(engine="dbt-redshift"),
        lambda contract: contract.update(
            exposes=[*contract["exposes"], _expose("seeds", bucket="garden-lake", path="seeds/")],
            builds=[{"id": "load", "engine": "python", "outputs": ["seeds"]}],
        ),
    ],
    ids=["dbt on Redshift", "dbt-redshift", "a build of another expose"],
)
def test_a_build_that_cannot_write_there_changes_nothing(
    change: Callable[[Dict[str, Any]], None],
) -> None:
    contract = _contract()
    change(contract)
    assert aws_redshift.keeps_table(contract, contract["exposes"][0])


@pytest.mark.parametrize("fmt", ["redshift_serverless", "redshift_external_schema"])
def test_a_redshift_format_never_had_a_glue_table_to_forget(fmt: str) -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["format"] = fmt
    assert _in_glue(contract) == [] and _removed(contract) == []


_LISTED = {"namespace": "n", "workgroup": "w", "database": ["harvest"], "table": "beds"}


@pytest.mark.parametrize(
    "exposure", [None, {}, {"binding": None}, {"binding": {"platform": "aws", "location": "x"}}]
)
def test_a_shape_the_schema_refuses_is_no_redshift_table(exposure: Any) -> None:
    assert not aws_redshift.keeps_table({"exposes": [exposure]}, exposure)


def test_a_database_that_is_no_name_raises_nothing() -> None:
    contract = _contract(_expose("spectrum", glue_database="harvest"))
    contract["exposes"][0]["binding"]["location"] = _LISTED
    aws_redshift.keeps_table(contract, contract["exposes"][0])


class TestTheOthers:
    def test_the_plan_lists_nothing_in_glue(self) -> None:
        actions = plan_actions(_contract(), "123456789012", "eu-west-1", _LOG)
        assert not [action["op"] for action in actions if action["op"].startswith("glue.")]
        # Every plan has the staging bucket; the bucket behind a Glue database is not there.
        buckets = [action["bucket"] for action in actions if action["op"] == "s3.ensure_bucket"]
        assert buckets == ["123456789012-fluid-staging"]

    def test_the_live_diff_asks_glue_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.providers import aws_validation

        monkeypatch.setattr(
            aws_validation, "AWSValidationProvider", lambda *_a, **_k: pytest.fail("asked AWS")
        )
        contract = _contract()
        expose = contract["exposes"][0]
        base = _diff_live.ExposeLiveResult("beds", "aws", "", "")
        found = _diff_live._inspect_glue(expose, expose["binding"], None, base, contract)
        assert found.status == _diff_live.NOT_CHECKED
        assert "Redshift Serverless" in found.detail

    def test_fluid_test_does_not_miss_a_glue_table(self) -> None:
        validator = ContractValidator(EXAMPLE, provider_name="aws")
        validator.contract = _contract()
        validator.report = ValidationReport(
            contract_path="contract.fluid.yaml",
            contract_id="garden.reads",
            contract_version="0.7.7",
            validation_time=datetime.now(),
            duration=0.0,
        )
        validator.validation_provider = None  # a look-up would be reported as a warning
        assert not validator._validate_against_actual_resource(
            validator.contract["exposes"][0], "exposes[0]"
        )
        [issue] = validator.report.issues
        assert issue.severity == "info" and "Redshift Serverless keeps it" in issue.message

    @pytest.mark.parametrize("severity, passes", [("error", False), ("warn", True)])
    def test_a_schema_rule_says_why_it_was_not_checked(self, severity: str, passes: bool) -> None:
        contract = _contract()
        rule = {"id": "conforms", "type": "schema", "selector": "*", "severity": severity}
        contract["exposes"][0]["contract"]["dq"] = {"rules": [rule]}
        validator = ContractValidator(EXAMPLE, provider_name="aws")
        validator.contract = contract
        validator.report = ValidationReport(
            contract_path="contract.fluid.yaml",
            contract_id="garden.reads",
            contract_version="0.7.7",
            validation_time=datetime.now(),
            duration=0.0,
        )
        validator.validation_provider = object()  # asked nothing: Glue has no such table
        validator._validate_single_expose(contract["exposes"][0], 0)
        [check] = [one for one in validator.report.checks if one.rule_id == "conforms"]
        assert not check.passed and check.severity == severity
        assert "the table is in Redshift Serverless" in check.message
        assert "severity: warn" in check.message and "could not be read" not in check.message
        assert validator.report.is_valid() is passes

    def test_the_access_warning_does_not_send_to_lake_formation(self) -> None:
        policy = {"grants": [{"principal": "group:readers", "permissions": ["read"]}]}
        lake = _expose("seeds", bucket="garden-lake", path="seeds/")
        contract = _contract(lake, accessPolicy=policy)
        warnings = aws_access_warnings(contract)
        [redshift] = [warning for warning in warnings if "binding(s) beds:" in warning]
        [glue] = [warning for warning in warnings if "binding(s) seeds:" in warning]
        assert "Grant access in Redshift." in redshift and "Add them" not in redshift
        assert "governance.lakeFormation.grants" in glue
        assert redshift in validate_governance(contract)[1]

    def test_a_grant_is_named_and_not_compiled(self) -> None:
        policy = {"grants": [{"principal": "group:readers", "permissions": ["read"]}]}
        lake = _expose("seeds", bucket="garden-lake", path="seeds/")
        bindings, warnings = compile_policy(_contract(lake, accessPolicy=policy))
        assert "beds" not in json.dumps(bindings) and "seeds" in json.dumps(bindings)
        [said] = [warning for warning in warnings if "Redshift Serverless" in warning]
        assert "group:readers" in said and "'beds'" in said and "Grant it in Redshift" in said


def test_nothing_of_the_contract_is_changed() -> None:
    contract = _contract()
    _build(engine="dbt-redshift", outputs=["beds_model"])(contract)
    before = copy.deepcopy(contract)
    get_iac_plugin("aws").emit(contract)
    aws_redshift.former_addresses(contract)
    assert contract == before
