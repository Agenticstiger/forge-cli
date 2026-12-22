# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The module applied again after a Snowflake build says it puts back the Time Travel retention.

A build that recreates a table with CREATE OR REPLACE resets its retention to the schema's, and
the module applied after the build sets the declared days again. The line printed before that
apply, and the refusal of that apply, say so only for a contract that declares a retention.
Neither the build nor ``tofu`` runs here.
"""

from __future__ import annotations

from typing import Optional

import pytest

from fluid_build.cli._common import CLIError
from tests.cli.test_apply_build_keeps_snowflake_governance import _contract
from tests.cli.test_apply_dbt_keeps_bigquery_governance import _run, ran  # noqa: F401  (ran)

pytestmark = pytest.mark.unit

_BUILD = {"engine": "dbt-snowflake", "properties": {"model": "loans"}}


def test_the_line_before_the_apply_says_the_retention_is_set_again(
    ran, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _contract(**_BUILD)
    contract["exposes"][0]["binding"]["properties"] = {"data_retention_time_in_days": 7}
    assert _run(contract) == 0
    assert len(ran.applied) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "drops its grants, masking policies, row access policy, tags and data metric functions "
        "and resets its Time Travel retention: applying them again" in out
    )


def test_the_line_names_no_retention_when_none_is_declared(
    ran, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_contract(**_BUILD)) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "row access policy, tags and data metric functions: applying them again" in out
    assert "Time Travel" not in out


@pytest.mark.parametrize(
    ("days", "lost"),
    [
        (7, "tags, data metric functions and Time Travel retention a recreated"),
        (None, "tags and data metric functions a recreated"),
    ],
)
def test_a_refused_apply_names_what_the_table_stays_without(
    ran, days: Optional[int], lost: str
) -> None:
    contract = _contract(**_BUILD)
    if days is not None:
        contract["exposes"][0]["binding"]["properties"] = {"data_retention_time_in_days": days}
    ran.refuse = "the plan replaces snowflake_table.loans; `tofu` would drop its rows"
    with pytest.raises(CLIError) as raised:
        _run(contract)
    assert raised.value.event == "apply_governance_after_build_refused"
    error = " ".join(raised.value.context["error"].split())
    assert f"masking policies, row access policy, {lost} Snowflake table loses" in error
    assert ("Time Travel" in error) is (days is not None)
