# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A schema version this forge bundles is always the bundled copy, never a cached download.

The cache lives in ``~/.fluid/schema_cache`` and is shared by every install and every tool on the
machine. A copy of 0.7.7 fetched from upstream by an install whose bundled set lacked 0.7.7 used to
shadow this forge's own 0.7.7 for a day, so a rule the bundled schema allows (``strategy: scale``)
was refused. The order is now: bundled, then a fresh cached copy, then a fetch.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from fluid_build.schema_manager import (
    FluidSchemaManager,
    SchemaCache,
    SchemaVersion,
    validate_contract_file,
)

pytestmark = pytest.mark.unit

BUNDLED = "0.7.7"
NOT_BUNDLED = "0.7.9"  # from 0.8 on nothing is read from the cache or downloaded
UPSTREAM_COPY = {"title": "a download of the same version", "type": "object"}
DOWNLOAD_THAT_REFUSES_EVERY_CONTRACT = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["notInTheBundledSchema"],
}


def _manager(cache_dir: Path) -> FluidSchemaManager:
    return FluidSchemaManager(cache_dir=cache_dir)


def _seed(cache_dir: Path, version: str, schema: dict) -> None:
    SchemaCache(cache_dir).cache_schema(SchemaVersion.parse(version), schema)


def _refuse_network(self, version):  # noqa: ARG001
    raise AssertionError("the lookup must not reach the network")


def test_a_cached_copy_of_a_bundled_version_does_not_change_what_get_schema_returns(tmp_path):
    _seed(tmp_path / "cache", BUNDLED, UPSTREAM_COPY)
    manager = _manager(tmp_path / "cache")
    assert BUNDLED in manager._bundled_schemas
    expected = manager._bundled_schemas[BUNDLED]
    assert expected != UPSTREAM_COPY

    with patch.object(FluidSchemaManager, "_fetch_schema", _refuse_network):
        assert manager.get_schema(BUNDLED) == expected
        assert manager.get_schema(BUNDLED, offline_only=True) == expected
        assert manager.get_schema(BUNDLED, force_refresh=True) == expected
        assert manager.get_schema(SchemaVersion.parse(BUNDLED)) == expected


def test_validation_uses_the_bundled_schema_when_a_cached_copy_would_refuse_the_contract(tmp_path):
    """The reported symptom: upstream's 0.7.7 has no ``scale`` strategy, the bundled one has."""
    _seed(tmp_path / "cache", BUNDLED, DOWNLOAD_THAT_REFUSES_EVERY_CONTRACT)
    manager = _manager(tmp_path / "cache")
    contract = {
        "fluidVersion": BUNDLED,
        "kind": "DataProduct",
        "id": "loans",
        "name": "loans",
        "domain": "circulation",
        "metadata": {"owner": {"team": "circulation"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {"platform": "local", "format": "parquet", "location": {"path": "x"}},
                "contract": {"schema": [{"name": "id", "type": "string"}]},
            }
        ],
    }

    with patch.object(FluidSchemaManager, "_fetch_schema", _refuse_network):
        result = manager.validate_contract(contract, offline_only=True)
    assert result.is_valid, result.errors


def test_a_version_that_is_not_bundled_still_comes_from_a_fresh_cache(tmp_path):
    _seed(tmp_path / "cache", NOT_BUNDLED, UPSTREAM_COPY)
    manager = _manager(tmp_path / "cache")
    assert NOT_BUNDLED not in manager._bundled_schemas

    with patch.object(FluidSchemaManager, "_fetch_schema", _refuse_network):
        assert manager.get_schema(NOT_BUNDLED) == UPSTREAM_COPY
        assert manager.get_schema(NOT_BUNDLED, offline_only=True) == UPSTREAM_COPY


def test_force_refresh_skips_the_cache_for_a_version_that_is_not_bundled(tmp_path):
    _seed(tmp_path / "cache", NOT_BUNDLED, UPSTREAM_COPY)
    manager = _manager(tmp_path / "cache")
    fresh = {"title": "fetched now", "type": "object"}

    with patch.object(FluidSchemaManager, "_fetch_schema", return_value=fresh) as fetch:
        assert manager.get_schema(NOT_BUNDLED, force_refresh=True) == fresh
    fetch.assert_called_once()
    # the fetched copy replaces the cached one
    assert _manager(tmp_path / "cache").get_schema(NOT_BUNDLED, offline_only=True) == fresh


def test_offline_only_never_fetches_a_version_that_is_not_bundled_or_cached(tmp_path):
    manager = _manager(tmp_path / "cache")
    with patch.object(FluidSchemaManager, "_fetch_schema", _refuse_network):
        assert manager.get_schema(NOT_BUNDLED, offline_only=True) is None
        assert manager.get_schema(NOT_BUNDLED, offline_only=True, force_refresh=True) is None


def test_a_bundled_version_is_never_written_to_the_cache(tmp_path):
    cache_dir = tmp_path / "cache"
    manager = _manager(cache_dir)
    with patch.object(FluidSchemaManager, "_fetch_schema", _refuse_network):
        manager.get_schema(BUNDLED, force_refresh=True)
    assert not cache_dir.exists()


def test_a_manager_built_without_a_folder_writes_nothing_into_the_home(tmp_path, monkeypatch):
    """The suite's default cache is a per-test folder, so a test that downloads a schema into the
    default cache (the version here is not bundled, and the fetch is stubbed) leaves the home alone.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert Path.home() == home

    manager = FluidSchemaManager()
    with patch.object(FluidSchemaManager, "_fetch_schema", return_value=UPSTREAM_COPY):
        assert manager.get_schema(NOT_BUNDLED) == UPSTREAM_COPY

    assert list(manager.cache.cache_dir.glob("*.schema.json"))
    assert not (home / ".fluid").exists()


def test_validating_a_file_of_a_version_that_is_not_bundled_offline_never_fetches(tmp_path):
    contract = tmp_path / "contract.yaml"
    contract.write_text(f"fluidVersion: '{NOT_BUNDLED}'\nkind: DataProduct\nid: x\n")
    fetched: list = []

    def record(self, version):  # noqa: ARG001
        fetched.append(str(version))

    with patch.object(FluidSchemaManager, "_fetch_schema", record):
        result = validate_contract_file(str(contract), offline_only=True)

    assert not result.is_valid
    assert fetched == []
