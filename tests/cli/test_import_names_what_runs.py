# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""An import says what the documents bring that ``fluid apply`` would run.

A bundle can come from somebody else, and its ODCS files can carry builds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli._import_runs import what_runs
from fluid_build.providers.odps_standard import BitolOdpsProvider

pytestmark = pytest.mark.unit

NOTE = "read them before you apply"


def _contract(**extra: Any) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gym.visits",
        "name": "Gym visits",
        "metadata": {"layer": "Silver", "owner": {"team": "front-desk"}},
        "exposes": [
            {
                "exposeId": "visits",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/visits.parquet"},
                },
                "contract": {"schema": [{"name": "visit_id", "type": "string"}]},
            }
        ],
        **extra,
    }


BUILDS = [
    {"id": "load", "pattern": "embedded-logic", "engine": "python", "outputs": ["visits"]},
    {"id": "model", "pattern": "hybrid-reference", "engine": "dbt", "outputs": ["visits"]},
]


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    out = tmp_path / "bundle"
    BitolOdpsProvider().render(_contract(builds=BUILDS), out_dir=out)
    return out


@pytest.fixture
def quiet_bundle(tmp_path: Path) -> Path:
    out = tmp_path / "bundle"
    BitolOdpsProvider().render(_contract(), out_dir=out)
    return out


def test_odps_import_names_them_on_stderr_and_keeps_stdout_clean(
    bundle: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["odps", "import", str(bundle)]) == 0

    captured = capsys.readouterr()
    assert "2 builds (dbt, python)" in captured.err and NOTE in captured.err
    assert NOTE not in captured.out
    assert yaml.safe_load(captured.out)["id"] == "gym.visits"


def test_odcs_import_names_them_on_stderr(
    bundle: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    document = next(bundle.glob("*.odcs.yaml"))

    assert main(["odcs", "import", str(document), "-o", "back.fluid.yaml"]) == 0

    captured = capsys.readouterr()
    assert "2 builds (dbt, python)" in captured.err and NOTE in captured.err
    assert NOTE not in captured.out


@pytest.mark.parametrize("command", ["odps", "odcs"])
def test_nothing_is_said_when_nothing_runs(
    quiet_bundle: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: Any,
    command: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    source = quiet_bundle if command == "odps" else next(quiet_bundle.glob("*.odcs.yaml"))

    assert main([command, "import", str(source), "-o", "back.fluid.yaml"]) == 0

    assert NOTE not in capsys.readouterr().err


@pytest.mark.parametrize(
    ("contract", "expected"),
    [
        ({}, []),
        ({"build": BUILDS[1]}, ["1 build (dbt)"]),
        ({"orchestration": {"engine": "airflow"}}, ["1 orchestration block"]),
        (
            {"environments": {"prod": {"builds": BUILDS}, "dev": {"domain": "gym"}}},
            ["1 environment overlay with such blocks"],
        ),
        (
            {"exposes": [{"binding": {"properties": {"query": "select 1"}}}, "x"]},
            ["1 view query"],
        ),
        ({"builds": ["x", {"engine": 5}]}, ["2 builds (unknown)"]),
        ({"builds": 5, "environments": 5, "exposes": 5}, []),
    ],
)
def test_what_counts(contract: Dict[str, Any], expected: Any) -> None:
    assert what_runs(contract) == expected


def test_no_text_of_the_document_reaches_the_line() -> None:
    marker = "\x1b[2Jpwned"
    build = {
        "engine": "sql",
        "pattern": "embedded-logic",
        "properties": {"sql": "select 1"},
        "execution": {"runtime": {"platform": marker}},
    }

    assert marker not in " ".join(what_runs({"builds": [build, {"engine": marker}]}))
