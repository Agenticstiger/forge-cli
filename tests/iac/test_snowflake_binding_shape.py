# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake binding the module cannot apply as written is refused at validate.

Each shape below used to validate and then differ silently from the contract: a table
with no name, a format Snowflake does not create, keys nothing reads. The validators and
the emitter must agree, so every refusal is also raised by ``SnowflakeIacPlugin.emit``.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.iceberg_validation import validate_iceberg_bindings

pytestmark = [pytest.mark.unit, pytest.mark.provider]

ROLE = "arn:aws:iam::123456789012:role/shelf-snowflake"


def _expose(**binding: Any) -> Dict[str, Any]:
    location = binding.pop("location", {})
    location = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS", **location}
    return {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": location,
            **binding,
        },
        "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
    }


def _contract(expose: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    return {"id": "silver.shelf.loans", "name": "Loans", "exposes": [expose], **extra}


def _errors(contract: Dict[str, Any]) -> List[str]:
    errors, _ = validate_governance(contract)
    iceberg_errors, _ = validate_iceberg_bindings(contract)
    return errors + iceberg_errors


def _warnings(contract: Dict[str, Any]) -> List[str]:
    _, warnings = validate_governance(contract)
    return warnings


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return get_iac_plugin("snowflake").emit(contract)


def _iceberg(**location: Any) -> Dict[str, Any]:
    base = {
        "catalog": "snowflake",
        "warehouse": "s3://shelf-archive/lending/",
        "iam_role_arn": ROLE,
    }
    return _expose(format="iceberg", location={**base, **location})


def _refused_both_ways(contract: Dict[str, Any], *needles: str) -> None:
    joined = " ".join(_errors(contract))
    for needle in ("exposes[loans]", *needles):
        assert needle in joined, (needle, joined)
    with pytest.raises(UnsupportedBindingError) as caught:
        _emit(contract)
    for needle in needles:
        assert needle in str(caught.value) + " ".join(caught.value.remediation)


@pytest.mark.parametrize("missing", ["database", "schema", "table"])
def test_a_location_without_a_name_is_refused(missing: str) -> None:
    expose = _expose()
    del expose["binding"]["location"][missing]
    _refused_both_ways(_contract(expose), f"binding.location.{missing}")


def test_every_missing_name_is_listed_once() -> None:
    expose = _expose()
    expose["binding"]["location"] = {"region": "eu-west-1"}
    contract = _contract(expose)
    refusals = [e for e in _errors(contract) if "exposes[loans]" in e]
    assert len(refusals) == 1
    for key in ("database", "schema", "table"):
        assert key in refusals[0]


@pytest.mark.parametrize("fmt", ["delta_table", "parquet", "bigquery_table", "csv"])
def test_a_format_snowflake_does_not_create_is_refused(fmt: str) -> None:
    _refused_both_ways(_contract(_expose(format=fmt)), "binding.format", fmt)


@pytest.mark.parametrize("fmt", ["snowflake_table", "snowflake_view", "ICEBERG", "iceberg_table"])
def test_the_formats_snowflake_creates_are_allowed(fmt: str) -> None:
    expose = _iceberg() if "ICEBERG" in fmt.upper() else _expose()
    expose["binding"]["format"] = fmt
    assert not [e for e in _errors(_contract(expose)) if "binding.format" in e]


@pytest.mark.parametrize(
    "key",
    [
        "project",
        "dataset",
        "gateway",
        "baseUrl",
        "topic",
        "zone",
        "environment_id",
        "kafka_cluster_id",
        "stream",
        "namespace",
        "workgroup",
        "external_schema",
        "glue_database",
        "confluent_role_arn",
        "uri",
        "path",
        "bucket",
        "iam_role_arn",
        "catalog",
        "partitionBy",
    ],
)
def test_a_location_key_a_plain_table_never_reads_is_refused(key: str) -> None:
    expose = _expose(location={key: "x"})
    _refused_both_ways(_contract(expose), f"binding.location.{key}", "does not read")


def test_a_location_key_a_view_never_reads_is_refused() -> None:
    expose = _expose(format="snowflake_view", location={"bucket": "shelf-archive"})
    assert any("binding.location.bucket" in e for e in _errors(_contract(expose)))


def test_an_empty_location_key_is_not_a_value() -> None:
    expose = _expose(location={"project": "", "topic": None})
    assert not _errors(_contract(expose))
    _emit(_contract(expose))


@pytest.mark.parametrize("key", ["namespace", "dataset", "topic"])
def test_an_iceberg_location_key_no_snowflake_path_reads_is_refused(key: str) -> None:
    _refused_both_ways(_contract(_iceberg(**{key: "x"})), f"binding.location.{key}")


@pytest.mark.parametrize(
    "location",
    [
        {"uri": "https://shelf.example/api/catalog"},
        {"partitionBy": ["BORROWED_ON"]},
        {"catalog": "bigquery", "project": "shelf-project"},
    ],
)
def test_the_iceberg_keys_a_streaming_sink_reads_are_allowed(location: Dict[str, Any]) -> None:
    """A Kafka Connect Iceberg sink writing a Snowflake-managed table needs the catalog
    endpoint, and takes its partitioning from the location."""
    contract = _contract(_iceberg(**location))
    assert not _errors(contract)
    _emit(contract)


def test_the_older_nested_location_shape_is_named() -> None:
    expose = _expose()
    expose["binding"]["location"] = {
        "format": "TABLE",
        "properties": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
    }
    contract = _contract(expose)
    refusals = [e for e in _errors(contract) if "exposes[loans]" in e]
    assert len(refusals) == 1, refusals
    assert "binding.location.properties" in refusals[0]
    assert "Move database, schema and table up into binding.location" in refusals[0]
    with pytest.raises(UnsupportedBindingError):
        _emit(contract)


@pytest.mark.parametrize("key", ["table_type", "change_tracking", "transient", "cluter_by"])
def test_a_property_forge_does_not_map_is_refused(key: str) -> None:
    expose = _expose(properties={key: True})
    _refused_both_ways(_contract(expose), f"binding.properties.{key}", "cluster_by")


def test_the_data_retention_property_is_mapped() -> None:
    """``test_snowflake_retention.py`` covers the values it refuses."""
    contract = _contract(_expose(properties={"data_retention_time_in_days": 7}))
    assert _errors(contract) == []
    (table,) = _emit(contract)["snowflake_table"].values()
    assert str(table["data_retention_time_in_days"]).endswith(": 7}")


@pytest.mark.parametrize("bad", [["LOAN ID; DROP"], 7, {"a": "b"}])
def test_a_bad_cluster_by_is_refused_before_generate(bad: Any) -> None:
    expose = _expose(properties={"cluster_by": bad})
    _refused_both_ways(_contract(expose), "binding.properties.cluster_by")


def test_cluster_by_on_a_view_is_refused() -> None:
    expose = _expose(format="snowflake_view", properties={"cluster_by": ["LOAN_ID"]})
    errors = _errors(_contract(expose))
    assert any("binding.properties.cluster_by" in e and "view" in e for e in errors)


def test_a_view_nothing_builds_is_a_warning_not_an_error() -> None:
    contract = _contract(_expose(format="snowflake_view"))
    assert not _errors(contract)
    assert any(
        "exposes[loans]" in w and "nothing creates this view" in w for w in _warnings(contract)
    )
    _emit(contract)  # a warning only: the module still emits


def test_a_view_a_build_writes_has_no_warning() -> None:
    contract = _contract(
        _expose(format="snowflake_view"),
        builds=[{"id": "make_loans", "outputs": ["loans"]}],
    )
    assert not [w for w in _warnings(contract) if "nothing creates this view" in w]


@pytest.mark.parametrize(
    "config, needle",
    [
        ({"writeVersion": 2}, "binding.icebergConfig.writeVersion"),
        ({"fileFormat": "parquet"}, "binding.icebergConfig.fileFormat"),
        ({"partitionSpec": ["day(ts)"]}, "binding.icebergConfig.partitionSpec"),
        ({"sortOrder": ["ts"]}, "binding.icebergConfig.sortOrder"),
        ({"properties": {"write.target-file-size-bytes": "1"}}, "icebergConfig.properties"),
    ],
)
def test_an_iceberg_config_key_the_module_does_not_apply_is_refused(
    config: Dict[str, Any], needle: str
) -> None:
    expose = _iceberg()
    expose["binding"]["icebergConfig"] = config
    _refused_both_ways(_contract(expose), needle, "dbt")


def test_a_flink_build_applies_its_own_iceberg_config() -> None:
    expose = _iceberg()
    expose["binding"]["icebergConfig"] = {"writeVersion": 2, "partitionSpec": ["day(ts)"]}
    contract = _contract(expose, builds=[{"id": "stream", "engine": "flink", "outputs": ["loans"]}])
    assert not [e for e in _errors(contract) if "icebergConfig" in e]
    _emit(contract)


def _pair(second_table: str, **second_binding: Any) -> Dict[str, Any]:
    first = _expose()
    second = _expose(**second_binding)
    second["exposeId"] = "returns"
    second["binding"]["location"]["table"] = second_table
    return {"id": "silver.shelf.loans", "name": "Loans", "exposes": [first, second]}


def test_two_exposes_whose_names_differ_only_by_case_are_refused() -> None:
    contract = _pair("loans")
    refusals = [e for e in _errors(contract) if "differ only by case" in e]
    assert len(refusals) == 1 and "exposes[loans] and exposes[returns]" in refusals[0]
    assert "SHELF_DB.LENDING.LOANS and SHELF_DB.LENDING.loans" in refusals[0]
    with pytest.raises(UnsupportedBindingError, match="differ only by case"):
        _emit(contract)


def test_two_exposes_describing_one_table_differently_are_refused() -> None:
    contract = _pair("LOANS", properties={"cluster_by": ["LOAN_ID"]})
    refusals = [e for e in _errors(contract) if "describe it differently" in e]
    assert len(refusals) == 1 and "SHELF_DB.LENDING.LOANS" in refusals[0]
    with pytest.raises(UnsupportedBindingError, match="describe it differently"):
        _emit(contract)


def test_two_exposes_describing_one_table_alike_share_it() -> None:
    contract = _pair("LOANS")
    assert not [e for e in _errors(contract) if "exposes[returns]" in e]
    (table,) = _emit(contract)["snowflake_table"].values()
    assert table["name"] == "LOANS"


@pytest.mark.parametrize(
    "fmt", ["Snowflake_View", "SNOWFLAKE_TABLE", " snowflake_table", " iceberg ", "Iceberg\n"]
)
def test_a_format_spelled_otherwise_is_refused_with_its_spelling(fmt: str) -> None:
    expose = _expose(format=fmt)
    _refused_both_ways(_contract(expose), "binding.format", fmt.strip().lower())


def test_a_view_with_a_query_has_no_warning() -> None:
    expose = _expose(format="snowflake_view", location={"query": "SELECT 1"})
    assert not [w for w in _warnings(_contract(expose)) if "nothing creates" in w]


def test_a_build_with_no_outputs_writes_the_view() -> None:
    contract = _contract(_expose(format="snowflake_view"), builds=[{"id": "b", "engine": "dbt"}])
    assert not [w for w in _warnings(contract) if "nothing creates" in w]


def test_two_unread_keys_read_as_plural_and_odd_keys_do_not_crash() -> None:
    expose = _expose(location={"bucket": "b", "topic": "t", 1: "x"})
    (refusal,) = [e for e in _errors(_contract(expose)) if "does not read" in e]
    assert "does not read them" in refusal and "without them" in refusal
    assert "binding.location.1" in refusal


@pytest.mark.parametrize(
    "where, values",
    [
        ("properties", {"warehouse": "SHELF_WH", "role": "SHELF_READER", "account": "acct"}),
        ("properties", {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"}),
        ("location", {"role": "SHELF_READER", "host": "acct.snowflakecomputing.com"}),
    ],
)
def test_the_keys_other_commands_read_are_allowed(where: str, values: Dict[str, Any]) -> None:
    expose = _expose()
    expose["binding"].setdefault(where, {}).update(values)
    contract = _contract(expose)
    assert not _errors(contract)
    _emit(contract)


@pytest.mark.parametrize("where", ["location", "properties"])
@pytest.mark.parametrize(
    "key, variable", [("user", "SNOWFLAKE_USER"), ("authenticator", "SNOWFLAKE_AUTHENTICATOR")]
)
def test_sign_in_settings_are_refused_toward_the_environment(
    where: str, key: str, variable: str
) -> None:
    expose = _expose()
    expose["binding"].setdefault(where, {})[key] = "x"
    _refused_both_ways(_contract(expose), f"binding.{where}.{key}", variable)


def test_a_stray_nested_name_beside_top_level_names_is_an_unread_key() -> None:
    expose = _expose(location={"properties": {"database": "OTHER"}})
    joined = " ".join(_errors(_contract(expose)))
    assert "binding.location.properties" in joined and "does not read" in joined
    assert "write nothing" not in joined


def test_the_iceberg_expose_block_is_left_to_maintenance() -> None:
    expose = _iceberg()
    expose["iceberg"] = {"compaction": {"enabled": True}}
    assert not [e for e in _errors(_contract(expose)) if "exposes[loans].iceberg." in e]


def test_the_external_volume_property_is_read() -> None:
    expose = _iceberg()
    expose["binding"]["icebergConfig"] = {"properties": {"external_volume": "SHELF_VOL"}}
    assert not _errors(_contract(expose))


def test_allowed_shapes_validate_and_emit_unchanged() -> None:
    table = _expose(
        location={"region": "eu-west-1", "account": "shelf-acct", "warehouse": "SHELF_WH"},
        properties={"cluster_by": ["LOAN_ID"], "comment": "Loans on the shelf"},
    )
    contracts = [_contract(table), _contract(_iceberg(account="123456789012"))]
    for contract in contracts:
        before = copy.deepcopy(contract)
        assert not _errors(contract)
        _emit(contract)
        assert contract == before


def test_a_table_with_cluster_by_emits_its_body() -> None:
    contract = _contract(_expose(properties={"cluster_by": ["LOAN_ID"], "comment": "c"}))
    resources = _emit(contract)
    (table,) = resources["snowflake_table"].values()
    assert table["cluster_by"] == ["LOAN_ID"]


def test_other_platforms_are_not_judged() -> None:
    expose = _expose(platform="gcp", format="bigquery_table")
    expose["binding"]["location"] = {"project": "shelf", "dataset": "lending", "table": "loans"}
    errors, _ = validate_governance(_contract(expose))
    assert not [e for e in errors if "exposes[loans]" in e and "Snowflake" in e]


def test_a_view_named_by_view_with_a_body_is_allowed() -> None:
    expose = _expose(
        format="snowflake_view",
        location={"view": "OVERDUE", "query": "SELECT 1", "table": None},
    )
    del expose["binding"]["location"]["table"]
    contract = _contract(expose)
    assert not _errors(contract)
    (view,) = _emit(contract)["snowflake_view"].values()
    assert view["statement"] == "SELECT 1"
