# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``binding.properties.topic``: the typed settings of a Kafka topic expose.

A topic expose declares its columns, but not its partitions, replication or retention:
``labels`` that look like them are read by nothing. The block types them, and
``fluid validate`` checks it offline.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.iac.kafka_topics import (
    TopicSpec,
    is_kafka_topic,
    retention_ms,
    topic_config,
    topic_findings,
    topic_specs,
)
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

COLUMNS = [
    {"name": "alarm_id", "type": "string", "required": True},
    {"name": "site_id", "type": "string", "required": True},
]


def _topic(
    name: str = "demo.alarms.v1",
    block: Optional[Dict[str, Any]] = None,
    *,
    expose_id: str = "alarms_stream",
    lifecycle: Optional[Dict[str, Any]] = None,
    labels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    expose: Dict[str, Any] = {
        "exposeId": expose_id,
        "kind": "topic",
        "binding": {
            "platform": "kafka",
            "format": "kafka_topic",
            "location": {"topic": name},
            "serialization": {"value": "json"},
        },
        "contract": {"schema": copy.deepcopy(COLUMNS)},
    }
    if block is not None:
        expose["binding"]["properties"] = {"topic": block}
    if lifecycle:
        expose["lifecycle"] = lifecycle
    if labels:
        expose["labels"] = labels
    return expose


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.alarms",
        "name": "Alarms",
        "domain": "demo",
        "metadata": {"layer": "Bronze", "owner": {"team": "demo-team"}},
        "exposes": list(exposes),
    }


def _validate(contract: Dict[str, Any]):
    return FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)


BLOCK = {"partitions": 3, "cleanupPolicy": "delete"}


class TestTheSchema:
    def test_the_issue_block_is_valid(self) -> None:
        contract = _contract(
            _topic(
                block={**BLOCK, "replicationFactor": 3, "key": ["site_id"]},
                lifecycle={"retention": "P7D", "expire": True},
            )
        )
        result = _validate(contract)
        assert result.is_valid, result.errors

    @pytest.mark.parametrize(
        "block",
        [
            {},  # partitions is required
            {"partitions": 0},
            {"partitions": "3"},
            {"partitions": 3, "replicationFactor": 0},
            {"partitions": 3, "replicationFactor": -2},
            {"partitions": 3, "cleanupPolicy": "purge"},
            {"partitions": 3, "key": []},
            {"partitions": 3, "key": ["a", "a"]},
            {"partitions": 3, "config": {"min.insync.replicas": 2}},
            {"partitions": 3, "retention": "P7D"},
        ],
    )
    def test_a_malformed_block_is_refused(self, block: Dict[str, Any]) -> None:
        assert not _validate(_contract(_topic(block=block))).is_valid

    @pytest.mark.parametrize("factor", [-1, 1, 3])
    def test_replication_factor_is_minus_one_or_positive(self, factor: int) -> None:
        result = _validate(_contract(_topic(block={"partitions": 1, "replicationFactor": factor})))
        assert result.is_valid, result.errors


class TestTheRules:
    def _errors(self, *exposes: Dict[str, Any]) -> List[str]:
        return topic_findings(_contract(*exposes))[0]

    def test_a_clean_block_has_no_finding(self) -> None:
        assert topic_findings(_contract(_topic(block=BLOCK))) == ([], [], [])

    def test_a_typed_setting_in_config_is_refused_with_its_home(self) -> None:
        block = {
            "partitions": 3,
            "config": {"cleanup.policy": "compact", "retention.ms": "1", "partitions": "9"},
        }
        errors = self._errors(_topic(block=block))
        text = " ".join(errors)
        assert len(errors) == 3
        assert "binding.properties.topic.cleanupPolicy" in text
        assert "lifecycle.retention with lifecycle.expire: true" in text

    def test_a_key_column_that_is_not_in_the_schema_is_refused(self) -> None:
        errors = self._errors(_topic(block={"partitions": 1, "key": ["nope"]}))
        assert errors and "'nope' is not a column" in errors[0]

    @pytest.mark.parametrize("name", [".", "..", "a b", "a/b", "x" * 250, "tópic"])
    def test_a_name_outside_kafkas_grammar_is_refused(self, name: str) -> None:
        errors = self._errors(_topic(name=name, block=BLOCK))
        assert any("is not a Kafka topic name" in e for e in errors)

    def test_two_exposes_naming_one_topic_are_refused(self) -> None:
        errors = self._errors(_topic(block=BLOCK), _topic(block=BLOCK, expose_id="second_stream"))
        assert any("is also declared by exposes[0]" in e for e in errors)

    def test_names_that_differ_only_in_punctuation_are_refused(self) -> None:
        errors = self._errors(_topic("a.b", BLOCK), _topic("a_b", BLOCK, expose_id="other_stream"))
        assert any("differ only in punctuation" in e for e in errors)

    def test_an_unreadable_retention_is_refused(self) -> None:
        errors = self._errors(
            _topic(block=BLOCK, lifecycle={"retention": "7 days", "expire": True})
        )
        assert errors and "lifecycle.retention" in errors[0]

    def test_labels_that_look_like_settings_get_a_note_never_an_error(self) -> None:
        errors, warnings, notes = topic_findings(
            _contract(_topic(labels={"partitions": "3", "retention": "P7D", "team": "x"}))
        )
        assert errors == [] and warnings == []
        assert len(notes) == 1
        assert "labels are not read" in notes[0] and "partitions, retention" in notes[0]

    def test_a_topic_with_no_block_still_validates(self) -> None:
        result = _validate(_contract(_topic()))
        assert result.is_valid, result.errors

    def test_the_findings_reach_fluid_validate(self) -> None:
        result = _validate(_contract(_topic(block={"partitions": 1, "key": ["nope"]})))
        assert not result.is_valid
        message = next(e for e in result.errors if "'nope'" in e)
        assert result.issue_meta[message][0] == "contract_kafka_topic"
        assert result.issue_meta[message][1].startswith("/exposes/0")


#: What a topic expose with no block can be called without a finding, as ``(what it is, the
#: exposes as (exposeId, topic), what the same names get once the block is declared)``.
NO_BLOCK_NAMES = [
    (
        "two exposes on one topic",
        [("alarms", "demo.alarms.v1"), ("alarms_copy", "demo.alarms.v1")],
        "is also declared by exposes[0]",
    ),
    (
        "names that differ only in punctuation",
        [("alarms_a", "demo.alarms"), ("alarms_b", "demo_alarms")],
        "differ only in punctuation",
    ),
    (
        "a templated name",
        [("alarms", "{{ env.TOPIC_ENV }}.events")],
        "is not a Kafka topic name",
    ),
    ("a name with a space", [("alarms", "demo alarms")], "is not a Kafka topic name"),
    ("a name of 250 characters", [("alarms", "x" * 250)], "is not a Kafka topic name"),
]
_NAME_IDS = [what for what, _names, _refusal in NO_BLOCK_NAMES]
_NO_BLOCK_EXPOSES = [names for _what, names, _refusal in NO_BLOCK_NAMES]
_WITH_BLOCK_REFUSALS = [(names, refusal) for _what, names, refusal in NO_BLOCK_NAMES]


def _plain_topic(expose_id: str, name: str, version: str, block: Optional[Dict[str, Any]] = None):
    """A topic expose as a contract of schema ``version`` writes it: ``serialization`` is 0.7.6's."""
    expose = _topic(name, block, expose_id=expose_id)
    if version == "0.7.5":
        del expose["binding"]["serialization"]
    return expose


def _versioned(version: str, *exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {**_contract(*exposes), "fluidVersion": version}


@pytest.fixture
def validate_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture):
    """``fluid validate <contract> --offline --format json``, in-process: ``(exit code, report)``."""
    from fluid_build.cli import main
    from fluid_build.credentials.dotenv_store import DOTENV_SWITCH

    monkeypatch.delenv(DOTENV_SWITCH, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fluid").mkdir()  # a workspace boundary: the composition scan stops here

    def invoke(contract: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        capsys.readouterr()
        try:
            code = main(["validate", str(path), "--offline", "--format", "json"])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
        out = capsys.readouterr().out
        return code, json.loads(out[out.index("{") :])

    return invoke


class TestATopicWithNoBlock:
    """An expose with no ``binding.properties.topic`` names a topic to describe it: forge-cli
    creates nothing for it (``--provider kafka`` refuses it for the missing partition count), so
    the rules that guard what forge creates do not apply to it. A contract that validated before
    the block existed still does, and the same names on an expose that declares the block are
    refused as before."""

    @pytest.mark.parametrize("version", ["0.7.5", "0.7.6", "0.7.7"])
    @pytest.mark.parametrize("names", _NO_BLOCK_EXPOSES, ids=_NAME_IDS)
    def test_it_validates_whatever_it_is_called(
        self, names: List[Tuple[str, str]], version: str
    ) -> None:
        contract = _versioned(version, *[_plain_topic(i, n, version) for i, n in names])

        assert topic_findings(contract) == ([], [], [])
        result = _validate(contract)
        assert result.is_valid, result.errors
        assert not [m for m, meta in result.issue_meta.items() if meta[0] == "contract_kafka_topic"]

    @pytest.mark.parametrize("names, refusal", _WITH_BLOCK_REFUSALS, ids=_NAME_IDS)
    def test_the_same_names_are_refused_once_the_block_is_declared(
        self, names: List[Tuple[str, str]], refusal: str
    ) -> None:
        contract = _contract(*[_topic(n, BLOCK, expose_id=i) for i, n in names])

        errors = topic_findings(contract)[0]
        assert any(refusal in e for e in errors), errors
        result = _validate(contract)
        assert not result.is_valid
        message = next(e for e in result.errors if refusal in e)
        assert result.issue_meta[message][0] == "contract_kafka_topic"

    @pytest.mark.parametrize("version", ["0.7.5", "0.7.7"])
    @pytest.mark.parametrize("names", _NO_BLOCK_EXPOSES, ids=_NAME_IDS)
    def test_fluid_validate_passes_it(
        self, validate_cli: Any, names: List[Tuple[str, str]], version: str
    ) -> None:
        code, report = validate_cli(
            _versioned(version, *[_plain_topic(i, n, version) for i, n in names])
        )

        assert code == 0 and report["valid"] is True
        # a clean report has no ``issues`` key at all
        assert [
            i for i in report.get("issues", []) if i["code"] == "ERR_CONTRACT_KAFKA_TOPIC"
        ] == []

    @pytest.mark.parametrize("names, refusal", _WITH_BLOCK_REFUSALS, ids=_NAME_IDS)
    def test_fluid_validate_refuses_the_same_names_with_the_block(
        self, validate_cli: Any, names: List[Tuple[str, str]], refusal: str
    ) -> None:
        code, report = validate_cli(_contract(*[_topic(n, BLOCK, expose_id=i) for i, n in names]))

        assert code != 0 and report["valid"] is False
        issues = [i for i in report["issues"] if i["code"] == "ERR_CONTRACT_KAFKA_TOPIC"]
        assert issues and any(refusal in i["message"] for i in issues)

    def test_an_expose_with_no_block_claims_no_name(self) -> None:
        """It only describes the topic an expose with the block creates: it neither collides
        with that one, wherever it stands, nor takes the name from a later one."""
        creates = _topic("demo.alarms", BLOCK, expose_id="creates")
        describes = _topic("demo.alarms", expose_id="describes")
        creates_again = _topic("demo.alarms", BLOCK, expose_id="creates_again")

        assert topic_findings(_contract(creates, describes)) == ([], [], [])
        assert topic_findings(_contract(describes, creates)) == ([], [], [])
        errors = topic_findings(_contract(creates, describes, creates_again))[0]
        assert len(errors) == 1
        assert errors[0].startswith("exposes[2].binding.location.topic")
        assert "is also declared by exposes[0]" in errors[0]

    def test_its_labels_still_get_their_note(self) -> None:
        errors, warnings, notes = topic_findings(
            _contract(_topic("a b", labels={"partitions": "3"}), _topic("a b", expose_id="again"))
        )

        assert errors == [] and warnings == []
        assert len(notes) == 1 and notes[0].startswith("exposes[0].labels partitions")


class TestTheConfigMap:
    def _spec(self, expose: Dict[str, Any]) -> TopicSpec:
        return next(topic_specs(_contract(expose)))

    def test_the_issues_topic_config(self) -> None:
        spec = self._spec(_topic(block=BLOCK, lifecycle={"retention": "P7D", "expire": True}))
        assert topic_config(spec) == {"cleanup.policy": "delete", "retention.ms": "604800000"}

    def test_retention_is_a_declaration_without_expire(self) -> None:
        expose = _topic(block=BLOCK, lifecycle={"retention": "P7D"})
        assert retention_ms(expose) is None
        assert "retention.ms" not in topic_config(self._spec(expose))
        expose = _topic(block=BLOCK, lifecycle={"retention": "P7D", "expire": False})
        assert retention_ms(expose) is None

    def test_free_settings_are_carried_as_strings(self) -> None:
        spec = self._spec(_topic(block={"partitions": 1, "config": {"min.insync.replicas": "2"}}))
        assert topic_config(spec) == {"min.insync.replicas": "2"}

    def test_only_kafka_topic_bindings_are_topics(self) -> None:
        confluent = _topic()
        confluent["binding"]["platform"] = "confluent"
        table = _topic()
        table["binding"]["format"] = "parquet"
        assert not is_kafka_topic(confluent["binding"])
        assert not is_kafka_topic(table["binding"])
        assert list(topic_specs(_contract(confluent, table))) == []


def test_a_topic_name_with_a_final_newline_is_not_a_kafka_topic_name() -> None:
    """``$`` matches before a final newline: ``demo.alarms\\n`` would have passed the grammar."""
    from fluid_build.iac.kafka_topics import topic_findings

    contract = {
        "exposes": [
            {
                "exposeId": "alarms",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "demo.alarms\n"},
                    "properties": {"topic": {"partitions": 3}},
                },
            }
        ]
    }
    errors, _warnings, _notes = topic_findings(contract)
    assert any("is not a Kafka topic name" in message for message in errors)


def _config_contract(key: str) -> dict:
    return {
        "exposes": [
            {
                "exposeId": "alarms",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "demo.alarms.v1"},
                    "properties": {"topic": {"partitions": 3, "config": {key: "x"}}},
                },
            }
        ]
    }


@pytest.mark.parametrize(
    "key",
    ['${file("/etc/passwd")}', "%{ for x in [1] }a%{ endfor }", "a b", "", "-lead", "a\n"],
)
def test_a_config_key_that_is_not_a_setting_name_is_refused(key: str) -> None:
    from fluid_build.iac.kafka_topics import topic_findings

    errors, _warnings, _notes = topic_findings(_config_contract(key))
    assert any("not a Kafka topic setting name" in message for message in errors)
    assert not any(key and key in message for message in errors)  # the key is not echoed


@pytest.mark.parametrize("key", ["min.insync.replicas", "message.timestamp.type", "x_y-z.1"])
def test_a_setting_name_is_accepted(key: str) -> None:
    from fluid_build.iac.kafka_topics import topic_findings

    errors, _warnings, _notes = topic_findings(_config_contract(key))
    assert errors == []
