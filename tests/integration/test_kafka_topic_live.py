# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply --provider kafka`` against a real Kafka broker and Confluent schema registry.

The topics of a contract are created by the ``Mongey/kafka`` provider and their value
subjects registered by the confluent provider, both driven by ``fluid`` itself. What unit
tests and ``tofu validate`` cannot prove is checked here: the broker holds the topic with the
partitions and settings forge emitted, a second plan finds nothing to change (for a topic that
names no replication factor too), a nullable column registers version 2 while a required one
is refused by ``fluid plan`` from the state alone, more partitions are applied in place, a
retention lowered is refused without ``--allow-data-loss``, a setting changed by hand is
drift, and a topic removed from the contract is deleted only with ``--allow-data-loss``.

The job ``confluent-schema-registry`` in ``.github/workflows/integration-emulated-heavy.yml``
starts a single-node Apache Kafka (KRaft) and ``cp-schema-registry`` and sets
``FLUID_SR_LIVE_ENDPOINT`` (the registry), ``FLUID_KAFKA_LIVE_BOOTSTRAP`` (``host:port`` of the
broker's listener on this machine) and ``FLUID_KAFKA_LIVE_CONTAINER`` (the broker's container,
which this test asks ``kafka-topics.sh`` and ``kafka-configs.sh`` questions: no Kafka client is
a dependency of forge). With any of them unset, or nothing answering, every test here skips.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
import yaml

from fluid_build.cli import main

ENDPOINT = os.environ.get("FLUID_SR_LIVE_ENDPOINT", "").rstrip("/")
BOOTSTRAP = os.environ.get("FLUID_KAFKA_LIVE_BOOTSTRAP", "")
CONTAINER = os.environ.get("FLUID_KAFKA_LIVE_CONTAINER", "")
_TOFU = shutil.which("tofu")
_DOCKER = shutil.which("docker")


def _answers() -> bool:
    if not (ENDPOINT and BOOTSTRAP and CONTAINER) or _TOFU is None or _DOCKER is None:
        return False
    host, _, port = BOOTSTRAP.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=5):
            pass
        return httpx.get(f"{ENDPOINT}/subjects", timeout=5).status_code == 200
    except (OSError, ValueError, httpx.HTTPError):
        return False


pytestmark = [
    pytest.mark.integration,
    pytest.mark.emulated_heavy,
    pytest.mark.slow,
    # Provider downloads, four applies and a plan.
    pytest.mark.timeout(1200),
    pytest.mark.skipif(
        not _answers(),
        reason=(
            "set FLUID_SR_LIVE_ENDPOINT, FLUID_KAFKA_LIVE_BOOTSTRAP and FLUID_KAFKA_LIVE_CONTAINER "
            "to a running Kafka broker and Confluent schema registry, with `tofu` and `docker` on "
            "PATH, to run the Kafka topic live test"
        ),
    ),
]

_COLUMNS: List[Dict[str, Any]] = [
    {"name": "alarm_id", "type": "string", "required": True},
    {"name": "site_id", "type": "string", "required": True},
]


def _contract(
    run: str,
    *,
    partitions: int = 3,
    extra: List[Dict[str, Any]] = (),
    audit: bool = True,
    retention: str = "P7D",
) -> Dict[str, Any]:
    exposes: List[Dict[str, Any]] = [
        {
            "exposeId": "alarms",
            "kind": "topic",
            "binding": {
                "platform": "kafka",
                "format": "kafka_topic",
                "location": {"topic": f"fluid-ci-kafka-{run}.alarms"},
                "serialization": {"value": "avro"},
                "properties": {
                    "topic": {
                        "partitions": partitions,
                        "replicationFactor": 1,
                        "cleanupPolicy": "delete",
                        "config": {"min.insync.replicas": "1"},
                    },
                    "registry": {"kind": "confluent", "url": ENDPOINT, "compatibility": "BACKWARD"},
                },
            },
            "lifecycle": {"retention": retention, "expire": True},
            "contract": {"schema": [*_COLUMNS, *extra]},
        }
    ]
    if audit:
        exposes.append(
            {
                "exposeId": "audit",
                "kind": "topic",
                "binding": {
                    "platform": "kafka",
                    "format": "kafka_topic",
                    "location": {"topic": f"fluid-ci-kafka-{run}.audit"},
                    "properties": {
                        "topic": {
                            "partitions": 1,
                            "replicationFactor": 1,
                            "cleanupPolicy": "compact",
                        }
                    },
                },
                "contract": {"schema": [{"name": "audit_id", "type": "string", "required": True}]},
            }
        )
    # No replicationFactor: the broker's default applies at creation, and the count the provider
    # reads back must not make every later plan differ.
    exposes.append(
        {
            "exposeId": "bare",
            "kind": "topic",
            "binding": {
                "platform": "kafka",
                "format": "kafka_topic",
                "location": {"topic": f"fluid-ci-kafka-{run}.bare"},
                "properties": {"topic": {"partitions": 1}},
            },
            "contract": {"schema": [{"name": "bare_id", "type": "string", "required": True}]},
        }
    )
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": f"ci.kafka.{run}",
        "name": "Kafka topics live proof",
        "domain": "ci",
        "metadata": {"layer": "Bronze", "owner": {"team": "ci"}},
        "exposes": exposes,
    }


def _broker(*args: str) -> str:
    """One of the broker's own tools, run in its container (the topic tools are the broker's)."""
    done = subprocess.run(
        [
            _DOCKER,
            "exec",
            CONTAINER,
            f"/opt/kafka/bin/{args[0]}",
            "--bootstrap-server",
            "localhost:19092",
            *args[1:],
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, f"{args[0]}: {done.stdout}\n{done.stderr}"
    return done.stdout


def _describe(topic: str) -> str:
    return _broker("kafka-topics.sh", "--describe", "--topic", topic)


def _versions(subject: str) -> List[int]:
    response = httpx.get(f"{ENDPOINT}/subjects/{subject}/versions", timeout=15)
    return [] if response.status_code == 404 else response.json()


class _Workspace:
    """One workspace directory: every command is the real ``fluid`` CLI."""

    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.root, self.capsys = root, capsys
        monkeypatch.chdir(root)
        for name, value in {
            "KAFKA_BOOTSTRAP_SERVERS": BOOTSTRAP,
            "KAFKA_ENABLE_TLS": "false",
            "SCHEMA_REGISTRY_REST_ENDPOINT": ENDPOINT,
            # A registry without authentication ignores these; the provider only needs them set.
            "SCHEMA_REGISTRY_ID": "lsrc-fluid-ci",
            "SCHEMA_REGISTRY_API_KEY": "fluid-ci-key",  # pragma: allowlist secret
            "SCHEMA_REGISTRY_API_SECRET": "fluid-ci-secret",  # pragma: allowlist secret
        }.items():
            monkeypatch.setenv(name, value)

    def write(self, name: str, contract: Dict[str, Any]) -> str:
        path = self.root / name
        path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
        return str(path)

    def fluid(self, *args: str) -> int:
        """Run ``fluid``, and again where the Kafka provider found no open connection to the
        broker. It looks at the topics side by side over one client, and now and then one of them
        is too early. The command can be run again then: it says so before it changes that topic."""
        before = self.capsys.readouterr()
        for _ in range(3):
            code = main(["--provider", "kafka", *args])
            said = self.capsys.readouterr()
            if "kafka: broker not connected" not in said.out + said.err:
                break
        # The test reads what the last run said, and what it had not read before.
        sys.stdout.write(before.out + said.out)
        sys.stderr.write(before.err + said.err)
        return code


def test_forge_creates_evolves_and_removes_kafka_topics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run = uuid.uuid4().hex[:8]
    workspace = _Workspace(tmp_path, monkeypatch, capsys)
    alarms, audit = f"fluid-ci-kafka-{run}.alarms", f"fluid-ci-kafka-{run}.audit"
    bare = f"fluid-ci-kafka-{run}.bare"
    subject = f"{alarms}-value"
    base = workspace.write("base.yaml", _contract(run))

    try:
        assert workspace.fluid("apply", base, "--yes", "--ensure-opentofu") == 0

        # The broker holds what forge emitted.
        described = _describe(alarms)
        assert "PartitionCount: 3" in described and "ReplicationFactor: 1" in described
        assert "retention.ms=604800000" in described and "min.insync.replicas=1" in described
        assert "cleanup.policy=compact" in _describe(audit)
        assert "PartitionCount: 1" in _describe(bare) and "ReplicationFactor:" in _describe(bare)
        assert _versions(subject) == [1]
        config = httpx.get(f"{ENDPOINT}/config/{subject}", timeout=15).json()
        assert config["compatibilityLevel"] == "BACKWARD"

        # A second plan has nothing to do, the topic with no replication factor included.
        capsys.readouterr()
        assert workspace.fluid("plan", base, "--tofu", "--out", str(tmp_path / "again.json")) == 0
        assert "tofu plan: +0 ~0 -0" in capsys.readouterr().out

        # A required column cannot be read from the records version 1 holds: plan refuses it
        # from the apply's state, and the registry is not asked.
        required = workspace.write(
            "required.yaml",
            _contract(run, extra=[{"name": "severity", "type": "string", "required": True}]),
        )
        capsys.readouterr()
        assert workspace.fluid("plan", required, "--out", str(tmp_path / "no.json")) == 1
        assert "plan_schema_registry_failed" in capsys.readouterr().out
        assert _versions(subject) == [1]

        # A nullable column is a compatible change: version 2. More partitions apply in place.
        nullable = workspace.write(
            "nullable.yaml",
            _contract(
                run,
                partitions=6,
                extra=[{"name": "severity", "type": "string", "required": False}],
            ),
        )
        assert workspace.fluid("apply", nullable, "--yes") == 0
        assert _versions(subject) == [1, 2]
        assert "PartitionCount: 6" in _describe(alarms)

        # A retention lowered deletes records on the broker: refused without the flag, applied
        # with it, and raising it again needs none. Through the real provider's plan.
        shorter = workspace.write(
            "shorter.yaml",
            _contract(
                run,
                partitions=6,
                retention="P1D",
                extra=[{"name": "severity", "type": "string", "required": False}],
            ),
        )
        assert workspace.fluid("apply", shorter, "--yes") == 1
        assert "retention.ms=604800000" in _describe(alarms)
        assert workspace.fluid("apply", shorter, "--yes", "--allow-data-loss") == 0
        assert "retention.ms=86400000" in _describe(alarms)
        assert workspace.fluid("apply", nullable, "--yes") == 0
        assert "retention.ms=604800000" in _describe(alarms)

        # A setting changed outside forge is drift, in fluid diff and its exit code.
        _broker(
            "kafka-configs.sh", "--entity-type", "topics", "--entity-name", alarms,
            "--alter", "--add-config", "retention.ms=1234",
        )  # fmt: skip
        capsys.readouterr()
        workspace.fluid("diff", nullable, "--out", str(tmp_path / "diff.json"))
        shown = capsys.readouterr().out
        assert "retention.ms" in shown and "changed outside the apply" in shown
        assert (
            workspace.fluid("diff", nullable, "--exit-on-drift", "--out", str(tmp_path / "d2.json"))
            == 1
        )
        assert workspace.fluid("apply", nullable, "--yes") == 0  # puts the setting back
        assert "retention.ms=604800000" in _describe(alarms)

        # A topic removed from the contract is deleted only with --allow-data-loss.
        without = workspace.write(
            "without.yaml",
            _contract(
                run,
                partitions=6,
                audit=False,
                extra=[{"name": "severity", "type": "string", "required": False}],
            ),
        )
        assert workspace.fluid("apply", without, "--yes") == 1
        assert audit in _broker("kafka-topics.sh", "--list")
        assert workspace.fluid("apply", without, "--yes", "--allow-data-loss") == 0
        assert audit not in _broker("kafka-topics.sh", "--list")
        assert alarms in _broker("kafka-topics.sh", "--list")
    finally:
        # Only what this run created: its topics and its subject.
        for topic in (alarms, audit, bare):
            subprocess.run(
                [_DOCKER, "exec", CONTAINER, "/opt/kafka/bin/kafka-topics.sh", "--bootstrap-server",
                 "localhost:19092", "--delete", "--if-exists", "--topic", topic],
                capture_output=True, timeout=60, check=False,
            )  # fmt: skip
        for permanent in ({}, {"permanent": "true"}):
            try:
                httpx.delete(f"{ENDPOINT}/subjects/{subject}", params=permanent, timeout=15)
            except httpx.HTTPError:
                pass  # best effort: the job throws the registry away
