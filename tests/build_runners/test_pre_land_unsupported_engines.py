# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A build on an engine that runs no pre-land hook must not name one.

Only ``execute_duckdb_build`` builds a hook chain from ``properties.preLand``. The other
acquisition engines never read it, so a contract that named ``dlp_scan`` on a dlt build landed
its rows with no scan and said nothing. ``fluid validate``, ``fluid plan`` and ``fluid apply``
refuse it now, and so does the dispatcher for a contract that reached it another way.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

ENGINES = ["dlt", "meltano", "airbyte", "kafka-connect", "debezium"]
HOOKS = ["dlp_scan", "tokenize_pii"]


def _contract(engine: str, pre_land: List[str]) -> Dict[str, Any]:
    properties: Dict[str, Any] = {
        "source": {
            "kind": "filesystem",
            "connection": {"uri": "members.csv"},
            "mode": "full_refresh",
            "reader": {"format": "csv", "options": {"header": True}},
            "streams": ["members"],
        },
        "sink": {"format": "parquet"},
    }
    if pre_land:
        properties["preLand"] = pre_land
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
                "properties": properties,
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


def _validate(contract: Dict[str, Any]) -> Any:
    return FluidSchemaManager().validate_contract(contract, "0.7.5", offline_only=True)


def _pre_land_errors(result: Any) -> List[str]:
    return [e for e in result.errors if "properties.preLand names" in e]


# ── the check every command shares ───────────────────────────────────────


@pytest.mark.parametrize("engine", ENGINES)
def test_a_build_on_an_engine_that_runs_no_hook_is_refused(engine: str) -> None:
    result = _validate(_contract(engine, HOOKS))

    assert not result.is_valid
    (message,) = _pre_land_errors(result)
    assert "builds[0] 'ingest_members'" in message
    assert "dlp_scan and tokenize_pii" in message
    assert f"the {engine} runner does not run pre-land hooks" in message
    assert "Only builds on the duckdb engine run them today" in message
    assert result.issue_meta[message][:2] == (
        "contract_pre_land_hooks_unsupported",
        "/builds/0/properties/preLand",
    )


def test_the_message_as_a_person_reads_it() -> None:
    """The upgrade note quotes this, so a change is a decision."""
    (message,) = _pre_land_errors(_validate(_contract("dlt", HOOKS)))

    assert message == (
        "builds[0] 'ingest_members': properties.preLand names dlp_scan and tokenize_pii, and the "
        "dlt runner does not run pre-land hooks. Only builds on the duckdb engine run them "
        "today, so this build would land its rows without them and nothing would say so. Run "
        "the build on the duckdb engine, or remove preLand from it once you have decided that "
        "no hook should run."
    )


def test_a_duckdb_build_of_another_pattern_is_refused_with_its_own_words() -> None:
    """The duckdb runner that starts the hooks is the acquisition runner: another pattern on the
    same engine is not run by it."""
    contract = _contract("duckdb", ["dlp_scan"])
    contract["builds"][0]["pattern"] = "embedded-logic"

    (message,) = _pre_land_errors(_validate(contract))

    assert message == (
        "builds[0] 'ingest_members': properties.preLand names dlp_scan, and a build of pattern "
        "'embedded-logic' does not run pre-land hooks, though its engine is duckdb. Only "
        "acquisition builds on the duckdb engine run them today, so this build would land its "
        "rows without it and nothing would say so. Make it an acquisition build, or remove "
        "preLand from it once you have decided that no hook should run."
    )


def test_a_duckdb_build_with_no_pattern_is_refused_in_plain_words() -> None:
    contract = _contract("duckdb", ["dlp_scan"])
    del contract["builds"][0]["pattern"]

    (message,) = _pre_land_errors(_validate(contract))

    assert "and a build with no pattern does not run pre-land hooks" in message


def test_one_hook_is_named_in_the_singular() -> None:
    (message,) = _pre_land_errors(_validate(_contract("meltano", ["dlp_scan"])))

    assert "names dlp_scan, and" in message and "without it and nothing" in message


def test_a_duckdb_build_may_name_every_hook() -> None:
    result = _validate(
        _contract("duckdb", ["dlp_scan", "tokenize_pii", "quality_gate", "emit_lineage_input"])
    )

    assert result.is_valid and _pre_land_errors(result) == []


@pytest.mark.parametrize("engine", ENGINES)
def test_a_build_that_names_no_hook_is_not_affected(engine: str) -> None:
    assert _pre_land_errors(_validate(_contract(engine, []))) == []


def test_only_the_build_that_names_a_hook_is_refused() -> None:
    contract = _contract("duckdb", ["dlp_scan"])
    second = _contract("dlt", ["dlp_scan"])["builds"][0]
    second["id"] = "ingest_visits"
    contract["builds"].append(second)

    result = _validate(contract)

    (message,) = _pre_land_errors(result)
    assert message.startswith("builds[1] 'ingest_visits':")
    assert result.issue_meta[message][1] == "/builds/1/properties/preLand"


# ── every command that reads the contract ────────────────────────────────


def _fluid(tmp_path: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    env = {k: v for k, v in os.environ.items() if k != "FLUID_PII_TOKENIZATION_KEY"}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=300,
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "members.csv").write_text("id,email\n1,reader@example.com\n", encoding="utf-8")
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract("dlt", HOOKS), sort_keys=False), encoding="utf-8"
    )
    return tmp_path


def _said(done: "subprocess.CompletedProcess[str]") -> str:
    return " ".join((done.stdout + done.stderr).split())


def test_fluid_validate_refuses_it(project: Path) -> None:
    done = _fluid(project, "validate", "contract.fluid.yaml")

    assert done.returncode == 1, done.stderr[-600:]
    assert "the dlt runner does not run pre-land hooks" in _said(done)


def test_fluid_plan_refuses_it_and_writes_no_plan(project: Path) -> None:
    done = _fluid(project, "plan", "contract.fluid.yaml", "--out", "plan.json")

    assert done.returncode != 0, done.stderr[-600:]
    assert "the dlt runner does not run pre-land hooks" in _said(done)
    assert not (project / "plan.json").exists()


def test_fluid_apply_refuses_it_before_any_build_runs(project: Path) -> None:
    done = _fluid(project, "apply", "contract.fluid.yaml", "--mode", "amend-and-build", "--yes")

    assert done.returncode != 0, done.stderr[-600:]
    assert "the dlt runner does not run pre-land hooks" in _said(done)
    assert not (project / "out").exists()


# ── the dispatcher, for a contract that got there another way ────────────


def test_the_dispatcher_spells_out_a_control_character_of_the_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.build_runners import base

    contract = _contract("dlt", ["dlp_scan"])
    contract["builds"][0]["properties"]["preLand"] = ["dlp_scan\x1b[31m"]
    contract["builds"][0]["engine"] = "dlt"

    assert (
        base._execute_acquisition_build(contract["builds"][0], contract, tmp_path, dry_run=False)
        == 1
    )

    shown = capsys.readouterr().out
    assert "\x1b" not in shown and "dlp_scan" in shown


def test_the_dispatcher_refuses_it_without_loading_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from fluid_build.build_runners import base

    # importing this would raise: the refusal comes before the runner is touched
    monkeypatch.setitem(base._ACQUISITION_RUNNER_REGISTRY, "dlt", (".no_such_runner", "x"))
    contract = _contract("dlt", HOOKS)

    assert (
        base._execute_acquisition_build(contract["builds"][0], contract, tmp_path, dry_run=False)
        == 1
    )

    shown = " ".join(capsys.readouterr().out.split())
    assert "ingest_members" in shown and "dlp_scan and tokenize_pii" in shown
    assert "the dlt runner does not run pre-land hooks" in shown
