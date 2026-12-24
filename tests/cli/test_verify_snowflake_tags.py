# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` reads back every tag apply sets on a Snowflake table, not only the
cost-attribution keys: the product's labels, classification and lineage as well."""

from __future__ import annotations

import copy
from typing import Any, Dict, List

import pytest

from fluid_build.providers.snowflake.util.metadata import extract_snowflake_tags

from .test_verify_snowflake_governance import CONTRACT, FakeSnowflake, _dims, _verify_exit

pytestmark = [pytest.mark.unit, pytest.mark.snowflake]


def _labelled() -> Dict[str, Any]:
    contract = copy.deepcopy(CONTRACT)
    contract["version"] = "1.4.0"
    contract["labels"] = {"cost-center": "cc-100"}
    contract["exposes"][0]["labels"] = {"retention-class": "long"}
    contract["exposes"][0]["policy"]["classification"] = "Internal"
    return contract


def _live(contract: Dict[str, Any], **override: Any) -> List[tuple]:
    tags = extract_snowflake_tags(contract, contract["exposes"][0])
    tags.update(override)
    return [(name, value, "TABLE") for name, value in tags.items() if value is not None]


def test_a_table_that_carries_every_tag_apply_sets_passes() -> None:
    contract = _labelled()
    dimension = _dims(FakeSnowflake(tags=_live(contract)), contract)["tags"]
    assert dimension["status"] == "pass"
    assert "FLUID_CLASSIFICATION" in extract_snowflake_tags(contract, contract["exposes"][0])


def test_a_governance_tag_the_table_lacks_fails_and_names_it() -> None:
    contract = _labelled()
    dimension = _dims(FakeSnowflake(tags=_live(contract, FLUID_CLASSIFICATION=None)), contract)[
        "tags"
    ]
    assert dimension["status"] == "fail"
    messages = [finding["message"] for finding in dimension["findings"]]
    assert any("FLUID_CLASSIFICATION" in message for message in messages)
    assert "attribution" not in dimension["message"]


def test_a_lineage_tag_with_another_value_fails_and_names_both() -> None:
    contract = _labelled()
    dimension = _dims(
        FakeSnowflake(tags=_live(contract, FLUID_CONTRACT_VERSION="0.1.0")), contract
    )["tags"]
    assert dimension["status"] == "fail"
    text = " ".join(finding["message"] for finding in dimension["findings"])
    assert "FLUID_CONTRACT_VERSION" in text and "0.1.0" in text and "1.4.0" in text


def test_a_tag_a_person_added_is_not_a_finding() -> None:
    contract = _labelled()
    tags = _live(contract) + [("TEAM_NOTE", "added by hand", "TABLE")]
    assert _dims(FakeSnowflake(tags=tags), contract)["tags"]["status"] == "pass"


def _only_labels(tmp_contract: bool = True) -> Dict[str, Any]:
    """A contract whose only declaration is a label: no grant, mask or row filter."""
    contract = copy.deepcopy(CONTRACT)
    contract.pop("accessPolicy")
    contract["exposes"][0]["policy"] = {}
    contract["exposes"][0]["binding"].pop("principals", None)
    contract["labels"] = {"cost-center": "cc-100"}
    return contract


def test_an_expose_that_declares_only_a_label_gets_a_tags_row() -> None:
    contract = _only_labels()
    dims = _dims(FakeSnowflake(tags=[]), contract)
    assert set(dims) == {"tags"}
    assert dims["tags"]["status"] == "fail"
    assert any("COST_CENTER" in f["message"] for f in dims["tags"]["findings"])
    assert _dims(FakeSnowflake(tags=_live(contract)), contract)["tags"]["status"] == "pass"


def test_missing_label_tags_fail_strict_and_not_a_plain_verify(tmp_path: Any) -> None:
    contract = _only_labels()
    assert _verify_exit(tmp_path, contract, FakeSnowflake(tags=[]), strict=True) == 1
    assert _verify_exit(tmp_path, contract, FakeSnowflake(tags=[]), strict=False) == 0
    live = FakeSnowflake(tags=_live(contract))
    assert _verify_exit(tmp_path, contract, live, strict=True) == 0


def test_a_product_that_declares_no_tag_gets_no_row_and_keeps_its_exit_code(tmp_path: Any) -> None:
    contract = _only_labels()
    contract.pop("labels")
    assert _dims(FakeSnowflake(tags=[]), contract) == {}
    assert _verify_exit(tmp_path, contract, FakeSnowflake(tags=[]), strict=True) == 0


def _certified() -> Dict[str, Any]:
    """A contract whose only declaration is the label ``certification: certified``."""
    contract = _only_labels()
    contract["labels"] = {"certification": "certified"}
    return contract


def test_a_table_missing_the_certification_tag_is_reported_with_the_fix() -> None:
    contract = _certified()
    dims = _dims(FakeSnowflake(tags=_live(contract, FLUID_CERTIFICATION=None)), contract)
    assert set(dims) == {"tags"}
    assert dims["tags"]["status"] == "fail"
    messages = [finding["message"] for finding in dims["tags"]["findings"]]
    assert any(
        "FLUID_CERTIFICATION is not on the table" in m and "'certified'" in m for m in messages
    )
    assert "fluid apply" in dims["tags"]["fix"]


def test_a_certification_tag_with_another_value_fails_and_names_both() -> None:
    contract = _certified()
    contract["exposes"][0]["lifecycle"] = {"state": "deprecated"}
    dims = _dims(FakeSnowflake(tags=_live(contract, FLUID_CERTIFICATION="certified")), contract)
    assert dims["tags"]["status"] == "fail"
    text = " ".join(finding["message"] for finding in dims["tags"]["findings"])
    assert "FLUID_CERTIFICATION" in text and "'certified'" in text and "'deprecated'" in text


def test_a_table_that_carries_the_certification_tag_passes() -> None:
    contract = _certified()
    assert _dims(FakeSnowflake(tags=_live(contract)), contract)["tags"]["status"] == "pass"


def test_a_deprecated_state_alone_is_read_back_too() -> None:
    contract = _only_labels()
    contract.pop("labels")
    contract["exposes"][0]["lifecycle"] = {"state": "deprecated"}
    dims = _dims(FakeSnowflake(tags=_live(contract, FLUID_CERTIFICATION=None)), contract)
    assert dims["tags"]["status"] == "fail"
    text = " ".join(finding["message"] for finding in dims["tags"]["findings"])
    assert "FLUID_CERTIFICATION is not on the table" in text and "'deprecated'" in text
    assert _dims(FakeSnowflake(tags=_live(contract)), contract)["tags"]["status"] == "pass"
