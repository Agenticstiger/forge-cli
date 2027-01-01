# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid test`` and ``fluid contract-validation`` check the schema with the variables filled in.
A message about such a field quotes ``{{ env.NAME }}``, as ``fluid validate`` does."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli.contract_validation import ContractValidator, ValidationReport
from fluid_build.util.env_templates import (
    forget_filled_after,
    message_as_written,
    remember_filled,
    text_as_written,
)

VALUE = "made-up-value-77421"
PLACEHOLDER = "{{ env.LIBRARY_SETTING }}"
BEFORE_08 = ("0.7.6", "0.7.7")
VERSIONS = (*BEFORE_08, "0.8.0-preview.1")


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


def _report(contract: Dict[str, Any], folder: Path, **options: Any) -> ValidationReport:
    path = folder / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract), encoding="utf-8")
    return ContractValidator(path, check_data=False, **options).validate()


def _schema_messages(contract: Dict[str, Any], folder: Path) -> List[str]:
    issues = _report(contract, folder).issues
    return [i.message for i in issues if i.category == "schema" and i.severity == "error"]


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


PLATFORM = (("exposes", 0, "binding", "platform"), "Unknown provider '{}'")
LAYER = (("metadata", "layer"), "Layer '{}' not in standard set: ")
COLUMN_TYPE = (
    ("exposes", 0, "contract", "schema", 0, "type"),
    "Non-standard column type '{}' in loans",
)


# From FLUID 0.8 on a platform or a type it does not know stops the read of the contract
# (tests/test_open_names.py).
@pytest.mark.parametrize("value", [VALUE, "abc"])
@pytest.mark.parametrize(
    ("version", "place", "said"),
    [
        *((version, *PLATFORM) for version in BEFORE_08),
        *((version, *LAYER) for version in VERSIONS),
        *((version, *COLUMN_TYPE) for version in BEFORE_08),
    ],
)
def test_no_other_message_shows_the_value_of_a_name(
    tmp_path, monkeypatch, version, value, place, said
):
    monkeypatch.setenv("LIBRARY_SETTING", value)
    contract = _loans(version)
    node: Any = contract
    for key in place[:-1]:
        node = node[key]
    node[place[-1]] = PLACEHOLDER
    report = _report(contract, tmp_path)
    messages = [issue.message for issue in report.issues]
    assert any(m.startswith(said.format(PLACEHOLDER)) for m in messages), messages
    # A type is shown in capitals where the contract writes it itself.
    assert not [m for m in messages if value.lower() in m.lower()]
    assert value not in str(report.provider_name)


def test_a_known_platform_is_named_and_not_its_placeholder(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARY_SETTING", "local")
    contract = _loans("0.7.7")
    contract["exposes"][0]["binding"]["platform"] = PLACEHOLDER
    assert _report(contract, tmp_path).provider_name == "local"


def test_a_platform_only_a_build_names_is_quoted_as_written(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARY_SETTING", VALUE)
    contract = _loans("0.7.7")
    del contract["exposes"][0]["binding"]["platform"]
    contract["builds"][0]["execution"] = {"runtime": {"platform": PLACEHOLDER}}
    report = _report(contract, tmp_path)
    assert report.provider_name == PLACEHOLDER
    assert f"Unknown provider '{PLACEHOLDER}'" in [i.message for i in report.issues]


def test_a_provider_the_caller_names_is_shown_as_named(tmp_path, monkeypatch):
    monkeypatch.setenv("LIBRARY_SETTING", VALUE)
    contract = _loans("0.7.7")
    contract["exposes"][0]["binding"]["platform"] = PLACEHOLDER
    assert _report(contract, tmp_path, provider_name="elsewhere").provider_name == "elsewhere"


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

    def test_a_name_is_read_at_its_own_place_first(self):
        contract = self._filled("open")
        assert text_as_written("name", "open", contract) == "{{ env.TITLE }}"
        assert text_as_written("tags[1]", "open", contract) == "open"
        assert text_as_written("somewhere.else", "open", contract) == "{{ env.TITLE }}"
        assert text_as_written("name", "never filled in", contract) == "never filled in"
        assert text_as_written("name", None, contract) is None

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
