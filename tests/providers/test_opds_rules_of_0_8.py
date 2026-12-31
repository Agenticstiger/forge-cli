# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The quality targets of an OPDS document for the rules of FLUID 0.8.0, and every older
contract written as it was."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import pytest

from fluid_build.providers.opds.opds import OdpsProvider

pytestmark = pytest.mark.unit

NEW = "0.8.0-preview.1"
OLD = "0.7.6"

COLUMNS = [
    {"name": "id", "type": "integer"},
    {"name": "state", "type": "enum('new','old')"},
    {"name": "note", "type": "string"},
]


def _export(version: str, rules: List[Dict[str, Any]]) -> Tuple[List[Tuple[str, int]], Dict]:
    """``(dimension, objective)`` of each target, and why each rule was left out."""
    contract = {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "bronze.garden_people",
        "name": "Garden people",
        "metadata": {"owner": {"team": "garden"}},
        "exposes": [
            {
                "exposeId": "people",
                "kind": "table",
                "binding": {"platform": "local", "format": "parquet", "location": {"path": "p"}},
                "contract": {"schema": COLUMNS, "dq": {"rules": rules}},
            }
        ],
    }
    left_out: List[Dict[str, str]] = []
    provider = OdpsProvider(version="4.1")
    quality = provider._extract_data_quality_info(contract, left_out) or {}
    targets = [
        (d["dimension"], d["objective"])
        for block in quality.get("declarative", {}).values()
        for d in block["dimensions"]
    ]
    return targets, {entry["from"]: entry["why"] for entry in left_out}


def _rule(kind: str, selector: str, **more: Any) -> Dict[str, Any]:
    return {"id": "r", "type": kind, "selector": selector, "severity": "error", **more}


_AT = "/exposes/0/contract/dq/rules/0"


class TestTheRulesOfFluid080:
    def test_valid_values_without_a_threshold_asks_for_every_row(self) -> None:
        assert _export(NEW, [_rule("valid_values", "state")]) == ([("conformity", 100)], {})

    @pytest.mark.parametrize(
        "rule, why",
        [
            (_rule("accuracy", "id", threshold=0.99), "It is an accuracy rule"),
            (_rule("completeness", "id", window="P7D"), "It names a window ('P7D')"),
            (_rule("valid_values", "note"), "It has nothing to compare with: column 'note'"),
            (_rule("valid_values", "state,note"), "It has nothing to compare with: column 'note'"),
        ],
    )
    def test_a_rule_that_is_not_checked_is_left_out_with_why(
        self, rule: Dict[str, Any], why: str
    ) -> None:
        targets, left_out = _export(NEW, [rule])

        assert targets == []
        assert why in left_out[_AT]

    def test_a_share_is_written_as_before(self) -> None:
        rules = [_rule("completeness", "id", threshold=0.99), _rule("uniqueness", "id")]

        assert _export(NEW, rules) == ([("completeness", 99), ("uniqueness", 100)], {})

    def test_an_older_contract_is_written_as_it_was(self) -> None:
        rules = [
            _rule("valid_values", "state"),
            _rule("accuracy", "id", threshold=0.99),
            _rule("completeness", "id", window="P7D"),
        ]

        targets, left_out = _export(OLD, rules)

        assert targets == [("completeness", 100)]
        assert left_out == {
            _AT: "It states no threshold, and only completeness and uniqueness ask for all "
            "rows without one.",
            "/exposes/0/contract/dq/rules/1": "Its threshold is a limit on values, not a share "
            "of rows, and accuracy in the specification compares data with its source.",
            "/exposes/0/contract/dq/rules/2/window": "A quality target has no window.",
        }
