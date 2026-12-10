# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A declared type that states arguments (``decimal(12,2)``) is compared with the type an engine
reports by what each side states: precision and scale are compared where both state them, a
declaration that states none matches any, and an engine that reports none does not contradict
the declaration. A different type family stays a mismatch."""

from __future__ import annotations

from typing import List, Optional

import pytest

from fluid_build.providers.aws_validation import AWSValidationProvider
from fluid_build.providers.bigquery_validation import BigQueryValidationProvider
from fluid_build.providers.local_validation import LocalValidationProvider
from fluid_build.providers.snowflake_validation import SnowflakeValidationProvider
from fluid_build.providers.validation_provider import FieldSchema, ValidationIssue

pytestmark = pytest.mark.unit


@pytest.fixture
def providers(tmp_path):
    return {
        "local": LocalValidationProvider({"base_dir": str(tmp_path)}),
        "bigquery": BigQueryValidationProvider({"project_id": "garden-demo-001"}),
        "aws": AWSValidationProvider({"region": "eu-west-1"}),
        "snowflake": SnowflakeValidationProvider({}),
    }


def _type_issues(provider, declared: str, actual: str, **kwargs) -> List[ValidationIssue]:
    issues = provider.compare_schemas(
        [FieldSchema("price", declared)], [FieldSchema("price", actual)], **kwargs
    )
    return [i for i in issues if i.category == "type_mismatch"]


def _verdict(provider, declared: str, actual: str, **kwargs) -> Optional[str]:
    """``None`` for no type issue, else the severity of the one issue."""
    issues = _type_issues(provider, declared, actual, **kwargs)
    assert len(issues) <= 1, issues
    return issues[0].severity if issues else None


# (provider, declared, what the engine reports, verdict)
DECIMAL_ROWS = [
    # the same decimal, spelled as the engine spells it
    ("local", "decimal(12,2)", "DECIMAL(12,2)", None),
    ("bigquery", "decimal(12,2)", "NUMERIC(12,2)", None),
    ("aws", "decimal(12,2)", "DECIMAL(12,2)", None),
    ("snowflake", "decimal(12,2)", "NUMBER(12,2)", None),
    # another name for the same type
    ("local", "numeric(12,2)", "DECIMAL(12,2)", None),
    ("local", "number(12,2)", "DECIMAL(12,2)", None),
    ("aws", "numeric(12,2)", "DECIMAL(12,2)", None),
    ("bigquery", "numeric(12,2)", "NUMERIC(12,2)", None),
    ("bigquery", "decimal(40,10)", "BIGNUMERIC(40,10)", None),
    ("bigquery", "bignumeric(40,10)", "BIGNUMERIC(40,10)", None),
    # a precision with no scale is a scale of 0
    ("local", "decimal(12)", "DECIMAL(12,0)", None),
    ("bigquery", "decimal(12)", "NUMERIC(12)", None),
    ("local", "decimal(12)", "DECIMAL(12,2)", "error"),
    # a different precision or scale is a mismatch
    ("local", "decimal(12,2)", "DECIMAL(18,3)", "error"),
    ("local", "decimal(12,2)", "DECIMAL(10,2)", "error"),
    ("local", "decimal(12,2)", "DECIMAL(12,3)", "error"),
    ("bigquery", "decimal(12,2)", "NUMERIC(10,2)", "error"),
    ("aws", "decimal(12,2)", "DECIMAL(10,0)", "error"),
    # a declaration that states no precision matches any decimal
    ("local", "decimal", "DECIMAL(18,3)", None),
    ("local", "numeric", "DECIMAL(12,2)", None),
    ("aws", "decimal", "DECIMAL(38,9)", None),
    ("bigquery", "decimal", "NUMERIC(12,2)", None),
    ("bigquery", "numeric", "NUMERIC", None),
    ("bigquery", "bignumeric", "BIGNUMERIC(40,10)", None),
    # an engine that reports none: a pass, with a warning where it could have reported them
    ("bigquery", "decimal(12,2)", "NUMERIC", "warning"),
    ("bigquery", "decimal(40,10)", "BIGNUMERIC", "warning"),
    ("snowflake", "decimal(12,2)", "NUMBER", None),
    ("snowflake", "number(38,0)", "NUMBER", None),
    # another type family stays a mismatch
    ("local", "decimal(12,2)", "VARCHAR", "error"),
    ("local", "decimal(12,2)", "DOUBLE", "error"),
    ("local", "decimal(12,2)", "BIGINT", "error"),
    ("local", "decimal(12,2)", "DATE", "error"),
    ("bigquery", "decimal(12,2)", "FLOAT64", "error"),
    ("bigquery", "decimal(12,2)", "STRING", "error"),
    ("aws", "decimal(12,2)", "DOUBLE", "error"),
    ("aws", "decimal(12,2)", "STRING", "error"),
    ("snowflake", "decimal(12,2)", "TEXT", "error"),
    ("snowflake", "decimal(12,2)", "FLOAT", "error"),
    # what passed before still passes
    ("local", "decimal", "DOUBLE", None),
    ("local", "integer", "BIGINT", None),
    ("local", "double", "FLOAT", None),
    ("bigquery", "numeric", "FLOAT64", None),
    ("aws", "decimal", "DOUBLE", None),
    ("snowflake", "integer", "NUMBER", None),
    # what failed before still fails
    ("local", "double", "DECIMAL(12,2)", "error"),
    ("local", "string", "BIGINT", "error"),
    ("aws", "float", "DECIMAL(12,2)", "error"),
]


@pytest.mark.parametrize(
    "provider_name, declared, actual, verdict",
    DECIMAL_ROWS,
    ids=[f"{p}:{d}->{a}" for p, d, a, _ in DECIMAL_ROWS],
)
def test_a_declared_decimal_is_compared_by_what_each_side_states(
    providers, provider_name: str, declared: str, actual: str, verdict: Optional[str]
):
    assert _verdict(providers[provider_name], declared, actual) == verdict


def test_a_precision_mismatch_names_both_types_and_stays_a_type_mismatch(providers):
    (issue,) = _type_issues(providers["local"], "decimal(12,2)", "DECIMAL(18,3)")
    assert issue.severity == "error" and issue.category == "type_mismatch"
    assert issue.path == "fields.price.type"
    assert (issue.expected, issue.actual) == ("decimal(12,2)", "DECIMAL(18,3)")
    assert "precision" in issue.message and "scale" in issue.message
    assert "decimal(12,2)" in (issue.suggestion or "")


def test_an_engine_that_reports_no_precision_is_warned_about_not_failed(providers):
    (issue,) = _type_issues(providers["bigquery"], "decimal(12,2)", "NUMERIC")
    assert issue.severity == "warning" and issue.category == "type_mismatch"
    assert (issue.expected, issue.actual) == ("decimal(12,2)", "NUMERIC")
    assert "no precision or scale" in issue.message
    report = providers["bigquery"].compare_schemas(
        [FieldSchema("price", "decimal(12,2)")], [FieldSchema("price", "NUMERIC")]
    )
    assert not [i for i in report if i.severity == "error"]


def test_snowflake_reports_no_precision_through_its_query_so_it_says_nothing(providers):
    assert providers["snowflake"].reports_type_parameters is False
    for other in ("local", "bigquery", "aws"):
        assert providers[other].reports_type_parameters is True


def test_the_other_checks_of_a_field_still_run_next_to_the_type_rules(providers):
    issues = providers["local"].compare_schemas(
        [FieldSchema("price", "numeric(12,2)", mode="REQUIRED"), FieldSchema("qty", "integer")],
        [FieldSchema("price", "DECIMAL(12,2)", mode="NULLABLE"), FieldSchema("extra", "VARCHAR")],
    )
    assert sorted((i.category, i.severity) for i in issues) == [
        ("extra_field", "info"),
        ("missing_field", "error"),
        ("mode_mismatch", "warning"),
    ]
