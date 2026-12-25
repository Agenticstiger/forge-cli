# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` of a Snowflake expose that expires its rows: its ``storage_lifecycle``
dimension reads the policy ``POLICY_REFERENCES`` lists on the table and its body from
``DESCRIBE``, against the policy the module derives from the contract."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _verify_snowflake_platform as platform
from fluid_build.cli.verify import _FINDINGS_DIMENSIONS
from fluid_build.iac.providers import snowflake_lifecycle

pytestmark = pytest.mark.unit

_TABLE = "BOOK_LOANS"


def _expose(**lifecycle: Any) -> Dict[str, Any]:
    return {
        "exposeId": "loans",
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {
                "database": "SHELF_DB",
                "schema": "LENDING",
                "table": _TABLE,
                "partitionBy": ["RETURNED_ON"],
            },
        },
        "lifecycle": {"retention": "P30D", "expire": True, **lifecycle},
        "contract": {
            "schema": [
                {"name": "LOAN_ID", "type": "integer"},
                {"name": "RETURNED_ON", "type": "date"},
            ]
        },
    }


def _expected(expose: Optional[Dict[str, Any]] = None) -> snowflake_lifecycle.Expiry:
    (expiry,) = snowflake_lifecycle.expiries({"exposes": [expose or _expose()]})
    return expiry


def _reference(name: Optional[str] = None, columns: str = '[ "RETURNED_ON" ]', status="ACTIVE"):
    return (
        "SHELF_DB",
        "LENDING",
        name or _expected().policy_name,
        "STORAGE_LIFECYCLE_POLICY",
        columns,
        status,
    )


def _fake(references: List[tuple], body: Optional[str] = None, fail: bool = False):
    sql: List[str] = []
    params: List[Any] = []

    def execute(statement: str, bound: Any = None) -> Any:
        sql.append(statement)
        params.append(bound)
        if fail:
            error = RuntimeError("secret detail that is never shown")
            error.errno = 2003  # type: ignore[attr-defined]
            raise error
        if "POLICY_REFERENCES" in statement:
            return references
        if "RESULT_SCAN" in statement:
            return [(_expected().body if body is None else body,)]
        return []

    execute.sql = sql  # type: ignore[attr-defined]
    execute.params = params  # type: ignore[attr-defined]
    return execute


def _run(references: List[tuple], *, body: Optional[str] = None, fail: bool = False, expose=None):
    execute = _fake(references, body=body, fail=fail)
    out = platform.for_expose(execute, expose or _expose(), {}, "SHELF_DB", "LENDING", _TABLE)
    return out, execute


def test_the_attached_policy_passes():
    out, execute = _run([_reference()])
    dimension = out["storage_lifecycle"]
    assert dimension["status"] == "pass", dimension
    assert "deletes the rows whose RETURNED_ON is older than 30 days" in dimension["message"]
    references = next(s for s in execute.sql if "POLICY_REFERENCES" in s)
    assert 'TABLE("SHELF_DB".INFORMATION_SCHEMA.POLICY_REFERENCES(' in references
    assert '"SHELF_DB"."LENDING"."BOOK_LOANS"' in execute.params[0]
    assert any(
        s.startswith('DESCRIBE STORAGE LIFECYCLE POLICY "SHELF_DB"."LENDING"."FLUID_EXPIRY_')
        for s in execute.sql
    )


def test_a_body_written_with_other_blanks_still_passes():
    out, _ = _run([_reference()], body="AGE  <  DATEADD(day, -30,\n CURRENT_DATE())")
    assert out["storage_lifecycle"]["status"] == "pass"


def test_no_policy_on_the_table_fails_and_says_how_to_put_it_back():
    out, _ = _run([])
    dimension = out["storage_lifecycle"]
    assert dimension["status"] == "fail"
    assert "no storage lifecycle policy is attached to BOOK_LOANS" in dimension["message"]
    assert "a build that creates the table again drops it" in dimension["message"]
    assert "--allow-data-loss" in dimension["fix"]
    assert "role that owns the table" in dimension["fix"]


def test_a_policy_of_another_kind_is_not_the_expiry():
    masking = ("SHELF_DB", "LENDING", "FLUID_MASK_X", "MASKING_POLICY", '[ "NOTE" ]', "ACTIVE")
    out, _ = _run([masking])
    assert out["storage_lifecycle"]["status"] == "fail"


@pytest.mark.parametrize(
    "reference, body, said",
    [
        (_reference(name="OTHER_POLICY"), None, "the policy OTHER_POLICY is attached"),
        (_reference(columns='[ "LOAN_ID" ]'), None, "it reads LOAN_ID, not RETURNED_ON"),
        (
            _reference(),
            "AGE < DATEADD(day, -7, CURRENT_DATE())",
            "its body is AGE < DATEADD(day, -7",
        ),
        (_reference(status="COLUMN_DATATYPE_MISMATCH_FOR_SECONDARY_ARG"), None, "its status is"),
    ],
)
def test_a_different_policy_fails_and_says_what_differs(reference, body, said):
    out, _ = _run([reference], body=body)
    dimension = out["storage_lifecycle"]
    assert dimension["status"] == "fail", dimension
    assert said in dimension["message"]
    assert "fluid apply" in dimension["fix"]


def test_a_read_that_fails_is_an_error_without_its_text():
    out, _ = _run([], fail=True)
    dimension = out["storage_lifecycle"]
    assert dimension["status"] == "error"
    assert "(Snowflake error 2003)" in dimension["message"]
    assert "secret" not in dimension["message"]


def test_an_expiry_validate_refuses_is_an_error_that_names_it():
    out, execute = _run([], expose=_expose(retention="P0D"))
    dimension = out["storage_lifecycle"]
    assert dimension["status"] == "error"
    assert "under a day" in dimension["message"]
    assert execute.sql == []


def test_an_expose_that_does_not_expire_gets_no_dimension():
    out, execute = _run([], expose=_expose(expire=False))
    assert "storage_lifecycle" not in out
    assert not any("POLICY_REFERENCES" in s for s in execute.sql)


def test_verify_prints_the_dimension_under_its_own_heading():
    assert ("storage_lifecycle", "\n   🔍 Storage lifecycle policy (Snowflake)") in (
        _FINDINGS_DIMENSIONS
    )


@pytest.mark.parametrize(
    "where, value",
    [("table", "{{ env.SHELF_LOANS_TABLE }}"), ("retention", "{{ env.SHELF_LOANS_KEEP }}")],
)
def test_placeholders_are_filled_in_as_apply_fills_them_in(monkeypatch, where, value):
    # apply fills in {{ env.NAME }} before it writes the module, so verify reads what it wrote.
    monkeypatch.setenv("SHELF_LOANS_TABLE", _TABLE)
    monkeypatch.setenv("SHELF_LOANS_KEEP", "P30D")
    expose = _expose()
    if where == "table":
        expose["binding"]["location"]["table"] = value
    else:
        expose["lifecycle"]["retention"] = value
    out, _ = _run([_reference()], expose=expose)
    assert out["storage_lifecycle"]["status"] == "pass", out["storage_lifecycle"]
