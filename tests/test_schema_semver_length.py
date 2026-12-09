# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``$defs/semver`` is bounded to 256 characters, as the npm semver package bounds a version.

The pattern allowed a version of any length, so a pre-release or build part could be
megabytes long; every field that refers to the definition (an expose's ``version``, a
dependency's) now refuses it.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

ROOT = Path(__file__).parents[1]


def _contract(version: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "example.library_loans",
        "name": "Library loans",
        "domain": "library",
        "metadata": {"layer": "Bronze", "owner": {"team": "circulation-team"}},
        "exposes": [
            {
                "exposeId": "loans",
                "version": version,
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "runtime/out/loans.parquet"},
                },
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
        ],
    }


def _validate(contract: Dict[str, Any]):
    return FluidSchemaManager().validate_contract(copy.deepcopy(contract), offline_only=True)


def _version_of(length: int) -> str:
    head = "1.0.0-"
    return head + "a" * (length - len(head))


def test_a_256_character_semver_is_accepted() -> None:
    version = _version_of(256)
    assert len(version) == 256
    result = _validate(_contract(version))
    assert result.is_valid, result.errors


def test_a_257_character_semver_is_refused_naming_the_field() -> None:
    result = _validate(_contract(_version_of(257)))
    assert not result.is_valid
    assert any("exposes[0].version" in e or "version" in e for e in result.errors), result.errors


def test_an_ordinary_version_still_passes() -> None:
    assert _validate(_contract("1.2.3+build.5")).is_valid


@pytest.mark.parametrize(
    "path",
    sorted(
        p
        for p in (ROOT / "examples").rglob("contract.fluid.yaml")
        if "node_modules" not in p.parts and ".venv" not in p.parts
    ),
    ids=lambda p: str(p.relative_to(ROOT / "examples")),
)
def test_no_shipped_example_carries_a_version_over_the_bound(path: Path) -> None:
    document = yaml.safe_load(path.read_text("utf-8"))

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "version" and isinstance(value, str):
                    assert len(value) <= 256, f"{path}: version of {len(value)} characters"
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(document)
