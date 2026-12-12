# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``kafka`` IaC plugin: a contract's topics (and their subjects) on a Kafka-API broker.

``kafka`` is a companion cloud: automatic resolution ignores it beside another cloud, so a
contract that applies through aws today (an MSK product) applies the same way, and
``--provider kafka`` selects the topic plane of any contract.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.cli._common import CLIError
from fluid_build.cli.generate_iac import _resolve_provider
from fluid_build.iac import get_iac_plugin, provider_match
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.module import build_module, required_providers_for

pytestmark = pytest.mark.unit

FIXTURE = Path(__file__).parents[1] / "fixtures" / "schema_registry" / "produced_protobuf_077.yaml"
COLUMNS = [
    {"name": "alarm_id", "type": "string", "required": True},
    {"name": "site_id", "type": "string", "required": True},
    {"name": "raised_at", "type": "timestamp", "required": True},
]
BROKERS = "kafka-1.example.net:9093,kafka-2.example.net:9093"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(__import__("os").environ):
        if name.startswith(("KAFKA_", "SCHEMA_REGISTRY_", "FLUID_KAFKA_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", BROKERS)


def _topic(
    name: str = "demo.alarms.v1",
    *,
    block: Optional[Dict[str, Any]] = None,
    registry: Optional[Dict[str, Any]] = None,
    host: Optional[str] = None,
    expose_id: str = "alarms_stream",
) -> Dict[str, Any]:
    properties: Dict[str, Any] = {}
    if block is not None:
        properties["topic"] = block
    if registry is not None:
        properties["registry"] = registry
    binding: Dict[str, Any] = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": name},
        "serialization": {"value": "json"},
    }
    if host:
        binding["location"]["host"] = host
    if properties:
        binding["properties"] = properties
    return {
        "exposeId": expose_id,
        "kind": "topic",
        "binding": binding,
        "contract": {"schema": copy.deepcopy(COLUMNS)},
    }


def _contract(*exposes: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.alarms",
        "name": "Alarms",
        "domain": "demo",
        "metadata": {"layer": "Bronze", "owner": {"team": "demo-team"}},
        "exposes": list(exposes),
    }
    contract.update(extra)
    return contract


def _table(platform: str = "aws") -> Dict[str, Any]:
    location = (
        {"bucket": "demo-lake", "path": "alarms/", "region": "eu-west-1"}
        if platform == "aws"
        else {"path": "runtime/out/alarms.parquet"}
    )
    return {
        "exposeId": "alarms_lake",
        "kind": "table",
        "binding": {"platform": platform, "format": "parquet", "location": location},
        "contract": {"schema": copy.deepcopy(COLUMNS)},
    }


BLOCK = {"partitions": 3, "cleanupPolicy": "delete"}
REGISTRY = {"kind": "confluent", "url": "https://registry.example.net"}


def _module(contract: Dict[str, Any]) -> Dict[str, Any]:
    plugin = get_iac_plugin("kafka")
    assert plugin is not None
    return json.loads(build_module(plugin, contract))


class TestRouting:
    """Adding a Kafka cloud must not move any contract that applies today."""

    def _msk(self) -> Dict[str, Any]:
        contract = yaml.safe_load(FIXTURE.read_text("utf-8"))
        contract["exposes"] = [
            e for e in contract["exposes"] if e["binding"]["platform"] != "confluent"
        ]
        return contract

    def test_the_msk_shape_still_resolves_to_aws(self) -> None:
        contract = self._msk()
        assert [e["binding"]["platform"] for e in contract["exposes"]] == ["aws", "kafka"]
        assert provider_match.detect_clouds(contract) == ["aws"]
        assert _resolve_provider(contract, "auto") == "aws"

    def test_the_msk_shape_still_emits_its_glue_subject_under_aws(self) -> None:
        plugin = get_iac_plugin("aws")
        assert plugin is not None
        resources = plugin.emit(self._msk())
        assert "aws_glue_schema" in resources and "kafka_topic" not in resources

    def test_the_explicit_pass_is_allowed_on_any_contract_that_declares_a_topic(self) -> None:
        assert _resolve_provider(self._msk(), "kafka") == "kafka"
        local = _contract(_table("local"), _topic(block=BLOCK))
        assert provider_match.detect_clouds(local) == ["local"]
        assert _resolve_provider(local, "kafka") == "kafka"

    def test_the_issue_contract_with_only_a_topic_resolves_to_kafka(self) -> None:
        contract = _contract(_topic(block=BLOCK))
        assert provider_match.detect_clouds(contract) == ["kafka"]
        assert _resolve_provider(contract, "auto") == "kafka"

    def test_a_kafka_only_contract_that_did_not_opt_in_keeps_the_apply_it_has(self) -> None:
        # A product that names topics to describe them (a Flink job or a connector creates
        # them) has no binding.properties.topic: nothing about its apply may change.
        contract = _contract(_topic())
        assert provider_match.detect_clouds(contract) == []
        assert provider_match.detect_cloud_declarations(contract)[0][0] == "kafka"
        assert _resolve_provider(contract, "kafka") == "kafka"  # still nameable

    def test_a_build_only_databricks_cloud_beside_a_topic_stays_the_contracts_cloud(self) -> None:
        build = {"engine": "dbt", "execution": {"runtime": {"platform": "databricks"}}}
        contract = _contract(_topic(), builds=[build])
        assert provider_match.detect_clouds(contract) == ["databricks"]

    def test_a_topic_beside_a_local_table_never_changes_the_choice(self) -> None:
        contract = _contract(_table("local"), _topic(block=BLOCK))
        assert provider_match.detect_clouds(contract) == ["local"]

    def test_a_contract_with_no_topic_cannot_ask_for_the_kafka_pass(self) -> None:
        with pytest.raises(CLIError) as exc:
            _resolve_provider(_contract(_table("aws")), "kafka")
        assert exc.value.event == "generate_iac_provider_mismatch"

    def test_kafka_is_a_companion_and_runs_through_opentofu(self) -> None:
        from fluid_build.iac.cutover import default_engine

        assert "kafka" in provider_match.COMPANION_CLOUDS
        assert default_engine("kafka") == "opentofu"

    def test_a_confluent_binding_beside_a_topic_stays_confluent(self) -> None:
        confluent = _topic("demo.other", expose_id="other_stream", registry=REGISTRY)
        confluent["binding"]["platform"] = "confluent"
        contract = _contract(_topic(block=BLOCK), confluent)
        assert provider_match.detect_clouds(contract) == ["confluent"]


class TestTheIssueContract:
    def test_one_topic_with_its_configs_and_one_subject(self) -> None:
        topic = _topic(block=BLOCK, registry=REGISTRY)
        topic["lifecycle"] = {"retention": "P7D", "expire": True}
        document = _module(_contract(topic))
        assert document["resource"]["kafka_topic"] == {
            "demo_alarms_demo_alarms_v1": {
                "name": "demo.alarms.v1",
                "partitions": 3,
                "replication_factor": -1,
                "config": {"cleanup.policy": "delete", "retention.ms": "604800000"},
                "lifecycle": {"ignore_changes": ["replication_factor"]},
            }
        }
        subjects = document["resource"]["confluent_schema"]
        assert [s["subject_name"] for s in subjects.values()] == ["demo.alarms.v1-value"]
        assert set(document["terraform"]["required_providers"]) == {"kafka", "confluent"}

    def test_a_topic_with_no_registry_needs_only_the_kafka_provider(self) -> None:
        contract = _contract(_topic(block=BLOCK))
        document = _module(contract)
        assert set(document["terraform"]["required_providers"]) == {"kafka"}
        assert "confluent_schema" not in document["resource"]
        plugin = get_iac_plugin("kafka")
        assert set(required_providers_for(plugin, contract)) == {"kafka"}

    def test_the_brokers_come_from_the_operators_environment(self) -> None:
        document = _module(_contract(_topic(block=BLOCK)))
        assert document["provider"] == {
            "kafka": {"bootstrap_servers": ["kafka-1.example.net:9093", "kafka-2.example.net:9093"]}
        }

    def test_the_module_holds_no_credential(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KAFKA_SASL_USERNAME", "svc-forge")
        monkeypatch.setenv("KAFKA_SASL_PASSWORD", "s3cr3t-value")  # pragma: allowlist secret
        text = build_module(get_iac_plugin("kafka"), _contract(_topic(block=BLOCK)))
        for needle in ("svc-forge", "s3cr3t-value", "sasl", "password"):
            assert needle not in text.lower()

    def test_a_rerun_is_byte_identical(self) -> None:
        contract = _contract(_topic(block=BLOCK, registry=REGISTRY))
        plugin = get_iac_plugin("kafka")
        assert build_module(plugin, contract) == build_module(plugin, contract)

    def test_credentials_reach_tofu_by_exact_name_only(self) -> None:
        plugin = get_iac_plugin("kafka")
        assert plugin.credential_env_prefixes == ()
        assert "KAFKA_SASL_PASSWORD" in plugin.credential_env_vars
        assert "KAFKA_SKIP_VERIFY" not in plugin.credential_env_vars
        assert "KAFKA_BOOTSTRAP_SERVERS" not in plugin.credential_env_vars


class TestTheBrokersOwnReplicationFactor:
    """A topic that names no replicationFactor, or -1, is created with the broker's default.

    The provider then reads the real count back and hides the difference from -1 only above 1,
    so on a broker whose default is 1 a module that kept saying -1 differed from the state on
    every plan, and applying that difference failed with "dropping too many replicas". The
    module leaves the count alone once the topic exists. A count the contract states is managed
    as before."""

    @staticmethod
    def _body(block: Dict[str, Any]) -> Dict[str, Any]:
        (body,) = _module(_contract(_topic(block=block)))["resource"]["kafka_topic"].values()
        return body

    @pytest.mark.parametrize(
        "block",
        [{"partitions": 3}, {"partitions": 3, "replicationFactor": -1}],
        ids=["omitted", "minus-one"],
    )
    def test_a_topic_that_names_no_count_leaves_it_to_the_broker(
        self, block: Dict[str, Any]
    ) -> None:
        body = self._body(block)

        assert body["replication_factor"] == -1
        assert body["lifecycle"] == {"ignore_changes": ["replication_factor"]}

    @pytest.mark.parametrize("factor", [1, 3])
    def test_a_count_the_contract_states_stays_managed(self, factor: int) -> None:
        body = self._body({"partitions": 3, "replicationFactor": factor})

        assert body["replication_factor"] == factor
        assert "lifecycle" not in body

    def test_the_other_settings_of_such_a_topic_stay_managed(self) -> None:
        body = self._body(
            {"partitions": 6, "cleanupPolicy": "compact", "config": {"min.insync.replicas": "2"}}
        )

        assert body["partitions"] == 6
        assert body["config"] == {"cleanup.policy": "compact", "min.insync.replicas": "2"}
        assert set(body["lifecycle"]["ignore_changes"]) == {"replication_factor"}


class TestRefusals:
    def _refused(self, contract: Dict[str, Any]) -> UnsupportedBindingError:
        with pytest.raises(UnsupportedBindingError) as exc:
            get_iac_plugin("kafka").emit(contract)
        return exc.value

    def test_a_topic_with_no_block_has_no_partition_count(self) -> None:
        error = self._refused(_contract(_topic()))
        assert error.kind == "kafka-topic-block-missing"
        assert "partition" in str(error) and error.remediation

    def test_a_topic_with_no_block_is_refused_for_the_block_and_not_for_its_name(self) -> None:
        """The name rules guard what forge creates, and it creates nothing for such a topic: the
        refusal is the one thing it lacks, whatever the topic is called."""
        found = get_iac_plugin("kafka").emit_refusals(
            _contract(_topic("{{ env.TOPIC_ENV }}.events"), _topic("a b", expose_id="other_stream"))
        )

        assert [e.kind for e in found] == ["kafka-topic-block-missing"] * 2

    @pytest.mark.parametrize(
        "name",
        [
            '${file("/etc/passwd")}',
            "%{ for x in [1] }a%{ endfor }",
            "{{ env.TOPIC_ENV }}.events",
            "a b",
        ],
    )
    def test_a_topic_with_no_block_never_reaches_the_module_whatever_it_is_called(
        self, name: str
    ) -> None:
        """The name rules guard the module against a template in a topic name, and they run for an
        expose that declares the block. One that does not never gets that far through this
        plugin: every way to its module (``emit``, ``emit_offline``) refuses it first. (A subject
        the confluent plugin names from a topic was never checked by these rules, and the module
        escapes template syntax in every name.)"""
        plugin = get_iac_plugin("kafka")
        contract = _contract(_topic(name))

        assert self._refused(contract).kind == "kafka-topic-block-missing"
        with pytest.raises(UnsupportedBindingError) as offline:
            plugin.emit_offline(contract)
        assert offline.value.kind == "kafka-topic-block-missing"

    def test_labels_do_not_stand_in_for_the_block(self) -> None:
        topic = _topic()
        topic["labels"] = {"partitions": "3", "retention": "P7D"}
        assert self._refused(_contract(topic)).kind == "kafka-topic-block-missing"

    def test_an_unset_broker_list_is_refused_by_name(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("KAFKA_BOOTSTRAP_SERVERS")
        error = self._refused(_contract(_topic(block=BLOCK)))
        assert error.kind == "kafka-bootstrap-unset"
        assert "KAFKA_BOOTSTRAP_SERVERS" in str(error)

    @pytest.mark.parametrize("value", ["not a host", "host:99999", "host:abc", "ho st:9092"])
    def test_an_unreadable_broker_entry_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", value)
        assert self._refused(_contract(_topic(block=BLOCK))).kind == "kafka-bootstrap-invalid"

    def test_a_contract_host_the_operator_did_not_name_is_refused(self) -> None:
        error = self._refused(_contract(_topic(block=BLOCK, host="evil.example.org:9093")))
        assert error.kind == "kafka-host-not-operator"
        assert "evil.example.org" not in str(error)  # a host from a contract is never quoted back

    def test_a_contract_host_the_operator_named_passes(self) -> None:
        for host in ("kafka-1.example.net:9093", "kafka-2.example.net", "KAFKA-1.example.net"):
            assert get_iac_plugin("kafka").emit(_contract(_topic(block=BLOCK, host=host)))

    @pytest.mark.parametrize(
        "broker", ["169.254.169.254:9092", "[fe80::1]:9092", "metadata.google.internal:80"]
    )
    def test_a_metadata_address_is_refused_even_when_listed(
        self, monkeypatch: pytest.MonkeyPatch, broker: str
    ) -> None:
        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", broker)
        assert self._refused(_contract(_topic(block=BLOCK))).kind == "kafka-metadata-address"

    def test_skipping_tls_verification_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KAFKA_SKIP_VERIFY", "true")
        assert self._refused(_contract(_topic(block=BLOCK))).kind == "kafka-skip-verify"

    @pytest.mark.parametrize("mechanism", ["aws-iam", "oauthbearer"])
    def test_a_mechanism_this_release_does_not_take_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, mechanism: str
    ) -> None:
        monkeypatch.setenv("KAFKA_SASL_MECHANISM", mechanism)
        assert self._refused(_contract(_topic(block=BLOCK))).kind == "kafka-sasl-mechanism"

    def test_a_password_without_tls_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KAFKA_SASL_PASSWORD", "x")  # pragma: allowlist secret
        monkeypatch.setenv("KAFKA_ENABLE_TLS", "false")
        assert self._refused(_contract(_topic(block=BLOCK))).kind == "kafka-plaintext-credentials"

    def test_a_password_without_tls_is_allowed_on_loopback_with_the_opt_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092")
        monkeypatch.setenv("KAFKA_SASL_PASSWORD", "x")  # pragma: allowlist secret
        monkeypatch.setenv("KAFKA_ENABLE_TLS", "false")
        assert self._refused(_contract(_topic(block=BLOCK))).kind == "kafka-plaintext-credentials"
        monkeypatch.setenv("FLUID_KAFKA_ALLOW_PLAINTEXT_LOOPBACK", "1")
        assert get_iac_plugin("kafka").emit(_contract(_topic(block=BLOCK)))

    def test_no_credential_without_tls_is_fine_for_a_local_broker(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092")
        monkeypatch.setenv("KAFKA_ENABLE_TLS", "false")
        assert get_iac_plugin("kafka").emit(_contract(_topic(block=BLOCK)))

    def test_emit_refusals_lists_them_without_raising(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("KAFKA_BOOTSTRAP_SERVERS")
        found = get_iac_plugin("kafka").emit_refusals(_contract(_topic()))
        assert [e.kind for e in found] == ["kafka-topic-block-missing", "kafka-bootstrap-unset"]
        assert "kafka-bootstrap-unset" in get_iac_plugin("kafka").environment_refusals

    def test_two_topics_that_fold_to_one_resource_are_refused(self) -> None:
        error = self._refused(
            _contract(
                _topic("a.b", block=BLOCK),
                _topic("a_b", block=BLOCK, expose_id="other_stream"),
            )
        )
        assert error.kind == "kafka-topic-invalid" and "punctuation" in str(error)


class TestTheRegistryMode:
    def _modes(self, contract: Dict[str, Any]) -> list:
        document = _module(contract)
        return [
            c["compatibility_level"]
            for c in document["resource"]["confluent_subject_config"].values()
        ]

    @pytest.mark.parametrize(
        "declared, mode",
        [
            ("backward_compatible", "BACKWARD_TRANSITIVE"),
            ("forward_compatible", "FORWARD_TRANSITIVE"),
            ("full_compatible", "FULL_TRANSITIVE"),
            ("breaking", "NONE"),
        ],
    )
    def test_schema_evolution_is_the_fallback_on_a_kafka_topic(
        self, declared: str, mode: str
    ) -> None:
        contract = _contract(
            _topic(block=BLOCK, registry=REGISTRY), schemaEvolution={"compatibility": declared}
        )
        assert self._modes(contract) == [mode]

    def test_the_registry_blocks_own_mode_wins(self) -> None:
        contract = _contract(
            _topic(block=BLOCK, registry={**REGISTRY, "compatibility": "FULL"}),
            schemaEvolution={"compatibility": "breaking"},
        )
        assert self._modes(contract) == ["FULL"]

    def test_the_default_is_unchanged_without_either(self) -> None:
        assert self._modes(_contract(_topic(block=BLOCK, registry=REGISTRY))) == [
            "BACKWARD_TRANSITIVE"
        ]

    def test_the_confluent_plugin_keeps_its_own_rule_whatever_schema_evolution_says(self) -> None:
        topic = _topic("demo.other", registry=REGISTRY, expose_id="other_stream")
        topic["binding"]["platform"] = "confluent"
        contract = _contract(topic, schemaEvolution={"compatibility": "breaking"})
        resources = get_iac_plugin("confluent").emit(contract)
        modes = [c["compatibility_level"] for c in resources["confluent_subject_config"].values()]
        assert modes == ["BACKWARD_TRANSITIVE"]

    def test_the_subject_is_left_to_the_confluent_plugin_when_the_contract_binds_it(self) -> None:
        confluent = _topic("demo.other", registry=REGISTRY, expose_id="other_stream")
        confluent["binding"]["platform"] = "confluent"
        contract = _contract(_topic(block=BLOCK, registry=REGISTRY), confluent)
        document = _module(contract)
        assert "confluent_schema" not in document["resource"]
        assert set(document["terraform"]["required_providers"]) == {"kafka"}


class TestTheNoticeOnAMixedContract:
    def _note(self, contract: Dict[str, Any], *, provider: Optional[str] = None) -> str:
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace

        from fluid_build.cli.apply import _note_unprovisioned_topics

        out = io.StringIO()
        with redirect_stdout(out):
            _note_unprovisioned_topics(
                contract, SimpleNamespace(provider=provider, contract="contract.fluid.yaml")
            )
        return out.getvalue()

    def test_a_table_beside_an_opted_in_topic_is_told_the_command(self) -> None:
        text = self._note(_contract(_table("aws"), _topic(block=BLOCK)))
        assert "demo.alarms.v1" in text
        assert "fluid apply contract.fluid.yaml --provider kafka" in text

    def test_the_kafka_pass_itself_says_nothing(self) -> None:
        contract = _contract(_table("aws"), _topic(block=BLOCK))
        assert self._note(contract, provider="kafka") == ""
        assert self._note(_contract(_topic(block=BLOCK))) == ""

    def test_a_contract_that_did_not_opt_in_hears_nothing_new(self) -> None:
        assert self._note(_contract(_table("aws"), _topic())) == ""


def test_another_provider_is_never_contradicted_by_a_topic() -> None:
    contract = _contract(_topic(block=BLOCK))
    provider_match.check_provider_matches_contract(contract, "local")  # no raise
    mixed = _contract(_table("aws"), _topic(block=BLOCK))
    provider_match.check_provider_matches_contract(mixed, "aws")
    with pytest.raises(provider_match.ProviderBindingMismatch):
        provider_match.check_provider_matches_contract(mixed, "gcp")


class TestTemplateKeys:
    """A mapping key is evaluated by OpenTofu as a string expression: it is escaped like a value."""

    def test_the_module_writer_escapes_a_template_in_a_key(self) -> None:
        from fluid_build.iac.module import _escape_tofu_literals

        escaped = _escape_tofu_literals({'${file("/x")}': "v", "%{if a}": "w", "plain.key": "p"})
        assert set(escaped) == {'$${file("/x")}', "%%{if a}", "plain.key"}

    def test_a_template_in_a_config_key_is_refused_before_a_module_is_written(self) -> None:
        topic = _topic(block={"partitions": 1, "config": {'${file("/x")}': "v"}})
        with pytest.raises(UnsupportedBindingError):
            get_iac_plugin("kafka").emit(_contract(topic))
