# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The realism benchmark end to end on Adult: fetch by digest, prepare, the engine's request,
the exact profile, init and run, then the scores and a scorecard rebuilt from its raw JSON.

It fetches a public table and runs the engine, so it carries the ``benchmark`` marker and is
skipped unless ``FLUID_FLUXSIM`` names a ``fluxsim`` executable. The expected scores are the ones
measured on forge 0.43.0 with engine 0.13.0 and again on forge 0.43.1 with engine 0.14.0 (seed 42,
the engine's default); a run must land within 0.003 of each.
"""

from __future__ import annotations

import json
import os
import shutil
import sys

import pytest

from benchmarks import scorecard
from benchmarks.realism import __main__ as cli

FLUXSIM = os.environ.get("FLUID_FLUXSIM")

pytestmark = [
    pytest.mark.benchmark,
    pytest.mark.skipif(not FLUXSIM, reason="FLUID_FLUXSIM names no fluxsim executable"),
]

EXPECTED = {
    "holdout": {"cramerv_gap": 0.0057, "mi_gap": 0.0018, "tvd3_mean": 0.0312},
    "independent": {"cramerv_gap": 0.1206, "mi_gap": 0.0573, "tvd3_mean": 0.1629},
    "flux-exact": {"cramerv_gap": 0.1002, "mi_gap": 0.0538, "tvd3_mean": 0.2149},
}


def test_adult_matches_the_measured_scores_and_rebuilds_its_scorecard(tmp_path, monkeypatch):
    pytest.importorskip("sklearn")
    if shutil.which("fluid", path=os.path.dirname(sys.executable)) is None:
        pytest.skip("no fluid executable beside this interpreter")
    out = tmp_path / "results.json"
    code = cli.main(
        [
            "run",
            "--tables",
            "adult",
            "--cache",
            str(tmp_path / "cache"),
            "--work",
            str(tmp_path / "work"),
            "--out",
            str(out),
            "--methods",
            "holdout,independent,flux-exact",
            "--seeds",
            "42",
            "--fluxsim",
            FLUXSIM,
            "--jobs-check",
            "2",
        ]
    )
    assert code == 0
    results = json.loads(out.read_text())
    table = results["tables"]["adult"]
    assert table["rows"] == {"train": 32561, "holdout": 16281}
    for method, expected in EXPECTED.items():
        (run,) = table["methods"][method]["seeds"].values()
        assert run["rows"] > 30000
        for name, value in expected.items():
            assert run["scores"]["profile"][name] == pytest.approx(value, abs=0.003), (method, name)
    (exact,) = table["methods"]["flux-exact"]["seeds"].values()
    assert exact["runs"]["1"] == exact["runs"]["2"]
    assert 0.75 < exact["tstrAuc"] < 0.85

    targets = tmp_path / "targets.json"
    targets.write_text(
        json.dumps(
            {
                "format": "realism-targets/1",
                "rule": {
                    "minSeeds": 1,
                    "level": 0.95,
                    "interval": "percentile, expanded",
                    "replicates": 1000,
                    "bootstrapSeed": 3,
                    "metBy": "bound",
                    "sealedRunBudget": 10,
                    "sealedReportStep": 0.01,
                },
                "milestones": {
                    "m": {
                        "description": "end to end",
                        "lines": [
                            {
                                "id": "exact-vgap",
                                "tables": {"adult": 0.103},
                                "kind": "mean",
                                "method": "flux-exact",
                                "score": "cramerv_gap",
                                "binning": "profile",
                                "op": "<=",
                            },
                            {
                                "id": "digests",
                                "tables": ["adult"],
                                "kind": "digests",
                                "method": "flux-exact",
                                "jobs": [1, 2],
                            },
                        ],
                    }
                },
            }
        )
    )
    card = tmp_path / "card.json"
    argv = ["--targets", str(targets), "--milestone", "m", "--results", str(out)]
    assert scorecard.main([*argv, "--out", str(card)]) == scorecard.EXIT_MET
    assert scorecard.main([*argv, "--check", str(card)]) == scorecard.EXIT_MET
