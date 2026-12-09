# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate --format json``: a masking or perturbation finding carries its own ``fix``.

Each of these findings is recorded under the privacy block's event, whose catalog advice is about
``maxRho`` and the columns the block lists. That advice is wrong for a masking rule or a
perturbation setting, so each check gives the advice that fits it, and the privacy block's own
check keeps the catalog's.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

from fluid_build.providers.local.planner import LOCAL_MASKING_ERROR_FIX, LOCAL_MASKING_NOTE_FIX
from tests.distortion import _gym
from tests.profiler.test_cell_perturbation import contract as perturbation_contract
from tests.providers.test_local_masking_refusal import PLAIN_SQL, _contract, _sql_build

pytestmark = pytest.mark.integration

CATALOG_FIX = "Name an expose and a column the contract declares in the privacy block"


def _narrow_scale() -> Dict[str, Any]:
    doc = copy.deepcopy(_gym.CONTRACT)
    dues = next(e for e in doc["exposes"] if e["exposeId"] == "dues")
    for rule in dues["policy"]["privacy"]["masking"]:
        if rule["strategy"] == "scale":
            rule["params"] = {"minPercent": 14, "maxPercent": 15}
    return doc


def _issues(tmp_path: Path, contract: Dict[str, Any]) -> List[Dict[str, Any]]:
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    run = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", "validate", "contract.fluid.yaml"]
        + ["--format", "json"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
    )
    return json.loads(run.stdout)["issues"]


def _fix_of(issues: List[Dict[str, Any]], severity: str, text: str) -> str:
    found = [i for i in issues if i["severity"] == severity and text in i["message"]]
    assert found, [(i["severity"], i["message"][:80]) for i in issues]
    return found[0]["fix"]


CASES: List[Tuple[str, Any, str, str, str]] = [
    (
        "local note",
        lambda: _contract(_sql_build(PLAIN_SQL), strategy="hash"),
        "note",
        "declares masking on email",
        LOCAL_MASKING_NOTE_FIX,
    ),
    (
        "local error",
        lambda: _contract(_sql_build(PLAIN_SQL), strategy="scale"),
        "error",
        "the local apply cannot check",
        LOCAL_MASKING_ERROR_FIX,
    ),
    (
        "family warning",
        lambda: copy.deepcopy(_gym.CONTRACT),
        "warning",
        "names no params.family",
        "Name the family in params.family, so the rule keeps its parameters when the contract "
        "is edited.",
    ),
    (
        "threat note",
        lambda: copy.deepcopy(_gym.CONTRACT),
        "note",
        "protects against casual reading",
        "Set a contributorKey and a wider band on scale and shift rules, or use another "
        "strategy for a column that analysis of the released data could expose.",
    ),
    (
        "rule error",
        _narrow_scale,
        "error",
        "never narrow",
        "Change the rule's params to what the message names (the band, a bound, the family or "
        "the secret source).",
    ),
    (
        "perturbation refusal",
        lambda: perturbation_contract(key=None),
        "error",
        "contributorKey",
        "Change the setting the message names (contributorKey, groupBy, basePercent, the secret "
        "source, or the column's type and scale), or give every expose over the same binding "
        "that declares the column the same treatment.",
    ),
]


@pytest.mark.parametrize(
    "build,severity,text,expected", [c[1:] for c in CASES], ids=[c[0] for c in CASES]
)
def test_a_finding_carries_its_own_fix(
    tmp_path: Path, build: Any, severity: str, text: str, expected: str
) -> None:
    fix = _fix_of(_issues(tmp_path, build()), severity, text)

    assert "maxRho" not in fix
    assert fix == expected


def test_the_privacy_block_check_keeps_the_catalog_fix(tmp_path: Path) -> None:
    contract = _contract(_sql_build(PLAIN_SQL), strategy="hash")
    contract["privacy"] = {
        "maxRho": 0.5,
        "sensitiveColumns": [{"expose": "nope", "column": "email"}],
    }

    issues = _issues(tmp_path, contract)

    found = [i for i in issues if i["code"] == "ERR_CONTRACT_PRIVACY" and "'nope'" in i["message"]]
    assert found, [(i["severity"], i["message"][:80]) for i in issues]
    assert all(i["fix"].startswith(CATALOG_FIX) for i in found)
