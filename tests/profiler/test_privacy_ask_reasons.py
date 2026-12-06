# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An ask over a column the contract's privacy block withholds names the block's reason.

A consumer query, a rank pair, a pair of clique columns, a grouping of the parents and a linked
statistic each name the withheld column and why it is withheld, not that fluid profile does not
read it.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Dict

import pytest

from fluid_build.profiler import policy
from fluid_build.profiler._stats import RequestQuery, RequestRankCorrelation, load_backend
from tests.profiler import _shop as shop

pytest.importorskip("flux_stats.profile")


def _contract(*columns: str) -> Dict[str, Any]:
    built = copy.deepcopy(shop.CONTRACT)
    built["privacy"] = {
        "formalDpRequired": False,
        "sensitiveColumns": [
            {"expose": each.split(".")[0], "column": each.split(".")[1]} for each in columns
        ],
    }
    return built


def _not_measured(tmp_path, monkeypatch, asked, *columns: str) -> Dict[str, str]:
    monkeypatch.setattr(shop, "CONTRACT", _contract(*columns))
    result = shop.profile(tmp_path, asked, load_backend())
    return dict(result.not_measured)


def _query() -> Any:
    return replace(
        shop.request(relationship=False),
        queries=(RequestQuery("big", "SELECT * FROM orders WHERE quantity > 5", table="orders"),),
    )


#: Each ask over a withheld column: what is asked, the column the block lists, the words that pick
#: the ask out of Not measured, and the column its reason names.
_ASKS = {
    "query": (_query, "orders.quantity", "big", "orders.quantity"),
    "rank pair": (
        lambda: shop.request(
            rank=[RequestRankCorrelation("kendallTau/1", ("quantity", "amount"))],
            relationship=False,
        ),
        "orders.quantity",
        "kendallTau",
        "quantity",
    ),
    "clique pair": (
        lambda: shop.request(clique=("status", "quantity"), relationship=False),
        "orders.quantity",
        "grouped by",
        "quantity",
    ),
    "parent grouping": (
        lambda: shop.request(group_by=("region",)),
        "customers.region",
        "grouped by customers.region",
        "region",
    ),
    "linked statistic": (
        lambda: shop.request(linked=[("status", "region")]),
        "customers.region",
        "grouped by customers.region",
        "region",
    ),
}


@pytest.mark.parametrize("ask", sorted(_ASKS))
def test_an_ask_over_a_withheld_column_names_the_privacy_reason(tmp_path, monkeypatch, ask):
    request, listed, picked_by, named = _ASKS[ask]
    reasons = _not_measured(tmp_path, monkeypatch, request(), listed)
    found = [why for what, why in reasons.items() if picked_by in what]
    assert found, reasons
    assert named in found[0] and policy.SENSITIVE_REASON in found[0]


def test_a_query_refused_for_another_reason_keeps_the_check_s_reason(tmp_path, monkeypatch):
    """The view reads every column with ``*``; the query itself names no column there is."""
    asked = replace(
        shop.request(relationship=False),
        queries=(
            RequestQuery(
                "typo",
                "SELECT nosuch FROM orders",
                unit_sql="SELECT * FROM orders WHERE status = 'open'",
            ),
        ),
    )
    reasons = _not_measured(tmp_path, monkeypatch, asked, "orders.quantity")
    found = [why for what, why in reasons.items() if "typo" in what]
    assert found and policy.SENSITIVE_REASON not in found[0]
    assert found[0].startswith("the check refuses the query")
