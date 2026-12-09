# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid privacy-audit`` under the contract's ``privacy`` block: thresholds only tighten.

A contract with the block holds an audit to forge's default thresholds or stricter; a threshold
weaker than the default is refused before any record is read, and a block that cannot be read as
written refuses the audit.
"""

from __future__ import annotations

import json

import pytest

from fluid_build.cli import main
from fluid_build.profiler.audit import checks
from tests.cli import test_privacy_audit_cmd as plain

pytest.importorskip("duckdb")
pytestmark = pytest.mark.unit

BLOCK = "privacy:\n  maxRho: 0.25\n"


@pytest.fixture(autouse=True)
def _few_synthetic_rows_are_enough(monkeypatch):
    monkeypatch.setattr(checks, "MIN_SYNTHETIC_ROWS", 1)


def _records(tmp_path, monkeypatch, block: str = ""):
    monkeypatch.chdir(tmp_path)
    contract = plain.CONTRACT.replace('"0.7.6"', '"0.7.7"') + block
    (tmp_path / "contract.fluid.yaml").write_text(contract, encoding="utf-8")
    plain.write_csv(
        tmp_path / "real.csv", [("rose", "10.0", "2024-03-01"), ("fern", "20.0", "2024-03-02")]
    )
    plain.write_csv(
        tmp_path / "synth.csv", [("rose", "10", "2024-03-01"), ("lily", "99", "2024-06-01")]
    )
    plain.write_csv(
        tmp_path / "hold.csv", [("rose", "12", "2024-03-05"), ("lily", "90", "2024-06-02")]
    )
    return tmp_path


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return _records(tmp_path, monkeypatch, BLOCK)


def _out(capsys):
    seen = capsys.readouterr()
    return " ".join((seen.out + seen.err).split())


@pytest.mark.parametrize(
    "threshold",
    ["exact-match=0.011", "exact-match=1", "nearest-record=0.25", "membership-inference=0.7"],
)
def test_a_threshold_weaker_than_the_default_is_refused_under_the_block(
    workspace, capsys, threshold
):
    (workspace / "real.csv").unlink()  # a read would be a different refusal
    extra = ["--without-holdout"] if threshold.startswith("exact") else ["--holdout", "hold.csv"]
    if threshold.startswith("membership"):
        extra.append("--membership")
        pytest.importorskip("syntheval")
    assert plain.audit(*extra, "--threshold", threshold) == 1
    out = _out(capsys)
    name = threshold.partition("=")[0]
    assert "privacy_audit_threshold_weaker_than_policy" in out
    assert f"--threshold {threshold}" in out and "privacy block" in out
    assert "nothing: no record was read" in out
    assert not (workspace / plain.DOCUMENT).exists()
    assert name in out


@pytest.mark.parametrize("threshold", ["exact-match=0.01", "exact-match=0.005", "exact-match=0"])
def test_a_threshold_at_or_below_the_default_runs_under_the_block(workspace, capsys, threshold):
    assert plain.audit("--without-holdout", "--threshold", threshold) == 2  # the copy fails
    (only,) = json.loads((workspace / plain.DOCUMENT).read_text(encoding="utf-8"))
    assert only["threshold"] == threshold.partition("=")[2]


def test_without_the_block_a_weaker_threshold_is_the_operator_s_choice(tmp_path, monkeypatch):
    found = _records(tmp_path, monkeypatch)
    assert plain.audit("--without-holdout", "--threshold", "exact-match=0.6") in (0, 3)
    (only,) = json.loads((found / plain.DOCUMENT).read_text(encoding="utf-8"))
    assert only["threshold"] == "0.6"


def test_a_block_that_cannot_be_enforced_refuses_the_audit_by_name(workspace, capsys):
    contract = workspace / "contract.fluid.yaml"
    contract.write_text(
        contract.read_text(encoding="utf-8").replace(BLOCK, "privacy:\n  minimumCell: 5\n"),
        encoding="utf-8",
    )
    (workspace / "real.csv").unlink()
    assert main(
        ["privacy-audit", "contract.fluid.yaml", "--source", "real.csv",
         "--synthetic", "synth.csv", "--without-holdout"]
    ) == 1  # fmt: skip
    out = _out(capsys)
    assert "privacy_audit_privacy_policy_invalid" in out and "privacy.minimumCell" in out
    assert not (workspace / plain.DOCUMENT).exists()


def test_an_environment_overlay_cannot_change_the_privacy_block_of_an_audit(workspace, capsys):
    (workspace / "overlays").mkdir()
    (workspace / "overlays" / "dev.yaml").write_text("privacy: null\n", encoding="utf-8")
    (workspace / "real.csv").unlink()
    assert plain.audit("--without-holdout", "--env", "dev", "--threshold", "exact-match=0.5") == 1
    out = _out(capsys)
    assert "privacy_audit_privacy_policy_overlay" in out
    assert not (workspace / plain.DOCUMENT).exists()


def test_every_check_states_the_direction_its_threshold_is_held_to():
    from fluid_build.cli import privacy_audit_cmd
    from fluid_build.profiler.audit import document

    assert set(privacy_audit_cmd.PASSES_WHEN) == set(document.CHECKS)
    assert set(privacy_audit_cmd.PASSES_WHEN.values()) <= {document.AT_MOST, document.AT_LEAST}
