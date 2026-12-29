# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the S3 bucket policy gives a reader of another account that the contract restricts.

An ``Allow`` in the bucket policy lets its principal read the table's files past Lake Formation,
so past its excluded columns, its masks and its row filter. The harness, a real ``tofu plan``
with moto answering for the account, is ``test_iac_lakeformation_bucket_policy_plan.py``'s.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest

from tests.iac.test_iac_lakeformation_bucket_policy_plan import (  # noqa: F401 - fixtures
    _SKIP,
    _SKIP_REASON,
    APPLYING_ACCOUNT,
    OTHER,
    SAME,
    _contract,
    _plan,
    moto_endpoint,
    tofu_env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.aws,
    pytest.mark.provider,
    pytest.mark.skipif(_SKIP, reason=_SKIP_REASON),
]

FREE = "arn:aws:iam::333333333333:role/unrestricted-reader"
DENY = {"columnRestrictions": [{"principal": OTHER, "columns": ["email"], "access": "deny"}]}
MASK = {
    "columnRestrictions": [
        {"principal": OTHER, "columns": ["email"], "access": "mask", "mask": "nullify"}
    ]
}
ROWS = {"rowFilters": [{"principal": OTHER, "name": "eu_only", "where": "region = 'EU'"}]}
#: No one is denied by name: the list leaves the other account's reader out.
ALLOW = {"columnRestrictions": [{"principal": SAME, "columns": ["email"], "access": "allow"}]}


def _restricted(authz: Dict[str, Any], readers: List[str], mode: Optional[str] = None):
    contract = _contract(readers, mode)
    (expose,) = contract["exposes"]
    expose["contract"]["schema"] = [
        {"name": name, "type": "string"} for name in ("id", "email", "region")
    ]
    expose["policy"] = {"authz": authz}
    if authz is MASK:
        expose["binding"]["governance"]["lakeFormation"]["maskedViews"] = {
            "definer": f"arn:aws:iam::{APPLYING_ACCOUNT}:role/view-definer",
            "validationConnection": "athena-validation",
        }
    return contract


def _given(planned: Dict[str, Any]) -> List[str]:
    """Who the planned bucket policy lets read objects, and which."""
    return sorted(
        f"{statement['Principal']['AWS']} {statement['Resource']}"
        for policy in planned.values()
        for statement in policy["Statement"]
        if "s3:GetObject" in statement["Action"]
    )


@pytest.mark.parametrize("authz", [DENY, ALLOW, MASK, ROWS], ids=["deny", "allow", "mask", "rows"])
def test_a_restricted_reader_of_another_account_does_not_get_the_files(
    authz, tmp_path, moto_endpoint, tofu_env  # noqa: F811
):
    planned = _plan(_restricted(authz, [SAME, OTHER, FREE]), tmp_path, moto_endpoint, tofu_env)
    left_out = authz is ALLOW
    expected = [] if left_out else [f"{FREE} arn:aws:s3:::lf-plan-lake/orders/*"]
    assert _given(planned) == expected
