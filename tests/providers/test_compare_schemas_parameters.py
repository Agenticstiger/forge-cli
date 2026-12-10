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


# (provider, declared, what the engine reports, verdict)
STRING_ROWS = [
    # the engine reports no length: a pass, with a note that the length is not enforced
    ("local", "varchar(255)", "VARCHAR", "info"),
    ("local", "char(10)", "VARCHAR", "info"),
    ("bigquery", "varchar(255)", "STRING", "info"),
    ("aws", "varchar(255)", "STRING", "info"),
    ("snowflake", "varchar(255)", "TEXT", None),
    # the same length
    ("local", "varchar(255)", "VARCHAR(255)", None),
    ("aws", "varchar(255)", "VARCHAR(255)", None),
    ("aws", "char(10)", "CHAR(10)", None),
    ("aws", "char(10)", "VARCHAR(10)", None),
    ("bigquery", "varchar(10)", "STRING(10)", None),
    # a longer column holds what the declaration allows: a pass, with a note
    ("local", "varchar(50)", "VARCHAR(255)", "info"),
    ("bigquery", "varchar(50)", "STRING(255)", "info"),
    # a shorter column cannot
    ("local", "varchar(255)", "VARCHAR(100)", "error"),
    ("bigquery", "varchar(50)", "STRING(10)", "error"),
    ("aws", "varchar(255)", "VARCHAR(100)", "error"),
    # a declaration that states no length matches any string
    ("local", "string", "VARCHAR(10)", None),
    ("local", "varchar", "VARCHAR(10)", None),
    ("bigquery", "string", "STRING(10)", None),
    ("bigquery", "text", "STRING(10)", None),
    ("local", "varchar(max)", "VARCHAR", None),
    # another type family stays a mismatch
    ("local", "varchar(255)", "BIGINT", "error"),
    ("local", "varchar(255)", "DECIMAL(12,2)", "error"),
    ("local", "varchar(255)", "DATE", "error"),
    ("bigquery", "varchar(255)", "INTEGER", "error"),
    ("snowflake", "varchar(255)", "NUMBER", "error"),
    ("aws", "varchar(255)", "BIGINT", "error"),
    ("local", "bigint", "VARCHAR(10)", "error"),
    # a length past 10000 is still its own length
    ("local", "varchar(20000)", "STRING(10001)", "error"),
    ("local", "varchar(1000000)", "STRING(20000)", "error"),
    ("aws", "varchar(65535)", "VARCHAR(65535)", None),
    ("aws", "varchar(20000)", "VARCHAR(65535)", "info"),
    ("local", "varchar(99999)", "VARCHAR(10000)", "error"),
    # text that is not plain printable ASCII is not read as a type's arguments
    ("local", "varchar(\x0b5)", "VARCHAR(5)", "error"),
    ("local", "decimal(12,\x1c2)", "DECIMAL(12,2)", "error"),
    ("local", "decimal(12,2)\n", "DECIMAL(12,2)", "error"),
    # what passed before still passes
    ("local", "string", "VARCHAR", None),
    ("bigquery", "string", "STRING", None),
    ("snowflake", "varchar", "TEXT", None),
    ("aws", "text", "STRING", None),
]


@pytest.mark.parametrize(
    "provider_name, declared, actual, verdict",
    STRING_ROWS,
    ids=[f"{p}:{d}->{a}" for p, d, a, _ in STRING_ROWS],
)
def test_a_declared_string_length_is_compared_by_what_each_side_states(
    providers, provider_name: str, declared: str, actual: str, verdict: Optional[str]
):
    assert _verdict(providers[provider_name], declared, actual) == verdict


def test_a_shorter_column_names_both_types_and_the_length(providers):
    (issue,) = _type_issues(providers["local"], "varchar(255)", "VARCHAR(100)")
    assert issue.severity == "error" and issue.category == "type_mismatch"
    assert issue.path == "fields.price.type"
    assert (issue.expected, issue.actual) == ("varchar(255)", "VARCHAR(100)")
    assert "shorter" in issue.message
    assert "varchar(255)" in (issue.suggestion or "")


def test_a_column_that_reports_no_length_is_noted_not_failed(providers):
    (issue,) = _type_issues(providers["local"], "varchar(255)", "VARCHAR")
    assert issue.severity == "info" and issue.category == "type_mismatch"
    assert (issue.expected, issue.actual) == ("varchar(255)", "VARCHAR")
    assert "length is not enforced" in issue.message


def test_a_longer_column_is_noted_not_failed(providers):
    (issue,) = _type_issues(providers["local"], "varchar(50)", "VARCHAR(255)")
    assert issue.severity == "info"
    assert "length is not enforced" in issue.message and "VARCHAR(255)" in issue.message


# (declared, what DuckDB reads, the kind of file the types were read from, verdict)
INFERRED_ROWS = [
    # a file with no decimal type: a number stands in for the declared decimal, with a note
    ("decimal(12,2)", "DOUBLE", "csv", "info"),
    ("decimal(12,2)", "BIGINT", "csv", "info"),
    ("decimal(12,2)", "FLOAT", "tsv", "info"),
    ("numeric(18,4)", "DOUBLE", "json", "info"),
    ("decimal(12,2)", "HUGEINT", "json", "info"),
    # a declaration with no precision loses nothing
    ("decimal", "DOUBLE", "csv", None),
    ("decimal", "BIGINT", "csv", None),
    ("numeric", "BIGINT", "tsv", None),
    # another family stays a mismatch
    ("decimal(12,2)", "VARCHAR", "csv", "error"),
    ("decimal(12,2)", "DATE", "csv", "error"),
    ("decimal(12,2)", "BOOLEAN", "csv", "error"),
    ("decimal(12,2)", "TIMESTAMP", "json", "error"),
    # a typed source states what it holds: a float or an integer is not a decimal
    ("decimal(12,2)", "DOUBLE", None, "error"),
    ("decimal(12,2)", "BIGINT", None, "error"),
    ("decimal", "BIGINT", None, "error"),
    # a decimal the reader does report is compared as usual
    ("decimal(12,2)", "DECIMAL(12,2)", "csv", None),
    ("decimal(12,2)", "DECIMAL(18,3)", "csv", "error"),
]


@pytest.mark.parametrize(
    "declared, actual, inferred_from, verdict",
    INFERRED_ROWS,
    ids=[f"{d}->{a}:{i}" for d, a, i, _ in INFERRED_ROWS],
)
def test_a_file_with_no_decimal_type_lets_a_number_stand_in_for_a_declared_decimal(
    providers, declared: str, actual: str, inferred_from: Optional[str], verdict: Optional[str]
):
    assert _verdict(providers["local"], declared, actual, inferred_from=inferred_from) == verdict


def test_the_note_names_the_file_kind_and_the_loss(providers):
    (issue,) = _type_issues(providers["local"], "decimal(12,2)", "DOUBLE", inferred_from="csv")
    assert issue.severity == "info" and issue.category == "type_mismatch"
    assert (issue.expected, issue.actual) == ("decimal(12,2)", "DOUBLE")
    assert "csv file has no decimal type" in issue.message
    assert "precision and scale are not checked" in issue.message


def test_only_a_provider_that_reads_such_files_lets_a_number_stand_in(providers):
    for other in ("bigquery", "aws", "snowflake"):
        assert _verdict(providers[other], "decimal(12,2)", "DOUBLE", inferred_from="csv") == "error"
