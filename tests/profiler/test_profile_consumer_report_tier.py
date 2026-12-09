# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid profile --consumer`` reports the tier the written profile holds.

A full release whose sums are perturbed holds the ``distorted`` tier, whatever tier the consumer
was cleared at: the report line names the tier of the file, not the one that was asked.
"""

from __future__ import annotations

import json

import pytest
import yaml

from fluid_build.cli import main
from tests.distortion._world import SECRET
from tests.profiler import test_cell_perturbation as T

pytestmark = pytest.mark.unit


def _serve(tmp_path, monkeypatch, capsys, *, perturb: bool):
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", SECRET)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "d.ndjson").write_text(
        "\n".join(json.dumps(each) for each in T.dues()) + "\n", encoding="utf-8"
    )
    built = T.contract(perturb=perturb)
    built["exposes"][0]["binding"]["location"]["path"] = "d.ndjson"
    built["consumers"] = [
        {
            "name": "front_desk",
            "type": "application",
            "audience": "internal",
            "clearance": "confidential",
        }
    ]
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    code = main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--expose",
            "dues",
            "--source",
            "d.ndjson",
            "--consumer",
            "front_desk",
            "--out",
            "o.profile.json",
        ]
    )
    assert code == 0
    written = json.loads((tmp_path / "o.profile.json").read_text(encoding="utf-8"))
    return written.get("confidentiality", {}).get("tier"), " ".join(capsys.readouterr().out.split())


def test_a_perturbed_profile_is_reported_at_the_tier_it_holds(tmp_path, monkeypatch, capsys):
    tier, out = _serve(tmp_path, monkeypatch, capsys, perturb=True)
    assert tier == ["distorted"]
    assert "Served to the consumer front_desk" in out
    assert "at tier distorted." in out
    assert "at tier full" not in out


def test_a_profile_with_no_tier_block_is_reported_at_full(tmp_path, monkeypatch, capsys):
    tier, out = _serve(tmp_path, monkeypatch, capsys, perturb=False)
    assert tier is None
    assert "Served to the consumer front_desk" in out and "at tier full." in out
