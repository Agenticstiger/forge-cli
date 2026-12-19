# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The versions of the standards one ``fluid generate artifacts`` run writes.

``StandardsVersions`` holds the version asked for, else the one the environment pins, else the
newest each exporter writes; a version no exporter writes is that standard's typed error.
"""

from __future__ import annotations

import pytest

from fluid_build.forge.core.standards_versions import StandardsVersions
from fluid_build.providers.odcs.versions import OdcsVersionError
from fluid_build.providers.odps_standard.versions import BitolVersionError
from fluid_build.providers.opds.versions import OpdsVersionError

pytestmark = pytest.mark.unit


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("ODPS_VERSION", "OPDS_VERSION", "ODPS_API_VERSION"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_stage_3_writes_the_newest_version_of_each_standard(clean_env: pytest.MonkeyPatch) -> None:
    standards = StandardsVersions()
    assert (standards.lf_version(), standards.bitol_version(), standards.odcs_version()) == (
        "4.2",
        "v1.1.0",
        "v3.2.0",
    )


def test_stage_3_writes_the_version_it_is_asked_for(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ODPS_VERSION", "4.2")
    clean_env.setenv("ODPS_API_VERSION", "v1.1.0")
    standards = StandardsVersions(odps_lf="4.1", odps_bitol="v1.0.0", odcs="v3.1.0")
    assert (standards.lf_version(), standards.bitol_version(), standards.odcs_version()) == (
        "4.1",
        "v1.0.0",
        "v3.1.0",
    )


def test_stage_3_keeps_a_version_the_environment_pins(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("ODPS_VERSION", "4.1")
    clean_env.setenv("ODPS_API_VERSION", "v1.0.0")
    standards = StandardsVersions()
    assert standards.lf_version() == "4.1" and standards.bitol_version() == "v1.0.0"
    clean_env.delenv("ODPS_VERSION")
    clean_env.setenv("OPDS_VERSION", "4.1")
    assert StandardsVersions().lf_version() == "4.1"


def test_stage_3_refuses_a_version_no_exporter_writes(clean_env: pytest.MonkeyPatch) -> None:
    with pytest.raises(OpdsVersionError):
        StandardsVersions(odps_lf="4.3").lf_version()
    with pytest.raises(BitolVersionError):
        StandardsVersions(odps_bitol="v2.0.0").bitol_version()
    with pytest.raises(OdcsVersionError):
        StandardsVersions(odcs="3.3.0").odcs_version()
