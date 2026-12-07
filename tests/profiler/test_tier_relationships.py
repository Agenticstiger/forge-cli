# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A tiered profile of two related tables: the dates and exposure a relationship holds.

The shop's customers sign up on one date and place orders on another. A coarse profile holds
the dates it releases of a sensitive column to its limits, and a distorted profile never pairs
two dates the masking rules did not move together.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from fluid_build.profiler import confidentiality as conf
from tests.profiler import test_date_pairs as shop

pytestmark = pytest.mark.unit

COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)


def _contract(sensitive=("signup", "left_on", "placed"), rule=True) -> Dict[str, Any]:
    built = shop._shop_contract(rule=rule)
    for expose in built["exposes"]:
        for column in expose["contract"]["schema"]:
            if column["name"] in sensitive:
                column["sensitivity"] = "confidential"
    return built


def _resolve(document: Dict[str, Any], at: str) -> Any:
    node: Any = document
    for step in at.split("/")[1:]:
        step = step.replace("~1", "/").replace("~0", "~")
        node = node[int(step)] if isinstance(node, list) else node[step]
    return node


def test_a_coarse_profile_forms_no_relationship_dates_over_a_sensitive_column(tmp_path):
    result = shop._profile_shop(tmp_path, _contract(), release=COARSE)
    named = [
        (pair.get("parent"), pair.get("child"))
        for relationship in result.document.get("relationships", ())
        for pair in relationship.get("dates", ())
    ]
    assert named == []


def test_a_coarse_profile_forms_no_exposure_over_a_sensitive_column(tmp_path):
    result = shop._profile_shop(tmp_path, _contract(), release=COARSE)
    for relationship in result.document.get("relationships", ()):
        assert "exposure" not in relationship


def test_the_relationship_dates_a_coarse_profile_leaves_out_are_named(tmp_path):
    result = shop._profile_shop(tmp_path, _contract(), release=COARSE)
    text = " | ".join(f"{what} {why}" for what, why in result.not_measured)
    assert "dates customers.signup to orders.placed" in text
    assert "sensitive column of a coarse profile" in text


def test_a_coarse_profile_keeps_the_dates_of_columns_that_are_not_sensitive(tmp_path):
    result = shop._profile_shop(tmp_path, _contract(sensitive=("order_count",)), release=COARSE)
    (relationship,) = result.document["relationships"]
    assert [(each["parent"], each["child"]) for each in relationship["dates"]] == [
        ("signup", "placed"),
        ("left_on", "placed"),
    ]


def test_check_coarse_refuses_a_relationship_date_over_a_sensitive_column():
    document = {
        "tables": {"customers": {"columns": {}}, "orders": {"columns": {}}},
        "relationships": [
            {
                "parent": {"table": "customers", "columns": ["customer_id"]},
                "child": {"table": "orders", "columns": ["customer_id"]},
                "dates": [{"parent": "signup", "child": "placed", "statistics": []}],
            }
        ],
    }
    sensitive = {"customers": frozenset({"signup"}), "orders": frozenset()}
    with pytest.raises(conf.ConfidentialityError) as raised:
        conf.check_coarse(document, sensitive, conf.DEFAULT_COARSENING)
    assert raised.value.event == "profile_coarse_limit_broken"
    assert "relationships[0].dates[0]" in str(raised.value)


def test_check_coarse_refuses_an_exposure_over_a_sensitive_column():
    document = {
        "tables": {"customers": {"columns": {}}, "orders": {"columns": {}}},
        "relationships": [
            {
                "parent": {"table": "customers", "columns": ["customer_id"]},
                "child": {"table": "orders", "columns": ["customer_id"]},
                "exposure": [{"start": "signup", "end": "left_on"}],
            }
        ],
    }
    sensitive = {"customers": frozenset({"left_on"}), "orders": frozenset()}
    with pytest.raises(conf.ConfidentialityError):
        conf.check_coarse(document, sensitive, conf.DEFAULT_COARSENING)


def test_sensitive_statistics_lists_relationship_dates_and_exposure_in_a_full_profile(tmp_path):
    result = shop._profile_shop(tmp_path, _contract(), release=conf.Release(("full",)))
    entries = result.document["confidentiality"]["sensitiveStatistics"]
    ats = [each["at"] for each in entries]
    assert ats == sorted(ats)
    dates_at = [at for at in ats if at.startswith("/relationships/0/dates/")]
    exposure_at = [at for at in ats if at.startswith("/relationships/0/exposure/")]
    assert dates_at and exposure_at
    for entry in entries:
        assert "definition" in _resolve(result.document, entry["at"])
    first = next(each for each in entries if each["at"] == "/relationships/0/dates/0/statistics/0")
    assert first["columns"] == [
        {"table": "customers", "column": "signup"},
        {"table": "orders", "column": "placed"},
    ]


def _definitions(node: Any, steps: List[Any]) -> List[str]:
    if isinstance(node, dict):
        if "definition" in node:
            return [conf.pointer(*steps)]
        return [at for key, value in node.items() for at in _definitions(value, [*steps, key])]
    if isinstance(node, list):
        return [at for i, value in enumerate(node) for at in _definitions(value, [*steps, i])]
    return []


def test_sensitive_statistics_lists_every_definition_that_involves_a_sensitive_column(tmp_path):
    result = shop._profile_shop(tmp_path, _contract(), release=conf.Release(("full",)))
    document = result.document
    listed = {each["at"] for each in document["confidentiality"]["sensitiveStatistics"]}
    rest = {key: value for key, value in document.items() if key != "confidentiality"}
    every = _definitions(rest, [])
    involving = [
        at
        for at in every
        if "/calendar/" in at
        or "/datePairs/" in at
        or "/relationships/0/dates/" in at
        or "/relationships/0/exposure/" in at
    ]
    assert involving
    assert set(involving) <= listed
    assert any("/calendar/" in at for at in listed)
    assert any("/datePairs/" in at for at in listed)


def test_a_coarse_profile_never_lists_two_sensitive_columns_in_one_entry(tmp_path):
    everything = ("signup", "left_on", "placed", "order_count", "status", "customer_id", "order_id")
    result = shop._profile_shop(tmp_path, _contract(sensitive=everything), release=COARSE)
    for entry in result.document["confidentiality"].get("sensitiveStatistics", ()):
        assert len(entry["columns"]) == 1
