# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The targets file states each baseline-set line as its rule gives it."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pytest

TARGETS = Path(__file__).resolve().parents[3] / "benchmarks" / "realism" / "targets.json"


def _doc():
    return json.loads(TARGETS.read_text(encoding="utf-8"))


def _baseline_lines():
    for milestone in _doc()["milestones"].values():
        for line in milestone["lines"]:
            if "baseline" in line:
                yield line


def test_the_baseline_names_a_full_commit_and_a_date():
    baseline = _doc()["baseline"]
    assert re.fullmatch(r"[0-9a-f]{40}", baseline["commit"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", baseline["date"])
    assert baseline["seeds"] == "42-46"


def test_some_lines_are_set_from_the_baseline():
    assert {line["id"] for line in _baseline_lines()} == {"mst-tvd2", "aim-vgap"}


@pytest.mark.parametrize("line", list(_baseline_lines()), ids=lambda line: line["id"])
def test_a_baseline_line_is_its_bound_plus_ten_percent_on_a_step_of_0_005(line):
    assert line["role"] == "development"
    assert line["op"] == "<="
    assert set(line["baseline"]) == set(line["tables"])
    for table, bound in line["baseline"].items():
        threshold = line["tables"][table] if isinstance(line["tables"], dict) else line["threshold"]
        expected = math.ceil(round(bound * 1.10 / 0.005, 9)) * 0.005
        assert threshold == pytest.approx(expected, abs=1e-12), table
        assert threshold > bound
