# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` and ``fluid diff`` of a Kafka topic: its registry subject, read only.

No Kafka client is involved: the registry is read over REST (here a fake), and the broker is
never dialled, which the socket guard enforces.
"""

from __future__ import annotations

import copy
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _diff_live, _verify_kafka
from fluid_build.iac import get_iac_plugin
from fluid_build.schema_registry.clients import RegistryError, SubjectVersion

pytestmark = pytest.mark.unit

SUBJECT = "demo.alarms.v1-value"
URL = "http://127.0.0.1:8081"
COLUMNS: List[Dict[str, Any]] = [
    {"name": "alarm_id", "type": "string", "required": True},
    {"name": "site_id", "type": "string", "required": True},
    {"name": "note", "type": "string", "required": False},
]


def _contract(
    columns: Optional[List[Dict[str, Any]]] = None, registry: bool = True
) -> Dict[str, Any]:
    properties: Dict[str, Any] = {"topic": {"partitions": 3}}
    if registry:
        properties["registry"] = {"kind": "confluent", "url": URL, "subject": SUBJECT}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "demo.alarms",
        "name": "Alarms",
        "domain": "demo",
        "metadata": {"layer": "Bronze", "owner": {"team": "demo-team"}},
        "exposes": [
            {
                "exposeId": "alarms_stream",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": "demo.alarms.v1"},
                    "serialization": {"value": "json"},
                    "properties": properties,
                },
                "contract": {"schema": copy.deepcopy(COLUMNS if columns is None else columns)},
            }
        ],
    }


def _registered_text(columns: List[Dict[str, Any]]) -> str:
    """The schema text apply registers for ``columns`` (what the registry then holds)."""
    import os

    os.environ.setdefault("KAFKA_BOOTSTRAP_SERVERS", "kafka-1.example.net:9093")
    emitted = get_iac_plugin("kafka").emit(_contract(columns))
    (resource,) = emitted["confluent_schema"].values()
    return str(resource["schema"])


class FakeRegistry:
    """Serves one subject's latest version; records what was asked."""

    calls: List[str] = []
    text: str = ""
    error: Optional[RegistryError] = None

    def __init__(self, url: str, **kwargs: Any) -> None:
        self.url = url
        self.credential = kwargs.get("credential")

    def get_version(self, subject: str, version: Any = "latest") -> SubjectVersion:
        FakeRegistry.calls.append(f"GET {subject}/{version}")
        if FakeRegistry.error is not None:
            raise FakeRegistry.error
        return SubjectVersion(subject, 4, "JSON", FakeRegistry.text, "17")

    def close(self) -> None:
        return None


@pytest.fixture(autouse=True)
def _fake_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeRegistry.calls = []
    FakeRegistry.error = None
    FakeRegistry.text = _registered_text(COLUMNS)
    monkeypatch.setattr("fluid_build.schema_registry.clients.ConfluentRegistry", FakeRegistry)

    def refuse(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a broker or another host was dialled")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    for name in ("SCHEMA_REGISTRY_API_KEY", "SCHEMA_REGISTRY_API_SECRET"):
        monkeypatch.delenv(name, raising=False)


def _verify(contract: Dict[str, Any], **kwargs: Any) -> Dict[str, Any]:
    expose = contract["exposes"][0]
    return _verify_kafka.verify_kafka_expose(
        expose["exposeId"], expose, contract=contract, **kwargs
    )


class TestVerify:
    def test_a_subject_that_holds_the_declared_columns_matches(self) -> None:
        result = _verify(_contract())
        assert result["status"] == "match"
        assert result["kind"] == "kafka_topic"
        assert result["metadata"] == {"subject": SUBJECT, "version": 4}
        assert FakeRegistry.calls == [f"GET {SUBJECT}/latest"]

    def test_a_column_the_subject_lacks_is_critical_and_named(self) -> None:
        FakeRegistry.text = _registered_text(COLUMNS[:2])
        result = _verify(_contract())
        assert result["status"] == "mismatch"
        assert result["severity"]["level"] == "CRITICAL"
        assert [f["field"] for f in result["dimensions"]["structure"]["missing_fields"]] == ["note"]

    def test_a_retyped_column_is_a_type_mismatch(self) -> None:
        other = copy.deepcopy(COLUMNS)
        other[1] = {"name": "site_id", "type": "integer", "required": True}
        FakeRegistry.text = _registered_text(other)
        result = _verify(_contract())
        assert result["severity"]["level"] == "CRITICAL"
        assert result["dimensions"]["types"]["mismatches"][0]["field"] == "site_id"

    def test_a_nullability_change_is_a_warning(self) -> None:
        other = copy.deepcopy(COLUMNS)
        other[2]["required"] = True
        FakeRegistry.text = _registered_text(other)
        result = _verify(_contract())
        assert result["severity"]["level"] == "WARNING"
        assert result["dimensions"]["constraints"]["mismatches"][0]["field"] == "note"

    def test_an_unregistered_subject_is_not_checked_and_does_not_fail_verify(self) -> None:
        FakeRegistry.error = RegistryError("HTTP 404 (40401): Subject not found", code=40401)
        result = _verify(_contract())
        assert result["status"] == "unsupported"
        assert "not registered yet" in result["error"]

    def test_a_registry_that_cannot_be_reached_is_an_error(self) -> None:
        FakeRegistry.error = RegistryError("http://127.0.0.1:8081 could not be reached")
        result = _verify(_contract())
        assert result["status"] == "error"
        assert "could not be read" in result["error"]

    def test_a_topic_with_no_registry_is_unsupported_and_says_where_the_topic_is_checked(
        self,
    ) -> None:
        result = _verify(_contract(registry=False))
        assert result["status"] == "unsupported"
        assert "--state-drift" in result["error"]
        assert FakeRegistry.calls == []

    def test_the_credential_goes_only_to_the_registry_the_operator_named(self) -> None:
        seen: List[Optional[str]] = []

        def opened(url: str, credential: Optional[str]) -> Any:
            seen.append(credential)
            return FakeRegistry(url)

        env = {"SCHEMA_REGISTRY_API_KEY": "k", "SCHEMA_REGISTRY_API_SECRET": "s"}
        _verify(
            _contract(), environ={**env, "SCHEMA_REGISTRY_REST_ENDPOINT": URL}, open_client=opened
        )
        _verify(
            _contract(),
            environ={**env, "SCHEMA_REGISTRY_REST_ENDPOINT": "http://127.0.0.2:8081"},
            open_client=opened,
        )
        _verify(_contract(), environ=env, open_client=opened)
        assert seen == ["k:s", None, None]

    def test_the_egress_rules_still_apply(self) -> None:
        contract = _contract()
        contract["exposes"][0]["binding"]["properties"]["registry"][
            "url"
        ] = "http://169.254.169.254"
        result = _verify(contract)
        assert result["status"] == "unsupported"
        assert result["error"].startswith("Not read:")
        assert FakeRegistry.calls == []


class TestDiff:
    def _inspect(self, contract: Dict[str, Any]) -> Any:
        return _diff_live.compare_live(contract, Path("."), last_applied=None).exposes[0]

    def test_a_matching_subject_is_a_match(self) -> None:
        result = self._inspect(_contract())
        assert result.status == "match"
        assert SUBJECT in result.target and "version 4" in result.target

    def test_a_column_removed_from_the_subject_is_drift(self) -> None:
        FakeRegistry.text = _registered_text(COLUMNS[:2])
        result = self._inspect(_contract())
        assert result.status == "drift"
        assert [c.column for c in result.columns if c.classification == "drift"] == ["note"]

    def test_an_unregistered_subject_is_absent(self) -> None:
        FakeRegistry.error = RegistryError("HTTP 404 (40401): Subject not found", code=40401)
        assert self._inspect(_contract()).status == "absent"

    def test_a_registry_that_cannot_be_reached_is_an_error_never_absent(self) -> None:
        FakeRegistry.error = RegistryError("http://127.0.0.1:8081 could not be reached")
        assert self._inspect(_contract()).status == "error"

    def test_a_topic_with_no_registry_is_not_checked(self) -> None:
        result = self._inspect(_contract(registry=False))
        assert result.status == "not_checked"
        assert "registry" in (result.detail or "")


class TestDiffCommand:
    """``fluid diff`` of a cloud with no provider: the live read and the apply's state decide."""

    def _write(self, tmp_path: Path, columns: Any = None) -> str:
        import yaml

        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(columns), sort_keys=False), encoding="utf-8")
        return str(path)

    def test_a_state_file_does_not_turn_the_comparison_into_a_vacuous_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fluid_build.cli import main

        monkeypatch.chdir(tmp_path)
        FakeRegistry.text = _registered_text(COLUMNS[:2])  # the subject lost a column
        contract = self._write(tmp_path)
        baseline = tmp_path / "state.json"
        baseline.write_text('{"results": []}', encoding="utf-8")
        rc = main(
            [
                "--provider",
                "kafka",
                "diff",
                contract,
                "--state",
                str(baseline),
                "--exit-on-drift",
                "--out",
                str(tmp_path / "drift.json"),
            ]
        )
        assert rc == 1
        assert '"drift_source": "live"' in (tmp_path / "drift.json").read_text(encoding="utf-8")

    def test_no_live_says_that_nothing_was_compared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from fluid_build.cli import main

        monkeypatch.chdir(tmp_path)
        contract = self._write(tmp_path)
        rc = main(
            [
                "--provider",
                "kafka",
                "diff",
                contract,
                "--no-live",
                "--out",
                str(tmp_path / "o.json"),
            ]
        )
        shown = capsys.readouterr()
        assert rc == 0
        assert "Nothing was compared" in shown.out + shown.err


class TestMarkedExpose:
    """``producer: {kind: external}``: apply lands nothing for it, so verify and diff do not look."""

    def _local_marked(self) -> Dict[str, Any]:
        return {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "demo.feed",
            "name": "Feed",
            "domain": "demo",
            "metadata": {"layer": "Bronze", "owner": {"team": "demo-team"}},
            "exposes": [
                {
                    "exposeId": "feed",
                    "kind": "stream",
                    "producer": {"kind": "external"},
                    "binding": {
                        "platform": "local",
                        "format": "csv",
                        "location": {"path": "out/feed.csv"},
                    },
                    "contract": {"schema": [{"name": "id", "type": "string"}]},
                }
            ],
        }

    def test_diff_does_not_look_for_a_stream_forge_never_wrote(self, tmp_path: Path) -> None:
        report = _diff_live.compare_live(self._local_marked(), tmp_path)
        (result,) = report.exposes
        assert result.status == "not_checked"
        assert "producer" in (result.detail or "")

    def test_verify_skips_it_and_exits_clean(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import yaml

        from fluid_build.cli import main

        monkeypatch.chdir(tmp_path)
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(self._local_marked(), sort_keys=False), encoding="utf-8")
        assert main(["verify", str(path), "--out", str(tmp_path / "report.json")]) == 0


def test_a_project_dotenv_cannot_switch_the_sasl_mechanism() -> None:
    from fluid_build.credentials.protected_env import is_protected_env_key

    assert is_protected_env_key("KAFKA_SASL_MECHANISM")


class TestPreflightClouds:
    """What an apply chooses from: a Kafka topic that did not opt in names no cloud."""

    def test_a_kafka_topic_with_no_block_is_no_cloud(self) -> None:
        from fluid_build.cli._preflight import _clouds

        contract = _contract(registry=False)
        del contract["exposes"][0]["binding"]["properties"]["topic"]
        assert _clouds(contract) == []

    def test_a_topic_block_makes_kafka_the_cloud(self) -> None:
        from fluid_build.cli._preflight import _clouds

        assert _clouds(_contract(registry=False)) == ["kafka"]


class TestPlanWithAnUnsetVariable:
    """A plan is read where the apply's variables may not be set: the schema check waits for them."""

    def test_a_contract_with_an_unset_placeholder_still_plans(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import yaml

        from fluid_build.cli import main

        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("K2_UNSET_VARIABLE", raising=False)
        contract = _contract(registry=False)
        contract["name"] = "Alarms {{ env.K2_UNSET_VARIABLE }}"
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        assert (
            main(["--provider", "kafka", "plan", str(path), "--out", str(tmp_path / "p.json")]) == 0
        )
