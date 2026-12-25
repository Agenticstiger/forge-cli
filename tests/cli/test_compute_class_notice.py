# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid plan`` and ``fluid apply`` say that a build's compute class is not applied yet where
the build's runner applies none (a script build, an acquisition build), so a class never changes
nothing in silence; ``fluid validate`` adds no note."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main
from tests.cli.test_validate_compute_class import _POLICY, _contract

pytestmark = pytest.mark.unit

_NOTE = "compute class transform-small is checked by fluid validate but not applied yet"


def _script(**resources: Any) -> Dict[str, Any]:
    contract = _contract(**resources)
    (build,) = contract["builds"]
    build.update(pattern="hybrid-reference", engine="python", repository="./ingest")
    build["properties"] = {"model": "load"}
    return contract


def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    contract: Dict[str, Any],
    *argv: str,
) -> tuple:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    (tmp_path / "fluid.compute.yaml").write_text(_POLICY, encoding="utf-8")
    (tmp_path / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )
    code = main([argv[0], "contract.fluid.yaml", *argv[1:]])
    captured = capsys.readouterr()
    return code, " ".join((captured.out + captured.err).split())


def test_plan_says_the_class_is_not_applied_yet(tmp_path, monkeypatch, capsys) -> None:
    contract = _script(computeClass="transform-small")
    code, out = _run(tmp_path, monkeypatch, capsys, contract, "plan", "--out", str(tmp_path / "p"))
    assert code == 0, out
    assert out.count(_NOTE) == 1
    assert "SNOWFLAKE_WAREHOUSE" in out


def test_apply_says_it_before_anything_is_planned_on_the_cloud(
    tmp_path, monkeypatch, capsys
) -> None:
    from fluid_build.iac import runner

    # The note comes before apply needs ``tofu``: stand in for the binary, so the test reads the
    # same on a machine without it, and do not judge how the run ends.
    monkeypatch.setattr(runner, "tofu_path", lambda: "/usr/bin/tofu")
    monkeypatch.setattr(runner, "require_tofu_version", lambda: None)
    contract = _script(computeClass="transform-small")
    _code, out = _run(
        tmp_path, monkeypatch, capsys, contract, "apply", "--mode", "dry-run", "--yes"
    )
    assert out.count(_NOTE) == 1


def test_a_build_that_names_no_class_gets_no_note(tmp_path, monkeypatch, capsys) -> None:
    code, out = _run(
        tmp_path, monkeypatch, capsys, _contract(), "plan", "--out", str(tmp_path / "p")
    )
    assert code == 0, out
    assert "compute class" not in out


def test_validate_adds_no_note_so_strict_still_passes(tmp_path, monkeypatch, capsys) -> None:
    contract = _contract(computeClass="transform-small")
    code, out = _run(tmp_path, monkeypatch, capsys, contract, "validate", "--offline", "--strict")
    assert code == 0, out
    assert "not applied yet" not in out
