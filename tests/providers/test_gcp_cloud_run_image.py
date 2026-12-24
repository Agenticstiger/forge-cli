# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A planned Cloud Run service runs the image that the contract names, or is not planned."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

import pytest

from fluid_build.cli import main
from fluid_build.providers._plan_validation import PlanValidationError
from fluid_build.providers.gcp.plan.schedule import plan_schedule_actions

pytestmark = [pytest.mark.unit, pytest.mark.provider]

IMAGE = "europe-west1-docker.pkg.dev/garden-dev/jobs/readings:1.4"
TRIGGERS: Dict[str, Dict[str, Any]] = {
    "schedule": {"type": "schedule", "cron": "0 6 * * *"},
    "event": {"type": "event"},
    "manual": {"type": "manual"},
}


#: What a contract can hold under ``properties`` without naming an image.
UNSET = [None, [], "text", {}, {"image": None}, {"image": ""}, {"image": "  "}]


def _contract(trigger: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "garden.readings",
        "name": "Readings",
        "domain": "garden",
        "metadata": {"layer": "Gold", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS bed_id"},
                "outputs": ["readings"],
            }
        ],
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "binding": {
                    "platform": "gcp",
                    "format": "bigquery_table",
                    "location": {"project": "garden-dev", "dataset": "garden", "table": "readings"},
                },
                "contract": {"schema": [{"name": "bed_id", "type": "INTEGER"}]},
            }
        ],
        "execution": {"trigger": trigger},
    }


def _generate_iac(tmp_path: Path, contract: Dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.chdir(tmp_path)
    Path("contract.json").write_text(json.dumps(contract), encoding="utf-8")
    try:
        return int(main(["generate", "iac", "contract.json", "--out", "module"]) or 0)
    except SystemExit as exc:
        return int(exc.code or 0)


@pytest.mark.parametrize("kind", sorted(TRIGGERS))
@pytest.mark.parametrize("properties", UNSET)
def test_without_an_image_nothing_is_planned(kind: str, properties: Any) -> None:
    trigger = {**TRIGGERS[kind], "properties": properties}
    with pytest.raises(PlanValidationError, match=r"execution\.trigger\.properties\.image"):
        plan_schedule_actions(
            trigger, _contract(trigger), "garden-dev", "europe-west1", logging.getLogger("test")
        )


@pytest.mark.parametrize("kind", sorted(TRIGGERS))
def test_the_generated_module_runs_the_contracts_image(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract({**TRIGGERS[kind], "properties": {"image": IMAGE}})
    assert _generate_iac(tmp_path, contract, monkeypatch) == 0
    module = json.loads((tmp_path / "module" / "main.tf.json").read_text(encoding="utf-8"))
    [service] = module["resource"]["google_cloud_run_v2_service"].values()
    assert [c["image"] for c in service["template"]["containers"]] == [IMAGE]


@pytest.mark.parametrize("given", [{}, {"properties": None}, {"properties": []}])
@pytest.mark.parametrize("kind", sorted(TRIGGERS))
def test_without_an_image_no_module_is_written(
    kind: str,
    given: Dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An error the generator would take for a missing planner leaves the service out silently."""
    assert _generate_iac(tmp_path, _contract({**TRIGGERS[kind], **given}), monkeypatch) != 0
    assert not (tmp_path / "module").exists()
    said = capsys.readouterr()
    assert "execution.trigger.properties.image" in said.out + said.err
