# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``--env <name>`` that is none of the contract's environments is a finding.

It was a log line, and ``--strict`` reads the findings, so a mistyped environment validated the
base contract and exited 0; ``fluid bundle`` records it, so the bundle fails alike. ``dev``, and
an environment named after a platform the base binds to, are the base. A contract with no
environment at all has nothing the name could have missed: there it stays a log line.
"""

from __future__ import annotations

import json
import logging
import tarfile
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pytest
import yaml

from fluid_build import loader
from fluid_build.cli import main

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _nothing_said_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(loader, "_NOTED_MISSING_OVERLAYS", set())


def _write(root: Path, *, overlays: Sequence[str] = (), **fields: Any) -> str:
    """A gym's contract, bound to local files, with an overlay file for each of ``overlays``."""
    document: Dict[str, Any] = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gym.visits",
        "name": "Gym visits",
        "description": "Visits of a gym's members.",
        "domain": "gym",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "visits.csv"},
                },
                "contract": {"schema": [{"name": "visit_id", "type": "string"}]},
            }
        ],
        **fields,
    }
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    for env in overlays:
        (root / "overlays").mkdir(exist_ok=True)
        (root / "overlays" / f"{env}.yaml").write_text(f"description: Visits in {env}.\n")
    return str(path)


@pytest.fixture
def contract(tmp_path: Path) -> str:
    """The contract with one overlay, ``prod``."""
    return _write(tmp_path, overlays=["prod"])


def _findings(capsys: pytest.CaptureFixture[str]) -> List[Dict[str, Any]]:
    return json.loads(capsys.readouterr().out)["issues"]


def test_a_mistyped_env_fails_strict_and_names_the_overlays_there_are(
    contract: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["validate", contract, "--env", "prdo", "--strict", "--format", "json"]) == 1

    (issue,) = [i for i in _findings(capsys) if "overlay_not_found" in i["message"]]
    assert issue["code"] == "ERR_CONTRACT_OVERLAY_MISSING"
    assert issue["severity"] == "warning"
    assert "--env 'prdo' matched no overlay" in issue["message"]
    assert "Overlays that exist: prod." in issue["message"]


def test_without_strict_it_is_a_warning_said_once_and_not_logged(
    contract: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["validate", contract, "--env", "prdo", "--format", "json"]) == 0

    printed = capsys.readouterr()
    issues = json.loads(printed.out)["issues"]
    assert len([i for i in issues if "overlay_not_found" in i["message"]]) == 1
    assert "overlay_not_found" not in printed.err


@pytest.mark.parametrize("env", ["prod", "dev", "local"])
def test_an_env_with_an_overlay_or_that_is_the_base_passes_strict(contract: str, env: str) -> None:
    assert main(["validate", contract, "--env", env, "--strict"]) == 0


def test_an_env_named_after_the_bases_platform_is_the_base(
    contract: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="fluid.loader")

    loader.load_with_overlay(contract, "local")

    (record,) = [r for r in caplog.records if "overlay_" in r.getMessage()]
    assert record.levelno == logging.INFO
    assert "using the base contract (it binds to local)" in record.getMessage()


def test_a_command_that_does_not_collect_it_still_logs_it_once(
    contract: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="fluid.loader")

    with loader.collect_overlay_warnings(frozenset({"overlay_patch_retargeted"})) as taken:
        loader.load_with_overlay(contract, "prdo")
        loader.load_with_overlay(contract, "prdo")

    assert taken == []
    (record,) = [r for r in caplog.records if "overlay_not_found" in r.getMessage()]
    assert "it binds to local, not to 'prdo'" in record.getMessage()


# -- what the name could have missed -------------------------------------------------------


@pytest.mark.parametrize("env", ["prod", "staging"])
def test_a_contract_with_no_environment_passes_strict_for_any(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], env: str
) -> None:
    assert main(["validate", _write(tmp_path), "--env", env, "--strict"]) == 0

    printed = capsys.readouterr()
    said = " ".join((printed.out + printed.err).split())
    assert said.count("overlay_not_found: ") == 1
    assert "No environment settings were found for the contract" in said
    assert f"so --env {env!r} changes nothing in it" in said


def test_doctor_names_the_mistyped_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, overlays=["prod"])

    main(["doctor", "--contract", path, "--env", "prdo"])

    printed = capsys.readouterr()
    assert "--env 'prdo' matched no overlay" in " ".join((printed.out + printed.err).split())


@pytest.mark.parametrize("env, code", [("staging", 0), ("stagign", 1)])
def test_a_name_in_the_environments_block_is_one_of_its_environments(
    tmp_path: Path, env: str, code: int
) -> None:
    path = _write(tmp_path, environments={"staging": {}})

    assert main(["validate", path, "--env", env, "--strict"]) == code


@pytest.mark.parametrize(
    "overlays, code", [(["prod"], 1), ([], 0)], ids=["mistyped", "no environments"]
)
def test_a_bundle_fails_strict_where_the_contract_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], overlays: List[str], code: int
) -> None:
    path = _write(tmp_path, overlays=overlays)
    bundle = str(tmp_path / "bundle.tgz")
    assert main(["bundle", path, "--env", "prdo", "--format", "tgz", "--out", bundle]) == 0
    capsys.readouterr()

    assert main(["validate", bundle, "--env", "prdo", "--strict", "--format", "json"]) == code

    printed = capsys.readouterr().out
    assert ("overlay_not_found" in printed) is bool(code)
    with tarfile.open(bundle) as packed:
        manifest = packed.extractfile("MANIFEST.json")
        assert manifest is not None and str(tmp_path).encode() not in manifest.read()
