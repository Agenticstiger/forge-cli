# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every bundled template passes ``fluid validate`` and, once applied, ``fluid verify --strict``.

The first run a new user is told to do is ``init``, ``apply``, ``verify``. The customer-360
quickstart used to end that sequence in a CRITICAL mismatch: its ``high_value_customers``
expose declared six columns while the stage that fills it selected ten. Applying the
templates (``test_bundled_templates_apply_locally``) proved the rows land; nothing proved
the contract describes the rows it lands. This sweep does, for every template and on its own
sample data, and ``--strict`` makes a mismatch a failing exit code.

A template that cannot pass is listed in ``CANNOT_VERIFY`` with the reason; every entry is
asserted to really fail, so the list cannot rot, and it is empty today.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Dict

import pytest

import fluid_build

pytest.importorskip("duckdb")

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = Path(fluid_build.__file__).parent / "templates"

TEMPLATES = sorted(p.parent.name for p in TEMPLATES_DIR.glob("*/contract.fluid.yaml"))

#: ``{template name: why ``verify --strict`` cannot pass on it}``. Each entry is asserted to fail.
CANNOT_VERIFY: Dict[str, str] = {}


def _fluid(*args: str, cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess:
    env = os.environ.copy()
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
        timeout=timeout,
    )


def _scaffold(tmp_path: Path, *init_args: str) -> Path:
    scratch = tmp_path / "scratch"
    scratch.mkdir(parents=True)
    res = _fluid("init", "proj", *init_args, "--yes", cwd=scratch)
    assert res.returncode == 0, res.stdout + res.stderr
    project = scratch / "proj"
    assert (project / "contract.fluid.yaml").is_file()
    return project


def _walk(project: Path):
    steps = [
        ("validate", ["validate", "contract.fluid.yaml"]),
        ("apply", ["apply", "contract.fluid.yaml", "--yes"]),
        ("verify", ["verify", "contract.fluid.yaml", "--strict"]),
    ]
    for label, argv in steps:
        res = _fluid(*argv, cwd=project)
        yield label, res


def test_the_template_list_is_not_empty() -> None:
    assert len(TEMPLATES) >= 13  # a glob that finds nothing would make the sweep pass vacuously


@pytest.mark.parametrize("name", [t for t in TEMPLATES if t not in CANNOT_VERIFY])
def test_template_validates_applies_and_verifies_strict(tmp_path: Path, name: str) -> None:
    project = _scaffold(tmp_path, "--template", name)
    for label, res in _walk(project):
        assert res.returncode == 0, f"{name}: fluid {label} exited {res.returncode}\n" + (
            res.stdout + res.stderr
        )


def test_the_quickstart_verifies_strict_with_every_expose_matching(tmp_path: Path) -> None:
    project = _scaffold(tmp_path, "--quickstart")
    outcomes = dict(_walk(project))
    for label, res in outcomes.items():
        assert res.returncode == 0, f"fluid {label} exited {res.returncode}\n" + (
            res.stdout + res.stderr
        )
    summary = outcomes["verify"].stdout
    assert "Match: 2" in summary and "Mismatch: 0" in summary, summary
    assert "Error:" not in summary, summary


def test_the_quickstart_passes_fluid_test_as_generated(tmp_path: Path) -> None:
    """The first command after ``apply`` that a new user runs. Two ``valid_values`` rules once
    declared no allowed values, so ``fluid test`` exited 1 on a project nobody had edited."""
    project = _scaffold(tmp_path, "--quickstart")
    applied = _fluid("apply", "contract.fluid.yaml", "--yes", cwd=project)
    assert applied.returncode == 0, applied.stdout + applied.stderr

    res = _fluid("test", "contract.fluid.yaml", cwd=project)

    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "Data-quality rules: 5/5 passed" in out, out
    assert "declares no allowed values" not in out, out


def test_every_listed_template_really_cannot_verify(tmp_path: Path) -> None:
    # One test over the whole dict (not a parametrization, which an empty dict would skip).
    for name, reason in CANNOT_VERIFY.items():
        assert name in TEMPLATES, f"{name} is no bundled template: remove it from the dict"
        project = _scaffold(tmp_path / name, "--template", name)
        codes = [res.returncode for _, res in _walk(project)]
        assert any(codes), f"{name} now verifies strict: remove it from CANNOT_VERIFY ({reason})"
