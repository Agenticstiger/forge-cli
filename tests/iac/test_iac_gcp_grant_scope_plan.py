# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A scoped grant, applied by the real ``tofu`` and terraform-provider-google.

``accessPolicy.grants[].resources`` names the exposes a grant is for, and what lands is
what it names: a dataset member for a grant that covers every table of a dataset, table
members for one that covers only some of them, nothing on the others. The state is made
by a real ``tofu apply`` against ``_fake_bigquery.FakeBigQuery``, an in-process stand-in
for the BigQuery REST API, which keeps a table's IAM policy apart from its dataset's
access list as BigQuery does. Narrowing a grant's scope plans the removal of the members
it no longer names, and the data-loss gate does not count that removal.

Skipped unless ``tofu`` is on PATH; ``tofu init`` needs the registry (or a provider cache)
for hashicorp/google.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from fluid_build.cli._apply_opentofu_engine import _data_loss_blocked
from fluid_build.iac import build_module, get_iac_plugin

from ._fake_bigquery import FakeBigQuery
from .test_iac_gcp_governance_plan import (  # noqa: F401 - fake and tofu_env are fixtures
    _SKIP,
    PROJECT,
    _actions,
    _apply,
    _data_bearing,
    _init,
    _live,
    _plan,
    _write,
    fake,
    tofu_env,
)

pytestmark = [pytest.mark.integration, pytest.mark.gcp, pytest.mark.provider]

AUDITORS = "group:loan-auditors@example.com"
EVERYONE = "group:readers@example.org"
LOANS = "$.exposes[?(@.exposeId=='loans')]"
MEMBERS = "$.exposes[?(@.exposeId=='members')]"
VIEWER = "roles/bigquery.dataViewer"
TABLE_MEMBERS = "google_bigquery_table_iam_member"
DATASET_MEMBERS = "google_bigquery_dataset_iam_member"


def _table(expose_id: str, dataset: str) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "project": PROJECT,
                "dataset": dataset,
                "table": expose_id,
                "region": "europe-west1",
            },
        },
        "contract": {"schema": [{"name": "id", "type": "string", "required": True}]},
    }


def _contract(*grants: Dict[str, Any], retention: str = "") -> Dict[str, Any]:
    """``loans`` and ``members`` share the dataset ``desk``; ``holds`` has ``stacks`` to itself."""
    exposes = [_table("loans", "desk"), _table("members", "desk"), _table("holds", "stacks")]
    if retention:
        exposes[0]["lifecycle"] = {"retention": retention, "expire": True}
    return {
        "fluidVersion": "0.7.6",
        "id": "library.scope",
        "accessPolicy": {"grants": list(grants)},
        "exposes": exposes,
    }


def _grant(principal: str, *resources: str) -> Dict[str, Any]:
    grant: Dict[str, Any] = {"principal": principal, "permissions": ["read"]}
    if resources:
        grant["resources"] = list(resources)
    return grant


def _members_on_table(fake: FakeBigQuery, dataset: str, table: str) -> List[str]:
    policy = fake.table_iam.get((PROJECT, dataset, table)) or {}
    return sorted(
        m for b in policy.get("bindings") or [] if b["role"] == VIEWER for m in b["members"]
    )


def _readers_of_dataset(fake: FakeBigQuery, dataset: str) -> List[str]:
    access = fake.datasets[(PROJECT, dataset)]["access"]
    return sorted(
        e["groupByEmail"] for e in access if e.get("role") == "READER" and "groupByEmail" in e
    )


def _addresses(plan: Dict[str, Any], rtype: str) -> Dict[str, List[str]]:
    return {
        a: c["change"]["actions"]
        for a, c in plan["changes"].items()
        if a.startswith(f"{rtype}.") and c["change"]["actions"] != ["no-op"]
    }


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_a_grant_scoped_to_one_table_of_a_dataset_is_applied_to_that_table_only(
    tmp_path, fake, tofu_env
):
    _live(_contract(_grant(AUDITORS, LOANS)), tmp_path, fake, tofu_env)
    assert _members_on_table(fake, "desk", "loans") == [AUDITORS]
    assert _members_on_table(fake, "desk", "members") == []
    assert _members_on_table(fake, "stacks", "holds") == []
    # a dataset member would reach `members` too, so none was written
    assert _readers_of_dataset(fake, "desk") == []
    assert _readers_of_dataset(fake, "stacks") == []


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_a_grant_scoped_to_every_table_of_a_dataset_is_applied_to_the_dataset(
    tmp_path, fake, tofu_env
):
    _live(_contract(_grant(AUDITORS, LOANS, MEMBERS)), tmp_path, fake, tofu_env)
    assert _readers_of_dataset(fake, "desk") == [AUDITORS.split(":", 1)[1]]
    assert _readers_of_dataset(fake, "stacks") == []
    assert _members_on_table(fake, "desk", "loans") == []
    assert _members_on_table(fake, "desk", "members") == []


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_a_grant_without_resources_is_applied_to_every_dataset(tmp_path, fake, tofu_env):
    _live(_contract(_grant(EVERYONE)), tmp_path, fake, tofu_env)
    readers = EVERYONE.split(":", 1)[1]
    assert _readers_of_dataset(fake, "desk") == [readers]
    assert _readers_of_dataset(fake, "stacks") == [readers]


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_the_applied_scope_plans_clean(tmp_path, fake, tofu_env):
    """Nothing about a table member or a dataset member drifts after the apply."""
    contract = _contract(
        _grant(AUDITORS, LOANS),
        _grant(EVERYONE),
        _grant("group:desk@example.net", MEMBERS, LOANS),
    )
    _live(contract, tmp_path, fake, tofu_env)
    assert _plan(tmp_path, tofu_env)["summary"] == {"add": 0, "change": 0, "remove": 0}


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_narrowing_a_grant_plans_the_removal_of_what_it_no_longer_names(tmp_path, fake, tofu_env):
    """A grant narrowed from every expose to one: the plan lists each removal.

    The removal of a member revokes access and deletes no data, so the data-loss gate
    does not count it, and the apply that follows leaves the principal on its table only.
    """
    _live(_contract(_grant(AUDITORS)), tmp_path, fake, tofu_env)
    assert _readers_of_dataset(fake, "desk") == [AUDITORS.split(":", 1)[1]]
    _write(_contract(_grant(AUDITORS, LOANS)), tmp_path, fake.endpoint)
    plan = _plan(tmp_path, tofu_env)
    assert sorted(a for acts in _addresses(plan, DATASET_MEMBERS).values() for a in acts) == [
        "delete",
        "delete",
    ]
    assert list(_addresses(plan, TABLE_MEMBERS).values()) == [["create"]]
    assert _data_loss_blocked(plan["summary"], allow_data_loss=False)  # what the gate saw before
    summary, (data_changes, revoked) = _data_bearing(tmp_path, tofu_env)
    assert len(revoked) == 2
    assert data_changes["remove"] == 0
    assert not _data_loss_blocked(data_changes, allow_data_loss=False)
    _apply(tmp_path, tofu_env)
    assert _readers_of_dataset(fake, "desk") == []
    assert _readers_of_dataset(fake, "stacks") == []
    assert _members_on_table(fake, "desk", "loans") == [AUDITORS]
    assert _members_on_table(fake, "desk", "members") == []


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_a_replaced_table_gets_its_table_members_back_in_the_same_apply(tmp_path, fake, tofu_env):
    """BigQuery deletes a table's IAM policy with the table (the stand-in deletes it too)."""
    _live(_contract(_grant(AUDITORS, LOANS)), tmp_path, fake, tofu_env)
    assert _members_on_table(fake, "desk", "loans") == [AUDITORS]
    _write(_contract(_grant(AUDITORS, LOANS), retention="P30D"), tmp_path, fake.endpoint)
    plan = _plan(tmp_path, tofu_env)
    (table,) = [
        a for a in plan["changes"] if a.startswith("google_bigquery_table.library_scope_loans")
    ]
    assert _actions(plan, table) == ["delete", "create"]
    assert list(_addresses(plan, TABLE_MEMBERS).values()) == [["delete", "create"]]
    _apply(tmp_path, tofu_env)
    assert _members_on_table(fake, "desk", "loans") == [AUDITORS]
    assert _plan(tmp_path, tofu_env)["summary"] == {"add": 0, "change": 0, "remove": 0}


@pytest.mark.skipif(_SKIP, reason="needs `tofu` on PATH")
def test_the_module_validates(tmp_path, tofu_env):
    """``tofu validate`` takes the table member's arguments and its ``replace_triggered_by``."""
    from fluid_build.iac import runner

    contract = _contract(_grant(AUDITORS, LOANS), _grant(EVERYONE))
    module = build_module(get_iac_plugin("gcp"), contract)
    assert TABLE_MEMBERS in json.loads(module)["resource"]
    (tmp_path / "main.tf.json").write_text(module)
    _init(tmp_path, tofu_env)
    checked = runner.tofu_validate(str(tmp_path), env=tofu_env)
    assert checked.ok, checked.stderr or checked.stdout
