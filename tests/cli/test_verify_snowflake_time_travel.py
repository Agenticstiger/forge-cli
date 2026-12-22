# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` of a Snowflake expose that declares a Time Travel retention: its
``time_travel`` dimension compares the ``retention_time`` of ``SHOW TABLES`` with the declared
days, and says why when a build left a transient table."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.cli import _verify_snowflake_platform as platform
from fluid_build.cli.verify import _FINDINGS_DIMENSIONS

pytestmark = pytest.mark.unit


def _expose(retention: Any = 7, fmt: str = "snowflake_table", **binding: Any) -> Dict[str, Any]:
    location = {"database": "SHELF_DB", "schema": "LENDING", "table": "BOOK_LOANS"}
    location.update(binding.pop("location", {}))
    return {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": fmt,
            "location": location,
            "properties": {"data_retention_time_in_days": retention},
            **binding,
        },
    }


def _fake(rows: List[tuple], fail: bool = False):
    sql: List[str] = []

    def execute(statement: str, params: Any = None) -> Any:
        sql.append(statement)
        if fail:
            error = RuntimeError("secret detail that is never shown")
            error.errno = 2003  # type: ignore[attr-defined]
            raise error
        return rows if statement.lstrip().startswith("SELECT") else []

    execute.sql = sql  # type: ignore[attr-defined]
    return execute


def _run(rows: List[tuple], expose: Dict[str, Any] = None, fail: bool = False):  # type: ignore[assignment]
    execute = _fake(rows, fail=fail)
    out = platform.for_expose(execute, expose or _expose(), {}, "SHELF_DB", "LENDING", "BOOK_LOANS")
    return out, execute


def test_a_matching_retention_passes() -> None:
    out, execute = _run([("BOOK_LOANS", "TABLE", "7")])
    dimension = out["time_travel"]
    assert dimension["status"] == "pass", dimension
    assert dimension["expected"] == 7 and dimension["actual"] == 7
    assert "7 days" in dimension["message"]
    show = execute.sql[0]
    assert show.startswith('SHOW TABLES LIKE \'BOOK\\\\_LOANS\' IN SCHEMA "SHELF_DB"."LENDING"')


def test_a_reset_retention_fails_and_names_the_property() -> None:
    out, _ = _run([("BOOK_LOANS", "TABLE", "1")])
    dimension = out["time_travel"]
    assert dimension["status"] == "fail", dimension
    assert "keeps 1 day" in dimension["message"]
    assert "declares 7 days" in dimension["message"]
    assert "data_retention_time_in_days" in dimension["message"]
    assert "fluid apply" in dimension["fix"]


def test_a_transient_table_is_named_as_the_cause() -> None:
    out, _ = _run([("BOOK_LOANS", "TRANSIENT", "1")])
    dimension = out["time_travel"]
    assert dimension["status"] == "fail"
    assert "transient table" in dimension["message"]
    assert "+transient: false" in dimension["fix"]
    assert "regenerat" not in dimension["fix"]


def test_a_longer_retention_than_declared_names_the_account_minimum() -> None:
    out, _ = _run([("BOOK_LOANS", "TABLE", "30")], _expose(7))
    assert "MIN_DATA_RETENTION_TIME_IN_DAYS" in out["time_travel"]["message"]


def test_zero_is_checked_like_any_other_value() -> None:
    out, _ = _run([("BOOK_LOANS", "TABLE", "0")], _expose(0))
    assert out["time_travel"]["status"] == "pass"
    out, _ = _run([("BOOK_LOANS", "TABLE", "1")], _expose(0))
    assert out["time_travel"]["status"] == "fail"


def test_a_row_for_another_name_does_not_count() -> None:
    out, _ = _run([("BOOKXLOANS", "TABLE", "7")])
    assert out["time_travel"]["status"] == "error"


def test_a_read_failure_is_not_checked_and_shows_no_detail() -> None:
    out, _ = _run([], fail=True)
    dimension = out["time_travel"]
    assert dimension["status"] == "error"
    assert "2003" in dimension["message"]
    assert "secret detail" not in dimension["message"]


def test_no_declaration_means_no_dimension_and_no_query() -> None:
    expose = _expose()
    del expose["binding"]["properties"]["data_retention_time_in_days"]
    out, execute = _run([], expose)
    assert "time_travel" not in out
    assert not [s for s in execute.sql if "SHOW TABLES" in s]


@pytest.mark.parametrize("bad", [True, "7", 7.5, 91])
def test_a_value_validate_refuses_is_not_checked(bad: Any) -> None:
    out, execute = _run([("BOOK_LOANS", "TABLE", "7")], _expose(bad))
    dimension = out["time_travel"]
    assert dimension["status"] == "error"
    assert "exposes[loans].binding.properties.data_retention_time_in_days" in dimension["message"]
    assert not [s for s in execute.sql if "SHOW TABLES" in s]


def test_a_failed_dimension_makes_the_result_a_mismatch() -> None:
    out, _ = _run([("BOOK_LOANS", "TRANSIENT", "1")])
    result: Dict[str, Any] = {"status": "match", "severity": {"level": "NONE"}, "dimensions": {}}
    platform.merge_into(result, out)
    assert result["status"] == "mismatch"
    assert result["severity"]["level"] == "CRITICAL"
    assert result["dimensions"]["time_travel"]["status"] == "fail"


def test_the_console_shows_the_dimension() -> None:
    assert "time_travel" in [key for key, _heading in _FINDINGS_DIMENSIONS]
