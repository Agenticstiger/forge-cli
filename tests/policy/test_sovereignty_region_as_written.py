# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Sovereignty findings name a Snowflake region as the contract writes it, and every region
Snowflake lists resolves to a jurisdiction.

A Snowflake binding names its account's region as the Snowflake region id
(``AWS_EU_CENTRAL_1``) or as the cloud's code (``eu-central-1``); the policy compares the cloud
code. A finding that showed only the code named a region the contract does not contain. A
denied region also came with "Use one of the allowed regions: none specified" when the policy
lists no allowed regions, a suggestion with nothing in it.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.policy.sovereignty import SovereigntyValidator, region_jurisdiction_map

pytestmark = [pytest.mark.unit, pytest.mark.policy]


def _contract(sovereignty: Dict[str, Any], *regions: str) -> Dict[str, Any]:
    exposes: List[Dict[str, Any]] = []
    for index, region in enumerate(regions):
        exposes.append(
            {
                "exposeId": f"shelf_{index}",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": "SHELF_DB",
                        "schema": "LENDING",
                        "table": f"SHELF_{index}",
                        "region": region,
                    },
                },
                "contract": {"schema": [{"name": "book_id", "type": "integer"}]},
            }
        )
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.lending.shelf_v1",
        "name": "Library Shelf",
        "sovereignty": sovereignty,
        "exposes": exposes,
    }


def _violations(contract: Dict[str, Any]) -> List[Any]:
    _valid, violations = SovereigntyValidator().validate(contract)
    return violations


def test_azure_mexico_central_resolves_to_mexico() -> None:
    assert region_jurisdiction_map().get("mexicocentral") == "MX"


def test_a_snowflake_region_in_azure_mexico_central_has_a_jurisdiction() -> None:
    contract = _contract(
        {"jurisdiction": "Global", "enforcementMode": "strict"}, "AZURE_MEXICOCENTRAL"
    )
    messages = [v.message for v in _violations(contract)]
    assert not any("no known jurisdiction" in m for m in messages), messages


def test_a_denied_snowflake_region_is_named_as_written_with_its_code() -> None:
    contract = _contract(
        {"jurisdiction": "Global", "deniedRegions": ["eu-central-1"], "enforcementMode": "strict"},
        "AWS_EU_CENTRAL_1",
    )
    denied = [v for v in _violations(contract) if "explicitly denied" in v.message]
    assert len(denied) == 1
    assert "AWS_EU_CENTRAL_1" in denied[0].message
    assert "eu-central-1" in denied[0].message


def test_a_denied_region_without_an_allowed_list_suggests_no_empty_list() -> None:
    contract = _contract(
        {"jurisdiction": "Global", "deniedRegions": ["eu-central-1"], "enforcementMode": "strict"},
        "AWS_EU_CENTRAL_1",
    )
    denied = [v for v in _violations(contract) if "explicitly denied" in v.message]
    assert len(denied) == 1
    assert "none specified" not in (denied[0].suggestion or "")
    assert denied[0].suggestion


def test_a_denied_cloud_code_still_reads_as_written() -> None:
    contract = _contract(
        {"jurisdiction": "Global", "deniedRegions": ["eu-central-1"], "enforcementMode": "strict"},
        "eu-central-1",
    )
    denied = [v for v in _violations(contract) if "explicitly denied" in v.message]
    assert len(denied) == 1
    assert "Region 'eu-central-1'" in denied[0].message


@pytest.mark.parametrize("written", [" eu-central-1 ", "eu-central-1\n", "\teu-central-1"])
def test_a_padded_region_is_read_as_the_region_check_reads_it(written: str) -> None:
    """The plan-time region check reads the region without its surrounding spaces, so the
    policy does too: a deny on eu-central-1 holds for a padded eu-central-1."""
    contract = _contract(
        {"jurisdiction": "Global", "deniedRegions": ["eu-central-1"], "enforcementMode": "strict"},
        written,
    )
    denied = [v for v in _violations(contract) if "explicitly denied" in v.message]
    assert len(denied) == 1
    assert denied[0].severity == "error"


def test_a_region_off_snowflake_is_named_once_as_written() -> None:
    contract = _contract(
        {"jurisdiction": "Global", "deniedRegions": ["eu-central-1"], "enforcementMode": "strict"},
        "eu-central-1",
    )
    contract["exposes"][0]["binding"]["platform"] = "aws"
    contract["exposes"][0]["binding"]["location"]["region"] = " eu-central-1 "
    messages = [v.message for v in _violations(contract)]
    assert not any("(" in m and "eu-central-1 )" in m for m in messages), messages
