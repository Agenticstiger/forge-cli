# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt-snowflake before 1.13 writes a base location in every Iceberg CREATE, which Snowflake
refuses for a table on its own storage: such a build is refused before dbt runs."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.build_runners.dbt.runner import _plugin_versions
from fluid_build.engines.dbt.catalogs_yml import refuse_unbuildable_iceberg

pytestmark = pytest.mark.unit

S3 = {
    "warehouse": "s3://shelf-archive/lending/",
    "iam_role_arn": "arn:aws:iam::123456789012:role/r",
}

CORE = """Core:
  - installed: 1.10.4
  - latest:    1.10.4 - Up to date!

Plugins:
  - duckdb:    1.9.3 - Up to date!
  - snowflake: 1.12.6 - Up to date!
"""

UPDATE_NOTE = """Plugins:
  - snowflake: 1.12.6 - Update available!
  - athena:   1.10.1   - Update available!

  At least one plugin is out of date with dbt-core.
"""


def _contract(managed: bool = True, **location: Any) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "iceberg",
        "location": {
            "database": "SHELF_DB",
            "schema": "LENDING",
            "table": "LOANS",
            "catalog": "snowflake",
            **location,
        },
    }
    if managed:
        binding["icebergConfig"] = {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}
    return {
        "id": "silver.shelf.loans",
        "exposes": [{"exposeId": "loans", "kind": "table", "binding": binding}],
        "builds": [
            {
                "id": "loans",
                "engine": "dbt",
                "pattern": "embedded-logic",
                "properties": {"sql": "SELECT 1 AS BOOK_ID"},
                "execution": {"runtime": {"platform": "snowflake"}},
                "outputs": ["loans"],
            }
        ],
    }


def _check(contract: Dict[str, Any], version: Any) -> None:
    refuse_unbuildable_iceberg(contract, contract["builds"][0], version)


def test_a_managed_iceberg_expose_is_refused_on_1_12() -> None:
    with pytest.raises(RuntimeError) as err:
        _check(_contract(), "1.12.6")
    text = str(err.value)
    assert "'loans'" in text and "1.12.6" in text and "base location" in text
    assert "1.13" in text and "external volume" in text


@pytest.mark.parametrize("version", ["1.13.0b1", "1.13.0", "1.14.2", "2.0.0", None, "", "weird"])
def test_a_new_or_unknown_version_passes(version: Any) -> None:
    _check(_contract(), version)


def test_a_volume_on_s3_passes_on_1_12() -> None:
    _check(_contract(managed=False, **S3), "1.12.6")


def test_a_plain_table_passes_on_1_12() -> None:
    contract = _contract()
    contract["exposes"][0]["binding"]["format"] = "snowflake_table"
    _check(contract, "1.12.6")


def test_another_adapter_passes() -> None:
    contract = _contract()
    contract["builds"][0]["execution"]["runtime"]["platform"] = "duckdb"
    _check(contract, "1.12.6")


def test_plugin_versions_read_the_listed_plugins() -> None:
    assert _plugin_versions(CORE) == {"duckdb": "1.9.3", "snowflake": "1.12.6"}


def test_plugin_versions_with_an_update_note() -> None:
    assert _plugin_versions(UPDATE_NOTE) == {"snowflake": "1.12.6", "athena": "1.10.1"}


def test_plugin_versions_without_a_plugins_section() -> None:
    assert _plugin_versions("dbt Fusion 2.0.0") == {}


def test_the_runner_gate_leaves_a_volume_name_that_is_no_identifier_to_validate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from fluid_build.build_runners.dbt import runner

    contract = _contract(managed=False)
    contract["exposes"][0]["binding"]["icebergConfig"] = {
        "properties": {"external_volume": "shelf-vol"}
    }
    monkeypatch.setattr(runner, "_contract_of_build", lambda directory, build: contract)
    runner._refuse_unbuildable_iceberg(contract["builds"][0], tmp_path)
