# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A masked expose named like an input table still passes ``fluid verify --strict``.

The local planner gives such an expose's copy its own action id (``<id>__expose``). The masking
check of the written file, and the verify dimension that reads it, find the expose by its
``exposeId`` and never by that action id. These rows run the real CLI on one contract: apply, then
``verify --strict``, with the copy's masked column holding values of its strategy's shape (pass)
and not (refused at apply, nothing in place).
"""

from __future__ import annotations

import copy
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest
import yaml

pytest.importorskip("duckdb")

from tests.providers.test_local_plan_name_clash import CONTRACT  # noqa: E402

pytestmark = pytest.mark.integration

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _fluid(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env: Dict[str, str] = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_REPO_ROOT), env.get("PYTHONPATH")]))
    env["COLUMNS"] = "200"
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _project(root: Path, names: Dict[int, str]) -> None:
    contract = copy.deepcopy(CONTRACT)
    contract["exposes"][1]["policy"] = {
        "privacy": {"masking": [{"column": "name", "strategy": "hash"}]}
    }
    (root / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    lines = ["member_id,name"] + [f"{i},{n}" for i, n in names.items()]
    (root / "members.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def test_the_copy_with_a_masked_column_applies_and_passes_strict_verify(tmp_path: Path) -> None:
    _project(tmp_path, {1: _hashed("a"), 2: _hashed("b")})
    applied = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=tmp_path)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert (tmp_path / "runtime" / "out" / "raw_copy.csv").is_file()
    verified = _fluid("verify", "contract.fluid.yaml", "--strict", cwd=tmp_path)
    out = verified.stdout + verified.stderr
    assert verified.returncode == 0, out
    assert "every non-null value has its strategy's shape: name (hash)" in out
    assert "__expose" not in out


def test_a_copy_whose_masked_column_has_the_wrong_shape_is_refused_at_apply(
    tmp_path: Path,
) -> None:
    _project(tmp_path, {1: "Ann", 2: "Bo"})
    applied = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=tmp_path)
    out = applied.stdout + applied.stderr
    assert "local_masking_unapplied" in out, out
    assert "members_raw" in out
    assert "__expose" not in out
    assert not (tmp_path / "runtime" / "out" / "raw_copy.csv").exists()
