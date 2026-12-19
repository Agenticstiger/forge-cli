# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ODPS versions the Linux Foundation exporter writes, and how a version is spelled.

``4.1`` is the exporter's default and ``4.2`` is written when asked for; any other version is a
typed error naming the ones that are written. The environment names a version too, and a
version it names that no exporter writes is logged and ignored, as ``ODPS_API_VERSION`` is.
"""

from __future__ import annotations

import pytest

from fluid_build.providers.opds.opds import ODPS_4_1_SCHEMA_URL, OdpsProvider
from fluid_build.providers.opds.versions import (
    DEFAULT_VERSION,
    NEWEST_VERSION,
    SUPPORTED_VERSIONS,
    OpdsVersionError,
    at_least,
    normalize_version,
    schema_url,
    version_of,
)

pytestmark = pytest.mark.unit


def test_the_supported_versions_and_the_default() -> None:
    assert SUPPORTED_VERSIONS == ("4.1", "4.2")
    assert DEFAULT_VERSION == "4.1"
    assert NEWEST_VERSION == "4.2"


@pytest.mark.parametrize(
    ("spelled", "version"),
    [
        (None, "4.1"),
        ("", "4.1"),
        ("4.1", "4.1"),
        ("4.2", "4.2"),
        ("v4.2", "4.2"),
        ("V4.2", "4.2"),
        ("4.2.0", "4.2"),
        (" 4.2 ", "4.2"),
        (4.2, "4.2"),
    ],
)
def test_a_version_is_read_in_any_of_its_spellings(spelled: object, version: str) -> None:
    assert normalize_version(spelled) == version


@pytest.mark.parametrize("spelled", ["4.0", "4.3", "5.0", "4.2.1", "latest", "4", "v", "4.2; x"])
def test_a_version_no_exporter_writes_names_the_ones_that_are_written(spelled: str) -> None:
    with pytest.raises(OpdsVersionError) as raised:
        normalize_version(spelled)
    message = str(raised.value)
    assert "4.1" in message and "4.2" in message


def test_a_schema_url_is_the_one_the_specification_publishes() -> None:
    assert schema_url("4.1") == ODPS_4_1_SCHEMA_URL
    assert schema_url("4.2") == "https://opendataproducts.org/v4.2/schema/odps.json"


def test_a_document_is_read_as_the_version_it_declares() -> None:
    assert version_of({"version": "4.2"}) == "4.2"
    assert version_of({"version": "4.1"}) == "4.1"
    assert version_of({"version": "v4.1"}) == "4.1"
    assert version_of({"version": 4.1}) == "4.1"
    assert version_of({"version": "dev"}) is None
    assert version_of({"version": "5.0"}) is None
    assert version_of({"version": True}) is None
    assert version_of({}) is None
    assert version_of([]) is None


def test_a_version_is_at_least_another() -> None:
    assert at_least("4.2", "4.1") and at_least("4.2", "4.2") and at_least("4.1", "4.1")
    assert not at_least("4.1", "4.2")


def test_the_exporter_writes_4_1_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ODPS_VERSION", raising=False)
    monkeypatch.delenv("OPDS_VERSION", raising=False)
    provider = OdpsProvider()
    assert provider.opds_version == "4.1"
    assert provider.opds_schema_url == ODPS_4_1_SCHEMA_URL


def test_the_exporter_writes_the_version_it_is_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODPS_VERSION", "4.1")
    provider = OdpsProvider(version="4.2")
    assert provider.opds_version == "4.2"
    assert provider.opds_schema_url == schema_url("4.2")
    assert provider.odcs_contract_version == "3.1.0"
    assert OdpsProvider(version="4.2", odcs_version="3.2.0").odcs_contract_version == "3.2.0"


def test_the_exporter_refuses_a_version_it_does_not_write() -> None:
    with pytest.raises(OpdsVersionError):
        OdpsProvider(version="4.3")


def test_the_environment_names_the_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODPS_VERSION", "4.2")
    assert OdpsProvider().opds_version == "4.2"


def test_a_version_the_environment_names_and_no_exporter_writes_is_ignored(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ODPS_VERSION", "4.9")
    with caplog.at_level("WARNING"):
        provider = OdpsProvider()
    assert provider.opds_version == "4.1"
    assert "ODPS_VERSION ignored" in caplog.text
