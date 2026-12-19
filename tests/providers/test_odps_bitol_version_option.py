# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Bitol ODPS and ODCS versions the Bitol exporter writes.

The Bitol exporter takes the ``apiVersion`` it is asked for (v1.0.0 or v1.1.0, whose
top-level ``type`` is written from ``metadata.productType``) and the ODCS version of the
contract it writes beside each output port. A version it does not write is a typed error.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.providers.odcs.versions import OdcsVersionError
from fluid_build.providers.odps_standard.provider import BitolOdpsProvider
from fluid_build.providers.odps_standard.versions import (
    NEWEST_API_VERSION,
    SUPPORTED_API_VERSIONS,
    BitolVersionError,
    normalize_api_version,
)

pytestmark = pytest.mark.unit


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.loans",
        "name": "loans",
        "metadata": {"name": "loans", "version": "1.0.0", "status": "active", "productType": "ADP"},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "LIB", "schema": "PUBLIC", "table": "LOANS"},
                },
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
    }


def test_the_supported_bitol_versions() -> None:
    assert SUPPORTED_API_VERSIONS == ("v1.0.0", "v1.1.0")
    assert NEWEST_API_VERSION == "v1.1.0"


@pytest.mark.parametrize(
    ("spelled", "version"),
    [
        (None, "v1.0.0"),
        ("", "v1.0.0"),
        ("1.1.0", "v1.1.0"),
        ("v1.1.0", "v1.1.0"),
        ("V1.0.0", "v1.0.0"),
    ],
)
def test_a_bitol_version_is_read_in_any_of_its_spellings(spelled: object, version: str) -> None:
    assert normalize_api_version(spelled) == version


@pytest.mark.parametrize("spelled", ["1.2.0", "2.0.0", "1.1", "latest", "v1.1.0.1"])
def test_a_bitol_version_no_exporter_writes_names_the_ones_that_are_written(spelled: str) -> None:
    with pytest.raises(BitolVersionError) as raised:
        normalize_api_version(spelled)
    assert "1.0.0" in str(raised.value) and "1.1.0" in str(raised.value)


def test_the_bitol_exporter_writes_the_version_it_is_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ODPS_API_VERSION", "v1.0.0")
    product = BitolOdpsProvider(api_version="v1.1.0").render(_contract())["product"]
    assert product["apiVersion"] == "v1.1.0"
    assert product["type"] == "aggregate"


def test_the_bitol_exporter_keeps_its_default_and_its_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ODPS_API_VERSION", raising=False)
    assert BitolOdpsProvider().api_version == "v1.0.0"
    monkeypatch.setenv("ODPS_API_VERSION", "v1.1.0")
    assert BitolOdpsProvider().api_version == "v1.1.0"


def test_the_bitol_exporter_refuses_a_version_it_does_not_write() -> None:
    with pytest.raises(BitolVersionError):
        BitolOdpsProvider(api_version="v1.2.0")


def test_the_contract_beside_each_port_is_written_at_the_odcs_version_asked_for() -> None:
    bundle = BitolOdpsProvider(api_version="v1.1.0", odcs_version="3.2.0").render(_contract())
    assert {c["apiVersion"] for c in bundle["contracts"].values()} == {"v3.2.0"}
    default = BitolOdpsProvider().render(_contract())
    assert {c["apiVersion"] for c in default["contracts"].values()} == {"v3.1.0"}


def test_the_bitol_exporter_refuses_an_odcs_version_it_does_not_write() -> None:
    with pytest.raises(OdcsVersionError):
        BitolOdpsProvider(odcs_version="3.9.0")
