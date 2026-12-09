# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract that states no version has none after an ODCS export and import.

ODCS requires ``version``, so the exporter writes ``1.0.0`` when the contract states none. The
importer read that back as a version the contract had stated and, for a 0.7.7 document (which has a
root ``version``), wrote ``version: "1.0.0"`` at the root: an export followed by an import was not
a fixed point. The export now marks the fallback it wrote, and the import leaves the root version
out while the marker and the fallback agree.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.providers.odcs.odcs import OdcsProvider

pytestmark = pytest.mark.unit

FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "contracts"
    / "compatibility"
    / "minimal_077.yaml"
)


def _contract(version: Any = None) -> Dict[str, Any]:
    contract = yaml.safe_load(FIXTURE.read_text("utf-8"))
    assert "version" not in contract
    if version is not None:
        contract["version"] = version
    return contract


def _round_trip(contract: Dict[str, Any]) -> Dict[str, Any]:
    provider = OdcsProvider()
    return provider.import_contract(provider.render(copy.deepcopy(contract)))


def test_a_contract_with_no_version_has_none_after_the_round_trip() -> None:
    back = _round_trip(_contract())
    assert back["fluidVersion"] == "0.7.7"
    assert "version" not in back, back.get("version")


def test_the_exported_document_still_carries_the_version_odcs_requires() -> None:
    assert OdcsProvider().render(_contract())["version"] == "1.0.0"


@pytest.mark.parametrize("stated", ["1.0.0", "2.0.0", "0.3.1"])
def test_a_version_the_contract_states_survives_unchanged(stated: str) -> None:
    assert _round_trip(_contract(stated))["version"] == stated


def test_a_second_round_trip_is_a_fixed_point() -> None:
    once = _round_trip(_contract())
    provider = OdcsProvider()
    assert provider.render(copy.deepcopy(once))["version"] == "1.0.0"
    assert "version" not in provider.import_contract(provider.render(copy.deepcopy(once)))


def test_a_document_from_another_tool_that_states_1_0_0_keeps_it() -> None:
    exported = OdcsProvider().render(_contract())
    exported["customProperties"] = [
        p for p in exported.get("customProperties", []) if p.get("property") != "fluidExtras"
    ]
    assert exported["version"] == "1.0.0"
    back = OdcsProvider().import_contract(exported)
    # Where the declared schema has no root ``version`` it rides in the round-trip bucket.
    kept = back.get("version") or back["extensions"]["odcs"].get("version")
    assert kept == "1.0.0"


def test_a_marker_does_not_hide_a_version_that_differs_from_the_fallback() -> None:
    provider = OdcsProvider()
    exported = provider.render(_contract())
    exported["version"] = "3.1.4"
    assert provider.import_contract(exported)["version"] == "3.1.4"
