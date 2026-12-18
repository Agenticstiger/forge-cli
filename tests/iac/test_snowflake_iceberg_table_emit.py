# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake expose bound as ``format: iceberg`` is created as a ``snowflake_iceberg_table``.

The module never writes a plain table for it, keeps the columns the build owns out of the
plan, and leaves no table to the catalog-linked database of a Glue or REST catalog.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.iceberg_validation import validate_iceberg_bindings
from fluid_build.iac.naming import safe_ident
from fluid_build.iac.providers.snowflake import _container_deps
from fluid_build.iac.providers.snowflake_bindings import binding_shape_findings
from fluid_build.iac.shadow import _TF_TYPE_TO_KIND

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ROLE = "arn:aws:iam::123456789012:role/gym-reader"
S3 = {"warehouse": "s3://gym-archive/classes/", "iam_role_arn": ROLE}
KEY = safe_ident("gym_bookings_GYM_DB_CLASSES_BOOKINGS")
LOCKED = ["column", "base_location", "external_volume", "catalog"]


def _contract(config: Dict[str, Any] | None = None, **location: Any) -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "iceberg",
        "location": {
            "database": "GYM_DB",
            "schema": "CLASSES",
            "table": "BOOKINGS",
            **location,
        },
    }
    if config is not None:
        binding["icebergConfig"] = config
    return {
        "id": "gym.bookings",
        "name": "Bookings",
        "exposes": [
            {
                "exposeId": "bookings",
                "binding": binding,
                "contract": {
                    "schema": [
                        {"name": "BOOKING_ID", "type": "integer", "required": True},
                        {"name": "MEMBER", "type": "string", "description": "who booked"},
                    ]
                },
            }
        ],
    }


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("snowflake").emit(contract)


def _table(res: Dict[str, Any]) -> Dict[str, Any]:
    return res["snowflake_iceberg_table"][KEY]


def _managed() -> Dict[str, Any]:
    return {"properties": {"external_volume": "SNOWFLAKE_MANAGED"}}


def test_an_iceberg_expose_gets_no_plain_snowflake_table() -> None:
    resources = _emit(_contract(**S3))
    assert "snowflake_table" not in resources
    plain = [t.get("name") for t in resources.get("snowflake_table", {}).values()]
    assert "BOOKINGS" not in plain, plain


def test_the_body_of_a_table_on_a_volume_the_module_creates() -> None:
    res = _emit(_contract(**S3))
    body = _table(res)
    (vol_key,) = res["snowflake_external_volume"]
    assert body["name"] == "BOOKINGS"
    assert body["external_volume"] == f"${{snowflake_external_volume.{vol_key}.name}}"
    assert body["base_location"] == "_dbt/CLASSES/BOOKINGS"
    assert body["column"] == [
        {"name": "BOOKING_ID", "type": "NUMBER(38,0)", "not_null": True},
        {
            "name": "MEMBER",
            "type": "VARCHAR(134217728)",
            "not_null": False,
            "comment": "who booked",
        },
    ]
    assert body["catalog"] == "SNOWFLAKE"
    assert body["comment"]


@pytest.mark.parametrize(
    "storage",
    [S3, {"config": {"properties": {"external_volume": "GYM_VOL"}}}, {"config": _managed()}],
    ids=["module-volume", "operator-volume", "managed"],
)
def test_the_table_names_snowflake_as_its_catalog(storage: Dict[str, Any]) -> None:
    # The account's CATALOG parameter is empty by default, and Snowflake refuses an Iceberg
    # table on an external volume that names no catalog.
    assert _table(_emit(_contract(**storage)))["catalog"] == "SNOWFLAKE"


def test_an_operator_volume_is_named_literally() -> None:
    res = _emit(_contract(config={"properties": {"external_volume": "GYM_VOL"}}))
    body = _table(res)
    assert body["external_volume"] == "GYM_VOL"
    assert body["base_location"] == "_dbt/CLASSES/BOOKINGS"
    assert "snowflake_external_volume" not in res


def test_managed_storage_sets_no_volume_and_no_base_location() -> None:
    res = _emit(_contract(config=_managed()))
    body = _table(res)
    assert "external_volume" not in body and "base_location" not in body
    assert "snowflake_external_volume" not in res


def test_the_lifecycle_ignores_what_the_build_rewrites() -> None:
    assert _table(_emit(_contract(**S3)))["lifecycle"] == {"ignore_changes": LOCKED}
    assert _table(_emit(_contract(config=_managed())))["lifecycle"] == {"ignore_changes": LOCKED}


def test_cluster_by_is_carried() -> None:
    contract = _contract(config=_managed())
    contract["exposes"][0]["binding"]["properties"] = {"cluster_by": ["BOOKING_ID"]}
    assert _table(_emit(contract))["cluster_by"] == ["BOOKING_ID"]


def test_an_unsupported_column_type_is_refused_as_for_a_plain_table() -> None:
    contract = _contract(config=_managed())
    contract["exposes"][0]["contract"]["schema"][0]["type"] = "decimal(40,20)"
    with pytest.raises(UnsupportedBindingError):
        _emit(contract)


def test_shadow_maps_the_iceberg_table_to_a_table() -> None:
    assert _TF_TYPE_TO_KIND["snowflake_iceberg_table"] == "table"


def test_the_provider_block_enables_the_preview_resource() -> None:
    flags = get_iac_plugin("snowflake").provider_block()["preview_features_enabled"]
    assert "snowflake_iceberg_table_resource" in flags
    assert flags == sorted(flags)


def test_the_import_address_is_the_iceberg_table() -> None:
    blocks = get_iac_plugin("snowflake").discover_imports(_contract(**S3))
    got = {b.to: b.id for b in blocks}
    assert got[f"snowflake_iceberg_table.{KEY}"] == '"GYM_DB"."CLASSES"."BOOKINGS"'
    assert f"snowflake_table.{KEY}" not in got


def test_a_glue_expose_imports_no_table() -> None:
    blocks = get_iac_plugin("snowflake").discover_imports(_contract(catalog="glue"))
    assert not [b for b in blocks if "table" in b.to]


def test_container_deps_name_the_iceberg_table() -> None:
    res = _emit(_contract(config=_managed()))
    deps = _container_deps(res, "gym_bookings", "GYM_DB", "CLASSES", table="BOOKINGS")
    assert f"snowflake_iceberg_table.{KEY}" in deps


def test_suppressed_drift_reads_an_iceberg_table() -> None:
    contract = _contract(config=_managed())
    prior = [
        {
            "type": "snowflake_iceberg_table",
            "name": KEY,
            "values": {
                "column": [
                    {"name": "BOOKING_ID", "type": "VARCHAR"},
                    {"name": "MEMBER", "type": "VARCHAR(16777216)"},
                ]
            },
        }
    ]
    (found,) = get_iac_plugin("snowflake").suppressed_drift(contract, prior)
    assert found["table"] == "GYM_DB.CLASSES.BOOKINGS"
    assert [m["column"] for m in found["type_mismatches"]] == ["BOOKING_ID"]


@pytest.mark.parametrize("catalog", ["glue", "rest"])
def test_a_glue_or_rest_expose_emits_no_table(catalog: str) -> None:
    res = _emit(_contract(catalog=catalog, **S3))
    assert "snowflake_table" not in res and "snowflake_iceberg_table" not in res
    assert "snowflake_database" in res and "snowflake_schema" in res


def test_the_glue_integration_stays() -> None:
    res = _emit(_contract(catalog="glue", iam_role_arn=ROLE, account="123456789012"))
    assert "snowflake_catalog_integration_aws_glue" in res
    assert "snowflake_iceberg_table" not in res


def _grants(contract: Dict[str, Any]) -> Dict[str, Any]:
    contract["accessPolicy"] = {
        "grants": [{"principal": "group:trainers", "permissions": ["read"]}]
    }
    contract["exposes"][0]["binding"]["principals"] = {"group:trainers": "TRAINER"}
    return contract


@pytest.mark.parametrize("catalog", ["glue", "rest"])
def test_grants_on_an_external_catalog_expose_are_refused_at_emit_and_validate(
    catalog: str,
) -> None:
    contract = _grants(_contract(catalog=catalog, iam_role_arn=ROLE, account="123456789012"))
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert caught.value.kind == "snowflake-iceberg-external-catalog-access"
    refusals, _ = binding_shape_findings(contract)
    assert [r.kind for r in refusals] == ["snowflake-iceberg-external-catalog-access"]


def test_no_grant_no_refusal_for_an_external_catalog_expose() -> None:
    refusals, _ = binding_shape_findings(_contract(catalog="glue"))
    assert not [r for r in refusals if r.kind == "snowflake-iceberg-external-catalog-access"]


@pytest.mark.parametrize("catalog", ["glue", "rest"])
def test_masks_and_row_filters_stay_refused_on_an_external_catalog_expose(catalog: str) -> None:
    contract = _contract(catalog=catalog, iam_role_arn=ROLE, account="123456789012")
    contract["exposes"][0]["binding"]["principals"] = {"group:trainers": "TRAINER"}
    contract["exposes"][0]["policy"] = {
        "authz": {"rowFilters": [{"principal": "group:trainers", "where": "MEMBER = 'a'"}]}
    }
    with pytest.raises(UnsupportedBindingError):
        _emit(contract)


# --- storage refusal at emit and at validate: the same facts -----------------

_CASES = [
    # (label, location, config, usable)
    ("nothing", {}, None, False),
    ("s3 without role", {"warehouse": "s3://gym-archive/classes/"}, None, False),
    ("bucket without role", {"bucket": "gym-archive"}, None, False),
    ("s3 with role", S3, None, True),
    ("bucket with role", {"bucket": "gym-archive", "iam_role_arn": ROLE}, None, True),
    ("gcs", {"warehouse": "gs://gym-archive/classes/"}, None, True),
    ("operator volume", {}, {"properties": {"external_volume": "GYM_VOL"}}, True),
    ("managed", {}, _managed(), True),
]


@pytest.mark.parametrize("label,location,config,usable", _CASES, ids=[c[0] for c in _CASES])
def test_emit_and_validate_agree_on_the_storage(
    label: str, location: Dict[str, Any], config: Any, usable: bool
) -> None:
    contract = _contract(config=config, **location)
    errors, _warnings = validate_iceberg_bindings(contract)
    try:
        _emit(contract)
        refused = False
    except UnsupportedBindingError as exc:
        refused = True
        assert exc.kind == "snowflake-iceberg-storage"
        said = " ".join((str(exc), *exc.remediation))
        assert "SNOWFLAKE_MANAGED" in said and "iam_role_arn" in said
    assert refused is (not usable)
    assert bool(errors) is (not usable), errors
    if errors:
        assert "SNOWFLAKE_MANAGED" in errors[0]


def test_validate_warns_that_an_external_catalog_expose_has_no_module_table() -> None:
    _errors, warnings = validate_iceberg_bindings(
        _contract(catalog="glue", iam_role_arn=ROLE, account="123456789012")
    )
    text = " ".join(warnings)
    assert "creates no table" in text and "LINKED_CATALOG" in text
    assert "'GYM_DB'" in text and "glue_database" in text


def test_the_warning_names_glue_database_when_it_is_set() -> None:
    _errors, warnings = validate_iceberg_bindings(
        _contract(
            catalog="glue",
            iam_role_arn=ROLE,
            account="123456789012",
            glue_database="GYM_LINKED",
        )
    )
    text = " ".join(warnings)
    assert "'GYM_LINKED'" in text and "regular database" not in text


def test_a_volume_name_that_is_no_identifier_is_a_storage_refusal() -> None:
    contract = _contract({"properties": {"external_volume": "gym-vol"}})
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert caught.value.kind == "snowflake-iceberg-storage"
    assert "external_volume" in str(caught.value)


def test_a_grant_on_a_catalog_snowflake_cannot_read_says_so() -> None:
    contract = _contract(catalog="hive")
    contract["accessPolicy"] = {"grants": [{"principal": "role:COACH", "permissions": ["read"]}]}
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert caught.value.kind == "snowflake-iceberg-external-catalog-access"
    assert "no catalog integration" in str(caught.value)
    assert "catalog-linked" not in str(caught.value)


def test_an_operator_volume_is_written_in_the_case_snowflake_folds_it_to() -> None:
    # dbt writes the name unquoted, so Snowflake reads it upper case; the provider quotes it.
    res = _emit(_contract(config={"properties": {"external_volume": "gym_vol"}}))
    assert _table(res)["external_volume"] == "GYM_VOL"


def test_the_tags_of_an_iceberg_table_are_set_on_an_iceberg_table() -> None:
    contract = _contract(config=_managed())
    contract["labels"] = {"cost-center": "cc-100"}
    contract["metadata"] = {"layer": "Silver", "owner": {"team": "coaches"}}
    resources = _emit(contract)
    address = f"snowflake_iceberg_table.{KEY}."
    on_table = [
        body
        for body in resources.get("snowflake_tag_association", {}).values()
        if any(address in str(i) for i in body["object_identifiers"])
    ]
    assert on_table, "the product's tags reach the Iceberg table"
    assert {body["object_type"] for body in on_table} == {"ICEBERG TABLE"}


@pytest.mark.parametrize("location", [{"table": "../BOOKINGS"}, {"schema": "CLASSES/OTHER"}])
def test_a_name_that_leaves_the_table_s_folder_is_refused_on_a_volume(
    location: Dict[str, Any],
) -> None:
    contract = _contract(None, **{**S3, **location})
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    assert "no '/' and no '..'" in str(caught.value)
    errors, _ = validate_governance(contract)
    assert any("no '/' and no '..'" in e for e in errors), errors


def test_a_name_with_dots_is_fine_on_snowflake_s_own_storage() -> None:
    contract = _contract(_managed(), table="../BOOKINGS")
    _emit(contract)


def test_the_glue_note_says_apply_sets_none_of_the_expose_s_tags() -> None:
    _errors, warnings = validate_iceberg_bindings(
        _contract(catalog="glue", iam_role_arn=ROLE, account="123456789012")
    )
    assert any("sets none of the expose's tags on that table" in w for w in warnings), warnings
