# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` on BigQuery reads a column's precision, scale and length from the table's
schema, so a declared ``decimal(12,2)`` or ``varchar(50)`` is compared with what the column
states instead of failing against its bare type name."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, List, Optional, Tuple

import pytest

from fluid_build.providers.bigquery_validation import BigQueryValidationProvider

pytestmark = pytest.mark.unit

LOCATION = {"properties": {"project": "garden-demo-001", "dataset": "library", "table": "books"}}


def _field(name: str, field_type: str, **arguments: Any) -> SimpleNamespace:
    """A schema field as the client returns it (``precision``, ``scale`` and ``max_length``
    are ints, or ``None`` for a column that states none)."""
    return SimpleNamespace(
        name=name, field_type=field_type, mode="NULLABLE", description=None, **arguments
    )


def _provider(*fields: SimpleNamespace) -> BigQueryValidationProvider:
    table = SimpleNamespace(
        schema=list(fields),
        num_rows=3,
        num_bytes=30,
        modified=None,
        table_type="TABLE",
        location="US",
        created=None,
        description=None,
    )
    provider = BigQueryValidationProvider({"project_id": "garden-demo-001"})
    provider._client = SimpleNamespace(get_table=lambda fqn: table)
    return provider


def _expose(*columns: Tuple[str, str]) -> dict:
    return {
        "id": "books",
        "binding": {"platform": "gcp", "location": LOCATION},
        "schema": [{"name": name, "type": declared} for name, declared in columns],
    }


def _type_issues(provider: BigQueryValidationProvider, *columns: Tuple[str, str]) -> List[Any]:
    expose = _expose(*columns)
    result = provider.validate_resource(expose, provider.get_resource_schema(expose))
    return [i for i in result.issues if i.category == "type_mismatch"]


@pytest.mark.parametrize(
    "field_type, arguments, text",
    [
        ("NUMERIC", {"precision": 12, "scale": 2}, "NUMERIC(12,2)"),
        ("NUMERIC", {"precision": 12, "scale": None}, "NUMERIC(12)"),
        ("NUMERIC", {"precision": 12, "scale": 0}, "NUMERIC(12,0)"),
        ("NUMERIC", {"precision": None, "scale": None}, "NUMERIC"),
        ("BIGNUMERIC", {"precision": 40, "scale": 10}, "BIGNUMERIC(40,10)"),
        ("BIGNUMERIC", {"precision": None, "scale": None}, "BIGNUMERIC"),
        ("STRING", {"max_length": 10}, "STRING(10)"),
        ("STRING", {"max_length": None}, "STRING"),
        ("FLOAT", {"precision": None, "scale": None}, "FLOAT"),
        ("INTEGER", {}, "INTEGER"),
        ("NUMERIC", {}, "NUMERIC"),
        ("STRING", {}, "STRING"),
    ],
)
def test_a_column_is_read_with_the_precision_scale_and_length_it_states(
    field_type: str, arguments: dict, text: str
):
    provider = _provider(_field("c", field_type, **arguments))
    schema = provider.get_resource_schema(_expose(("c", "string")))
    assert [f.type for f in schema.fields] == [text]


@pytest.mark.parametrize(
    "arguments, declared, severity",
    [
        ({"precision": 12, "scale": 2}, "decimal(12,2)", None),
        ({"precision": 12, "scale": 2}, "numeric(12,2)", None),
        ({"precision": 12, "scale": 2}, "decimal", None),
        ({"precision": 12, "scale": 2}, "decimal(10,2)", "error"),
        ({"precision": 12, "scale": 2}, "decimal(12,3)", "error"),
        ({"precision": 12, "scale": None}, "decimal(12)", None),
        ({"precision": None, "scale": None}, "decimal(12,2)", "warning"),
        ({"precision": None, "scale": None}, "decimal", None),
        ({"precision": None, "scale": None}, "numeric", None),
    ],
)
def test_a_declared_decimal_is_compared_with_the_numeric_column_it_describes(
    arguments: dict, declared: str, severity: Optional[str]
):
    issues = _type_issues(_provider(_field("price", "NUMERIC", **arguments)), ("price", declared))
    assert [i.severity for i in issues] == ([severity] if severity else [])


def test_a_bignumeric_column_is_compared_the_same_way():
    provider = _provider(_field("price", "BIGNUMERIC", precision=40, scale=10))
    assert _type_issues(provider, ("price", "decimal(40,10)")) == []
    assert [i.severity for i in _type_issues(provider, ("price", "decimal(40,9)"))] == ["error"]


@pytest.mark.parametrize(
    "max_length, declared, severity",
    [
        (10, "varchar(10)", None),
        (10, "varchar(50)", "error"),
        (255, "varchar(50)", "info"),
        (10, "string", None),
        (None, "varchar(50)", "info"),
        (None, "string", None),
    ],
)
def test_a_declared_string_length_is_compared_with_the_string_column(
    max_length: Optional[int], declared: str, severity: Optional[str]
):
    issues = _type_issues(
        _provider(_field("title", "STRING", max_length=max_length)), ("title", declared)
    )
    assert [i.severity for i in issues] == ([severity] if severity else [])


def test_a_float_column_is_not_a_declared_decimal():
    issues = _type_issues(_provider(_field("price", "FLOAT")), ("price", "decimal(12,2)"))
    assert [i.severity for i in issues] == ["error"]


def test_a_numeric_column_still_satisfies_a_declared_float_as_it_did():
    # BigQuery's type table lumps NUMERIC with FLOAT64; reading the column's precision must
    # not turn a contract that passed into one that fails.
    provider = _provider(_field("price", "NUMERIC", precision=12, scale=2))
    for declared in ("float", "float64", "double", "numeric"):
        assert _type_issues(provider, ("price", declared)) == [], declared


def test_a_string_column_still_satisfies_a_declared_string_as_it_did():
    provider = _provider(_field("title", "STRING", max_length=10))
    for declared in ("string", "text", "varchar"):
        assert _type_issues(provider, ("title", declared)) == [], declared
    assert [i.severity for i in _type_issues(provider, ("title", "integer"))] == ["error"]
