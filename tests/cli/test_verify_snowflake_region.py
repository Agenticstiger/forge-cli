# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` compares a Snowflake expose's declared region with the account's.

The plan-time check stops an apply to an account in another region; verify reports a product
whose account is not, or no longer, in the region its contract declares. ``CURRENT_REGION()``
is matched as the plan-time check matches it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _verify_snowflake_platform as platform

pytestmark = [pytest.mark.unit]


def _expose(region: Optional[Any]) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"}
    if region is not None:
        location["region"] = region
    return {
        "exposeId": "loans",
        "binding": {"platform": "snowflake", "format": "snowflake_table", "location": location},
    }


class _Account:
    def __init__(self, region: Optional[str] = None, error: Optional[Exception] = None) -> None:
        self.region = region
        self.error = error
        self.statements: List[str] = []

    def __call__(self, sql: str, params: Any = None) -> List[tuple]:
        self.statements.append(sql)
        if self.error is not None:
            raise self.error
        return [(self.region,)]


def _dimensions(region: Optional[Any], account: _Account) -> Dict[str, Dict[str, Any]]:
    return platform.for_expose(account, _expose(region), {}, "SHELF_DB", "LENDING", "LOANS")


@pytest.mark.parametrize(
    "declared, live",
    [
        ("eu-central-2", "AWS_EU_CENTRAL_2"),
        ("AWS_EU_CENTRAL_2", "PUBLIC.AWS_EU_CENTRAL_2"),
        ("eu-central-2", "SHELF_GROUP.AWS_EU_CENTRAL_2"),
        ("us-gov-west-1", "AWS_US_GOV_WEST_1_FHPLUS"),
    ],
)
def test_the_declared_region_passes(declared: str, live: str) -> None:
    dimension = _dimensions(declared, _Account(live))["region"]
    assert dimension["status"] == "pass"
    assert dimension["actual"] == live


def test_another_region_fails_and_makes_the_result_a_critical_mismatch() -> None:
    dimension = _dimensions("eu-west-1", _Account("AWS_EU_CENTRAL_2"))["region"]
    assert dimension["status"] == "fail"
    assert "AWS_EU_CENTRAL_2" in dimension["message"]
    assert "eu-west-1" in dimension["message"]
    result: Dict[str, Any] = {"status": "match", "severity": {"level": "INFO"}, "dimensions": {}}
    platform.merge_into(result, {"region": dimension})
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"


def test_an_unread_region_is_an_error_without_the_driver_text() -> None:
    class _Denied(Exception):
        errno = 3001

    dimension = _dimensions("eu-central-2", _Account(error=_Denied("secret detail")))["region"]
    assert dimension["status"] == "error"
    assert "3001" in dimension["message"]
    assert "secret detail" not in dimension["message"]


@pytest.mark.parametrize("region", [None, "", "   "])
def test_no_region_reads_nothing(region: Any) -> None:
    account = _Account("AWS_EU_CENTRAL_2")
    assert "region" not in _dimensions(region, account)
    assert account.statements == []


def test_a_region_from_the_environment_is_filled_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHELF_REGION", "eu-central-2")
    dimension = _dimensions("{{ env.SHELF_REGION }}", _Account("AWS_EU_CENTRAL_2"))["region"]
    assert dimension["status"] == "pass"
    assert dimension["expected"] == "eu-central-2"


@pytest.mark.parametrize("region", ["{{ env.SHELF_REGION }}", "eu central", "EU", 12])
def test_a_region_that_cannot_be_compared_is_an_error_not_a_skip(
    region: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SHELF_REGION", raising=False)
    account = _Account("AWS_EU_CENTRAL_2")
    dimension = _dimensions(region, account)["region"]
    assert dimension["status"] == "error"
    assert "binding.location.region" in dimension["message"]
    assert account.statements == []
    result: Dict[str, Any] = {"status": "match", "severity": {"level": "INFO"}, "dimensions": {}}
    platform.merge_into(result, {"region": dimension})
    assert result["status"] == "error"


def test_a_filled_in_value_that_is_no_region_is_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHELF_REGION", "shelf secret value")
    dimension = _dimensions("{{ env.SHELF_REGION }}", _Account("AWS_EU_CENTRAL_2"))["region"]
    assert dimension["status"] == "error"
    assert "shelf secret value" not in dimension["message"]
    assert "{{ env.SHELF_REGION }}" in dimension["message"]


def test_a_variable_that_holds_a_secret_is_never_filled_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", "shelfvalue99")
    account = _Account("AWS_EU_CENTRAL_2")
    dimension = _dimensions("{{ env.SNOWFLAKE_PASSWORD }}", account)["region"]
    assert dimension["status"] == "error"
    assert "shelfvalue99" not in str(dimension)
    assert account.statements == []
