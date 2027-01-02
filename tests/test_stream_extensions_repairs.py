# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract with streams in FLUID 0.8.0 is checked as the same contract of 0.7.7 is: the region
of a managed Flink job, a job that nothing would run, the map keys of a stream, and a finding
that is said once."""

from __future__ import annotations

import copy
import json
import logging
import re
import socket
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.cli import main
from fluid_build.loader import compose_contract
from fluid_build.secrets.contract import secret_ref_sites
from fluid_build.streaming.compiler import lane_config, managed_builds
from tests.spark.conftest import CONTRACT as SPARK_STREAM
from tests.test_stream_extensions_equivalence import _topics

pytestmark = pytest.mark.unit

ROOT = Path(__file__).parents[1]
PREVIEW = "0.8.0-preview.1"
FLINK = ROOT / "examples/flink-iceberg/contract.fluid.yaml"
STREAMS = ext.STREAMS

VALIDATE = "validate contract.fluid.yaml"
PLAN = "plan contract.fluid.yaml --out plan.json"
APPLY = "apply contract.fluid.yaml --dry-run"
FLINK_FILES = "generate flink contract.fluid.yaml --out flink"
IAC = "generate iac contract.fluid.yaml --out tofu"
BUNDLE = "bundle contract.fluid.yaml --out bundle.tgz --format tgz"
COMMANDS = (VALIDATE, PLAN, APPLY, FLINK_FILES, IAC, BUNDLE)


def _moved(old: Dict[str, Any]) -> Dict[str, Any]:
    new, left = ext.into_extensions(copy.deepcopy(old))
    assert left == [], left
    new = {**new, "fluidVersion": PREVIEW}
    required = [name for name, _path in ext.required_by(new)]
    return {**new, "requiredExtensions": required} if required else new


def _flink() -> Dict[str, Any]:
    return compose_contract(FLINK).document


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("COLUMNS", "4000")
    for variable in ("FLUID_PROVIDER", "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "CR", "LR", "SEG"):
        monkeypatch.delenv(variable, raising=False)
    for variable, value in {
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "KAFKA_BOOTSTRAP_SERVERS": "kafka.example:9092",
    }.items():
        monkeypatch.setenv(variable, value)

    def refused(*_args: Any) -> None:
        raise OSError("no test here connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    return tmp_path


def _run(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    contract: Dict[str, Any],
    command: str,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    folder: str = "product",
) -> Tuple[int, str]:
    """The exit code of ``fluid <command>`` on ``contract`` and what it printed and logged."""
    here = work / folder
    here.mkdir(exist_ok=True)
    if not command.startswith("apply plan.json"):
        (here / "contract.fluid.yaml").write_text(
            yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
        )
    monkeypatch.chdir(here)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        code = main(command.split())
    out = capsys.readouterr()
    logged = [record.getMessage() for record in caplog.records]
    return code, " ".join("".join((out.out, out.err, *logged)).split())


# ── the region of a managed job ───────────────────────────────────────────────


def _sovereign(mode: str, placed: str = "eu-west-1") -> Dict[str, Any]:
    """The Flink example under a policy of the EU, its job's clients set to a region outside."""
    contract = _flink()
    contract["sovereignty"] = {
        "jurisdiction": "EU",
        "allowedRegions": ["eu-west-1"],
        "enforcementMode": mode,
    }
    contract["exposes"][0]["binding"]["location"]["region"] = placed
    flink = contract["builds"][0]["properties"]["parameters"]["flink"]
    flink["catalogProperties"] = {"client.region": "us-east-1"}
    return contract


_TOLD = "catalogProperties.client.region"


@pytest.mark.parametrize("command", COMMANDS, ids=lambda c: c.split(" contract")[0])
@pytest.mark.parametrize(
    "mode, placed",
    [("strict", "eu-west-1"), ("advisory", "eu-west-1"), ("strict", "{{ env.LR }}")],
    ids=["strict", "advisory", "templated"],
)
def test_the_region_of_a_managed_job_is_seen_in_both_versions(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
    caplog: Any,
    mode: str,
    placed: str,
    command: str,
) -> None:
    monkeypatch.setenv("LR", "eu-west-1")
    old = _sovereign(mode, placed)

    before = _run(work, monkeypatch, old, command, capsys, caplog, "old")
    after = _run(work, monkeypatch, _moved(old), command, capsys, caplog, "new")

    assert after[0] == before[0]
    assert (_TOLD in after[1]) is (_TOLD in before[1])
    if command in (VALIDATE, PLAN, APPLY, FLINK_FILES) and not (
        mode == "advisory" and command == PLAN
    ):
        assert _TOLD in after[1]
        if mode == "strict":
            assert after[0] != 0


def test_the_gate_of_a_saved_plan_sees_the_region_in_both_versions(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any
) -> None:
    old = _sovereign("advisory")
    said: List[str] = []
    for folder, contract in (("old", old), ("new", _moved(old))):
        assert _run(work, monkeypatch, contract, PLAN, capsys, caplog, folder)[0] == 0
        command = "apply plan.json --dry-run"
        said.append(_run(work, monkeypatch, contract, command, capsys, caplog, folder)[1])

    assert [_TOLD in each for each in said] == [True, True]
