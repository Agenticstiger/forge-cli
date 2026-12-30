# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column declared ``enum(...)`` is created as a string column on every platform, so the
schema check of ``fluid test`` compares it as a string."""

from __future__ import annotations

from typing import List

import pytest

from fluid_build.providers.aws_validation import AWSValidationProvider
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider
from fluid_build.providers.databricks_validation import DatabricksValidationProvider
from fluid_build.providers.local_validation import LocalValidationProvider
from fluid_build.providers.snowflake_validation import SnowflakeValidationProvider
from fluid_build.providers.validation_provider import FieldSchema, ValidationIssue

pytestmark = pytest.mark.unit

ENUM = "enum('bike','car')"


@pytest.fixture
def providers(tmp_path):
    return {
        "local": LocalValidationProvider({"base_dir": str(tmp_path)}),
        "bigquery": BigQueryValidationProvider({"project_id": "garden-demo-001"}),
        "aws": AWSValidationProvider({"region": "eu-west-1"}),
        "snowflake": SnowflakeValidationProvider({}),
        "databricks": DatabricksValidationProvider({}),
    }


def _issues(provider, declared: str, reported: str) -> List[ValidationIssue]:
    """The type issues of a contract column ``declared`` over a column ``reported``, the
    declared side read as the provider reads a contract."""
    columns = [{"name": "kind", "type": declared}]
    # ``fluid test`` hands a provider the expose with ``schema`` lifted out of ``contract``.
    spec = {"schema": columns, "contract": {"schema": columns}}
    read = getattr(provider, "_expected_fields", None) or provider._extract_expected_fields
    found = provider.compare_schemas(read(spec), [FieldSchema("kind", reported)])
    return [i for i in found if i.category == "type_mismatch"]


# What each platform reports for the column forge creates for an enum.
STRING_AS_REPORTED = [
    ("local", "VARCHAR"),
    ("bigquery", "STRING"),
    ("aws", "STRING"),
    ("snowflake", "TEXT"),
    ("databricks", "string"),
]


@pytest.mark.parametrize("name, reported", STRING_AS_REPORTED)
def test_an_enum_column_held_as_a_string_is_right(providers, name, reported) -> None:
    assert _issues(providers[name], ENUM, reported) == []


@pytest.mark.parametrize("name", [n for n, _ in STRING_AS_REPORTED])
def test_an_enum_column_held_as_a_number_is_still_wrong(providers, name) -> None:
    (issue,) = _issues(providers[name], ENUM, "BOOLEAN")

    assert issue.severity == "error"
    # Databricks names the type ``fluid apply`` creates, as it does for every column.
    assert issue.expected.lower() == ("string" if name == "databricks" else ENUM)


@pytest.mark.parametrize("name", [n for n, _ in STRING_AS_REPORTED])
@pytest.mark.parametrize("declared", [ENUM, "string"])
def test_a_reported_enum_type_is_a_string(providers, name, declared) -> None:
    assert _issues(providers[name], declared, "ENUM('bike', 'car', 'van')") == []


@pytest.mark.parametrize("name", [n for n, _ in STRING_AS_REPORTED])
def test_a_number_declared_over_an_enum_type_is_still_wrong(providers, name) -> None:
    (issue,) = _issues(providers[name], "integer", "ENUM('bike', 'car')")

    assert issue.severity == "error"


@pytest.mark.parametrize("suffix", ["csv", "parquet"])
def test_a_local_enum_column_passes_the_schema_check(tmp_path, suffix) -> None:
    duckdb = pytest.importorskip("duckdb")
    path = tmp_path / f"goods.{suffix}"
    with duckdb.connect() as con:
        con.execute(f"copy (select 'bike' as kind) to '{path}'")
    spec = {
        "exposeId": "goods",
        "binding": {"platform": "local", "format": suffix, "location": {"path": path.name}},
        "contract": {"schema": [{"name": "kind", "type": ENUM}]},
    }
    provider = LocalValidationProvider({"base_dir": str(tmp_path)})

    result = provider.validate_resource(spec, provider.get_resource_schema(spec))

    assert [i.message for i in result.issues if i.severity == "error"] == []
