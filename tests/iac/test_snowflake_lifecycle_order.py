# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The order OpenTofu works in when a table's expiry moves to another column.

Snowflake refuses to drop a storage lifecycle policy a table still uses (003531), so the new policy
comes first, then the attachment moves to it, and the old policy goes last. The old policy is no
longer in the module by then: OpenTofu takes its place in the order from the
``create_before_destroy`` its state recorded when the module made it. These runs apply the module's
policies and attachment as OpenTofu's built-in ``terraform_data``, so they need no provider and no
account.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.iac.providers.snowflake_lifecycle import ATTACHMENT_TYPE, POLICY_TYPE
from tests.iac.test_snowflake_lifecycle import _contract, _emit, _expose

_TOFU = shutil.which("tofu")

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(_TOFU is None, reason="tofu not on PATH"),
]


def _stand_ins(contract: Dict[str, Any], keep_lifecycle: bool) -> Dict[str, Dict[str, Any]]:
    """The policies and the attachment the module emits for ``contract``, as ``terraform_data``
    at their own names: a policy with the lifecycle the module gives it, the attachment reading
    the policy it names."""
    resources = _emit(contract)
    out: Dict[str, Dict[str, Any]] = {}
    for name, policy in resources[POLICY_TYPE].items():
        out[name] = {"input": policy["body"]}
        if keep_lifecycle:
            out[name]["lifecycle"] = policy["lifecycle"]
    for name, attachment in resources[ATTACHMENT_TYPE].items():
        used = re.search(
            rf"{POLICY_TYPE}\.(\w+)\.", attachment["storage_lifecycle_policy_name"]
        ).group(1)
        out[name] = {"input": [f"${{terraform_data.{used}.id}}", *attachment["on"]]}
    return out


def _tofu(workdir: Path, *args: str) -> str:
    done = subprocess.run(
        [str(_TOFU), *args], cwd=workdir, capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, (done.stdout + done.stderr)[-3000:]
    return done.stdout


def _apply(workdir: Path, resources: Dict[str, Dict[str, Any]]) -> List[Tuple[str, str, str]]:
    """``(resource, action, "apply_start" or "apply_complete")`` as the apply reported them."""
    (workdir / "main.tf.json").write_text(json.dumps({"resource": {"terraform_data": resources}}))
    events = map(json.loads, _tofu(workdir, "apply", "-auto-approve", "-json").splitlines())
    return [
        (event["hook"]["resource"]["resource_name"], event["hook"]["action"], event["type"])
        for event in events
        if event.get("type") in ("apply_start", "apply_complete")
    ]


@pytest.mark.parametrize("keep_lifecycle", [True, False], ids=["the module", "without the flag"])
def test_the_old_policy_goes_only_after_the_table_has_moved(
    tmp_path: Path, keep_lifecycle: bool
) -> None:
    """The second case is the control: without the flag OpenTofu drops the old policy first,
    while the attachment still uses it."""
    before = _stand_ins(_contract(), keep_lifecycle)
    after = _stand_ins(_contract(_expose(partition_by=["RETURNED_AT"])), keep_lifecycle)
    (old,) = set(before) - set(after)
    (attachment,) = set(before) & set(after)
    (tmp_path / "main.tf.json").write_text("{}")
    _tofu(tmp_path, "init", "-input=false")
    _apply(tmp_path, before)
    order = _apply(tmp_path, after)
    moved = order.index((attachment, "update", "apply_complete"))
    dropped = order.index((old, "delete", "apply_start"))
    assert (moved < dropped) is keep_lifecycle, order
