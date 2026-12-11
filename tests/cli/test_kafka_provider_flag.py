# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--provider kafka`` names a cloud that has an OpenTofu plugin and no provider.

The flag is checked against the provider registry before a command runs, and ``plan`` and ``diff``
built a provider from it: ``fluid apply --provider kafka``, the explicit second pass for a
contract's topics, was refused as an unknown provider until those commands knew an IaC-only cloud.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli.diff import _iac_only_cloud

pytestmark = pytest.mark.unit


def _contract() -> Dict[str, Any]:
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
                    "properties": {"topic": {"partitions": 3}},
                },
                "contract": {"schema": [{"name": "alarm_id", "type": "string", "required": True}]},
            }
        ],
    }


@pytest.fixture
def contract_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "kafka-1.example.net:9093")
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(), sort_keys=False), encoding="utf-8")
    return path


class TestIacOnlyCloud:
    def test_kafka_and_confluent_have_a_plugin_and_no_provider(self) -> None:
        log = logging.getLogger("t")
        assert _iac_only_cloud("kafka", log) and _iac_only_cloud("Confluent", log)

    @pytest.mark.parametrize("name", ["aws", "gcp", "local", "snowflake", "databricks", None, ""])
    def test_a_provider_is_not_iac_only(self, name: Any) -> None:
        assert not _iac_only_cloud(name, logging.getLogger("t"))

    def test_an_unknown_name_is_not_a_cloud(self) -> None:
        assert not _iac_only_cloud("nonesuch", logging.getLogger("t"))


@pytest.mark.parametrize("command", ["plan", "verify"])
def test_the_flag_is_accepted_by_the_commands_that_run_the_iac_engine(
    command: str, contract_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--provider", "kafka", command, str(contract_file)]
    if command == "plan":
        args += ["--out", str(contract_file.parent / "plan.json")]
    rc = main(args)
    shown = capsys.readouterr()
    assert "Unknown provider" not in shown.out + shown.err
    assert rc == 0, shown.out + shown.err


def test_an_unknown_name_is_still_refused(
    contract_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = main(["--provider", "nonesuch", "plan", str(contract_file)])
    shown = capsys.readouterr()
    assert rc == 2
    assert "nonesuch" in shown.out + shown.err
