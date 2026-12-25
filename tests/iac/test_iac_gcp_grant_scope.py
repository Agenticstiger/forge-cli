# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``accessPolicy.grants[].resources`` scopes a grant to exposes on GCP.

The emitter reads the expose filters a data product writes,
``$.exposes[?(@.exposeId=='<id>')]``, and ``$.exposes[*]`` / ``$.exposes`` for every expose:
a grant lands on the datasets, tables and buckets of the exposes it names and nowhere else.
A grant that names some of the exposes sharing one BigQuery dataset is granted on those
tables, not on the dataset, and one that names some of the exposes sharing a bucket is
refused, since bucket access cannot be narrowed to one expose. A scope the emitter cannot
evaluate, or an expose id the contract does not have, is refused
(``gcp-grant-scope-unmapped``). The Databricks emitter reads the same scope
(``test_iac_databricks_grant_scope.py``).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import pytest
import yaml

from fluid_build._contract_loader import CLIError
from fluid_build.cli import generate_iac
from fluid_build.iac import build_module, get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.providers.gcp_governance import ALL_ROWS_POLICY_ID, row_policies

pytestmark = [pytest.mark.unit, pytest.mark.provider]

PROJECT = "library-prod"
LOANS = "$.exposes[?(@.exposeId=='loans')]"
MEMBERS = "$.exposes[?(@.exposeId=='members')]"
HOLDS = "$.exposes[?(@.exposeId=='holds')]"
SCANS = "$.exposes[?(@.exposeId=='scans')]"
AUDITORS = "group:loan-auditors@example.com"
CLERKS = "group:desk-clerks@example.com"
EVERYONE = "group:readers@example.com"
VIEWER = "roles/bigquery.dataViewer"
OBJECT_VIEWER = "roles/storage.objectViewer"

Members = Dict[str, Set[Tuple[str, str]]]

#: What a contract file can hold in ``resources`` that is not a list of strings: a blank
#: value, a mapping, a number, ``true``, or a list with a number or a null in it, and the
#: resource the refusal names for it (a string is its own resource, any other value its
#: ``repr``). A number or a boolean names no expose.
NOT_A_LIST_OF_STRINGS = [
    pytest.param("", "", id="blank"),
    pytest.param({}, "{}", id="mapping"),
    pytest.param(False, "False", id="false"),
    pytest.param(0, "0", id="zero"),
    pytest.param(5, "5", id="number"),
    pytest.param(True, "True", id="true"),
    pytest.param(1.5, "1.5", id="float"),
    pytest.param([LOANS, 5], repr([LOANS, 5]), id="list-with-number"),
    pytest.param([None], "[None]", id="list-with-null"),
]


def _table(expose_id: str, dataset: str, *, table: str = "", view: str = "", **extra: Any):
    location: Dict[str, Any] = {"project": PROJECT, "dataset": dataset}
    if view:
        location.update(view=view, query="select 1")
    else:
        location["table"] = table or expose_id
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "gcp",
            "format": "bigquery_view" if view else "bigquery_table",
            "location": location,
            **extra,
        },
        "contract": {"schema": [{"name": "id", "type": "string"}]},
    }


def _bucket(expose_id: str, bucket: str, *, path: str = "", fmt: str = "gcs_bucket"):
    location: Dict[str, Any] = {"bucket": bucket}
    if path:
        location["path"] = path
    return {
        "exposeId": expose_id,
        "kind": "file",
        "binding": {"platform": "gcp", "format": fmt, "location": location},
    }


def _grant(principal: str, *resources: str, permissions: Tuple[str, ...] = ("read",)):
    grant: Dict[str, Any] = {"principal": principal, "permissions": list(permissions)}
    if resources:
        grant["resources"] = list(resources)
    return grant


def _contract(exposes: List[Dict[str, Any]], grants: List[Dict[str, Any]], **extra: Any):
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans_v1",
        "name": "Library loans",
        "exposes": exposes,
        "accessPolicy": {"grants": grants},
        **extra,
    }


def _resources(contract: Dict[str, Any]) -> Dict[str, Any]:
    return json.loads(build_module(get_iac_plugin("gcp"), contract)).get("resource") or {}


def _refusal(contract: Dict[str, Any]) -> UnsupportedBindingError:
    with pytest.raises(UnsupportedBindingError) as raised:
        build_module(get_iac_plugin("gcp"), contract)
    return raised.value


def _named(res: Dict[str, Any], rtype: str, ref: str, field: str) -> str:
    """The ``field`` of the resource an interpolation like ``${rtype.key.attr}`` points at."""
    match = re.fullmatch(r"\$\{" + re.escape(rtype) + r"\.([A-Za-z0-9_]+)\.[a-z_]+\}", ref)
    assert match, ref
    return res[rtype][match.group(1)][field]


def _dataset_members(res: Dict[str, Any]) -> Members:
    """``{dataset id: {(role, member)}}`` from the dataset-level IAM members."""
    found: Members = {}
    for body in (res.get("google_bigquery_dataset_iam_member") or {}).values():
        dataset = _named(res, "google_bigquery_dataset", body["dataset_id"], "dataset_id")
        found.setdefault(dataset, set()).add((body["role"], body["member"]))
    return found


def _table_members(res: Dict[str, Any]) -> Members:
    """``{table id: {(role, member)}}`` from the table-level IAM members."""
    found: Members = {}
    for body in (res.get("google_bigquery_table_iam_member") or {}).values():
        table = _named(res, "google_bigquery_table", body["table_id"], "table_id")
        found.setdefault(table, set()).add((body["role"], body["member"]))
    return found


def _bucket_members(res: Dict[str, Any]) -> Members:
    """``{bucket: {(role, member)}}`` from the bucket-level IAM members."""
    found: Members = {}
    for body in (res.get("google_storage_bucket_iam_member") or {}).values():
        bucket = _named(res, "google_storage_bucket", body["bucket"], "name")
        found.setdefault(bucket, set()).add((body["role"], body["member"]))
    return found


def _two_datasets() -> List[Dict[str, Any]]:
    return [_table("loans", "library_loans"), _table("members", "library_members")]


# ── BigQuery: one dataset per expose ────────────────────────────────────────


class TestOneDatasetPerExpose:
    def test_a_grant_scoped_to_one_expose_lands_on_its_dataset_only(self):
        res = _resources(_contract(_two_datasets(), [_grant(AUDITORS, LOANS)]))
        assert _dataset_members(res) == {"library_loans": {(VIEWER, AUDITORS)}}

    def test_each_grant_lands_on_the_exposes_it_names(self):
        grants = [_grant(AUDITORS, LOANS), _grant(CLERKS, MEMBERS), _grant(EVERYONE)]
        res = _resources(_contract(_two_datasets(), grants))
        assert _dataset_members(res) == {
            "library_loans": {(VIEWER, AUDITORS), (VIEWER, EVERYONE)},
            "library_members": {(VIEWER, CLERKS), (VIEWER, EVERYONE)},
        }

    def test_a_grant_scoped_to_two_exposes_lands_on_both(self):
        res = _resources(_contract(_two_datasets(), [_grant(AUDITORS, LOANS, MEMBERS)]))
        assert _dataset_members(res) == {
            "library_loans": {(VIEWER, AUDITORS)},
            "library_members": {(VIEWER, AUDITORS)},
        }

    @pytest.mark.parametrize("resource", ["$.exposes[*]", "$.exposes", " $.exposes[ * ] "])
    def test_the_every_expose_selectors_land_on_every_dataset(self, resource):
        res = _resources(_contract(_two_datasets(), [_grant(AUDITORS, resource)]))
        assert set(_dataset_members(res)) == {"library_loans", "library_members"}

    def test_an_unscoped_grant_lands_on_every_dataset(self):
        res = _resources(_contract(_two_datasets(), [_grant(AUDITORS)]))
        assert _dataset_members(res) == {
            "library_loans": {(VIEWER, AUDITORS)},
            "library_members": {(VIEWER, AUDITORS)},
        }

    def test_a_grant_on_the_legacy_surface_still_lands_on_every_dataset(self):
        contract = _contract(
            _two_datasets(),
            [],
            metadata={
                "policies": {
                    "staff": {"principals": ["clerk@example.com"], "permissions": ["read"]}
                }
            },
        )
        res = _resources(contract)
        assert _dataset_members(res) == {
            "library_loans": {(VIEWER, "user:clerk@example.com")},
            "library_members": {(VIEWER, "user:clerk@example.com")},
        }

    def test_a_cross_project_service_account_keeps_its_member(self):
        consumer = "serviceAccount:consumer@example.net"
        res = _resources(_contract(_two_datasets(), [_grant(consumer, LOANS)]))
        assert _dataset_members(res) == {"library_loans": {(VIEWER, consumer)}}

    def test_a_cross_project_service_account_on_the_legacy_surface_still_lands_on_every_dataset(
        self,
    ):
        consumer = "serviceAccount:consumer@example.net"
        policies = {"consumers": {"principals": [consumer], "permissions": ["read"]}}
        res = _resources(_contract(_two_datasets(), [], metadata={"policies": policies}))
        member = (VIEWER, consumer)
        assert _dataset_members(res) == {"library_loans": {member}, "library_members": {member}}

    def test_a_scope_written_as_one_string_lands_on_its_dataset(self):
        grant = {"principal": AUDITORS, "permissions": ["read"], "resources": LOANS}
        res = _resources(_contract(_two_datasets(), [grant]))
        assert _dataset_members(res) == {"library_loans": {(VIEWER, AUDITORS)}}

    def test_the_scope_names_the_expose_id_not_the_table(self):
        exposes = [
            _table("loans", "library_loans", table="members"),
            _table("members", "library_members", table="loans"),
        ]
        res = _resources(_contract(exposes, [_grant(AUDITORS, LOANS)]))
        assert _dataset_members(res) == {"library_loans": {(VIEWER, AUDITORS)}}

    def test_a_scoped_grant_keeps_its_permissions(self):
        grant = _grant(AUDITORS, LOANS, permissions=("read", "write"))
        res = _resources(_contract(_two_datasets(), [grant]))
        assert _dataset_members(res) == {
            "library_loans": {(VIEWER, AUDITORS), ("roles/bigquery.dataEditor", AUDITORS)}
        }

    def test_a_scope_naming_an_expose_of_another_platform_places_nothing_here(self):
        elsewhere = {
            "exposeId": "archive",
            "binding": {"platform": "aws", "format": "s3_file", "location": {"bucket": "b"}},
        }
        contract = _contract(
            _two_datasets() + [elsewhere], [_grant(AUDITORS, "$.exposes[?(@.exposeId=='archive')]")]
        )
        assert _dataset_members(_resources(contract)) == {}


# ── BigQuery: exposes that share a dataset ──────────────────────────────────


class TestDatasetSharedByExposes:
    def _exposes(self) -> List[Dict[str, Any]]:
        return [
            _table("loans", "library_desk"),
            _table("members", "library_desk"),
            _table("holds", "library_stacks"),
        ]

    def test_a_grant_scoped_to_one_table_of_a_dataset_lands_on_that_table_only(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS, LOANS)]))
        assert _table_members(res) == {"loans": {(VIEWER, AUDITORS)}}
        # a dataset-level member would reach `members` through the dataset
        assert _dataset_members(res) == {}

    def test_a_grant_scoped_to_every_table_of_a_dataset_lands_on_the_dataset(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS, LOANS, MEMBERS)]))
        assert _dataset_members(res) == {"library_desk": {(VIEWER, AUDITORS)}}
        assert _table_members(res) == {}

    def test_a_grant_scoped_to_the_only_table_of_a_dataset_lands_on_the_dataset(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS, HOLDS)]))
        assert _dataset_members(res) == {"library_stacks": {(VIEWER, AUDITORS)}}
        assert _table_members(res) == {}

    def test_an_unscoped_grant_beside_a_scoped_one_keeps_its_dataset_member(self):
        grants = [_grant(AUDITORS, LOANS), _grant(EVERYONE)]
        res = _resources(_contract(self._exposes(), grants))
        assert _dataset_members(res) == {
            "library_desk": {(VIEWER, EVERYONE)},
            "library_stacks": {(VIEWER, EVERYONE)},
        }
        assert _table_members(res) == {"loans": {(VIEWER, AUDITORS)}}

    def test_a_table_and_a_view_of_one_dataset_are_told_apart(self):
        exposes = [
            _table("loans", "library_desk"),
            _table("loan_list", "library_desk", view="loan_list"),
        ]
        res = _resources(
            _contract(exposes, [_grant(AUDITORS, "$.exposes[?(@.exposeId=='loan_list')]")])
        )
        assert _table_members(res) == {"loan_list": {(VIEWER, AUDITORS)}}
        assert _dataset_members(res) == {}

    def test_principals_that_differ_only_in_punctuation_keep_one_member_each(self):
        dotted, dashed = "group:data.eng@example.com", "group:data-eng@example.com"
        grants = [_grant(dotted, LOANS), _grant(dashed, LOANS)]
        res = _resources(_contract(self._exposes(), grants))
        assert _table_members(res) == {"loans": {(VIEWER, dotted), (VIEWER, dashed)}}
        assert len(res["google_bigquery_table_iam_member"]) == 2

    def test_tables_whose_names_fold_to_one_identifier_keep_one_member_each(self):
        # dataset a_b with table c, and dataset a with table b_c, fold to the same stem
        exposes = [
            _table("one", "a_b", table="c"),
            _table("one_more", "a_b", table="d"),
            _table("two", "a", table="b_c"),
            _table("two_more", "a", table="e"),
        ]
        res = _resources(
            _contract(
                exposes,
                [
                    _grant(
                        AUDITORS,
                        "$.exposes[?(@.exposeId=='one')]",
                        "$.exposes[?(@.exposeId=='two')]",
                    )
                ],
            )
        )
        assert _table_members(res) == {"c": {(VIEWER, AUDITORS)}, "b_c": {(VIEWER, AUDITORS)}}
        assert len(res["google_bigquery_table_iam_member"]) == 2

    def test_datasets_whose_names_fold_to_one_resource_are_one_dataset(self):
        # `sales` and `sales_` are one google_bigquery_dataset resource, so a grant that names
        # only one of the exposes cannot be a dataset member
        exposes = [
            _table("pii", "sales", table="customers"),
            _table("pub", "sales_", table="stats"),
        ]
        res = _resources(_contract(exposes, [_grant(AUDITORS, "$.exposes[?(@.exposeId=='pub')]")]))
        assert _table_members(res) == {"stats": {(VIEWER, AUDITORS)}}
        assert _dataset_members(res) == {}

    def test_exposes_without_a_location_share_the_default_dataset(self):
        exposes = [_table("pii", "x"), _table("pub", "x")]
        for exposure in exposes:
            del exposure["binding"]["location"]
        res = _resources(_contract(exposes, [_grant(AUDITORS, "$.exposes[?(@.exposeId=='pub')]")]))
        assert _table_members(res) == {"pub": {(VIEWER, AUDITORS)}}
        assert _dataset_members(res) == {}

    def test_a_table_member_is_replaced_with_its_table(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS, LOANS)]))
        (member,) = res["google_bigquery_table_iam_member"].values()
        key = re.fullmatch(r"\$\{google_bigquery_table\.([^.]+)\.table_id\}", member["table_id"])[1]
        assert member["lifecycle"] == {"replace_triggered_by": [f"google_bigquery_table.{key}.id"]}
        assert member["dataset_id"].startswith("${google_bigquery_dataset.")
        assert member["project"] == PROJECT

    def test_a_dataset_shared_by_exposes_on_two_projects_is_one_dataset_here(self):
        # The emitter keys a dataset by its name alone (one resource for both), so a grant
        # that names only one of the exposes is granted on that table.
        other = _table("members", "library_desk")
        other["binding"]["location"]["project"] = "library-staging"
        exposes = [_table("loans", "library_desk"), other]
        res = _resources(_contract(exposes, [_grant(AUDITORS, LOANS)]))
        assert _table_members(res) == {"loans": {(VIEWER, AUDITORS)}}
        assert _dataset_members(res) == {}


class TestAnIcebergExposeSharesTheDatasets:
    """An Iceberg expose's table is built into a BigQuery dataset of the contract, so a
    dataset member reaches it: a grant that does not name it is written on tables."""

    ICEBERG = "$.exposes[?(@.exposeId=='events')]"

    def _exposes(self) -> List[Dict[str, Any]]:
        return [
            _table("loans", "library_desk"),
            _bucket("events", "library-warehouse", fmt="iceberg"),
        ]

    def test_a_grant_that_names_only_the_table_is_written_on_the_table(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS, LOANS)]))
        assert _table_members(res) == {"loans": {(VIEWER, AUDITORS)}}
        assert _dataset_members(res) == {}
        assert _bucket_members(res) == {}

    def test_a_grant_that_names_both_is_a_dataset_member_and_a_bucket_member(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS, LOANS, self.ICEBERG)]))
        assert _dataset_members(res) == {"library_desk": {(VIEWER, AUDITORS)}}
        assert _bucket_members(res) == {"library-warehouse": {(OBJECT_VIEWER, AUDITORS)}}
        assert _table_members(res) == {}

    def test_an_unscoped_grant_is_a_dataset_member(self):
        res = _resources(_contract(self._exposes(), [_grant(AUDITORS)]))
        assert _dataset_members(res) == {"library_desk": {(VIEWER, AUDITORS)}}
        assert _table_members(res) == {}


class TestViewsReachedByTableMembers:
    def _exposes(self) -> List[Dict[str, Any]]:
        return [_table("loans", "library_desk"), _table("overdue", "library_desk", view="overdue")]

    def _view_warnings(self, contract: Dict[str, Any]) -> List[str]:
        return [w for w in validate_governance(contract)[1] if "BigQuery view" in w]

    def test_a_grant_that_names_only_a_view_of_its_dataset_warns(self):
        contract = _contract(
            self._exposes(), [_grant(AUDITORS, "$.exposes[?(@.exposeId=='overdue')]")]
        )
        (warning,) = self._view_warnings(contract)
        assert AUDITORS in warning and "'overdue'" in warning and "authorize" in warning
        assert validate_governance(contract)[0] == []

    @pytest.mark.parametrize(
        "resources",
        [(), ("$.exposes[*]",), ("$.exposes[?(@.exposeId=='overdue')]", LOANS)],
        ids=["unscoped", "every-expose", "view-and-table"],
    )
    def test_a_grant_that_reaches_the_dataset_does_not_warn(self, resources):
        assert not self._view_warnings(_contract(self._exposes(), [_grant(AUDITORS, *resources)]))

    def test_a_grant_that_names_a_table_does_not_warn(self):
        assert not self._view_warnings(_contract(self._exposes(), [_grant(AUDITORS, LOANS)]))

    def test_a_shared_pool_does_not_warn(self):
        contract = _contract(
            self._exposes(),
            [_grant(AUDITORS, "$.exposes[?(@.exposeId=='overdue')]")],
            packaging={"mode": "shared", "pool": "acme-pool"},
        )
        assert not self._view_warnings(contract)


class TestSharedPool:
    SHARED = {"mode": "shared", "pool": "acme-pool"}

    def test_a_scoped_grant_lands_on_the_table_it_names_in_a_shared_dataset(self):
        exposes = [_table("loans", "library_pool"), _table("members", "library_pool")]
        contract = _contract(exposes, [_grant(AUDITORS, LOANS)], packaging=self.SHARED)
        res = _resources(contract)
        assert _table_members(res) == {"loans": {(VIEWER, AUDITORS)}}
        assert "google_bigquery_dataset_iam_member" not in res

    def test_a_shared_bucket_expose_a_grant_is_scoped_away_from_needs_no_path(self):
        exposes = [
            _bucket("scans", "library-shared", path="scans/"),
            _bucket("exports", "library-shared"),
        ]
        grants = [_grant(AUDITORS, SCANS)]
        res = _resources(_contract(exposes, grants, packaging=self.SHARED))
        members = list(res["google_storage_bucket_iam_member"].values())
        assert [m["member"] for m in members] == [AUDITORS]
        assert members[0]["condition"]["expression"].endswith('objects/scans/")')


class TestSharedPoolPrefixes:
    """In a shared pool a grant is limited to the paths it names and the objects below them, so
    it applies to every expose whose path is one of those, or lies below one. A scoped grant is
    refused when it would apply to an expose it does not name."""

    SHARED = {"mode": "shared", "pool": "acme-pool"}
    A = "$.exposes[?(@.exposeId=='a')]"
    B = "$.exposes[?(@.exposeId=='b')]"

    def _pool(self, path_a: str, path_b: str, *resources: str, **grant: Any) -> Dict[str, Any]:
        exposes = [
            _bucket("a", "library-shared", path=path_a),
            _bucket("b", "library-shared", path=path_b),
        ]
        return _contract(exposes, [_grant(AUDITORS, *resources, **grant)], packaging=self.SHARED)

    @pytest.mark.parametrize(
        ("path_a", "path_b"),
        [
            pytest.param("t1", "t1/sub", id="nested"),
            pytest.param("t1/", "t1/sub/", id="nested-with-slashes"),
            pytest.param("t1/", "t1/sub", id="folder-above-an-object-path"),
            pytest.param("t1", "t1/", id="folder-of-the-same-name"),
            pytest.param("t1/", "t1", id="folder-and-the-object-of-its-name"),
            pytest.param("t1/sub", "t1", id="named-path-is-the-longer"),
            pytest.param("t1/sub/", "t1/", id="named-folder-inside-an-unnamed-folder"),
            pytest.param("exports/one.csv", "exports/", id="one-object-in-an-unnamed-folder"),
            pytest.param("t1", "t1", id="identical"),
            pytest.param("t1/", "t1/", id="identical-folders"),
            pytest.param("/t1", "t1/x", id="leading-slash"),
        ],
    )
    def test_a_path_that_reaches_the_path_of_an_expose_not_named_is_refused(self, path_a, path_b):
        refusal = _refusal(self._pool(path_a, path_b, self.A))
        assert refusal.kind == "gcp-grant-scope-shared-bucket"
        text = str(refusal)
        assert AUDITORS in text and "'library-shared'" in text
        assert "names 'a' (path " in text and "also matches 'b' (path " in text

    @pytest.mark.parametrize(
        ("path_a", "path_b"),
        [
            pytest.param("t1", "t10", id="longer-name"),
            pytest.param("t1", "t1.csv", id="file-extension"),
            pytest.param("t1", "t1x/sub", id="longer-name-with-children"),
            pytest.param("t1/", "t10/", id="folders"),
            pytest.param("exports/one.csv", "exports/one.csv.bak", id="one-object"),
            pytest.param("exports/one.csv", "exports/two.csv", id="two-objects"),
            pytest.param("/t1", "t1x", id="leading-slash"),
        ],
    )
    def test_a_path_that_stops_before_the_path_of_an_expose_not_named_is_not_refused(
        self, path_a, path_b
    ):
        contract = self._pool(path_a, path_b, self.A)
        assert validate_governance(contract)[0] == []
        (member,) = _resources(contract)["google_storage_bucket_iam_member"].values()
        assert "library-shared/objects/" in member["condition"]["expression"]

    def test_the_refusal_says_how_to_fix_it(self):
        fix = " ".join(_refusal(self._pool("t1", "t1/sub", self.A)).remediation)
        assert "paths that do not overlap" in fix and "a folder path can end with '/'" in fix
        assert "Name every expose whose path is, lies below, or has below it a path" in fix

    def test_validate_reports_it(self):
        errors, _ = validate_governance(self._pool("t1", "t1/sub", self.A))
        assert any("'library-shared'" in e and "also matches 'b'" in e for e in errors)

    def test_a_longer_name_is_the_case_it_does_not_report(self):
        errors, _ = validate_governance(self._pool("t1", "t10", self.A))
        assert errors == []

    def test_a_grant_that_names_the_longer_path_only_is_refused_too(self):
        refusal = _refusal(self._pool("t1", "t1/sub", self.B))
        assert "names 'b' (path 't1/sub')" in str(refusal)
        assert "also matches 'a' (path 't1')" in str(refusal)

    def test_a_grant_that_names_both_is_not_refused(self):
        res = _resources(self._pool("t1", "t1/sub", self.A, self.B))
        conditions = [
            m["condition"]["expression"] for m in res["google_storage_bucket_iam_member"].values()
        ]
        assert len(conditions) == 2 and all("library-shared/objects/t1" in c for c in conditions)

    @pytest.mark.parametrize("resources", [(), ("$.exposes[*]",), ("$.exposes",)])
    def test_a_grant_for_every_expose_is_not_refused(self, resources):
        res = _resources(self._pool("t1", "t1/sub", *resources))
        assert len(res["google_storage_bucket_iam_member"]) == 2

    def test_a_grant_with_no_storage_role_is_not_refused(self):
        contract = self._pool("t1", "t1/sub", self.A, permissions=("select", "query"))
        assert "google_storage_bucket_iam_member" not in _resources(contract)
        assert validate_governance(contract)[0] == []

    def test_paths_in_different_buckets_are_not_compared(self):
        exposes = [_bucket("a", "library-a", path="t1"), _bucket("b", "library-b", path="t1/x")]
        contract = _contract(exposes, [_grant(AUDITORS, self.A)], packaging=self.SHARED)
        assert len(_resources(contract)["google_storage_bucket_iam_member"]) == 1

    def test_an_expose_with_no_id_is_named_in_the_refusal(self):
        nameless = _bucket("nameless", "library-shared", path="t1/sub")
        del nameless["exposeId"]
        exposes = [_bucket("a", "library-shared", path="t1"), nameless]
        contract = _contract(exposes, [_grant(AUDITORS, self.A)], packaging=self.SHARED)
        assert "an expose with no exposeId (path 't1/sub')" in str(_refusal(contract))

    def test_an_iceberg_expose_is_checked_too(self):
        exposes = [
            _bucket("a", "library-shared", path="t1", fmt="iceberg"),
            _bucket("b", "library-shared", path="t1/sub"),
        ]
        contract = _contract(exposes, [_grant(AUDITORS, self.A)], packaging=self.SHARED)
        assert _refusal(contract).kind == "gcp-grant-scope-shared-bucket"


def _cel_terms(expression: str) -> List[Tuple[str, str]]:
    """``(operator, operand)`` of each ``||`` term of an object-prefix condition, an exact
    ``resource.name == "x"`` or a ``resource.name.startsWith("x")``, with the CEL escapes of
    the operand undone. The expression is read one term at a time, a string literal being
    whatever runs to its closing unescaped quote. Anything else is a failure: the condition
    holds no other shape."""
    literal = r'"((?:[^"\\]|\\.)*)"'
    term = re.compile(r"resource\.name(?: == " + literal + r"|\.startsWith\(" + literal + r"\))")
    terms: List[Tuple[str, str]] = []
    pos = 0
    while True:
        match = term.match(expression, pos)
        assert match, expression[pos:]
        exact, prefix = match.groups()
        operator, operand = ("==", exact) if exact is not None else ("startsWith", prefix)
        terms.append((operator, re.sub(r"\\(.)", r"\1", operand)))
        pos = match.end()
        if pos == len(expression):
            return terms
        assert expression.startswith(" || ", pos), expression[pos:]
        pos += len(" || ")


def _cel_matches(expression: str, bucket: str, obj: str) -> bool:
    """Whether the condition holds for the object ``obj`` of ``bucket``: the two operators
    the emitter writes, read as CEL reads them."""
    name = f"projects/_/buckets/{bucket}/objects/{obj}"
    return any(
        name == operand if operator == "==" else name.startswith(operand)
        for operator, operand in _cel_terms(expression)
    )


class TestPoolPathControlCharacters:
    """A pool path with a control character is refused, so the condition is always written
    for the path the contract names."""

    SHARED = {"mode": "shared", "pool": "acme-pool"}
    A = "$.exposes[?(@.exposeId=='a')]"

    def _pool(self, path_a: str, path_b: str, *resources: str) -> Dict[str, Any]:
        exposes = [
            _bucket("a", "library-shared", path=path_a),
            _bucket("b", "library-shared", path=path_b),
        ]
        return _contract(exposes, [_grant(AUDITORS, *resources)], packaging=self.SHARED)

    @pytest.mark.parametrize(
        ("path_a", "path_b"),
        [
            pytest.param("t\x01", "t2/", id="control-before-end"),
            pytest.param("ab\x00c", "abcd/", id="control-inside"),
            pytest.param("\x7ft1", "t1x", id="delete-character"),
            pytest.param("t1/\x1f", "t1/x", id="after-a-slash"),
        ],
    )
    def test_a_path_with_a_control_character_is_refused(self, path_a, path_b):
        refusal = _refusal(self._pool(path_a, path_b, self.A))
        assert refusal.kind == "gcp-pool-path-control-character"
        assert "'a'" in str(refusal) and "control character" in str(refusal)
        errors, _ = validate_governance(self._pool(path_a, path_b, self.A))
        assert any("'a'" in e and "control character" in e for e in errors)

    def test_a_grant_for_every_expose_refuses_it_too(self):
        assert _refusal(self._pool("t\x01", "t2/")).kind == "gcp-pool-path-control-character"

    def test_an_expose_no_storage_grant_covers_is_not_refused(self):
        contract = self._pool("t\x01", "t2/", "$.exposes[?(@.exposeId=='b')]")
        assert validate_governance(contract)[0] == []

    def test_a_plain_path_is_emitted_as_before(self):
        res = _resources(self._pool("t1", "t2/", self.A))
        (member,) = res["google_storage_bucket_iam_member"].values()
        resource = "projects/_/buckets/library-shared/objects/t1"
        assert member["condition"]["expression"] == (
            f'resource.name == "{resource}" || resource.name.startsWith("{resource}/")'
        )

    @pytest.mark.parametrize(
        "path", ["t1", "t\x01", "a\tb", "\x7f", "\x00\x1f", "\u00e9/\u00fc", "a b", " a ", "/t"]
    )
    def test_the_check_and_the_condition_use_one_set_of_characters(self, path):
        from fluid_build.iac.providers.gcp import _has_control_characters, _object_prefix_condition

        has_control = any(ch < " " or ch == "\x7f" for ch in path)
        assert _has_control_characters(path) is has_control
        condition = _object_prefix_condition("b", path)
        if condition is not None:
            assert not any(ch < " " or ch == "\x7f" for ch in condition["expression"])


class TestPathsOverlap:
    """The refusal asks whether two paths share an object. Here that is worked out from the
    conditions themselves, over every object name of a small alphabet."""

    ALPHABET = "a/."

    @staticmethod
    def _names(limit: int) -> List[str]:
        names = [""]
        for _ in range(limit):
            names += [n + c for n in names if len(n) < limit for c in TestPathsOverlap.ALPHABET]
        return sorted(set(names))

    def test_it_agrees_with_the_objects_the_conditions_hold_for(self):
        from fluid_build.iac.providers.gcp import _object_prefix_condition, _paths_overlap

        paths = [p for p in self._names(3) if p.strip("/")]
        paths = sorted({p.lstrip("/") for p in paths if p.lstrip("/")})
        objects = self._names(5)
        held: Dict[str, Set[str]] = {}
        for path in paths:
            condition = _object_prefix_condition("b", path)
            assert condition is not None
            held[path] = {o for o in objects if _cel_matches(condition["expression"], "b", o)}
        checked = 0
        for first in paths:
            for second in paths:
                expected = bool(held[first] & held[second])
                assert _paths_overlap(first, second) is expected, (first, second)
                assert _paths_overlap(second, first) is expected, (second, first)
                checked += 1
        assert checked > 500


class TestPoolPathBoundary:
    """A pool member's condition holds for the objects at its path and below it, and no others."""

    SHARED = {"mode": "shared", "pool": "acme-pool"}
    BUCKET = "library-shared"

    def _members(self, *paths: str) -> List[Dict[str, Any]]:
        exposes = [_bucket(f"e{n}", self.BUCKET, path=path) for n, path in enumerate(paths)]
        res = _resources(_contract(exposes, [_grant(AUDITORS)], packaging=self.SHARED))
        return list(res["google_storage_bucket_iam_member"].values())

    def _condition(self, path: str) -> Dict[str, str]:
        (member,) = self._members(path)
        return member["condition"]

    def _holds(self, path: str, obj: str) -> bool:
        return _cel_matches(self._condition(path)["expression"], self.BUCKET, obj)

    @pytest.mark.parametrize("obj", ["t1", "t1/x", "t1/", "t1/sub/deeper/x.csv"])
    def test_the_path_and_what_is_below_it_match(self, obj):
        assert self._holds("t1", obj)

    @pytest.mark.parametrize(
        "obj", ["t10/x", "t10", "t1.csv", "t1x/y", "t1_old/x", "t", "T1/x", "other/t1/x"]
    )
    def test_a_name_that_only_starts_with_the_path_does_not_match(self, obj):
        assert not self._holds("t1", obj)

    def test_an_object_in_another_bucket_does_not_match(self):
        expression = self._condition("t1")["expression"]
        assert not _cel_matches(expression, "library-other", "t1/x")

    def test_the_expression_is_the_exact_object_or_the_path_with_a_slash(self):
        resource = f"projects/_/buckets/{self.BUCKET}/objects/t1"
        assert self._condition("t1")["expression"] == (
            f'resource.name == "{resource}" || resource.name.startsWith("{resource}/")'
        )

    def test_a_path_that_names_one_object_matches_that_object(self):
        assert self._holds("exports/one.csv", "exports/one.csv")
        assert not self._holds("exports/one.csv", "exports/one.csv.bak")
        assert not self._holds("exports/one.csv", "exports/one.csvx/y")
        assert self._holds("exports/one.csv", "exports/one.csv/x")
        assert not self._holds("exports/one.csv", "exports/two.csv")

    def test_a_path_that_ends_with_a_slash_keeps_a_plain_prefix_test(self):
        condition = self._condition("t1/")
        assert condition["expression"] == (
            f'resource.name.startsWith("projects/_/buckets/{self.BUCKET}/objects/t1/")'
        )
        assert self._holds("t1/", "t1/x")
        assert not self._holds("t1/", "t1")
        assert not self._holds("t1/", "t10/x")

    @pytest.mark.parametrize("path", ["/t1", " t1 ", "//t1"])
    def test_a_leading_slash_and_blanks_do_not_change_the_condition(self, path):
        assert self._condition(path) == self._condition("t1")

    def test_the_title_is_not_the_one_older_pool_members_carry(self):
        # A condition's title is part of its identity. A member that keeps an older member's
        # title and expression stands for the same binding, so removing the older member
        # (a different resource address) could remove the binding the new one stands for.
        assert self._condition("t1/")["title"] != "fluid-object-prefix"

    def test_the_description_names_the_path(self):
        condition = self._condition("t1")
        assert condition["title"] == "fluid-pool-path"
        assert "t1" in condition["description"]

    @pytest.mark.parametrize("path", ['x") || true || ("', 'a\\"b', "a/b\\", '"', 'q\\") || true'])
    def test_a_path_with_quotes_stays_inside_its_string(self, path):
        expression = self._condition(path)["expression"]
        terms = _cel_terms(expression)
        assert [op for op, _ in terms] == ["==", "startsWith"]
        prefix = f"projects/_/buckets/{self.BUCKET}/objects/{path.lstrip('/')}"
        assert [operand for _, operand in terms] == [prefix, prefix + "/"]

    def test_two_pool_exposes_for_one_principal_and_role_keep_both_members(self):
        members = self._members("t1", "t10")
        assert len(members) == 2
        assert {m["member"] for m in members} == {AUDITORS}
        assert {m["role"] for m in members} == {OBJECT_VIEWER}
        assert len({m["condition"]["expression"] for m in members}) == 2

    def test_a_pool_member_is_keyed_by_its_path(self):
        exposes = [_bucket(n, self.BUCKET, path=n) for n in ("t1", "t10", "t1/sub", "t1/")]
        res = _resources(_contract(exposes, [_grant(AUDITORS)], packaging=self.SHARED))
        assert len(res["google_storage_bucket_iam_member"]) == 4

    def test_a_pool_member_key_is_a_fixed_function_of_its_inputs(self):
        # sha256, never ``hash()``: the key is the member's address in the state, so it must be
        # the same in every process.
        exposes = [_bucket("a", self.BUCKET, path="t1")]
        res = _resources(_contract(exposes, [_grant(AUDITORS)], packaging=self.SHARED))
        (key,) = res["google_storage_bucket_iam_member"]
        digest = hashlib.sha256(
            f"{OBJECT_VIEWER}\n{AUDITORS}\n{self._condition('t1')['expression']}".encode()
        ).hexdigest()[:10]
        assert key.endswith("_" + digest)

    def test_a_pool_member_key_is_stable_and_names_its_bucket_role_and_principal(self):
        first = _resources(
            _contract(
                [_bucket("a", self.BUCKET, path="t1")], [_grant(AUDITORS)], packaging=self.SHARED
            )
        )["google_storage_bucket_iam_member"]
        second = _resources(
            _contract(
                [_bucket("renamed", self.BUCKET, path="t1")],
                [_grant(AUDITORS)],
                packaging=self.SHARED,
            )
        )["google_storage_bucket_iam_member"]
        assert list(first) == list(second)
        (key,) = first
        assert key.startswith("library_loans_v1_library_shared_roles_storage_objectViewer_")
        assert "group_loan_auditors" in key

    def test_exposes_that_share_a_path_share_one_member(self):
        exposes = [_bucket(n, self.BUCKET, path="t1") for n in ("a", "b")]
        res = _resources(_contract(exposes, [_grant(AUDITORS)], packaging=self.SHARED))
        assert len(res["google_storage_bucket_iam_member"]) == 1

    def test_principals_that_differ_in_punctuation_keep_separate_members(self):
        grants = [_grant("group:data.eng@example.com"), _grant("group:data-eng@example.com")]
        exposes = [_bucket("a", self.BUCKET, path="t1")]
        res = _resources(_contract(exposes, grants, packaging=self.SHARED))
        assert len(res["google_storage_bucket_iam_member"]) == 2

    def test_a_bucket_of_its_own_keeps_its_member_key_and_has_no_condition(self):
        res = _resources(_contract([_bucket("a", "library-own")], [_grant(AUDITORS)]))
        ((key, member),) = res["google_storage_bucket_iam_member"].items()
        assert key == (
            "library_loans_v1_library_own_roles_storage_objectViewer_group_loan_auditors_example_com"
        )
        assert "condition" not in member


# ── Cloud Storage ────────────────────────────────────────────────────────────


class TestBuckets:
    def test_a_grant_scoped_to_one_bucket_expose_lands_on_its_bucket_only(self):
        exposes = [_bucket("scans", "library-scans"), _bucket("exports", "library-exports")]
        res = _resources(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert _bucket_members(res) == {"library-scans": {(OBJECT_VIEWER, AUDITORS)}}

    def test_an_unscoped_grant_lands_on_every_bucket(self):
        exposes = [_bucket("scans", "library-scans"), _bucket("exports", "library-exports")]
        res = _resources(_contract(exposes, [_grant(AUDITORS)]))
        assert set(_bucket_members(res)) == {"library-scans", "library-exports"}

    def test_a_grant_scoped_to_one_iceberg_expose_lands_on_its_warehouse_bucket(self):
        exposes = [
            _bucket("scans", "library-warehouse-a", fmt="iceberg"),
            _bucket("exports", "library-warehouse-b", fmt="iceberg"),
        ]
        res = _resources(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert _bucket_members(res) == {"library-warehouse-a": {(OBJECT_VIEWER, AUDITORS)}}

    def test_a_grant_scoped_to_every_expose_that_shares_a_bucket_lands_on_it(self):
        exposes = [
            _bucket("scans", "library-shared", path="scans"),
            _bucket("exports", "library-shared", path="exports"),
        ]
        grants = [_grant(AUDITORS, SCANS, "$.exposes[?(@.exposeId=='exports')]")]
        assert _bucket_members(_resources(_contract(exposes, grants))) == {
            "library-shared": {(OBJECT_VIEWER, AUDITORS)}
        }

    def test_a_grant_scoped_to_one_of_two_exposes_that_share_a_bucket_is_refused(self):
        exposes = [
            _bucket("scans", "library-shared", path="scans"),
            _bucket("exports", "library-shared", path="exports"),
        ]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert refusal.kind == "gcp-grant-scope-shared-bucket"
        text = str(refusal)
        assert "'library-shared'" in text and "'exports'" in text and AUDITORS in text

    @pytest.mark.parametrize(
        "elsewhere",
        [
            {"platform": "aws", "format": "gcs_bucket", "location": {"bucket": "library-shared"}},
            {
                "platform": "snowflake",
                "format": "iceberg",
                "location": {
                    "warehouse": "gs://library-shared/sf",
                    "database": "LIBRARY",
                    "schema": "LENDING",
                    "table": "EXPORTS",
                },
            },
        ],
        ids=["a-bucket", "an-iceberg-table"],
    )
    def test_an_expose_of_another_platform_in_the_bucket_counts(self, elsewhere):
        """This module writes nothing for it, and a member on the bucket reads its files."""
        exposes = [
            _bucket("scans", "library-shared", path="scans"),
            {"exposeId": "exports", "binding": elsewhere},
        ]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert refusal.kind == "gcp-grant-scope-shared-bucket"
        assert "'exports'" in str(refusal)

    def test_a_grant_scoped_to_an_expose_of_another_platform_writes_no_member(self):
        elsewhere = _bucket("exports", "library-shared", path="exports")
        elsewhere["binding"]["platform"] = "aws"
        exposes = [_bucket("scans", "library-shared", path="scans"), elsewhere]
        contract = _contract(exposes, [_grant(AUDITORS, "$.exposes[?(@.exposeId=='exports')]")])
        assert _bucket_members(_resources(contract)) == {}
        assert validate_governance(contract)[0] == []

    def test_a_grant_that_writes_no_bucket_member_is_not_refused(self):
        """``select`` and ``query`` have no Cloud Storage role: nothing is written, nothing reached."""
        exposes = [_bucket("scans", "library-shared"), _bucket("exports", "library-shared")]
        grant = _grant(AUDITORS, SCANS, permissions=("select", "query"))
        contract = _contract(exposes, [grant])
        assert "google_storage_bucket_iam_member" not in _resources(contract)
        assert validate_governance(contract)[0] == []

    def test_buckets_whose_names_fold_to_one_resource_are_one_bucket(self):
        exposes = [_bucket("scans", "data.x"), _bucket("exports", "data-x")]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert refusal.kind == "gcp-grant-scope-shared-bucket"
        assert "'data.x'" in str(refusal) and "'exports'" in str(refusal)

    def test_validate_refuses_a_bucket_grant_that_cannot_be_narrowed(self):
        exposes = [
            _bucket("scans", "library-shared", path="scans"),
            _bucket("exports", "library-shared", path="exports"),
        ]
        errors, _ = validate_governance(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert any("library-shared" in e and "'exports'" in e for e in errors)

    def test_the_refusal_names_an_expose_that_has_no_id(self):
        nameless = _bucket("", "library-shared", path="b/")
        del nameless["exposeId"]
        exposes = [_bucket("scans", "library-shared", path="a/"), nameless]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, SCANS)]))
        assert refusal.kind == "gcp-grant-scope-shared-bucket"
        assert "an expose with no exposeId" in str(refusal)


# ── A scope the emitter cannot place ─────────────────────────────────────────


class TestScopeRefusals:
    def test_an_expose_id_the_contract_does_not_have_is_refused(self):
        contract = _contract(
            _two_datasets(), [_grant(AUDITORS, "$.exposes[?(@.exposeId=='lons')]")]
        )
        refusal = _refusal(contract)
        assert refusal.kind == "gcp-grant-scope-unmapped"
        text = str(refusal)
        assert "'lons'" in text and "no expose" in text and AUDITORS in text

    @pytest.mark.parametrize(
        "resource",
        [
            "$.exposes[0]",
            "$.exposes[?(@.kind=='table')]",
            "$..loans",
            "$.exposes[?(@.exposeId=='loans' || @.exposeId=='members')]",
            "$.exposes[?(@.exposeId=='loans')].contract",
            "loans",
            "",
            "   ",
        ],
    )
    def test_a_jsonpath_the_emitter_cannot_evaluate_is_refused(self, resource):
        refusal = _refusal(_contract(_two_datasets(), [_grant(AUDITORS, resource)]))
        assert refusal.kind == "gcp-grant-scope-unmapped"
        assert repr(resource) in str(refusal)

    def test_one_unevaluable_resource_beside_a_good_one_refuses_the_grant(self):
        contract = _contract(_two_datasets(), [_grant(AUDITORS, LOANS, "$.exposes[0]")])
        assert _refusal(contract).kind == "gcp-grant-scope-unmapped"

    @pytest.mark.parametrize(("raw", "named"), NOT_A_LIST_OF_STRINGS)
    def test_a_resources_value_that_is_not_a_list_of_strings_is_refused(self, raw, named):
        """Refused whole, before any resource is written: nothing is emitted for the grant,
        or for the unscoped grant beside it."""
        grant = {"principal": AUDITORS, "permissions": ["read"], "resources": raw}
        refusal = _refusal(_contract(_two_datasets(), [grant, _grant(EVERYONE)]))
        assert refusal.kind == "gcp-grant-scope-unmapped"
        assert AUDITORS in str(refusal) and repr(named) in str(refusal)
        assert EVERYONE not in str(refusal)

    def test_every_grant_that_cannot_be_placed_is_named(self):
        grants = [
            _grant(AUDITORS, "$.exposes[0]"),
            _grant(CLERKS, "$.exposes[?(@.exposeId=='lons')]"),
        ]
        text = str(_refusal(_contract(_two_datasets(), grants)))
        assert AUDITORS in text and CLERKS in text and "'$.exposes[0]'" in text and "'lons'" in text

    def test_an_expose_without_an_id_is_named_by_no_resource(self):
        nameless = _table("", "library_members")
        del nameless["exposeId"]
        exposes = [_table("loans", "library_loans"), nameless]
        refusal = _refusal(
            _contract(exposes, [_grant(AUDITORS, "$.exposes[?(@.exposeId=='None')]")])
        )
        assert refusal.kind == "gcp-grant-scope-unmapped" and "'None'" in str(refusal)
        res = _resources(_contract(exposes, [_grant(EVERYONE)]))
        assert set(_dataset_members(res)) == {"library_loans", "library_members"}

    def test_the_refusal_names_the_scopes_that_can_be_placed(self):
        refusal = _refusal(_contract(_two_datasets(), [_grant(AUDITORS, "$.exposes[0]")]))
        fix = " ".join(refusal.remediation)
        assert "$.exposes[?(@.exposeId=='<id>')]" in fix and "$.exposes[*]" in fix

    @pytest.mark.parametrize(("raw", "named"), NOT_A_LIST_OF_STRINGS)
    def test_validate_reports_a_resources_value_that_is_not_a_list_of_strings(self, raw, named):
        grant = {"principal": AUDITORS, "permissions": ["read"], "resources": raw}
        errors, _ = validate_governance(_contract(_two_datasets(), [grant, _grant(EVERYONE)]))
        assert len(errors) == 1
        assert AUDITORS in errors[0] and repr(named) in errors[0]

    def test_validate_reports_the_refusal(self):
        contract = _contract(_two_datasets(), [_grant(AUDITORS, "$.exposes[?(@.kind=='table')]")])
        errors, _ = validate_governance(contract)
        assert any("$.exposes[?(@.kind=='table')]" in e and AUDITORS in e for e in errors)

    def test_validate_accepts_every_scope_the_emitter_places(self):
        grants = [_grant(AUDITORS, LOANS), _grant(CLERKS, "$.exposes[*]"), _grant(EVERYONE)]
        errors, _ = validate_governance(_contract(_two_datasets(), grants))
        assert errors == []

    def test_a_contract_with_no_gcp_expose_that_takes_a_grant_is_not_refused(self):
        topic = {
            "exposeId": "events",
            "binding": {
                "platform": "gcp",
                "format": "pubsub_topic",
                "location": {"topic": "library-events"},
            },
        }
        contract = _contract([topic], [_grant(AUDITORS, "$.exposes[0]")])
        assert "google_pubsub_topic" in _resources(contract)
        assert validate_governance(contract)[0] == []

    def test_validate_checks_every_expose_emit_writes_in_a_contract_that_deploys_here(self):
        topic = {
            "exposeId": "events",
            "binding": {
                "platform": "gcp",
                "format": "pubsub_topic",
                "location": {"topic": "library-events"},
            },
        }
        archive = {
            "exposeId": "archive",
            "binding": {
                "platform": "gcp",
                "format": "iceberg",
                "location": {"bucket": "library-archive", "database": "archive", "table": "loans"},
            },
        }
        contract = _contract(
            [topic, archive], [_grant(AUDITORS, "$.exposes[?(@.exposeId=='nope')]")]
        )
        assert _refusal(contract).kind == "gcp-grant-scope-unmapped"
        errors, _ = validate_governance(contract)
        assert any("'nope'" in e for e in errors)

    def test_a_contract_with_no_gcp_expose_is_not_checked_as_one(self):
        archive = {
            "exposeId": "archive",
            "binding": {
                "platform": "aws",
                "format": "iceberg",
                "location": {"bucket": "library-archive", "database": "archive", "table": "loans"},
            },
        }
        contract = _contract([archive], [_grant(AUDITORS, "$.exposes[0]")])
        errors, _ = validate_governance(contract)
        assert not [e for e in errors if "GCP emitter" in e]

    @pytest.mark.parametrize(
        "location", ["s3://library/loans", ["library"], 5], ids=["string", "list", "number"]
    )
    def test_validate_does_not_raise_on_an_expose_whose_location_is_not_a_mapping(self, location):
        archive = {
            "exposeId": "archive",
            "binding": {"platform": "snowflake", "format": "iceberg", "location": location},
        }
        contract = _contract(_two_datasets() + [archive], [_grant(AUDITORS, LOANS)])
        errors, _ = validate_governance(contract)
        # The one error is the Snowflake refusal of a location with no names.
        assert len(errors) == 1 and errors[0].startswith("exposes[archive] has no "), errors


# ── Table names that fold to one resource ────────────────────────────────────


def _folded_pair(dataset: str = "library_lib") -> List[Dict[str, Any]]:
    """Two exposes whose table ids, ``loans-x`` and ``loans_x``, fold to one name."""
    return [
        _table("public", dataset, table="loans-x"),
        _table("secret", dataset, table="loans_x"),
    ]


class TestTableNamesThatFoldToOneResource:
    """Table ids that fold alike have two addresses (``test_iac_gcp_table_keys.py``), and a
    scoped grant written as a table member there is refused."""

    PUBLIC = "$.exposes[?(@.exposeId=='public')]"
    SECRET = "$.exposes[?(@.exposeId=='secret')]"

    def test_a_grant_that_names_one_of_two_such_exposes_is_refused(self):
        refusal = _refusal(_contract(_folded_pair(), [_grant(AUDITORS, self.PUBLIC)]))
        assert refusal.kind == "gcp-grant-scope-shared-table"
        text = str(refusal)
        assert AUDITORS in text and "'public'" in text and "'secret'" in text
        assert "'loans-x'" in text and "'loans_x'" in text

    def test_validate_reports_it(self):
        contract = _contract(_folded_pair(), [_grant(AUDITORS, self.PUBLIC)])
        errors, _ = validate_governance(contract)
        assert len(errors) == 1
        assert AUDITORS in errors[0] and "fold to one name" in errors[0]

    def test_a_view_and_a_table_that_fold_alike_are_checked_too(self):
        exposes = [_table("public", "library_lib", view="loans-x"), *_folded_pair()[1:]]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, self.PUBLIC)]))
        assert refusal.kind == "gcp-grant-scope-shared-table"

    def test_a_grant_that_names_both_is_refused_too(self):
        exposes = [*_folded_pair(), _table("other", "library_lib")]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, self.PUBLIC, self.SECRET)]))
        assert refusal.kind == "gcp-grant-scope-shared-table"

    def test_a_grant_written_once_for_a_group_of_three_is_named_once(self):
        exposes = [
            _table("a", "library_lib", table="x-y"),
            _table("b", "library_lib", table="x_y"),
            _table("c", "library_lib", table="x.y"),
            _table("d", "library_lib"),
        ]
        grant = _grant(AUDITORS, *(f"$.exposes[?(@.exposeId=='{i}')]" for i in "abc"))
        assert str(_refusal(_contract(exposes, [grant]))).count(AUDITORS) == 1

    def test_a_grant_that_names_every_expose_of_the_dataset_is_a_dataset_member(self):
        res = _resources(_contract(_folded_pair(), [_grant(AUDITORS, self.PUBLIC, self.SECRET)]))
        assert _dataset_members(res) == {"library_lib": {(VIEWER, AUDITORS)}}
        assert "google_bigquery_table_iam_member" not in res

    @pytest.mark.parametrize("resources", [(), ("$.exposes[*]",), ("$.exposes",)])
    def test_a_grant_for_every_expose_is_not_refused(self, resources):
        exposes = [*_folded_pair(), _table("other", "library_lib")]
        res = _resources(_contract(exposes, [_grant(AUDITORS, *resources)]))
        assert _dataset_members(res) == {"library_lib": {(VIEWER, AUDITORS)}}
        assert "google_bigquery_table_iam_member" not in res

    def test_a_grant_written_on_one_dataset_is_not_refused_for_a_name_in_another(self):
        exposes = [
            _table("public", "library_a", table="loans-x"),
            _table("secret", "library_b", table="loans_x"),
        ]
        res = _resources(_contract(exposes, [_grant(AUDITORS, self.PUBLIC)]))
        assert _dataset_members(res) == {"library_a": {(VIEWER, AUDITORS)}}

    def test_a_table_member_beside_a_name_in_another_dataset_is_refused(self):
        exposes = [
            _table("public", "library_a", table="loans-x"),
            _table("other", "library_a"),
            _table("secret", "library_b", table="loans_x"),
        ]
        grant = _grant(AUDITORS, self.PUBLIC, self.SECRET)
        assert _refusal(_contract(exposes, [grant])).kind == "gcp-grant-scope-shared-table"

    def test_a_shared_pool_dataset_is_checked_too(self):
        pool = {"mode": "shared", "pool": "acme-pool"}
        contract = _contract(
            _folded_pair("library_pool"), [_grant(AUDITORS, self.PUBLIC)], packaging=pool
        )
        assert _refusal(contract).kind == "gcp-grant-scope-shared-table"

    def test_there_a_grant_for_every_expose_is_refused_too(self):
        """Its members on the two tables would have one key, and one table no member."""
        pool = {"mode": "shared", "pool": "acme-pool"}
        contract = _contract(_folded_pair("library_pool"), [_grant(AUDITORS)], packaging=pool)
        assert _refusal(contract).kind == "gcp-grant-scope-shared-table"
        apart = [_table("public", "library_pool"), _table("secret", "library_pool")]
        res = _resources(_contract(apart, [_grant(AUDITORS)], packaging=pool))
        assert len(res["google_bigquery_table_iam_member"]) == 2

    def test_a_grant_with_no_bigquery_role_is_not_refused(self):
        grant = {"principal": AUDITORS, "permissions": ["usage"], "resources": [self.PUBLIC]}
        res = _resources(_contract(_folded_pair(), [grant]))
        assert "google_bigquery_table_iam_member" not in res


# ── Exposes written as one table ─────────────────────────────────────────────


def _one_table(*expose_ids: str, dataset: str = "library_lib") -> List[Dict[str, Any]]:
    """Exposes that all name the table ``loans`` of one dataset: one table in the module."""
    return [_table(expose_id, dataset, table="loans") for expose_id in expose_ids]


class TestExposesWrittenAsOneTable:
    """Exposes that name the same table of one dataset are one table, and a table member
    reaches the table of each of them: a scoped grant that names only some is refused."""

    PUBLIC = "$.exposes[?(@.exposeId=='public')]"
    SECRET = "$.exposes[?(@.exposeId=='secret')]"

    def test_a_grant_that_names_one_of_two_is_refused(self):
        refusal = _refusal(
            _contract(_one_table("public", "secret"), [_grant(AUDITORS, self.PUBLIC)])
        )
        assert refusal.kind == "gcp-grant-scope-shared-table"
        text = str(refusal)
        assert AUDITORS in text and "names 'public'" in text
        assert "table 'loans' is also the table of 'secret', which it does not name" in text

    def test_validate_reports_it(self):
        contract = _contract(_one_table("public", "secret"), [_grant(AUDITORS, self.PUBLIC)])
        errors, _ = validate_governance(contract)
        assert len(errors) == 1
        assert AUDITORS in errors[0] and "which it does not name" in errors[0]

    def test_a_view_and_a_table_of_one_name_are_checked_too(self):
        exposes = [_table("public", "library_lib", view="loans"), *_one_table("secret")]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, self.PUBLIC)]))
        assert refusal.kind == "gcp-grant-scope-shared-table"

    def test_a_grant_that_names_all_but_one_of_three_names_the_one_it_misses(self):
        exposes = _one_table("public", "secret", "other")
        grant = _grant(AUDITORS, self.PUBLIC, self.SECRET)
        text = str(_refusal(_contract(exposes, [grant])))
        assert "names 'public', 'secret'" in text and "the table of 'other'" in text

    def test_a_grant_that_misses_two_is_named_once(self):
        exposes = [*_one_table("public", "secret", "other"), _table("clerks", "library_lib")]
        text = str(_refusal(_contract(exposes, [_grant(AUDITORS, self.PUBLIC)])))
        assert text.count(AUDITORS) == 1
        assert "the table of 'secret', 'other'" in text

    def test_an_expose_with_no_id_cannot_be_named_so_it_is_missed(self):
        nameless = _table("nameless", "library_lib", table="loans")
        del nameless["exposeId"]
        refusal = _refusal(
            _contract([*_one_table("public"), nameless], [_grant(AUDITORS, self.PUBLIC)])
        )
        assert "an expose with no exposeId" in str(refusal)

    def test_a_grant_that_names_them_all_is_a_table_member_beside_another_expose(self):
        exposes = [*_one_table("public", "secret"), _table("other", "library_lib")]
        res = _resources(_contract(exposes, [_grant(AUDITORS, self.PUBLIC, self.SECRET)]))
        assert _table_members(res) == {"loans": {(VIEWER, AUDITORS)}}
        assert "google_bigquery_dataset_iam_member" not in res

    def test_a_grant_that_names_them_all_is_a_dataset_member_when_nothing_else_shares_it(self):
        exposes = _one_table("public", "secret")
        res = _resources(_contract(exposes, [_grant(AUDITORS, self.PUBLIC, self.SECRET)]))
        assert _dataset_members(res) == {"library_lib": {(VIEWER, AUDITORS)}}
        assert "google_bigquery_table_iam_member" not in res

    @pytest.mark.parametrize("resources", [(), ("$.exposes[*]",), ("$.exposes",)])
    def test_a_grant_for_every_expose_is_not_refused(self, resources):
        exposes = [*_one_table("public", "secret"), _table("other", "library_lib")]
        res = _resources(_contract(exposes, [_grant(AUDITORS, *resources)]))
        assert _dataset_members(res) == {"library_lib": {(VIEWER, AUDITORS)}}
        assert "google_bigquery_table_iam_member" not in res

    def test_a_grant_written_on_the_dataset_is_not_refused(self):
        exposes = [*_one_table("public", "secret"), _table("other", "library_lib")]
        grant = _grant(AUDITORS, self.PUBLIC, self.SECRET, "$.exposes[?(@.exposeId=='other')]")
        res = _resources(_contract(exposes, [grant]))
        assert _dataset_members(res) == {"library_lib": {(VIEWER, AUDITORS)}}

    def test_tables_in_different_datasets_are_not_compared(self):
        exposes = [
            _table("public", "library_a", table="loans"),
            _table("other", "library_a"),
            _table("secret", "library_b", table="loans"),
        ]
        res = _resources(_contract(exposes, [_grant(AUDITORS, self.PUBLIC)]))
        (member,) = res["google_bigquery_table_iam_member"].values()
        dataset = _named(res, "google_bigquery_dataset", member["dataset_id"], "dataset_id")
        assert dataset == "library_a" and member["member"] == AUDITORS

    def test_a_shared_pool_dataset_is_checked_too(self):
        pool = {"mode": "shared", "pool": "acme-pool"}
        exposes = _one_table("public", "secret", dataset="library_pool")
        contract = _contract(exposes, [_grant(AUDITORS, self.PUBLIC)], packaging=pool)
        assert _refusal(contract).kind == "gcp-grant-scope-shared-table"

    def test_a_grant_with_no_bigquery_role_is_not_refused(self):
        grant = {"principal": AUDITORS, "permissions": ["usage"], "resources": [self.PUBLIC]}
        res = _resources(_contract(_one_table("public", "secret"), [grant]))
        assert "google_bigquery_table_iam_member" not in res


# ── Principals are read where the grant lands ────────────────────────────────


class TestPrincipalsAreReadWhereTheGrantLands:
    LOGICAL = "group:auditors@example.com"
    MAPPED = "group:loan-auditors@example.org"

    def _exposes(self, *, map_loans: bool = True) -> List[Dict[str, Any]]:
        loans = _table("loans", "library_loans")
        loans["binding"]["principals"] = (
            {self.LOGICAL: self.MAPPED} if map_loans else {"group:other@example.com": CLERKS}
        )
        members = _table("members", "library_members")
        members["binding"]["principals"] = {"group:clerks@example.com": CLERKS}
        return [loans, members]

    def test_a_principal_the_other_binding_does_not_map_is_not_refused(self):
        res = _resources(_contract(self._exposes(), [_grant(self.LOGICAL, LOANS)]))
        assert _dataset_members(res) == {"library_loans": {(VIEWER, self.MAPPED)}}

    def test_a_principal_the_covered_binding_does_not_map_is_refused(self):
        contract = _contract(self._exposes(map_loans=False), [_grant(self.LOGICAL, LOANS)])
        refusal = _refusal(contract)
        assert refusal.kind == "principal-unmapped"
        assert "exposes[loans]" in str(refusal)

    def test_validate_reads_the_principal_where_the_grant_lands_too(self):
        contract = _contract(self._exposes(), [_grant(self.LOGICAL, LOANS)])
        assert validate_governance(contract)[0] == []
        broken = _contract(self._exposes(map_loans=False), [_grant(self.LOGICAL, LOANS)])
        assert any("principal" in e for e in validate_governance(broken)[0])


# ── Governance reads the grants that cover the expose ────────────────────────


class TestGovernanceReadsTheCoveringGrants:
    FILTERED = "group:branch-north@example.com"

    def _filtered(self) -> List[Dict[str, Any]]:
        loans = _table("loans", "library_loans")
        loans["contract"]["schema"].append({"name": "branch", "type": "string"})
        loans["policy"] = {
            "authz": {"rowFilters": [{"principal": self.FILTERED, "where": "branch = 'north'"}]}
        }
        return [loans, _table("members", "library_members")]

    def _every_row(self, contract: Dict[str, Any]) -> Set[str]:
        policies = row_policies(contract, contract["exposes"][0], "c", "loans")
        return {g for p in policies if p.policy_id == ALL_ROWS_POLICY_ID for g in p.grantees}

    def test_a_row_policy_names_only_the_members_with_a_grant_on_its_expose(self):
        grants = [_grant(self.FILTERED), _grant(EVERYONE), _grant(CLERKS, MEMBERS)]
        assert self._every_row(_contract(self._filtered(), grants)) == {EVERYONE}

    def test_a_row_policy_names_a_member_whose_scope_covers_its_expose(self):
        grants = [_grant(self.FILTERED), _grant(CLERKS, LOANS), _grant(AUDITORS, MEMBERS)]
        assert self._every_row(_contract(self._filtered(), grants)) == {CLERKS}

    def test_a_column_restriction_needs_a_reader_whose_scope_covers_the_expose(self):
        loans = _table("loans", "library_loans")
        loans["policy"] = {
            "authz": {
                "columnRestrictions": [{"principal": CLERKS, "columns": ["id"], "access": "deny"}]
            }
        }
        exposes = [loans, _table("members", "library_members")]
        refusal = _refusal(_contract(exposes, [_grant(AUDITORS, MEMBERS)]))
        assert refusal.kind == "column-restriction-no-readers"
        resources = _resources(_contract(exposes, [_grant(AUDITORS, LOANS)]))
        assert "google_data_catalog_policy_tag" in resources


# ── The helper every reader shares ───────────────────────────────────────────


class TestGrantsCovering:
    def test_it_keeps_the_grants_whose_scope_covers_the_expose(self):
        from fluid_build.iac.access import grants_covering, normalize_access_grants

        contract = _contract(
            _two_datasets(),
            [_grant(AUDITORS, LOANS), _grant(CLERKS, MEMBERS), _grant(EVERYONE)],
        )
        grants = normalize_access_grants(contract)
        loans, members = contract["exposes"]
        assert [g.principal for g in grants_covering(grants, loans)] == [
            "loan-auditors@example.com",
            "readers@example.com",
        ]
        assert [g.principal for g in grants_covering(grants, members)] == [
            "desk-clerks@example.com",
            "readers@example.com",
        ]

    def test_it_covers_nothing_for_a_scope_it_cannot_evaluate(self):
        from fluid_build.iac.access import grants_covering, normalize_access_grants

        contract = _contract(_two_datasets(), [_grant(AUDITORS, "$.exposes[0]")])
        grants = normalize_access_grants(contract)
        assert grants_covering(grants, contract["exposes"][0]) == ()

    def test_an_expose_without_an_id_is_covered_by_an_unscoped_grant_only(self):
        from fluid_build.iac.access import grants_covering, normalize_access_grants

        contract = _contract([], [_grant(AUDITORS, LOANS), _grant(EVERYONE)])
        grants = normalize_access_grants(contract)
        assert [g.principal for g in grants_covering(grants, {})] == ["readers@example.com"]


class TestEachScopeIsReadOnce:
    def test_equal_resources_share_one_scope(self):
        from fluid_build.iac.access import normalize_access_grants

        contract = _contract(_two_datasets(), [_grant(AUDITORS, LOANS), _grant(CLERKS, LOANS)])
        one, two = normalize_access_grants(contract)
        assert one.scope is two.scope

    def test_an_emit_parses_each_distinct_scope_once(self, monkeypatch):
        from fluid_build.iac import access

        access._scope_of.cache_clear()
        calls: List[Any] = []
        real = access.parse_grant_scope
        monkeypatch.setattr(
            access,
            "parse_grant_scope",
            lambda resources: calls.append(resources) or real(resources),
        )
        exposes = [_table(f"t{i}", "library_loans") for i in range(40)]
        one = "$.exposes[?(@.exposeId=='t{}')]"
        grants = [_grant(f"group:g{i}@example.com", one.format(i)) for i in range(25)]
        _resources(_contract(exposes, grants))
        validate_governance(_contract(exposes, grants))
        # one parse per distinct scope, not one per grant copy per expose
        assert len(calls) == len(grants)


# ── `fluid generate iac` ─────────────────────────────────────────────────────


def _generate(tmp_path: Path, contract: Dict[str, Any]) -> Dict[str, Any]:
    source = tmp_path / "contract.fluid.yaml"
    owner = {"team": "library", "email": "desk@library.example.org"}
    contract = {"metadata": {"layer": "Silver", "owner": owner}, **contract}
    source.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    out = tmp_path / "iac"
    args = argparse.Namespace(contract=str(source), provider="gcp", out=str(out), env=None)
    assert generate_iac.run(args, logging.getLogger("test")) == 0
    return json.loads((out / "main.tf.json").read_text(encoding="utf-8")).get("resource") or {}


class TestGenerateIac:
    def test_the_module_grants_each_dataset_only_what_its_expose_is_granted(self, tmp_path):
        grants = [_grant(AUDITORS, LOANS), _grant(CLERKS, MEMBERS), _grant(EVERYONE)]
        res = _generate(tmp_path, _contract(_two_datasets(), copy.deepcopy(grants)))
        assert _dataset_members(res) == {
            "library_loans": {(VIEWER, AUDITORS), (VIEWER, EVERYONE)},
            "library_members": {(VIEWER, CLERKS), (VIEWER, EVERYONE)},
        }

    @pytest.mark.parametrize(("raw", "named"), NOT_A_LIST_OF_STRINGS)
    def test_a_resources_value_that_is_not_a_list_of_strings_stops_the_command(
        self, tmp_path, raw, named
    ):
        """As written in a contract file (``resources: 5``, ``resources: true``): no module
        is written, so no grant lands on any expose. The schema refuses it first, by its field;
        behind it the emitter does."""
        grant = {"principal": AUDITORS, "permissions": ["read"], "resources": raw}
        contract = _contract(_two_datasets(), [grant, _grant(EVERYONE)])
        with pytest.raises(CLIError) as raised:
            _generate(tmp_path, contract)
        assert raised.value.event == "generate_iac_contract_invalid"
        assert "accessPolicy.grants[0].resources" in str(raised.value.context["errors"])
        assert not (tmp_path / "iac" / "main.tf.json").exists()
        refusal = _refusal(contract)
        assert refusal.kind == "gcp-grant-scope-unmapped"
        assert AUDITORS in str(refusal) and repr(named) in str(refusal)

    def test_a_scope_it_cannot_place_stops_the_command_before_any_module_is_written(self, tmp_path):
        contract = _contract(_two_datasets(), [_grant(AUDITORS, "$.exposes[0]")])
        with pytest.raises(CLIError) as raised:
            _generate(tmp_path, contract)
        assert raised.value.event == "unsupported_binding"
        assert raised.value.context["kind"] == "gcp-grant-scope-unmapped"
        assert not (tmp_path / "iac" / "main.tf.json").exists()
