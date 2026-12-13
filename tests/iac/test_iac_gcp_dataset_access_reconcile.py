# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The one-time revocation of a dataset's old authoritative access list.

forge-cli 0.16.6 and earlier wrote a dataset's grants as its ``access`` list, which replaced
the whole ACL. A dataset those versions applied reports exactly the entries they wrote. A
dataset this emitter creates reports BigQuery's default list instead: the creator's OWNER
entry and the three project special groups. The reconciliation revokes what the old list
held and the contract no longer grants on the dataset, and nothing else: never the default
list, never the ACL of a dataset someone else created, never a grant this emitter writes.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Dict, List

import pytest

from fluid_build.iac import build_module, get_iac_plugin
from fluid_build.iac.providers.gcp import reconcile_legacy_dataset_access

pytestmark = [pytest.mark.unit, pytest.mark.provider]

PROJECT = "library-prod"
DATASET = "circulation"
CREATOR = "owner@example.com"
AUDITORS = "group:loan-auditors@example.com"
LOANS = "$.exposes[?(@.exposeId=='loans')]"
OWNER_ENTRY = "OWNER user:owner@example.com"


def _entry(role: str, **named: Any) -> Dict[str, Any]:
    """An ``access`` entry as ``tofu show -json`` prints it: every field present."""
    entry: Dict[str, Any] = {
        "role": role,
        "user_by_email": "",
        "group_by_email": "",
        "domain": "",
        "special_group": "",
        "iam_member": "",
        "view": [],
        "dataset": [],
        "routine": [],
    }
    entry.update(named)
    return entry


def _default_list() -> List[Dict[str, Any]]:
    """What BigQuery gives a dataset created with no ``access``: the creator and the three
    project special groups (read back from a real dataset)."""
    return [
        _entry("OWNER", user_by_email=CREATOR),
        _entry("OWNER", special_group="projectOwners"),
        _entry("READER", special_group="projectReaders"),
        _entry("WRITER", special_group="projectWriters"),
    ]


def _table(expose_id: str, dataset: str = DATASET) -> Dict[str, Any]:
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {"project": PROJECT, "dataset": dataset, "table": expose_id},
        },
        "contract": {"schema": [{"name": "id", "type": "string"}]},
    }


def _contract(grants: List[Dict[str, Any]], exposes=("loans", "members")) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans_v1",
        "name": "Library loans",
        "exposes": [_table(e) for e in exposes],
    }
    if grants:
        contract["accessPolicy"] = {"grants": grants}
    return contract


def _grant(principal: str, *resources: str) -> Dict[str, Any]:
    grant: Dict[str, Any] = {"principal": principal, "permissions": ["read"]}
    if resources:
        grant["resources"] = list(resources)
    return grant


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(get_iac_plugin("gcp"), contract))


def _dataset_key(module: Dict[str, Any], dataset: str = DATASET) -> str:
    for key, body in module["resource"]["google_bigquery_dataset"].items():
        if body["dataset_id"] == dataset:
            return key
    raise AssertionError(f"no dataset {dataset} in the module")


def _state(
    module: Dict[str, Any], access: List[Dict[str, Any]], *, members=(), dataset: str = DATASET
) -> List[Dict[str, Any]]:
    """State holding the module's dataset with ``access``, plus the IAM member resources the
    emitter had already applied (``members``: ``(type, values)`` pairs)."""
    resources = [
        {
            "type": "google_bigquery_dataset",
            "name": _dataset_key(module, dataset),
            "mode": "managed",
            "values": {"dataset_id": dataset, "access": copy.deepcopy(access)},
        }
    ]
    for index, (rtype, values) in enumerate(members):
        resources.append(
            {"type": rtype, "name": f"member_{index}", "mode": "managed", "values": values}
        )
    return resources


def _body(module: Dict[str, Any], dataset: str = DATASET) -> Dict[str, Any]:
    return module["resource"]["google_bigquery_dataset"][_dataset_key(module, dataset)]


def _written(module: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The ``access`` list the reconciliation left in the module (empty if it left none)."""
    return _body(module).get("access") or []


# --- what it must never touch ------------------------------------------------------------


def test_a_dataset_this_emitter_created_with_no_grants_keeps_its_creator_entry():
    """Applied twice with no grants: the state is BigQuery's default list, no member
    resource exists, and the second apply must not revoke the creator's OWNER entry."""
    module = _module(_contract([]))
    state = _state(module, _default_list())
    assert reconcile_legacy_dataset_access(module, state) == []
    assert "access" not in _body(module)


def test_a_dataset_with_only_table_members_is_not_reconciled_again():
    """A grant scoped to some exposes is written as table members, with no dataset member.
    That is not an old list, and its default entries stay."""
    module = _module(_contract([_grant(AUDITORS, LOANS)]))
    state = _state(
        module,
        _default_list(),
        members=[("google_bigquery_table_iam_member", {"dataset_id": DATASET, "member": AUDITORS})],
    )
    assert reconcile_legacy_dataset_access(module, state) == []
    assert "access" not in _body(module)


def test_a_table_member_beside_an_old_list_does_not_hide_it():
    """0.16.6 wrote table members too (a legacy column or row policy), beside the
    dataset's authoritative list. A table member is not a sign the dataset was applied
    by the current emitter, so the old list is still reconciled."""
    module = _module(_contract([_grant(AUDITORS)]))
    old = [
        _entry("READER", group_by_email="loan-auditors@example.com"),
        _entry("READER", group_by_email="gone@example.com"),
    ]
    state = _state(
        module,
        old,
        members=[
            (
                "google_bigquery_table_iam_member",
                {"dataset_id": DATASET, "member": "group:gone@example.com"},
            )
        ],
    )
    reports = reconcile_legacy_dataset_access(module, state)
    assert [r["revoked"] for r in reports] == [["READER group:gone@example.com"]]


def test_a_dataset_that_keeps_the_default_entries_is_never_treated_as_an_old_list():
    """An adopted dataset: BigQuery's default entries plus grants someone made by hand.
    The old emitter never wrote the project special groups, so this is not its list."""
    module = _module(_contract([_grant(AUDITORS)]))
    by_hand = _entry("READER", group_by_email="analysts@example.com")
    state = _state(module, _default_list() + [by_hand])
    assert reconcile_legacy_dataset_access(module, state) == []
    assert "access" not in _body(module)


# --- what it must still revoke -----------------------------------------------------------


def test_a_grant_the_old_list_wrote_and_the_contract_dropped_is_revoked():
    """The owner the contract no longer names stays when no other owner would remain: the
    patched list must keep one, or BigQuery refuses it."""
    module = _module(_contract([_grant(AUDITORS)]))
    old = _old_list("loan-auditors@example.com", "gone@example.com")
    reports = reconcile_legacy_dataset_access(module, _state(module, old))
    assert [r["revoked"] for r in reports] == [["READER group:gone@example.com"]]
    assert reports[0]["kept"] == [OWNER_ENTRY]
    assert reports[0]["blocked"] is False
    written = {e["role"]: e for e in _written(module)}
    assert sorted(written) == ["OWNER", "READER"]
    assert written["READER"]["group_by_email"] == "loan-auditors@example.com"


def _old_list(*groups: str) -> List[Dict[str, Any]]:
    """What forge-cli 0.16.6 left on a dataset: the owner the contract named, and its grantees.
    BigQuery refuses a list with no owner, so a real old list always held one."""
    return [_entry("OWNER", user_by_email=CREATOR)] + [
        _entry("READER", group_by_email=g) for g in groups
    ]


def test_an_old_list_narrowed_to_a_scoped_grant_plans_without_a_refusal():
    """A grant that now names one expose of a shared dataset is a table member, so its old
    dataset-wide entry is revoked. The owner entry is not a grant to narrow: it stays, since
    the dataset must keep an owner, and nothing is added to the list."""
    module = _module(_contract([_grant(AUDITORS, LOANS)]))
    old = _old_list("loan-auditors@example.com")
    reports = reconcile_legacy_dataset_access(module, _state(module, old))
    assert [r["revoked"] for r in reports] == [["READER group:loan-auditors@example.com"]]
    assert [r["kept"] for r in reports] == [[OWNER_ENTRY]]
    assert reports[0]["blocked"] is False
    assert [e.get("user_by_email") for e in _written(module)] == [CREATOR]
    assert module["resource"]["google_bigquery_table_iam_member"]  # the scoped grant is kept


def test_an_old_list_whose_every_grant_was_dropped_keeps_its_owner_and_no_longer_refuses():
    module = _module(_contract([]))
    reports = reconcile_legacy_dataset_access(module, _state(module, _old_list("gone@example.com")))
    assert reports[0]["blocked"] is False
    assert reports[0]["revoked"] == ["READER group:gone@example.com"]
    assert reports[0]["kept"] == [OWNER_ENTRY]
    assert [e["role"] for e in _written(module)] == ["OWNER"]


def test_nothing_is_added_to_an_old_list():
    module = _module(_contract([]))
    reconcile_legacy_dataset_access(module, _state(module, _old_list("gone@example.com")))
    assert not any(e.get("special_group") for e in _written(module))


def test_an_owner_entry_is_never_revoked_even_while_another_owner_remains():
    """State does not say which owner is the identity that applies, so no OWNER entry goes,
    whatever the contract grants. The entries below owner that it no longer grants do."""
    admin = {"principal": "group:admins@example.com", "permissions": ["admin"]}
    module = _module(_contract([admin]))
    old = _old_list("gone@example.com") + [_entry("OWNER", group_by_email="admins@example.com")]
    reports = reconcile_legacy_dataset_access(module, _state(module, old))
    assert [r["revoked"] for r in reports] == [["READER group:gone@example.com"]]
    assert reports[0]["kept"] == [OWNER_ENTRY]
    assert sorted(e.get("user_by_email") or e.get("group_by_email") for e in _written(module)) == [
        "admins@example.com",
        CREATOR,
    ]


def test_project_special_groups_are_never_revoked_from_an_old_list():
    """A list that carries a special group is not an old list at all, whatever else it holds."""
    module = _module(_contract([]))
    old = _old_list("gone@example.com") + [_entry("READER", special_group="projectReaders")]
    assert reconcile_legacy_dataset_access(module, _state(module, old)) == []
    assert "access" not in _body(module)


def test_an_owner_entry_alone_is_left_in_place_without_a_notice():
    """The only stale entry is the last owner: there is nothing to revoke."""
    module = _module(_contract([]))
    assert reconcile_legacy_dataset_access(module, _state(module, _old_list())) == []
    assert "access" not in _body(module)


def test_a_list_with_no_owner_at_all_is_still_refused():
    """BigQuery cannot hold one, so this is not an old list the apply can narrow safely."""
    module = _module(_contract([]))
    old = [_entry("READER", group_by_email="gone@example.com")]
    reports = reconcile_legacy_dataset_access(module, _state(module, old))
    assert reports[0]["blocked"] is True
    assert "access" not in _body(module)


def test_entries_that_name_no_single_principal_are_kept_as_they_are():
    """A view, routine or dataset entry is not an old grant: it stays."""
    module = _module(_contract([_grant(AUDITORS, LOANS)]))
    view = _entry(
        "",
        view=[{"project_id": PROJECT, "dataset_id": "reports", "table_id": "v"}],
    )
    old = [view] + _old_list("gone@example.com")
    reports = reconcile_legacy_dataset_access(module, _state(module, old))
    assert [r["revoked"] for r in reports] == [["READER group:gone@example.com"]]
    written = _written(module)
    assert [bool(e.get("view")) for e in written] == [True, False]
    assert written[1]["user_by_email"] == CREATOR


def test_each_dataset_is_judged_on_its_own_list():
    """One state, two datasets: the old list is revoked on the one that holds it only."""
    contract = _contract([_grant(AUDITORS)])
    contract["exposes"].append(_table("holds", dataset="reservations"))
    module = _module(contract)
    state = _state(module, _old_list("gone@example.com")) + _state(
        module, _default_list(), dataset="reservations"
    )
    reports = reconcile_legacy_dataset_access(module, state)
    assert [r["dataset"] for r in reports] == [DATASET]
    assert "access" not in _body(module, "reservations")
