# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` reports the tag refusals the Snowflake emitter raises, before apply."""

from __future__ import annotations

from typing import Any, Dict

from fluid_build.iac.governance_validation import validate_governance
from fluid_build.iac.providers.snowflake_tags import validate_snowflake_tags


def _contract(**extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.members",
        "name": "Gym Members",
        "version": "1.0.0",
        "labels": {"cost-center": "cc-100"},
        "exposes": [
            {
                "exposeId": "members",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "GYM_DB", "schema": "CLUB", "table": "MEMBERS"},
                },
                "contract": {"schema": [{"name": "MEMBER_ID", "type": "integer"}]},
            }
        ],
    }
    contract.update(extra)
    return contract


def test_a_contract_with_plain_labels_has_nothing_to_report() -> None:
    assert validate_snowflake_tags(_contract()) == ([], [])


def test_two_labels_that_meet_at_one_tag_name_are_an_error() -> None:
    errors, warnings = validate_snowflake_tags(
        _contract(labels={"cost-center": "a", "cost_center": "b"})
    )
    assert warnings == []
    assert len(errors) == 1
    assert "COST_CENTER" in errors[0]
    assert "Rename" in errors[0]


def test_a_label_that_meets_a_tag_forge_sets_is_an_error() -> None:
    errors, _warnings = validate_snowflake_tags(_contract(labels={"fluid-layer": "x"}))
    assert len(errors) == 1
    assert "FLUID_LAYER" in errors[0]


def test_a_value_over_256_characters_is_an_error() -> None:
    errors, _warnings = validate_snowflake_tags(_contract(labels={"cost-center": "x" * 257}))
    assert len(errors) == 1
    assert "256" in errors[0] and "COST_CENTER" in errors[0]
    assert validate_snowflake_tags(_contract(labels={"cost-center": "x" * 256})) == ([], [])


def test_more_than_50_tags_on_an_object_is_an_error() -> None:
    labels = {f"label-{i:02d}": "v" for i in range(60)}
    errors, _warnings = validate_snowflake_tags(_contract(labels=labels))
    assert len(errors) == 1
    assert "50" in errors[0]


def test_every_problem_is_reported_not_only_the_first() -> None:
    labels = {"cost-center": "x" * 300, "fluid-layer": "y"}
    errors, _warnings = validate_snowflake_tags(_contract(labels=labels))
    assert len(errors) == 2


def test_a_product_with_no_schema_of_its_own_is_not_refused() -> None:
    contract = _contract(
        labels={"cost-center": "x" * 300}, packaging={"mode": "shared", "pool": "gym-pool"}
    )
    assert validate_snowflake_tags(contract) == ([], [])


def test_validate_governance_carries_the_tag_errors() -> None:
    errors, _warnings = validate_governance(_contract(labels={"cost-center": "x" * 257}))
    assert any("COST_CENTER" in error for error in errors)
