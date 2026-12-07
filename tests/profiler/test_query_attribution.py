# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The block lists a consumer query under the sensitive columns it reads, filters on or groups by.

A query is matched by the columns it reads, never by a string or a key of its entry that happens
to equal a column name. A query whose reads are not known is listed with every sensitive column
the profile holds. The profile written passes the reader's own check each time.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler._stats import load_backend
from tests.profiler import _gym

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)
HELD = {"dues": frozenset({"amount", "club"})}


def _query(name: str, sql: str, **more: Any) -> Dict[str, Any]:
    return {"name": name, "sql": sql, "unit": {"table": "dues"}, **more}


def _request(columns: Dict[str, Any], queries: List[Dict[str, Any]], tier: str = "full"):
    built = {
        "_schemaURL": URL,
        "tables": {"dues": {"rowCount": True, "columns": columns}},
        "queries": queries,
        "tier": tier,
    }
    return load_backend().read_request(json.dumps(built), name="dues.yml")


def _listed(result) -> Dict[str, List[str]]:
    """The columns the block lists for each answered query, by the query's name."""
    names = [each["name"] for each in result.document.get("queries", [])]
    found: Dict[str, List[str]] = {}
    for entry in result.document["confidentiality"].get("sensitiveStatistics", []):
        parts = entry["at"].split("/")
        if parts[1] == "queries":
            found[names[int(parts[2])]] = [each["column"] for each in entry["columns"]]
    return found


REGION = {"region": {"domain": "category", "statistics": ["levelHistogram/1"]}}
HELD_COLUMNS = {
    **REGION,
    "amount": {"domain": "number", "metrics": ["sum"]},
    "club": {"domain": "category", "statistics": ["levelHistogram/1"]},
}
QUERIES = [
    _query("over_990", "SELECT region FROM dues WHERE amount > 990"),
    _query("club00", "SELECT region FROM dues WHERE club = 'club00'"),
    _query("north", "SELECT region FROM dues WHERE region = 'north'"),
    _query("by_club", "SELECT club FROM dues", groupBy="club"),
]


def test_a_query_is_listed_with_the_sensitive_columns_it_reads_filters_on_or_groups_by(tmp_path):
    result = _gym.profile(
        _gym.contract(), _gym.write(tmp_path), request=_request(HELD_COLUMNS, QUERIES)
    )
    assert _listed(result) == {
        "over_990": ["amount"],
        "club00": ["club"],
        "by_club": ["club"],
    }


@pytest.mark.parametrize("name", ["status", "k", "group"])
def test_a_sensitive_column_named_like_an_entry_key_lists_only_the_queries_that_read_it(
    tmp_path, name
):
    built = _gym.contract(amount=None, club=None)
    built["exposes"][0]["contract"]["schema"].append(
        {"name": name, "type": "enum('F', 'T')", "sensitivity": "confidential"}
    )
    data = [{**each, name: "FT"[n % 2]} for n, each in enumerate(_gym.rows())]
    source = _gym.write(tmp_path, data)
    columns = {**REGION, name: {"domain": "category", "statistics": ["levelHistogram/1"]}}
    reads = _query("reads_it", f"SELECT region FROM dues WHERE {name} = 'F'")
    plain = _query("plain", "SELECT region FROM dues WHERE region = 'north'")
    result = _gym.profile(built, source, request=_request(columns, [reads, plain]))
    assert _listed(result) == {"reads_it": [name]}


@pytest.mark.parametrize("name", ["status", "k", "group"])
def test_a_sensitive_column_the_profile_does_not_hold_is_listed_for_no_query(tmp_path, name):
    built = _gym.contract(amount=None, club=None)
    built["exposes"][0]["contract"]["schema"].append(
        {"name": name, "type": "enum('F', 'T')", "sensitivity": "confidential"}
    )
    data = [{**each, name: "FT"[n % 2]} for n, each in enumerate(_gym.rows())]
    plain = _query("plain", "SELECT region FROM dues WHERE region = 'north'")
    result = _gym.profile(built, _gym.write(tmp_path, data), request=_request(REGION, [plain]))
    assert result.document["queries"]
    assert _listed(result) == {}


def test_a_query_whose_reads_are_not_known_is_listed_with_every_sensitive_column_held():
    document = {
        "tables": {"dues": {"columns": {"amount": {}, "club": {}, "region": {}}}},
        "queries": [{"name": "q", "statistics": [{"definition": "levelHistogram/1"}]}],
    }
    (entry,) = conf.sensitive_statistics(document, HELD)
    assert [each["column"] for each in entry["columns"]] == ["amount", "club"]
    (entry,) = conf.sensitive_statistics(document, HELD, reads={})
    assert [each["column"] for each in entry["columns"]] == ["amount", "club"]
    (entry,) = conf.sensitive_statistics(document, HELD, reads={"q": [("dues", "club")]})
    assert [each["column"] for each in entry["columns"]] == ["club"]
    assert conf.sensitive_statistics(document, HELD, reads={"q": [("dues", "region")]}) == []
