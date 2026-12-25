# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build must not declare an ``image_signature``: forge checks none.

A server, a cluster or PyAirbyte picks the connector image, so forge cannot say which one runs.
``fluid validate``, ``fluid plan`` and ``fluid apply`` refuse the block, and so does the dispatcher
for a contract that reached it another way.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.build_runners import base
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

KEY = {"verifier": "cosign", "publicKey": "kms://library/signing"}
CONNECT = "the Kafka Connect cluster runs the connector plugins that its workers have"
WHO = [
    ("airbyte", None, "the Airbyte server picks the image that runs"),
    ("airbyte", "bring-your-own", "the Airbyte server picks the image that runs"),
    ("airbyte", "managed", "the Airbyte server picks the image that runs"),
    ("airbyte", "embedded", "PyAirbyte picks the connector that runs"),
    ("kafka-connect", None, CONNECT),
    ("kafka-connect", "bring-your-own", CONNECT),
    ("debezium", "bring-your-own", CONNECT),
    ("debezium", "embedded", "Debezium Server runs as it is installed on this machine"),
]


def _contract(engine: str, mode: Optional[str] = None, signature: Any = None) -> Dict[str, Any]:
    settings: Dict[str, Any] = {}
    if mode:
        settings["deployment"] = {"mode": mode, "server_url": "https://connect.library.test"}
    if signature is not None:
        settings["image_signature"] = signature
    return {
        "fluidVersion": "0.7.5",
        "kind": "DataProduct",
        "id": "library.members",
        "name": "Members",
        "metadata": {"layer": "Bronze", "owner": {"team": "library"}},
        "builds": [
            {
                "id": "ingest_members",
                "pattern": "acquisition",
                "engine": engine,
                "capabilities": ["full_refresh"],
                "properties": {
                    "source": {
                        "kind": "postgres",
                        "connection": {
                            "secretRef": "env://LIBRARY_PASSWORD"  # pragma: allowlist secret
                        },
                        "mode": "full_refresh",
                        "streams": ["members"],
                    },
                    "sink": {"format": "parquet"},
                    engine: settings,
                },
                "outputs": ["members"],
            }
        ],
        "exposes": [
            {
                "exposeId": "members",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/members.parquet"},
                },
                "contract": {"schema": []},
            }
        ],
    }


def _errors(contract: Dict[str, Any]) -> Any:
    result = FluidSchemaManager().validate_contract(contract, "0.7.5", offline_only=True)
    return result, [error for error in result.errors if "image_signature" in error]


class TestTheContractChecks:
    @pytest.mark.parametrize("engine, mode, who", WHO)
    def test_refuse_it_and_say_who_picks_the_image(self, engine, mode, who):
        result, (message,) = _errors(_contract(engine, mode, KEY))
        assert not result.is_valid
        assert message.startswith(f"builds[0] 'ingest_members': properties.{engine}.image_sign")
        assert f"forge does not check it: {who}." in message
        assert result.issue_meta[message][:2] == (
            "contract_image_signature_not_checked",
            f"/builds/0/properties/{engine}/image_signature",
        )

    @pytest.mark.parametrize("signature", [{}, {"slsaProvenance": "disabled"}])
    def test_refuse_any_block(self, signature):
        assert len(_errors(_contract("airbyte", signature=signature))[1]) == 1

    @pytest.mark.parametrize(
        "engine, block, who",
        [
            ("debezium", "kafka-connect", CONNECT),
            ("dlt", "airbyte", "a build on the dlt engine does not read properties.airbyte"),
        ],
    )
    def test_refuse_it_in_the_block_of_another_engine(self, engine, block, who):
        """The schema takes each block in a build of any engine."""
        contract = _contract(engine, "bring-your-own" if engine == "debezium" else None)
        contract["builds"][0]["properties"][block] = {"image_signature": KEY}
        result, (message,) = _errors(contract)
        assert f"properties.{block}.image_signature asks" in message and f"it: {who}." in message
        assert result.issue_meta[message][1] == f"/builds/0/properties/{block}/image_signature"

    def test_the_message_as_a_person_reads_it(self):
        assert _errors(_contract("airbyte", "embedded", KEY))[1] == [
            "builds[0] 'ingest_members': properties.airbyte.image_signature asks for a signed "
            "connector image, and forge does not check it: PyAirbyte picks the connector that "
            "runs. Signatures can be enforced on an Airbyte server (deployment.mode: "
            "bring-your-own), by the registry or an admission policy of the cluster that runs its "
            "connectors. Remove image_signature from the build once that is in place, or once you "
            "have decided that you do not need it."
        ]

    @pytest.mark.parametrize("engine", ["airbyte", "kafka-connect", "debezium"])
    def test_leave_a_build_without_it_alone(self, engine):
        assert _errors(_contract(engine, "bring-your-own"))[1] == []

    def test_name_only_the_build_that_has_it(self):
        contract = _contract("airbyte")
        second = _contract("kafka-connect", signature=KEY)["builds"][0]
        second["id"] = "ingest_visits"
        contract["builds"].append(second)
        (message,) = _errors(contract)[1]
        assert message.startswith("builds[1] 'ingest_visits':")

    def test_the_change_that_removes_it_can_be_diffed_against_the_contract_that_has_it(self):
        from fluid_build.api.changelog import _BASELINE_MAY_REPEAT, _schema_errors

        contract = _contract("airbyte", signature=KEY)
        manager = FluidSchemaManager()
        assert len(_schema_errors(manager, contract)) == 1
        assert _schema_errors(manager, contract, tolerated=_BASELINE_MAY_REPEAT) == []


class TestTheDispatcher:
    @pytest.mark.parametrize("engine", ["airbyte", "kafka-connect", "debezium"])
    def test_refuses_it_before_the_runner_is_loaded_or_a_secret_is_read(
        self, tmp_path, monkeypatch, capsys, engine
    ):
        from fluid_build.util import acquisition_credentials

        touched: List[Any] = []
        monkeypatch.setitem(base._ACQUISITION_RUNNER_REGISTRY, engine, (".no_such_runner", "x"))
        monkeypatch.setattr(
            acquisition_credentials, "resolve_for_runner", lambda *a, **k: touched.append(a)
        )
        contract = _contract(engine, "bring-your-own", KEY)
        build = contract["builds"][0]
        del build["capabilities"]  # asked first, and not every engine has this one
        assert base._execute_acquisition_build(build, contract, tmp_path, dry_run=False) == 1
        assert "forge does not check it" in " ".join(capsys.readouterr().out.split())
        assert touched == []

    def test_spells_out_a_control_character_of_the_contract(self, tmp_path, capsys):
        contract = _contract("airbyte", signature=KEY)
        build = contract["builds"][0]
        build["id"] = "ingest\x1b[31m"
        assert base._execute_acquisition_build(build, contract, tmp_path, dry_run=False) == 1
        shown = " ".join(capsys.readouterr().out.split())
        assert "forge does not check it" in shown and "\x1b" not in shown


class TestTheCommands:
    @pytest.mark.parametrize(
        "command",
        [
            ("validate", "contract.fluid.yaml"),
            ("plan", "contract.fluid.yaml", "--out", "plan.json"),
            ("apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes"),
        ],
        ids=lambda command: command[0],
    )
    def test_give_the_same_answer(self, tmp_path: Path, command):
        contract = _contract("airbyte", "embedded", KEY)
        text = yaml.safe_dump(contract, sort_keys=False)
        (tmp_path / "contract.fluid.yaml").write_text(text, encoding="utf-8")
        done = subprocess.run(
            [sys.executable, "-m", "fluid_build.cli", *command],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=300,
        )
        said = " ".join((done.stdout + done.stderr).split())
        assert done.returncode != 0, said[-600:]
        assert "forge does not check it: PyAirbyte picks the connector that runs" in said
        assert not (tmp_path / "plan.json").exists() and not (tmp_path / "out").exists()
