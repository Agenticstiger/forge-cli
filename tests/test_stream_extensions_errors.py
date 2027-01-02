# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a command that stops says about a part of the streams, Spark or Kafka extension: the place
in the file of a 0.8.0 contract, and for a contract of 0.7.7 every word as before."""

from __future__ import annotations

import copy
import json
import logging
import socket
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build import _written_places
from fluid_build.cli import main
from tests.build_runners.test_sink_changes import _contract as cdc_contract
from tests.spark.conftest import CONTRACT as SPARK_STREAM

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

PREVIEW = "0.8.0-preview.1"
STREAMS, SPARK, KAFKA = ext.STREAMS, ext.SPARK, ext.KAFKA


def _spark(**settings: Any) -> Dict[str, Any]:
    contract = copy.deepcopy(SPARK_STREAM)
    cfg = contract["builds"][0]["properties"]["parameters"]["spark"]
    cfg.update(
        executionRoleArn="arn:aws:iam::000000000001:role/orders-spark",
        applicationId="00fexampleapp0001",
    )
    cfg.update(settings)
    return contract


def _no_application() -> Dict[str, Any]:
    contract = _spark()
    del contract["builds"][0]["properties"]["parameters"]["spark"]["applicationId"]
    return contract


def _watermark() -> Dict[str, Any]:
    contract = _spark()
    contract["builds"][0]["properties"]["stream"]["watermark"]["column"] = "nope"
    return contract


def _pyspark_without_settings() -> Dict[str, Any]:
    """A local build whose ``sql`` is said to be code; nothing of it stands in an extension."""
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "bike.local",
        "name": "Bike trips",
        "metadata": {"owner": {"team": "bike-data"}},
        "builds": [
            {
                "id": "load",
                "engine": "spark",
                "pattern": "embedded-logic",
                "outputs": ["trips"],
                "properties": {"sql": "SELECT 'a' AS trip_id", "language": "pyspark"},
            }
        ],
        "exposes": [
            {
                "exposeId": "trips",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "out/trips.csv"},
                },
                "contract": {"schema": [{"name": "trip_id", "type": "string"}]},
            }
        ],
    }


#: A fault, the command that stops on it, the place 0.7.7 names and the place in the 0.8.0 file.
CASES: Dict[str, Tuple[Callable[[], Dict[str, Any]], str, str, str]] = {
    "plan: no application": (
        _no_application,
        "plan contract.fluid.yaml --out plan.json",
        "parameters.spark.applicationId",
        f"extensions.{SPARK}.parameters.applicationId",
    ),
    "generate iac: no application": (
        _no_application,
        "generate iac contract.fluid.yaml --out tofu",
        "parameters.spark.applicationId",
        f"extensions.{SPARK}.parameters.applicationId",
    ),
    "plan: a watermark on no column": (
        _watermark,
        "plan contract.fluid.yaml --out plan.json",
        "properties.stream.watermark.column",
        f"extensions.{STREAMS}.stream.watermark.column",
    ),
    "generate iac: a setting the operator has not allowed": (
        lambda: _spark(sparkConf={"spark.jars": "s3://x/y.jar"}),
        "generate iac contract.fluid.yaml --out tofu",
        "parameters.spark.sparkConf",
        f"extensions.{SPARK}.parameters.sparkConf",
    ),
    "plan: a sink that does not say what it does with changes": (
        cdc_contract,
        "plan contract.fluid.yaml --out plan.json",
        "sink.changes: apply",
        f"extensions.{STREAMS}.changes: apply",
    ),
    "apply: code where sql is run": (
        _pyspark_without_settings,
        "apply contract.fluid.yaml --yes",
        "properties.parameters.spark",
        f"extensions.{SPARK}.parameters",
    ),
}


def _moved(old: Dict[str, Any]) -> Dict[str, Any]:
    new, left = ext.into_extensions(old)
    assert left == [], left
    new = {**new, "fluidVersion": PREVIEW}
    required = [name for name, _path in ext.required_by(new)]
    return {**new, "requiredExtensions": required} if required else new


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    (tmp_path / "work").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "2000")
    monkeypatch.chdir(tmp_path / "work")
    for variable in ("FLUID_PROVIDER", "AWS_PROFILE", "AWS_ACCESS_KEY_ID"):
        monkeypatch.delenv(variable, raising=False)
    for variable, value in {
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "FLUID_SPARK_EXECUTION_ROLE_ALLOWLIST": "arn:aws:iam::000000000001:role/",
        "FLUID_SPARK_TARGET_ALLOWLIST": "emr-serverless:00fexampleapp0001",
        "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST": "msk.example,example.internal",
    }.items():
        monkeypatch.setenv(variable, value)

    def refused(*_args: Any) -> None:
        raise OSError("no test here connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    return tmp_path / "work"


def _said(
    work: Path,
    contract: Dict[str, Any],
    command: str,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> str:
    """What ``fluid <command>`` prints and logs about ``contract``, which it refuses."""
    (work / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert main(command.split()) != 0
    out = capsys.readouterr()
    logged = [
        " ".join(str(value) for value in (record.getMessage(), getattr(record, "error", "")))
        for record in caplog.records
    ]
    return " ".join("".join((out.out, out.err, *logged)).split())


@pytest.mark.parametrize("case", CASES)
def test_a_command_that_stops_names_the_place_of_the_file(
    work: Path, capsys: Any, caplog: Any, case: str
) -> None:
    make, command, old_place, new_place = CASES[case]

    said = _said(work, _moved(make()), command, capsys, caplog)

    assert new_place in said
    assert old_place not in said.replace(new_place, "")


@pytest.mark.parametrize("case", CASES)
def test_a_contract_of_0_7_7_keeps_its_words(
    work: Path, capsys: Any, caplog: Any, case: str
) -> None:
    make, command, old_place, _new_place = CASES[case]

    said = _said(work, make(), command, capsys, caplog)

    assert old_place in said
    assert "extensions.io.github" not in said


def test_the_json_of_a_typed_error_names_the_place_too(
    work: Path, capsys: Any, caplog: Any
) -> None:
    contract = _moved(_spark(sparkConf={"spark.jars": "s3://x/y.jar"}))

    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    main("validate contract.fluid.yaml --format json".split())

    document = capsys.readouterr().out
    assert f"extensions.{SPARK}.parameters" in document
    # The new place ends as the old one begins, so it goes first.
    assert "parameters.spark" not in document.replace(f"extensions.{SPARK}.parameters", "")


def test_the_fix_of_a_finding_names_the_place_too(work: Path, capsys: Any) -> None:
    binding = {
        "platform": "kafka",
        "format": "kafka_topic",
        "location": {"topic": "trips"},
        "extensions": {KAFKA: {"topic": {"partitions": 1, "key": ["nope"]}}},
    }
    contract = {
        "fluidVersion": PREVIEW,
        "kind": "DataProduct",
        "id": "bike.trips",
        "name": "Bike trips",
        "metadata": {"owner": {"team": "bike-data"}},
        "exposes": [
            {
                "exposeId": "trips",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": [{"name": "trip_id", "type": "string"}]},
            }
        ],
    }
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")

    main("validate contract.fluid.yaml --report report.json".split())

    issues = json.loads((work / "report.json").read_text(encoding="utf-8"))["issues"]
    fixes = " ".join(issue["fix"] for issue in issues)
    assert f"extensions.{KAFKA}.topic" in fixes
    assert "binding.properties.topic" not in fixes


def test_said_translates_only_for_a_contract_of_0_8() -> None:
    old = {"fluidVersion": "0.7.7"}
    read = ext.for_engines(_moved(_spark()))
    texts = {"errors": ["parameters.spark.mode", ("properties.stream", 3)], "n": None}

    _written_places.remember(old)
    assert _written_places.said(texts) is texts

    _written_places.remember(read)
    assert _written_places.said(texts) == {
        "errors": [
            f"extensions.{SPARK}.parameters.mode",
            (f"extensions.{STREAMS}.stream", 3),
        ],
        "n": None,
    }
    assert _written_places.said(None) is None

    _written_places.forget()
    assert _written_places.said("parameters.spark") == "parameters.spark"
