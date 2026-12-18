# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a Snowflake Iceberg expose is built on: the shared storage rule."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.iac.providers import snowflake_platform as sp

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ROLE = "arn:aws:iam::123456789012:role/gym-reader"


def _binding(*, fmt: str = "iceberg", catalog: Any = None, **extra: Any) -> Dict[str, Any]:
    location: Dict[str, Any] = {"database": "GYM_DB", "schema": "CLASSES", "table": "BOOKINGS"}
    location.update(extra.pop("location", {}))
    if catalog is not None:
        location["catalog"] = catalog
    return {"platform": "snowflake", "format": fmt, "location": location, **extra}


def _contract(binding: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": "gym.bookings",
        "name": "Bookings",
        "exposes": [{"exposeId": "b", "binding": binding}],
    }


def test_the_format_alone_makes_a_snowflake_binding_iceberg() -> None:
    assert sp.is_snowflake_iceberg(_binding(fmt="iceberg"))
    assert sp.is_snowflake_iceberg(_binding(fmt="ICEBERG_TABLE"))
    assert not sp.is_snowflake_iceberg(_binding(fmt="snowflake_table"))
    assert not sp.is_snowflake_iceberg({**_binding(), "platform": "aws"})


@pytest.mark.parametrize("catalog", [None, "snowflake"])
def test_snowflake_catalog_is_the_cataloged_case(catalog: Any) -> None:
    assert sp.is_snowflake_cataloged(_binding(catalog=catalog))


@pytest.mark.parametrize("catalog", ["glue", "rest", "polaris"])
def test_an_external_catalog_is_not_cataloged_by_snowflake(catalog: str) -> None:
    binding = _binding(catalog=catalog)
    assert sp.is_snowflake_iceberg(binding)
    assert not sp.is_snowflake_cataloged(binding)


def test_a_plain_table_is_not_cataloged() -> None:
    assert not sp.is_snowflake_cataloged(_binding(fmt="snowflake_table"))


def test_an_s3_warehouse_with_a_role_gives_a_volume_the_module_creates() -> None:
    binding = _binding(location={"warehouse": "s3://gym-archive/classes/", "iam_role_arn": ROLE})
    storage = sp.iceberg_storage(_contract(binding), binding)
    assert storage is not None and storage.created_by_module and not storage.managed


def test_a_gcs_warehouse_needs_no_role() -> None:
    binding = _binding(location={"warehouse": "gs://gym-archive/classes/"})
    storage = sp.iceberg_storage(_contract(binding), binding)
    assert storage is not None and storage.created_by_module


def test_a_bucket_counts_as_s3_and_needs_the_role() -> None:
    bare = _binding(location={"bucket": "gym-archive"})
    assert sp.iceberg_storage(_contract(bare), bare) is None
    roled = _binding(location={"bucket": "gym-archive", "iam_role_arn": ROLE})
    assert sp.iceberg_storage(_contract(roled), roled) is not None


def test_s3_without_a_role_and_no_storage_give_none() -> None:
    no_role = _binding(location={"warehouse": "s3://gym-archive/classes/"})
    assert sp.iceberg_storage(_contract(no_role), no_role) is None
    nothing = _binding()
    assert sp.iceberg_storage(_contract(nothing), nothing) is None


def test_a_named_volume_is_used_as_written_and_not_created() -> None:
    binding = _binding(icebergConfig={"properties": {"external_volume": "GYM_VOL"}})
    storage = sp.iceberg_storage(_contract(binding), binding)
    assert storage == sp.IcebergStorage("GYM_VOL", False)
    assert not storage.managed


@pytest.mark.parametrize("spelling", ["SNOWFLAKE_MANAGED", "snowflake_managed"])
def test_the_managed_name_means_snowflakes_own_storage(spelling: str) -> None:
    binding = _binding(icebergConfig={"properties": {"external_volume": spelling}})
    storage = sp.iceberg_storage(_contract(binding), binding)
    assert storage is not None and storage.managed and not storage.created_by_module


def test_dbt_base_location_is_schema_then_table() -> None:
    assert sp.dbt_base_location("CLASSES", "BOOKINGS") == "_dbt/CLASSES/BOOKINGS"


NOT_A_MAPPING = pytest.mark.parametrize(
    "location", ["s3://gym/classes", ["gym"], 5], ids=["string", "list", "number"]
)


@NOT_A_MAPPING
def test_a_location_that_is_not_a_mapping_reads_as_no_location(location: Any) -> None:
    # fluid validate refuses such a location; until then the rule reads it as none.
    binding = {"platform": "snowflake", "format": "iceberg", "location": location}
    no_location = {"platform": "snowflake", "format": "iceberg"}
    assert sp.is_snowflake_cataloged(binding) == sp.is_snowflake_cataloged(no_location)
    assert sp.iceberg_storage(_contract(binding), binding) is None


@NOT_A_MAPPING
def test_only_the_location_is_refused_when_it_is_not_a_mapping(location: Any) -> None:
    from fluid_build.iac.providers.snowflake_bindings import binding_shape_findings

    binding = {
        "platform": "snowflake",
        "format": "iceberg",
        "location": location,
        "icebergConfig": {"properties": {"external_volume": "GYM_VOL"}},
    }
    refusals, _ = binding_shape_findings(_contract(binding))
    assert [str(r).split(" has no ")[0] for r in refusals] == ["exposes[b]"], refusals
