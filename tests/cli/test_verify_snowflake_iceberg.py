# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` of a Snowflake Iceberg expose: it is read like a table, and its ``iceberg``
dimension fails for a plain table or a different volume."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.cli import _verify_snowflake_platform as platform
from fluid_build.cli.verify import _is_snowflake_relation

pytestmark = pytest.mark.unit

S3 = {
    "warehouse": "s3://shelf-archive/lending/",
    "iam_role_arn": "arn:aws:iam::123456789012:role/r",
}


def _expose(table: str = "LOANS", fmt: str = "iceberg", **location: Any) -> Dict[str, Any]:
    return {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": fmt,
            "location": {
                "database": "SHELF_DB",
                "schema": "LENDING",
                "table": table,
                "catalog": location.pop("catalog", "snowflake"),
                **location,
            },
        },
    }


def _fake(rows: List[tuple]):
    sql: List[str] = []

    def execute(statement: str, params: Any = None) -> Any:
        sql.append(statement)
        return rows if statement.lstrip().startswith("SELECT") else []

    execute.sql = sql  # type: ignore[attr-defined]
    return execute


def _run(rows, expose=None, table="LOANS", contract=None):
    expose = expose or _expose(table, **S3)
    execute = _fake(rows)
    out = platform.for_expose(execute, expose, contract or {}, "SHELF_DB", "LENDING", table)
    return out, execute


def _volume(expose: Dict[str, Any]) -> str:
    from fluid_build.iac.providers.snowflake_platform import iceberg_storage

    return iceberg_storage({}, expose["binding"]).volume.upper()


def test_an_iceberg_expose_is_verified_as_a_snowflake_relation() -> None:
    assert _is_snowflake_relation("iceberg", _expose())
    assert _is_snowflake_relation("iceberg_table", _expose(fmt="iceberg_table"))
    assert _is_snowflake_relation("snowflake_table", {})
    assert not _is_snowflake_relation("parquet", {})


def test_an_iceberg_format_on_another_platform_is_not_a_snowflake_relation() -> None:
    expose = _expose()
    expose["binding"]["platform"] = "gcp"
    assert not _is_snowflake_relation("iceberg", expose)


def test_the_volume_and_catalog_match() -> None:
    expose = _expose(**S3)
    row = ("LOANS", _volume(expose), "SNOWFLAKE", "_dbt/LENDING/LOANS")
    out, _ = _run([row], expose)
    dim = out["iceberg"]
    assert dim["status"] == "pass"
    assert dim["base_location"] == "_dbt/LENDING/LOANS"


def test_no_row_means_the_table_is_not_iceberg() -> None:
    out, _ = _run([])
    assert out["iceberg"]["status"] == "fail"
    assert out["iceberg"]["message"] == "LOANS is not an Iceberg table"


def test_a_different_volume_fails_and_names_both() -> None:
    expose = _expose(**S3)
    out, _ = _run([("LOANS", "OTHER_VOL", "SNOWFLAKE", None)], expose)
    dim = out["iceberg"]
    assert dim["status"] == "fail"
    assert "OTHER_VOL" in dim["message"] and _volume(expose) in dim["message"]


def test_a_different_catalog_fails() -> None:
    expose = _expose(**S3)
    out, _ = _run([("LOANS", _volume(expose), "GLUE_CAT", None)], expose)
    assert out["iceberg"]["status"] == "fail"
    assert "GLUE_CAT" in out["iceberg"]["message"]


def test_a_managed_volume_is_compared_by_its_name() -> None:
    expose = _expose()
    expose["binding"]["icebergConfig"] = {"properties": {"external_volume": "snowflake_managed"}}
    out, _ = _run([("LOANS", "SNOWFLAKE_MANAGED", "SNOWFLAKE", None)], expose)
    assert out["iceberg"]["status"] == "pass"


def test_a_glue_expose_is_only_checked_for_being_iceberg() -> None:
    expose = _expose(catalog="glue", glue_database="shelf", **S3)
    out, _ = _run([("LOANS", None, "GLUE_CAT", "x")], expose)
    assert out["iceberg"]["status"] == "pass"
    assert out["iceberg"]["base_location"] == "x"


def test_a_plain_expose_has_no_dimension() -> None:
    execute = _fake([])
    expose = _expose(fmt="snowflake_table")
    assert platform.for_expose(execute, expose, {}, "SHELF_DB", "LENDING", "LOANS") == {}
    assert execute.sql == []


def test_an_underscore_in_the_table_is_escaped_and_only_its_row_is_kept() -> None:
    expose = _expose("LOAN_ARCHIVE", **S3)
    rows = [
        ("LOANXARCHIVE", "OTHER", "OTHER", None),
        ("LOAN_ARCHIVE", _volume(expose), "SNOWFLAKE", "b"),
    ]
    out, execute = _run(rows, expose, table="LOAN_ARCHIVE")
    show = execute.sql[0]
    assert show == ('SHOW ICEBERG TABLES LIKE \'LOAN\\\\_ARCHIVE\' IN SCHEMA "SHELF_DB"."LENDING"')
    assert out["iceberg"]["status"] == "pass"
    assert out["iceberg"]["base_location"] == "b"


def test_an_unsafe_name_is_refused_before_any_statement() -> None:
    execute = _fake([])
    out = platform.for_expose(
        execute, _expose("X", **S3), {}, "SHELF_DB", "LENDING", "X'; DROP TABLE Y; --"
    )
    assert out["iceberg"]["status"] == "error"
    assert execute.sql == []


def test_merge_makes_a_failed_dimension_a_critical_mismatch() -> None:
    result: Dict[str, Any] = {"status": "match", "dimensions": {}, "severity": {"level": "INFO"}}
    out, _ = _run([])
    platform.merge_into(result, out)
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"
    assert "iceberg" in result["dimensions"]


def test_merge_of_a_passing_dimension_keeps_the_result() -> None:
    expose = _expose(**S3)
    result: Dict[str, Any] = {"status": "match", "dimensions": {}, "severity": {"level": "INFO"}}
    out, _ = _run([("LOANS", _volume(expose), "SNOWFLAKE", None)], expose)
    platform.merge_into(result, out)
    assert result["status"] == "match"
    assert result["severity"] == {"level": "INFO"}


def test_merge_of_an_unreadable_dimension_is_an_error() -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("secret detail")

    out = platform.for_expose(boom, _expose(**S3), {}, "SHELF_DB", "LENDING", "LOANS")
    result: Dict[str, Any] = {"status": "match", "dimensions": {}, "severity": {"level": "INFO"}}
    platform.merge_into(result, out)
    assert result["status"] == "error"
    assert "secret detail" not in result["error"]


def test_only_an_iceberg_table_in_snowflake_s_catalog_is_verified_as_a_table() -> None:
    from fluid_build.cli.verify import _is_snowflake_relation

    def expose(**location: Any) -> Dict[str, Any]:
        loc = {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS", **location}
        return {"binding": {"platform": "snowflake", "format": "iceberg", "location": loc}}

    assert _is_snowflake_relation("iceberg", expose()) is True
    assert _is_snowflake_relation("iceberg", expose(catalog="glue")) is False
    assert _is_snowflake_relation("iceberg", expose(catalog="lakekeeper")) is False
    assert _is_snowflake_relation("snowflake_table", {"binding": {}}) is True
