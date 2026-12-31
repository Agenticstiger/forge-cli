# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` and ``fluid contract-validation`` check the schema with the variables filled in.
A message about such a field quotes ``{{ env.NAME }}``, as ``fluid validate`` does."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.contract_validation import ContractValidator
from fluid_build.util.env_templates import (
    forget_filled_after,
    message_as_written,
    remember_filled,
)

VALUE = "made-up-value-77421"
PLACEHOLDER = "{{ env.LIBRARY_SETTING }}"
VERSIONS = ("0.7.6", "0.7.7", "0.8.0-preview.1")


@pytest.fixture(autouse=True)
def _nothing_kept():
    with forget_filled_after():
        yield


def _loans(version: str) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "bronze.library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "productType": "SDP", "owner": {"team": "library"}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS loan_id"},
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/loans.csv"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
        ],
    }


def _schema_messages(contract: Dict[str, Any], folder: Path) -> List[str]:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    report = ContractValidator(path, check_data=False).validate()
    return [i.message for i in report.issues if i.category == "schema" and i.severity == "error"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "place",
    [("kind",), ("builds", 0, "pattern"), ("exposes", 0, "kind")],
    ids=lambda place: ".".join(map(str, place)),
)
def test_a_message_quotes_the_placeholder_and_not_the_value(tmp_path, monkeypatch, version, place):
    monkeypatch.setenv("LIBRARY_SETTING", VALUE)
    contract = _loans(version)
    node: Any = contract
    for key in place[:-1]:
        node = node[key]
    node[place[-1]] = VALUE
    literal = _schema_messages(contract, tmp_path)
    assert any(VALUE in message for message in literal), "the value is not refused there"

    node[place[-1]] = PLACEHOLDER
    filled_in = _schema_messages(contract, tmp_path)

    assert filled_in == [m.replace(VALUE, PLACEHOLDER) for m in literal]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_placeholder_whose_value_the_schema_takes_still_passes(tmp_path, monkeypatch, version):
    monkeypatch.setenv("LIBRARY_SETTING", "table")
    contract = _loans(version)
    contract["exposes"][0]["kind"] = PLACEHOLDER
    assert _schema_messages(contract, tmp_path) == []


def test_a_short_value_is_put_back_at_its_own_place(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARY_SETTING", "abc")
    contract = _loans("0.7.7")
    contract["builds"][0]["pattern"] = PLACEHOLDER
    (message,) = _schema_messages(contract, tmp_path)
    assert message.startswith(f"builds[0].pattern: '{PLACEHOLDER}' is not one of ")
    assert "'abc'" not in message


class TestMessageAsWritten:
    WRITTEN = {
        "id": "bronze.library.loans",
        "name": "{{ env.TITLE }}",
        "tags": ["{{ env.LIBRARY_SETTING }}", "open"],
        "builds": [{"id": "load", "source": {"url": "https://{{ env.LIBRARY_SETTING }}/loans"}}],
    }

    def _filled(self, title: str) -> Dict[str, Any]:
        rendered = {
            "id": "bronze.library.loans",
            "name": title,
            "tags": [VALUE, "open"],
            "builds": [{"id": "load", "source": {"url": f"https://{VALUE}/loans"}}],
        }
        remember_filled(self.WRITTEN, rendered)
        return rendered

    def test_a_short_value_elsewhere_is_a_word_like_any_other(self):
        contract = self._filled("string")
        said = "exposes[0].contract.schema[0].name: 5 is not of type 'string'"
        assert message_as_written(said, contract) == said

    def test_a_short_value_inside_the_quoted_object_is_put_back(self):
        contract = self._filled("abc")
        assert (
            message_as_written("name: 'abc' is too short", contract)
            == "name: '{{ env.TITLE }}' is too short"
        )

    def test_a_long_value_is_put_back_wherever_it_stands(self):
        contract = self._filled("abc")
        said = f"tags: ['{VALUE}', 'open'] has a problem, see https://{VALUE}/loans"
        assert message_as_written(said, contract) == (
            "tags: ['{{ env.LIBRARY_SETTING }}', 'open'] has a problem, "
            "see https://{{ env.LIBRARY_SETTING }}/loans"
        )

    def test_a_contract_without_a_placeholder_changes_no_message(self):
        contract = {"id": "bronze.library.members", "name": "Members"}
        remember_filled(contract, contract)
        assert message_as_written("name: 'Members' is wrong", contract) == (
            "name: 'Members' is wrong"
        )

    def test_the_placeholder_of_another_product_is_not_shown(self):
        self._filled("abc")
        other = {"id": "bronze.library.members", "name": VALUE}
        remember_filled(other, other)
        said = f"name: '{VALUE}' is wrong"
        assert message_as_written(said, other) == said
