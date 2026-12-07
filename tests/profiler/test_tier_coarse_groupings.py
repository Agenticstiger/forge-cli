# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A coarse profile forms no consumer query and no grouping over a sensitive column.

The records are a gym's dues (``tests/profiler/_gym.py``): ``amount`` and ``club`` are
confidential, ``region`` is not. A query that reads, filters on or groups by a sensitive column
would count the column at the rounding base, finer than the limits allow, so it is named under
Not measured with the coarse reason, ``--strict`` refuses it before any record is read, and a
finished document that holds one is refused.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler import grouped, sources
from fluid_build.profiler import request as asked_for
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ProfileError
from tests.profiler import _gym

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.request")

URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)
COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)
COLUMNS: Dict[str, Any] = {
    "amount": {"domain": "number", "metrics": ["sum"], "statistics": ["marginalHistogram/1"]},
    "club": {"domain": "category", "statistics": ["levelHistogram/1"]},
    "region": {"domain": "category", "statistics": ["levelHistogram/1"]},
}


@pytest.fixture
def no_reading(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a record was read")

    monkeypatch.setattr(sources, "read_columns", refuse)


def _request(sql: str, by: Optional[str] = None, **more: Any):
    query: Dict[str, Any] = {"name": "q", "sql": sql, "unit": {"table": "dues"}}
    if by is not None:
        query["groupBy"] = by
    built = {
        "_schemaURL": URL,
        "tables": {"dues": {"rowCount": True, "columns": json.loads(json.dumps(COLUMNS)), **more}},
        "queries": [query],
        "tier": "coarse",
    }
    return load_backend().read_request(json.dumps(built), name="dues.yml")


QUERIES = [
    pytest.param("SELECT region FROM dues WHERE amount > 990", None, id="threshold"),
    pytest.param("SELECT club FROM dues WHERE club = 'club00'", None, id="folded-level"),
    pytest.param("SELECT club FROM dues", "club", id="grouped-by-sensitive"),
    pytest.param("SELECT region, club FROM dues WHERE amount > 500", "club", id="grouped-filtered"),
]


@pytest.mark.parametrize(("sql", "by"), QUERIES)
def test_a_query_over_a_sensitive_column_is_named_and_not_formed(tmp_path, sql, by):
    result = _gym.profile(_gym.contract(), _gym.write(tmp_path), request=_request(sql, by))
    named = [why for what, why in result.not_measured if what.startswith("query")]
    assert named and asked_for.COARSE_FACT in named[0]
    assert not result.document.get("queries")


@pytest.mark.parametrize(("sql", "by"), QUERIES)
def test_strict_refuses_a_query_over_a_sensitive_column_before_reading(
    tmp_path, no_reading, sql, by
):
    with pytest.raises(ProfileError) as refused:
        _gym.profile(_gym.contract(), _gym.write(tmp_path), request=_request(sql, by), strict=True)
    assert refused.value.event == "profile_request_not_formed"


def test_a_query_that_names_no_sensitive_column_is_still_formed(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path),
        request=_request("SELECT region FROM dues WHERE region = 'north'"),
    )
    assert result.document["queries"]
    assert not [what for what, _ in result.not_measured if what.startswith("query")]


def test_a_finished_document_with_a_query_over_a_sensitive_column_is_refused():
    document = {
        "tables": {"dues": {"columns": {}}},
        "queries": [{"name": "q", "statistics": [{"definition": "levelHistogram/1"}]}],
    }
    held = {"dues": frozenset({"club"})}
    for reads in ({"q": [("dues", "club")]}, {}, None):
        with pytest.raises(conf.ConfidentialityError):
            conf.check_coarse(document, held, conf.DEFAULT_COARSENING, reads)
    conf.check_coarse(document, held, conf.DEFAULT_COARSENING, {"q": [("dues", "region")]})


# -- a statistic grouped by a sensitive column ---------------------------------------------------


def _grouped_by(document: Dict[str, Any], sensitive: Dict[str, set]) -> list:
    """Each ``(table, column)`` a statistic of *document* is grouped by that is sensitive."""
    found = []

    def walk(node: Any, table: Optional[str]) -> None:
        if isinstance(node, dict):
            if "definition" in node:
                by = node.get("groupBy")
                bins = node.get("groupByBins")
                link = node.get("groupByLink")
                named = [(table, by)] if isinstance(by, str) else []
                if isinstance(bins, dict):
                    named.append((table, bins.get("column")))
                if isinstance(link, dict):
                    named.append((link["parent"]["table"], link.get("column")))
                found.extend(
                    (t, c) for t, c in named if t is not None and c in sensitive.get(t, set())
                )
                return
            for key, value in node.items():
                walk(value, key if table is None and key in sensitive else table)
        elif isinstance(node, list):
            for each in node:
                walk(each, table)

    walk(document.get("tables", {}), None)
    for relationship in document.get("relationships", ()):
        walk(relationship.get("statistics", []), relationship["parent"]["table"])
    return found


def _clique_request(*columns: str):
    built = {
        "_schemaURL": URL,
        "tables": {
            "dues": {
                "rowCount": True,
                "columns": json.loads(json.dumps(COLUMNS)),
                "cliqueColumns": list(columns),
            }
        },
        "tier": "coarse",
    }
    return load_backend().read_request(json.dumps(built), name="dues.yml")


def test_a_coarse_profile_groups_no_statistic_by_a_sensitive_column_from_a_request(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path, _gym.rows(1207, skew=True)),
        request=_clique_request("region", "club", "amount"),
    )
    assert _grouped_by(result.document, {"dues": {"amount", "club"}}) == []
    named = dict(result.not_measured)
    for what in ("region grouped by club of dues", "region grouped by amount of dues"):
        assert named[what] == grouped.COARSE_GROUPED


def test_a_coarse_profile_groups_no_statistic_by_a_sensitive_column_from_the_contract(tmp_path):
    result = _gym.profile(
        _gym.contract(), _gym.write(tmp_path, _gym.rows(1207, skew=True)), release=COARSE
    )
    assert _grouped_by(result.document, {"dues": {"amount", "club"}}) == []
    left_out = [why for each in result.tables for _, why in each.uncovered]
    assert any(grouped.COARSE_GROUPED in why for why in left_out)


def test_a_statistic_of_a_sensitive_column_grouped_by_one_that_is_not_is_still_formed(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path, _gym.rows(1207)),
        request=_clique_request("amount", "region"),
    )
    grouped_amount = [
        each
        for each in result.document["tables"]["dues"]["columns"]["amount"]["statistics"]
        if each.get("groupBy") == "region"
    ]
    assert grouped_amount


def test_strict_refuses_a_grouping_by_a_sensitive_column_before_reading(tmp_path, no_reading):
    with pytest.raises(ProfileError) as refused:
        _gym.profile(
            _gym.contract(),
            _gym.write(tmp_path),
            request=_clique_request("region", "club"),
            strict=True,
        )
    assert refused.value.event == "profile_request_not_formed"
    assert grouped.COARSE_GROUPED in refused.value.context


def test_a_finished_document_with_a_statistic_grouped_by_a_sensitive_column_is_refused():
    held = {"dues": frozenset({"club", "amount"})}
    for key, value in (
        ("groupBy", "club"),
        ("groupByBins", {"column": "amount", "bins": ["0", "10"]}),
    ):
        document = {
            "tables": {
                "dues": {
                    "columns": {
                        "region": {
                            "statistics": [
                                {"definition": "levelHistogram/1", key: value, "groups": []}
                            ]
                        }
                    }
                }
            }
        }
        with pytest.raises(conf.ConfidentialityError):
            conf.check_coarse(document, held, conf.DEFAULT_COARSENING)


def test_the_block_of_the_contract_s_dimensions_forms_no_grouping_by_a_sensitive_column():
    block = {
        "columns": {},
        "properties": [
            {"property": "levelHistogram", "column": "club"},
            {"property": "levelHistogram", "column": "tier", "groupBy": "club"},
            {"property": "levelHistogram", "column": "club", "groupBy": "tier"},
        ],
    }
    changed = conf.coarsen_block(block, frozenset({"club"}), conf.DEFAULT_COARSENING, {})
    kept = [(each["column"], each.get("groupBy")) for each in changed["properties"]]
    assert kept == [("club", None), ("club", "tier")]


# -- a relationship grouped by a sensitive parent column -----------------------------------------


def _shop_profile(tmp_path, asked, sensitive=("region",), **options):
    import copy

    from fluid_build.profiler.runner import ExposeSource, profile_exposes
    from tests.profiler import _shop as shop

    built = copy.deepcopy(shop.CONTRACT)
    for expose in built["exposes"]:
        for column in expose["contract"]["schema"]:
            if column["name"] in sensitive and expose["exposeId"] == "customers":
                column["sensitivity"] = "confidential"
    paths = shop.write(tmp_path, {"customers": shop.customers(), "orders": shop.orders()})
    return profile_exposes(
        built,
        [ExposeSource(each.expose_id, paths[each.expose_id]) for each in asked.tables],
        backend=load_backend(),
        request=asked,
        release=COARSE,
        **options,
    )


def test_a_relationship_is_grouped_by_no_sensitive_parent_column(tmp_path):
    from tests.profiler import _shop as shop

    asked = shop.request(group_by=("region", "age"), linked=[("status", "region")])
    result = _shop_profile(tmp_path, asked, sensitive=("region",))
    assert _grouped_by(result.document, {"customers": {"region"}}) == []
    named = " | ".join(f"{what} {why}" for what, why in result.not_measured)
    assert named.count(grouped.COARSE_GROUPED) == 2
    assert "customers.region" in named
    (relationship,) = result.document["relationships"]
    assert any("groupBy" in each or "groupByBins" in each for each in relationship["statistics"])


def test_strict_refuses_a_relationship_grouped_by_a_sensitive_parent_column(tmp_path, no_reading):
    from tests.profiler import _shop as shop

    asked = shop.request(group_by=("region",))
    with pytest.raises(ProfileError) as refused:
        _shop_profile(tmp_path, asked, strict=True)
    assert refused.value.event == "profile_request_not_formed"
    assert grouped.COARSE_GROUPED in refused.value.context


# -- a statistic grouped through a link, and what names a column ---------------------------------


def _linked(column: str) -> Dict[str, Any]:
    link = {
        "parent": {"table": "clubs", "columns": ["id"]},
        "columns": ["club"],
        "column": column,
    }
    statistic = {"definition": "levelHistogram/1", "groupByLink": link, "groups": []}
    return {"tables": {"dues": {"columns": {"region": {"statistics": [statistic]}}}}}


def test_a_finished_document_with_a_link_grouping_by_a_sensitive_parent_column_is_refused():
    held = {"clubs": frozenset({"tier"}), "dues": frozenset({"amount"})}
    with pytest.raises(conf.ConfidentialityError):
        conf.check_coarse(_linked("tier"), held, conf.DEFAULT_COARSENING, {})
    conf.check_coarse(_linked("size"), held, conf.DEFAULT_COARSENING, {})
    # a child table that holds no sensitive column of its own is checked as well
    with pytest.raises(conf.ConfidentialityError):
        conf.check_coarse(
            _linked("tier"), {"clubs": frozenset({"tier"})}, conf.DEFAULT_COARSENING, {}
        )


def test_a_link_by_a_parent_column_that_only_shares_a_name_with_a_sensitive_column_passes():
    held = {"dues": frozenset({"tier"})}
    conf.check_coarse(_linked("tier"), held, conf.DEFAULT_COARSENING, {})


def test_a_calendar_and_a_date_pair_are_matched_on_their_columns_not_on_a_key_or_a_string():
    group = {"group": "status", "status": "F", "k": 12}
    statistic = {"definition": "levelHistogram/1", "groups": [group]}
    document: Dict[str, Any] = {
        "tables": {
            "dues": {
                "columns": {},
                "calendar": [{"column": "paid_on", "status": "status", "statistics": [statistic]}],
                "datePairs": [
                    {"start": "paid_on", "end": "due_on", "status": "status", "group": [statistic]}
                ],
            }
        }
    }
    held = {"dues": frozenset({"status"})}
    conf.check_coarse(document, held, conf.DEFAULT_COARSENING, {})
    for section, field in (("calendar", "column"), ("datePairs", "start"), ("datePairs", "end")):
        sensitive_document = json.loads(json.dumps(document))
        sensitive_document["tables"]["dues"][section][0][field] = "status"
        with pytest.raises(conf.ConfidentialityError):
            conf.check_coarse(sensitive_document, held, conf.DEFAULT_COARSENING, {})


def test_a_query_whose_only_sensitive_use_is_its_group_by_is_named_with_the_coarse_reason(tmp_path):
    result = _gym.profile(
        _gym.contract(),
        _gym.write(tmp_path),
        request=_request("SELECT region FROM dues", "club"),
    )
    (named,) = [why for what, why in result.not_measured if what.startswith("query")]
    assert asked_for.COARSE_FACT in named
    assert "dues.club" in named
    assert "is not a column" not in named
