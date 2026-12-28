# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Restricted columns of two BigQuery tables never carry one policy tag."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance

pytestmark = [pytest.mark.unit, pytest.mark.provider]

DESK, BOARD = "group:desk@library.org", "group:board@library.org"


def _expose(dataset: str, table: str, reader: Optional[str], project: str = "library-prod"):
    exposure: Dict[str, Any] = {
        "exposeId": f"{project}_{dataset}_{table}",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_table",
            "location": {
                "project": project,
                "dataset": dataset,
                "table": table,
                "region": "europe-west1",
            },
        },
        "contract": {
            "schema": [{"name": "member", "type": "string"}, {"name": "note", "type": "string"}]
        },
    }
    if reader:
        rule = {"principal": reader, "columns": ["member"], "access": "allow"}
        exposure["policy"] = {"authz": {"columnRestrictions": [rule]}}
    return exposure


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    grants = [{"principal": reader, "permissions": ["read"]} for reader in (DESK, BOARD)]
    return {
        "fluidVersion": "0.7.7",
        "id": "library",
        "exposes": list(exposes),
        "accessPolicy": {"grants": grants},
    }


MEET = {
    "hyphen and underscore": [("adults", "late-loans"), ("adults", "late_loans")],
    "dataset and table": [("a_b", "loans"), ("a", "b_loans")],
}


@pytest.mark.parametrize("places", MEET.values(), ids=MEET)
def test_tables_whose_names_meet_in_a_tag_are_refused(places):
    contract = _contract(_expose(*places[0], DESK), _expose(*places[1], BOARD))
    with pytest.raises(UnsupportedBindingError) as refused:
        get_iac_plugin("gcp").emit(contract, [])
    assert refused.value.kind == "column-restriction-names-meet"
    errors, _warnings = validate_governance(contract)
    (error,) = [e for e in errors if "one BigQuery policy tag" in e]
    assert all(f"library-prod.{dataset}.{table}" in error for dataset, table in places)


def test_so_is_one_table_name_in_two_projects():
    contract = _contract(
        _expose("adults", "loans", DESK), _expose("adults", "loans", BOARD, project="archive")
    )
    with pytest.raises(UnsupportedBindingError, match="one BigQuery policy tag"):
        get_iac_plugin("gcp").emit(contract, [])


def _without_project(exposure: Dict[str, Any], expose_id: str = "again") -> Dict[str, Any]:
    exposure["exposeId"] = expose_id
    del exposure["binding"]["location"]["project"]
    return exposure


@pytest.mark.parametrize("last", [False, True], ids=["named last", "named first"])
def test_one_table_named_with_and_without_its_project_is_one(last):
    exposes = [
        _without_project(_expose("adults", "loans", DESK)),
        _expose("adults", "loans", DESK),
    ]
    contract = _contract(*(reversed(exposes) if last else exposes))
    resources = get_iac_plugin("gcp").emit(contract, [])
    (member,) = resources["google_data_catalog_policy_tag_iam_member"].values()
    assert member["member"] == DESK
    assert not [e for e in validate_governance(contract)[0] if "policy tag" in e]


def test_an_expose_without_a_project_hides_no_two_projects():
    contract = _contract(
        _without_project(_expose("adults", "loans", DESK)),
        _expose("adults", "loans", DESK),
        _expose("adults", "loans", BOARD, project="archive"),
    )
    with pytest.raises(UnsupportedBindingError, match="'archive.adults.loans' and 'library-prod"):
        get_iac_plugin("gcp").emit(contract, [])


@pytest.mark.parametrize(
    "exposes",
    [
        [_expose("adults", "loans", DESK), _expose("children", "loans", BOARD)],
        [_expose("adults", "late-loans", DESK), _expose("adults", "late_loans", None)],
        [_expose("adults", "loans", DESK), _expose("adults", "loans", DESK)],
    ],
    ids=["two datasets", "one of them restricted", "one table twice"],
)
def test_other_tables_are_not(exposes):
    contract = _contract(*exposes)
    resources = get_iac_plugin("gcp").emit(contract, [])
    readers = resources["google_data_catalog_policy_tag_iam_member"].values()
    by_tag: Dict[str, set] = {}
    for member in readers:
        by_tag.setdefault(member["policy_tag"], set()).add(member["member"])
    assert all(len(members) == 1 for members in by_tag.values()), by_tag
    assert not [e for e in validate_governance(contract)[0] if "policy tag" in e]


#: What 0.55.0 wrote for the contract below.
_AS_BEFORE = {
    "policy_tag": {
        "library_a_b_loans_member": {
            "description": "loans: Restricted columns "
            "member: readable only by the "
            "principals granted the "
            "fine-grained reader role on this "
            "tag.",
            "display_name": "loans member",
            "taxonomy": "${google_data_catalog_taxonomy.library_a_b_taxonomy.id}",
        },
        "library_adults_late_loans_member": {
            "description": "late-loans: Restricted "
            "columns member: readable "
            "only by the principals "
            "granted the fine-grained "
            "reader role on this tag.",
            "display_name": "late-loans member",
            "taxonomy": "${google_data_catalog_taxonomy.library_adults_taxonomy.id}",
        },
    },
    "policy_tag_iam_member": {
        "library_a_b_loans_member_group_board_library_org_9ffc4c20e5": {
            "member": "group:board@library.org",
            "policy_tag": "${google_data_catalog_policy_tag.library_a_b_loans_member.name}",
            "role": "roles/datacatalog.categoryFineGrainedReader",
        },
        "library_adults_late_loans_member_group_desk_library_org_ac993f5601": {
            "member": "group:desk@library.org",
            "policy_tag": "${google_data_catalog_policy_tag.library_adults_late_loans_member.name}",
            "role": "roles/datacatalog.categoryFineGrainedReader",
        },
    },
    "taxonomy": {
        "library_a_b_taxonomy": {
            "activated_policy_types": ["FINE_GRAINED_ACCESS_CONTROL"],
            "description": "Column-level access for the data "
            "product library in dataset a_b, "
            "written by fluid apply from its column "
            "restrictions.",
            "display_name": "fluid library a_b",
            "project": "library-prod",
            "region": "europe-west1",
        },
        "library_adults_taxonomy": {
            "activated_policy_types": ["FINE_GRAINED_ACCESS_CONTROL"],
            "description": "Column-level access for the data "
            "product library in dataset adults, "
            "written by fluid apply from its "
            "column restrictions.",
            "display_name": "fluid library adults",
            "project": "library-prod",
            "region": "europe-west1",
        },
    },
}


def test_every_other_contract_keeps_its_tags_to_the_letter():
    """A tag of another name would be a new tag, and the column unreadable until it has readers."""
    contract = _contract(_expose("adults", "late-loans", DESK), _expose("a_b", "loans", BOARD))
    resources = get_iac_plugin("gcp").emit(contract, [])
    kinds = ("taxonomy", "policy_tag", "policy_tag_iam_member")
    assert json.dumps(
        {kind: resources[f"google_data_catalog_{kind}"] for kind in kinds}, sort_keys=True
    ) == json.dumps(_AS_BEFORE, sort_keys=True)
