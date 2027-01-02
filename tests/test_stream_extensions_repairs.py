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

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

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


# ── a job that nothing would run ──────────────────────────────────────────────


def _no_management(sql: bool, *, moved: bool = True) -> Dict[str, Any]:
    """The Flink example whose author left ``flinkManagement`` out."""
    contract = _flink()
    if sql:
        contract["builds"][0]["properties"]["sql"] = "SELECT event_id FROM source"
    if not moved:
        del contract["builds"][0]["properties"]["parameters"]["flink"]["management"]
        return contract
    new = _moved(contract)
    del new["builds"][0]["extensions"][STREAMS]["flinkManagement"]
    return new


_COMPILING = (VALIDATE, PLAN, APPLY, FLINK_FILES)


@pytest.mark.parametrize("command", _COMPILING, ids=lambda c: c.split(" contract")[0])
def test_a_job_that_nothing_would_run_is_refused(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any, command: str
) -> None:
    code, said = _run(work, monkeypatch, _no_management(True), command, capsys, caplog)

    assert code != 0
    assert "parameters.flink has deployment, maxSnapshotAgeSeconds, source" in said
    assert f"flinkManagement in extensions.{STREAMS} (operator or session)" in said
    assert "builds[ingest-orders].properties.parameters.flink" in said
    assert "somebody else runs" in said
    assert "management: must be one of" not in said
    old = _no_management(True, moved=False)
    assert _run(work, monkeypatch, old, command, capsys, caplog, "old")[0] == code


@pytest.mark.parametrize("command", _COMPILING, ids=lambda c: c.split(" contract")[0])
def test_a_missing_sql_names_flink_management(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any, command: str
) -> None:
    code, said = _run(work, monkeypatch, _no_management(False), command, capsys, caplog)

    assert code != 0
    assert f"flinkManagement in extensions.{STREAMS}" in said
    assert "is a required property" not in said
    # apply reads no schema: there the lane itself refuses the job.
    assert (command == APPLY) is ("sql is missing and nothing stands in for it" not in said)


def test_a_missing_sql_without_any_extension_names_it_too(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any
) -> None:
    contract = _no_management(False)
    del contract["builds"][0]["extensions"]
    del contract["requiredExtensions"]

    code, said = _run(work, monkeypatch, contract, VALIDATE, capsys, caplog)

    assert code != 0 and f"flinkManagement in extensions.{STREAMS}" in said


@pytest.mark.parametrize(
    "parameters", [{"parallelism": 2}, {}, {"restart-strategy": "none"}], ids=str
)
def test_other_settings_of_flink_are_nobody_s_business(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any, parameters: Any
) -> None:
    contract = _no_management(True)
    contract["builds"][0]["properties"]["parameters"] = {"flink": parameters}
    del contract["builds"][0]["extensions"]
    del contract["requiredExtensions"]

    assert managed_builds(ext.for_engines(contract)) == []
    assert _run(work, monkeypatch, contract, VALIDATE, capsys, caplog)[0] == 0


def test_a_build_that_is_no_flink_job_keeps_its_settings() -> None:
    contract = _no_management(True)
    contract["builds"][0].update(engine="sql", properties={"sql": "SELECT 1", "parameters": {}})
    contract["builds"][0]["properties"]["parameters"]["flink"] = {"source": {}}

    assert lane_config(contract, contract["builds"][0]) is None


def test_the_settings_of_the_lane_are_those_of_its_targets() -> None:
    from fluid_build.streaming.compiler import lane_settings

    flink = _flink()["builds"][0]["properties"]["parameters"]["flink"]

    assert lane_settings(flink) == ["deployment", "maxSnapshotAgeSeconds", "source"]
    assert lane_settings({"session": {}, "catalogAuth": {}, "management": "session", "x": 1}) == [
        "catalogAuth",
        "session",
    ]
    assert lane_settings("a text") == []


# ── the map keys of a stream ──────────────────────────────────────────────────


def _without_required_on_map_keys(node: Any) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("key"), dict):
            node["key"].pop("required", None)
        for value in node.values():
            _without_required_on_map_keys(value)
    elif isinstance(node, list):
        for value in node:
            _without_required_on_map_keys(value)


def test_a_map_key_of_a_stream_needs_no_required(
    work: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any
) -> None:
    contract = _moved(_flink())
    _without_required_on_map_keys(contract["builds"][0]["extensions"][STREAMS]["stream"])
    _without_required_on_map_keys(contract["exposes"])

    assert _run(work, monkeypatch, contract, VALIDATE, capsys, caplog)[0] == 0
    assert _run(work, monkeypatch, contract, FLINK_FILES, capsys, caplog)[0] == 0


def test_the_map_keys_of_a_stream_s_key_are_filled_in_too() -> None:
    from fluid_build._contract_loader import _normalize_map_keys

    tags = {"name": "tags", "type": "map", "key": {"type": "string"}, "value": {"type": "string"}}
    stream = {"schema": [dict(tags)], "key": {"format": "json", "schema": [dict(tags)]}}
    build = {"id": "a", "extensions": {STREAMS: {"stream": stream}}}

    read = _normalize_map_keys({"fluidVersion": PREVIEW, "builds": [build]})

    filled = read["builds"][0]["extensions"][STREAMS]["stream"]
    assert filled["schema"][0]["key"]["required"] is True
    assert filled["key"]["schema"][0]["key"]["required"] is True
    assert stream["key"]["schema"][0]["key"] == {"type": "string"}, "what came in is not changed"


# ── a finding is said once ────────────────────────────────────────────────────


def _named_after_variables(variable: str) -> Tuple[Dict[str, Any], str]:
    """A contract of 0.8.0 with a setting that names ``variable``, and where its author wrote
    it: a topic setting for a credential's name, a Spark setting for any other."""
    if variable == "SEG":
        contract = copy.deepcopy(SPARK_STREAM)
        spark = contract["builds"][0]["properties"]["parameters"]["spark"]
        spark.update(
            executionRoleArn="arn:aws:iam::000000000001:role/orders",
            applicationId="00fexampleapp0001",
            sparkConf={"spark.custom.segment": "{{ env.SEG }}"},
        )
        place = f"builds[0].extensions.{ext.SPARK}.parameters.sparkConf.spark.custom.segment"
    else:
        contract = _topics()
        topic = contract["exposes"][0]["binding"]["properties"]["topic"]
        topic["config"] = {"segment.ms": "{{ env.%s }}" % variable}
        place = f"exposes[0].binding.extensions.{ext.KAFKA}.topic.config.segment.ms"
    return _moved(contract), place


@pytest.mark.parametrize(
    "variable, command",
    [
        ("DB_PASSWORD", VALIDATE),
        ("DB_PASSWORD", PLAN),
        ("DB_PASSWORD", IAC + " --provider kafka"),
        ("SEG", VALIDATE),
        ("SEG", IAC),
        ("SEG", APPLY),
    ],
    ids=str,
)
def test_a_place_is_said_once(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
    caplog: Any,
    variable: str,
    command: str,
) -> None:
    contract, place = _named_after_variables(variable)

    _code, said = _run(work, monkeypatch, contract, command, capsys, caplog)

    # A typed error is drawn in a box that breaks a long place: the box and the spaces go.
    bare = re.sub("\x1b\\[[0-9;]*m|[\\s\u2500-\u257f]", "", said)
    assert place in bare, said
    for twice in (
        f"{place},{place}",
        f"{place}needs{variable};{place}",
        f"{variable}at{place};{variable}at{place}",
    ):
        assert twice not in bare


def test_a_secret_reference_is_one_site() -> None:
    contract = copy.deepcopy(SPARK_STREAM)
    contract["builds"][0]["properties"]["stream"]["registry"] = {
        "kind": "confluent",
        "url": "https://registry.example.com",
        "auth": {"secretRef": "plain"},  # pragma: allowlist secret - a bad reference, no value
    }
    old = [site.pointer for site in secret_ref_sites(contract)]

    read = ext.for_engines(_moved(contract))

    assert [site.pointer for site in secret_ref_sites(read)] == old
    written = [site.pointer for site in secret_ref_sites(_moved(contract))]
    assert len(written) == 1 and STREAMS in written[0]


def test_a_walk_of_the_written_form_passes_nothing_over(work: Path) -> None:
    from fluid_build._read_once import read_once

    written, _place = _named_after_variables("SEG")

    assert read_once(written) is written
    assert json.dumps(read_once(ext.for_engines(written))).count("{{ env.SEG }}") == 1
