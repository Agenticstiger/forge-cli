# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``binding.properties`` on a Snowflake table: ``cluster_by`` emitted or refused early, and
``comment`` written as the table's description."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from fluid_build.iac import get_iac_plugin
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.governance_validation import validate_governance

pytestmark = [pytest.mark.unit, pytest.mark.provider]


def _contract(cluster_by: Any) -> Dict[str, Any]:
    return {
        "id": "silver.shelf.loans",
        "name": "Loans",
        "exposes": [
            {
                "exposeId": "loans",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "SHELF_DB", "schema": "LENDING", "table": "LOANS"},
                    "properties": {"cluster_by": cluster_by},
                },
                "contract": {
                    "schema": [
                        {"name": "LOAN_ID", "type": "integer"},
                        {"name": "BORROWED_ON", "type": "date"},
                    ]
                },
            }
        ],
    }


def test_the_table_body_carries_cluster_by_in_declared_order() -> None:
    resources = get_iac_plugin("snowflake").emit(_contract(["BORROWED_ON", "LOAN_ID"]))
    (table,) = resources["snowflake_table"].values()
    assert table["cluster_by"] == ["BORROWED_ON", "LOAN_ID"]


@pytest.mark.parametrize("bad", [["BORROWED ON"], ["LOAN_ID", "x;y"], {"a": 1}, 3.5])
def test_a_bad_cluster_by_is_refused_at_validate_and_at_emit(bad: Any) -> None:
    contract = _contract(bad)
    errors, _ = validate_governance(contract)
    assert any("binding.properties.cluster_by" in e for e in errors), errors
    with pytest.raises(UnsupportedBindingError, match="cluster_by"):
        get_iac_plugin("snowflake").emit(contract)


def _table_comment(properties: Dict[str, Any], description: Any = None) -> str:
    contract = _contract(None)
    contract["exposes"][0]["binding"]["properties"] = properties
    if description is not None:
        contract["metadata"] = {"description": description}
    resources = get_iac_plugin("snowflake").emit(contract)
    (table,) = resources["snowflake_table"].values()
    return _after_the_marker(table["comment"], contract)


def _after_the_marker(comment: str, contract: Dict[str, Any]) -> str:
    """The comment without its first paragraph, which names the product."""
    head, _, rest = comment.partition("\n\n")
    assert head == f"FLUID product: {contract['id']}"
    return rest


def test_the_comment_property_describes_the_table() -> None:
    comment = _table_comment({"comment": "Loans on the shelf"}, description="The library")
    assert comment.split("\n\n")[0] == "Loans on the shelf"


def test_without_the_property_the_product_description_stays() -> None:
    assert _table_comment({}, description="The library").startswith("The library")


def test_an_object_description_is_written_as_text() -> None:
    comment = _table_comment(
        {}, description={"purpose": "Track loans", "limitations": "Daily", "usage": "Desk"}
    )
    head = comment.split("\n\n")[0]
    assert head == "Purpose: Track loans\nUsage: Desk\nLimitations: Daily"
    assert "{'purpose'" not in comment


def test_an_empty_description_does_not_hide_the_next() -> None:
    comment = _table_comment({"comment": "  "}, description={"purpose": ""})
    assert not comment.startswith("Purpose")
    contract = _contract(None)
    contract["exposes"][0]["binding"]["properties"] = {"comment": "  "}
    contract["metadata"] = {"description": {"purpose": ""}}
    contract["description"] = "The library"
    (table,) = get_iac_plugin("snowflake").emit(contract)["snowflake_table"].values()
    assert _after_the_marker(table["comment"], contract).startswith("The library")


def test_extra_description_keys_are_written_in_one_order() -> None:
    first = _table_comment({"comment": {"zeta": "z", "purpose": "p", "alpha": "a"}})
    second = _table_comment({"comment": {"alpha": "a", "purpose": "p", "zeta": "z"}})
    assert first == second
    assert first.split("\n\n")[0] == "Purpose: p\nAlpha: a\nZeta: z"


def test_a_description_with_odd_keys_does_not_crash() -> None:
    assert _table_comment({"comment": {1: "x", None: "y"}}).split("\n\n")[0] == "1: x\nNone: y"
