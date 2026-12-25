# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The module applied again after a Snowflake build says it puts back the storage lifecycle
policy of a table that expires its rows.

A build that recreates a table with CREATE OR REPLACE creates it with no storage lifecycle
policy, and the module applied after the build attaches it again. The line printed before that
apply, and that apply's refusal, name the policy only for a contract that expires a table, and
the refusal says which flag and command attach it again. Neither the build nor ``tofu`` runs.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.cli._common import CLIError
from tests.cli.test_apply_build_keeps_snowflake_governance import _contract
from tests.cli.test_apply_dbt_keeps_bigquery_governance import _run, ran  # noqa: F401  (ran)

pytestmark = pytest.mark.unit

_BUILD = {"engine": "dbt-snowflake", "properties": {"model": "loans"}}


def _expiring(retention_days: Any = None) -> Dict[str, Any]:
    contract = _contract(**_BUILD)
    expose = contract["exposes"][0]
    expose["binding"]["location"]["partitionBy"] = ["RETURNED_ON"]
    expose["contract"]["schema"].append({"name": "RETURNED_ON", "type": "date"})
    expose["lifecycle"] = {"retention": "P30D", "expire": True}
    if retention_days is not None:
        expose["binding"]["properties"] = {"data_retention_time_in_days": retention_days}
    return contract


def test_the_line_before_the_apply_says_the_policy_is_attached_again(
    ran, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_expiring()) == 0
    assert len(ran.applied) == 1
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "drops its grants, masking policies, row access policy, tags, data metric functions "
        "and storage lifecycle policy: applying them again" in out
    )


def test_the_line_names_both_the_retention_and_the_policy(
    ran, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_expiring(retention_days=7)) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert (
        "tags, data metric functions and storage lifecycle policy and resets its Time Travel "
        "retention: applying them again" in out
    )


def test_the_line_names_no_policy_when_nothing_expires(
    ran, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_contract(**_BUILD)) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "row access policy, tags and data metric functions: applying them again" in out
    assert "storage lifecycle" not in out


def test_a_refused_apply_says_which_flag_and_command_attach_the_policy_again(ran) -> None:
    ran.refuse = (
        "plan changes existing data in place (LIBRARY.LENDING.LOANS: a storage lifecycle "
        "policy the plan cannot show the build took off)"
    )
    with pytest.raises(CLIError) as raised:
        _run(_expiring(retention_days=7))
    assert raised.value.event == "apply_governance_after_build_refused"
    error = " ".join(raised.value.context["error"].split())
    assert (
        "masking policies, row access policy, tags, data metric functions, Time Travel "
        "retention and storage lifecycle policy a recreated Snowflake table loses" in error
    )
    assert error.endswith(
        "If it is the storage lifecycle policy, which the plan cannot show the build took off, "
        "run fluid apply --allow-data-loss to attach it again"
    )


def test_a_refusal_without_an_expiry_says_nothing_of_a_policy(ran) -> None:
    ran.refuse = "the plan replaces snowflake_table.loans; `tofu` would drop its rows"
    with pytest.raises(CLIError) as raised:
        _run(_contract(**_BUILD))
    assert "storage lifecycle" not in raised.value.context["error"]
