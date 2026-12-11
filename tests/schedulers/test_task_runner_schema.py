# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``builds[].execution.orchestration.airflow.taskRunner``: the schema rows and ``fluid validate``."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.schema_manager import FluidSchemaManager
from tests.cli._schedule_dag_fixtures import DEMO_CONTRACT

pytestmark = pytest.mark.unit

DIGEST = "sha256:" + "b" * 64
IMAGE = f"registry.example/library/loans@{DIGEST}"


def _contract(task_runner: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    doc = copy.deepcopy(yaml.safe_load(DEMO_CONTRACT))
    doc["fluidVersion"] = "0.7.7"
    doc["builds"][0]["properties"]["source"]["connection"].pop("password")
    if task_runner is not None:
        doc["builds"][0]["execution"]["orchestration"] = {
            "engine": "airflow",
            "airflow": {"taskRunner": task_runner},
        }
    return doc


def _errors(task_runner: Optional[Dict[str, Any]]) -> List[str]:
    result = FluidSchemaManager().validate_contract(
        _contract(task_runner), schema_version="0.7.7", offline_only=True
    )
    return [e for e in result.errors if "taskRunner" in e]


@pytest.mark.parametrize(
    "block",
    [
        None,
        {"kind": "bash"},
        {"kind": "container", "image": IMAGE},
        {"kind": "kubernetes", "image": IMAGE},
        {"kind": "container", "image": IMAGE, "release": "/release"},
        {"kind": "kubernetes", "image": IMAGE, "release": "/opt/releases/loans-2026.12"},
    ],
)
def test_a_good_block_is_accepted(block):
    assert _errors(block) == []


@pytest.mark.parametrize(
    "block, word",
    [
        ({"kind": "swarm", "image": IMAGE}, "swarm"),
        ({"kind": "container", "image": IMAGE, "namespace": "reading-room"}, "namespace"),
        ({"kind": "container", "image": "registry.example/library/loans:1.2"}, "match"),
        ({"kind": "container", "image": "registry.example/library/loans@sha256:abc"}, "match"),
        ({"kind": "container", "image": IMAGE.upper()}, "match"),
        ({"kind": "container", "image": 7}, "string"),
        ({"image": IMAGE}, "taskRunner"),
        ({"kind": "bash", "image": IMAGE}, "taskRunner"),
        ({"kind": "container", "image": IMAGE, "release": 7}, "string"),
        ({"kind": "container", "image": IMAGE, "release": "release"}, "match"),
        ({"kind": "container", "image": IMAGE, "release": "/"}, "match"),
        ({"kind": "container", "image": IMAGE, "release": "/a/../b"}, "match"),
        ({"kind": "container", "image": IMAGE, "release": "/a/.hidden"}, "match"),
        ({"kind": "container", "image": IMAGE, "release": "/a/{{ x }}"}, "match"),
        ({"kind": "container", "image": IMAGE, "release": "/" + "a" * 600}, "long"),
        ({"kind": "bash", "release": "/release"}, "taskRunner"),
        ({"release": "/release"}, "taskRunner"),
    ],
)
def test_a_bad_block_is_refused(block, word):
    errors = _errors(block)
    assert errors, block
    assert any(word in e for e in errors), errors


def test_an_unknown_key_is_still_refused_beside_the_release():
    errors = _errors({"kind": "container", "image": IMAGE, "release": "/release", "path": "/x"})
    assert errors and any("path" in e for e in errors)


def _validate(tmp_path: Path, block: Optional[Dict[str, Any]]) -> int:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_contract(block), sort_keys=False), encoding="utf-8")
    return int(main(["validate", str(path), "--offline"]))


def test_validate_accepts_a_good_block_and_flags_a_bad_one(tmp_path):
    good = _validate(tmp_path, {"kind": "container", "image": IMAGE})
    bad = _validate(tmp_path, {"kind": "swarm", "image": IMAGE})
    assert good == _validate(tmp_path, None)
    assert bad != good


def _top_level(block: Dict[str, Any]) -> Dict[str, Any]:
    doc = _contract(None)
    doc["orchestration"] = {"engine": "airflow", "airflow": {"taskRunner": block}}
    return doc


def test_validate_refuses_a_top_level_block_with_the_generators_message():
    from fluid_build.util.airflow_task_flags import MISPLACED_TASK_RUNNER

    result = FluidSchemaManager().validate_contract(
        _top_level({"kind": "container", "image": IMAGE}),
        schema_version="0.7.7",
        offline_only=True,
    )
    hits = [e for e in result.errors if MISPLACED_TASK_RUNNER in e]
    assert hits
    assert not result.is_valid


def test_the_same_block_under_a_build_still_validates():
    result = FluidSchemaManager().validate_contract(
        _contract({"kind": "container", "image": IMAGE}), schema_version="0.7.7", offline_only=True
    )
    assert result.is_valid


def test_the_generator_refuses_it_with_the_same_text():
    from fluid_build.schedulers.airflow import _container, fluid_apply
    from fluid_build.util.airflow_task_flags import MISPLACED_TASK_RUNNER

    with pytest.raises(fluid_apply.ScheduleRenderError) as caught:
        _container.declared_task_runners(_top_level({"kind": "bash"}))
    assert MISPLACED_TASK_RUNNER in str(caught.value)
