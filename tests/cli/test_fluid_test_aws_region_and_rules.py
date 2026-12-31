# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` on AWS: where it looks for the table, and what it says about the quality
rules it does not run. boto3 is a stand-in here: nothing reaches AWS."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import contract_validation as cv
from fluid_build.providers import aws_validation

pytestmark = pytest.mark.unit

NEW = "0.8.0-preview.1"


class _Missing(Exception):
    response = {"Error": {"Code": "EntityNotFoundException"}}


class _Aws:
    """A ``boto3`` whose Glue holds ``garden.people`` in ``home`` alone."""

    def __init__(self, home: str) -> None:
        self.home = home
        self.asked: List[Optional[str]] = []
        outer = self

        class _Glue:
            def __init__(self, region: Optional[str]) -> None:
                self.region = region

            def get_databases(self, **_: Any) -> Dict[str, Any]:
                return {}

            def get_table(self, **_: Any) -> Dict[str, Any]:
                outer.asked.append(self.region)
                if self.region != outer.home:
                    raise _Missing()
                columns = [{"Name": "id", "Type": "int"}]
                return {"Table": {"Name": "people", "StorageDescriptor": {"Columns": columns}}}

        class _Session:
            def __init__(self, region_name: Optional[str] = None, **_: Any) -> None:
                self.region = region_name

            def client(self, *_: Any, **__: Any) -> _Glue:
                return _Glue(self.region)

        self.Session = _Session


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> _Aws:
    fake = _Aws("eu-west-1")
    monkeypatch.setattr(cv, "AWS_VALIDATION_AVAILABLE", True)
    monkeypatch.setattr(aws_validation, "boto3", fake, raising=False)
    monkeypatch.setattr(aws_validation, "ClientError", _Missing, raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    return fake


def _expose(name: str, region: Optional[str], contract: Dict[str, Any]) -> Dict[str, Any]:
    location = {"database": "garden", "table": "people", "bucket": "garden-lake", "path": name}
    if region:
        location["region"] = region
    return {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": "aws", "format": "parquet", "location": location},
        "contract": {"schema": [{"name": "id", "type": "integer"}], **contract},
    }


def _report(
    root: Path,
    *,
    version: str = "0.7.6",
    regions: tuple = ("eu-west-1",),
    contract: Optional[Dict[str, Any]] = None,
    region_flag: Optional[str] = None,
) -> cv.ValidationReport:
    exposes = [_expose(f"people{n}", r, contract or {}) for n, r in enumerate(regions)]
    document = {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "bronze.garden_people",
        "name": "Garden people",
        "description": "People of a garden shop.",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "exposes": exposes,
    }
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return cv.ContractValidator(path, region=region_flag, track_history=False).validate()


class TestTheRegionOfTheBinding:
    def test_the_binding_names_the_region(self, tmp_path: Path, aws: _Aws) -> None:
        report = _report(tmp_path)

        assert set(aws.asked) == {"eu-west-1"}
        assert report.get_errors() == []

    def test_the_flag_wins(self, tmp_path: Path, aws: _Aws) -> None:
        report = _report(tmp_path, region_flag="eu-central-1")

        assert set(aws.asked) == {"eu-central-1"}
        assert report.get_errors()

    def test_the_binding_wins_over_the_environment(
        self, tmp_path: Path, aws: _Aws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_REGION", "eu-central-1")

        _report(tmp_path)

        assert set(aws.asked) == {"eu-west-1"}

    def test_a_silent_binding_takes_the_region_apply_takes(
        self, tmp_path: Path, aws: _Aws, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")

        _report(tmp_path, regions=(None,))

        assert set(aws.asked) == {"eu-west-1"}

    @pytest.mark.parametrize("regions", [(None,), ("eu-west-1", "eu-central-1")])
    def test_without_one_region_it_stays_us_east_1(
        self, tmp_path: Path, aws: _Aws, regions: tuple
    ) -> None:
        _report(tmp_path, regions=regions)

        assert set(aws.asked) == {"us-east-1"}


_RULES = {
    "dq": {
        "rules": [
            {"id": "complete", "type": "completeness", "selector": "id", "severity": "error"},
            {"id": "right", "type": "accuracy", "selector": "id", "severity": "critical"},
        ]
    },
    "quality": [{"rule": "positive", "expression": "id > 0", "severity": "error"}],
}


class TestRulesThatAthenaDoesNotRun:
    def test_a_0_8_contract_reads_them_as_not_checked(self, tmp_path: Path, aws: _Aws) -> None:
        report = _report(tmp_path, version=NEW, contract=_RULES)

        outcomes = {c.rule_id: c for c in report.checks if c.category == "quality"}
        assert sorted(outcomes) == ["complete", "positive", "right"]
        assert all(o.not_checked and not o.passed for o in outcomes.values())
        assert report.checks_not_checked == 3
        assert report.checks_failed == 0
        assert report.get_errors() == []
        assert outcomes["complete"].message.startswith("Rule 'complete' was not checked: it ")
        assert "AWS (Athena)" in outcomes["complete"].message
        # A rule no engine can check says why it cannot, as everywhere.
        assert "is an accuracy rule" in outcomes["right"].message

    def test_an_older_contract_fails_them_as_before(self, tmp_path: Path, aws: _Aws) -> None:
        report = _report(tmp_path, contract=_RULES)

        outcomes = [c for c in report.checks if c.category == "quality"]
        assert [(o.passed, o.not_checked, o.actual) for o in outcomes] == [
            (False, False, "not executed")
        ] * 3
        assert report.checks_failed == 3
        assert len(report.get_errors()) == 3
