# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a Snowflake name is the same object quoted and unquoted."""

from __future__ import annotations

from typing import Optional

import pytest

from fluid_build.iac.providers.snowflake_bindings import unquoted_name_problem

pytestmark = [pytest.mark.unit, pytest.mark.provider]


@pytest.mark.parametrize(
    "name",
    ["LOANS", "LOAN_EVENTS", "_STAGING", "SHELF$2", "{{ env.SHELF_DB }}", "{{ env.SHELF }}_DB"],
)
def test_a_name_snowflake_reads_the_same_either_way_passes(name: str) -> None:
    assert unquoted_name_problem(name) is None


@pytest.mark.parametrize(
    "name, reason",
    [
        ("loans", "lower-case"),
        ("Loan_Events", "lower-case"),
        ("{{ env.SHELF }}_db", "lower-case"),
        ("LOAN EVENTS", "characters other than"),
        ("LOAN-EVENTS", "characters other than"),
        ('LOAN"S', "characters other than"),
        ("2024_LOANS", "does not start with a letter or _"),
        ("$LOANS", "does not start with a letter or _"),
    ],
)
def test_a_name_that_differs_quoted_is_named_with_its_reason(
    name: str, reason: Optional[str]
) -> None:
    problem = unquoted_name_problem(name)
    assert problem is not None and reason in problem
