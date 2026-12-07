# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A relationship statistic grouped by a column groups by a column of the parent table.

Members pay dues. Both tables hold a ``region`` column. A statistic of the relationship that is
grouped by ``region`` groups by the member's region, never by the region a payment holds, so only
the member's column is involved in it.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler._stats import (
    Request,
    RequestColumn,
    RequestEnd,
    RequestRelationship,
    RequestTable,
    load_backend,
)
from fluid_build.profiler.runner import ExposeSource, profile_exposes

pytestmark = pytest.mark.unit

FULL = conf.Release(("full",))
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)
REGIONS = ("north", "south", "west")
MEMBERS = 1400


def _contract(*, member_region: Optional[str] = None, due_region: Optional[str] = None):
    def region(level: Optional[str]) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"name": "region", "type": "enum('north', 'south', 'west')"}
        if level is not None:
            entry["sensitivity"] = level
        return entry

    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.members",
        "exposes": [
            {
                "exposeId": "members",
                "kind": "table",
                "contract": {
                    "schema": [{"name": "member_id", "type": "int", "required": True}]
                    + [region(member_region)]
                },
                "semantics": {
                    "entities": [{"name": "member", "type": "primary", "expr": "member_id"}]
                },
            },
            {
                "exposeId": "dues",
                "kind": "table",
                "contract": {
                    "schema": [
                        {"name": "due_id", "type": "int", "required": True},
                        {"name": "member_id", "type": "int"},
                        region(due_region),
                    ]
                },
                "semantics": {
                    "entities": [{"name": "due", "type": "primary", "expr": "due_id"}],
                    "relationships": [
                        {
                            "name": "paid_by",
                            "to": "members",
                            "fromColumns": ["member_id"],
                            "toColumns": ["member_id"],
                            "cardinality": "many_to_one",
                        }
                    ],
                },
            },
        ],
    }


def _write(directory: Path) -> Dict[str, str]:
    members = [{"member_id": n, "region": REGIONS[n % 3]} for n in range(MEMBERS)]
    owners = [
        member
        for member in range(MEMBERS)
        for _ in range((0, 1, 2, 3, 6, 12, 25)[(member // 3) % 7])
    ]
    dues = [
        {"due_id": n, "member_id": owner, "region": REGIONS[n % 3]}
        for n, owner in enumerate(owners)
    ]
    found = {}
    for name, rows in (("members", members), ("dues", dues)):
        path = directory / f"{name}.ndjson"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        found[name] = str(path)
    return found


def _request(*, due_region_asked: bool) -> Request:
    due_columns = [RequestColumn("member_id", "number", ())]
    if due_region_asked:
        due_columns.append(RequestColumn("region", "category", ()))
    return Request(
        contract_digest=None,
        fractional_bits=16,
        tables=(
            RequestTable(
                "members",
                False,
                (
                    RequestColumn("member_id", "number", ()),
                    RequestColumn("region", "category", ()),
                ),
            ),
            RequestTable("dues", False, tuple(due_columns)),
        ),
        relationships=(
            RequestRelationship(
                RequestEnd("members", ("member_id",)),
                RequestEnd("dues", ("member_id",)),
                ("marginalHistogram/1",),
                group_by=("region",),
                linked=(),
            ),
        ),
    )


def _profile(tmp_path, release, built, *, due_region_asked: bool):
    paths = _write(tmp_path)
    asked = _request(due_region_asked=due_region_asked)
    return profile_exposes(
        built,
        [ExposeSource(table.expose_id, paths[table.expose_id]) for table in asked.tables],
        backend=load_backend(),
        request=asked,
        release=release,
    )


def _relationship_entries(document: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        entry
        for entry in document["confidentiality"].get("sensitiveStatistics", [])
        if entry["at"].startswith("/relationships")
    ]


def _grouped_by_region(document: Dict[str, Any]) -> List[int]:
    return [
        position
        for position, statistic in enumerate(document["relationships"][0]["statistics"])
        if statistic.get("groupBy") == "region"
    ]


@pytest.mark.parametrize("due_region_asked", [True, False])
def test_a_full_profile_does_not_list_a_childs_column_of_the_parents_group_name(
    tmp_path, due_region_asked
):
    result = _profile(
        tmp_path, FULL, _contract(due_region="confidential"), due_region_asked=due_region_asked
    )
    assert _grouped_by_region(result.document)
    assert _relationship_entries(result.document) == []


def test_a_full_profile_lists_the_parents_column_a_statistic_groups_by(tmp_path):
    result = _profile(
        tmp_path, FULL, _contract(member_region="confidential"), due_region_asked=True
    )
    (grouped,) = _grouped_by_region(result.document)
    assert _relationship_entries(result.document) == [
        {
            "at": f"/relationships/0/statistics/{grouped}",
            "columns": [{"table": "members", "column": "region"}],
        }
    ]


@pytest.mark.parametrize("due_region_asked", [True, False])
def test_a_coarse_profile_keeps_a_statistic_grouped_by_a_parent_column_a_child_namesake_hides(
    tmp_path, due_region_asked
):
    result = _profile(
        tmp_path, COARSE, _contract(due_region="confidential"), due_region_asked=due_region_asked
    )
    assert _grouped_by_region(result.document)


def _document(by: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "tables": {"members": {"columns": {}}, "dues": {"columns": {}}},
        "relationships": [
            {
                "parent": {"table": "members", "columns": ["member_id"]},
                "child": {"table": "dues", "columns": ["member_id"]},
                "statistics": [{"definition": "marginalHistogram/1", **by}],
            }
        ],
    }


def test_check_coarse_refuses_a_relationship_statistic_grouped_by_a_sensitive_parent_column():
    sensitive = {"members": frozenset({"region"})}
    with pytest.raises(Exception, match="grouped by a sensitive column"):
        conf.check_coarse(
            copy.deepcopy(_document({"groupBy": "region"})), sensitive, conf.DEFAULT_COARSENING
        )


def test_check_coarse_accepts_a_relationship_statistic_when_only_the_child_namesake_is_sensitive():
    sensitive = {"dues": frozenset({"region"})}
    conf.check_coarse(
        copy.deepcopy(_document({"groupBy": "region"})), sensitive, conf.DEFAULT_COARSENING
    )
