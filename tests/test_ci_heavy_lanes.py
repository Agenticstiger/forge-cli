# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every live test file has a CI job, and no such job stays green over a skip.

The jobs of integration-emulated-heavy.yml and the live job of flink-iceberg.yml name their
test files. These tests hold the three things that makes necessary: a file marked
``emulated_heavy`` is named by some job, the job's coverage check accounts for each file it
runs, and every report of such a job is checked with ``--no-skips``.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Dict, Iterator, Set, Tuple

import yaml

ROOT = Path(__file__).resolve().parents[1]
_FILE = r"tests/[\w/]+\.py"


def _live_jobs() -> Iterator[Tuple[str, Dict[str, Any]]]:
    workflows = ROOT / ".github" / "workflows"
    heavy = yaml.safe_load((workflows / "integration-emulated-heavy.yml").read_text("utf-8"))
    yield from heavy["jobs"].items()
    flink = yaml.safe_load((workflows / "flink-iceberg.yml").read_text("utf-8"))
    yield "flink live", flink["jobs"]["live"]


def _script(job: Dict[str, Any], marker: str) -> str:
    """The run steps of ``job`` that hold ``marker``, with continued lines joined."""
    runs = [str(step.get("run", "")) for step in job["steps"]]
    return "\n".join(run.replace("\\\n", " ") for run in runs if marker in run)


def _run_by(job: Dict[str, Any]) -> Set[str]:
    return {
        path
        for line in _script(job, "pytest ").splitlines()
        if "pytest " in line
        for path in re.findall(_FILE, line.split("pytest ", 1)[1])
    }


def _marked_files() -> Set[str]:
    marked = set()
    for path in (ROOT / "tests").rglob("test_*.py"):
        source = path.read_text("utf-8")
        if "emulated_heavy" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute) and node.attr == "emulated_heavy":
                marked.add(path.relative_to(ROOT).as_posix())
    return marked


class TestEveryLiveFileHasAJob:
    def test_every_marked_file_is_run_by_a_job(self) -> None:
        run = set().union(*(_run_by(job) for _, job in _live_jobs()))
        assert _marked_files() - run == set()


class TestNoLiveJobPassesOverASkip:
    def test_every_report_is_checked_for_skips(self) -> None:
        for name, job in _live_jobs():
            written = set(re.findall(r"--junitxml=([\w.-]+)", _script(job, "pytest ")))
            assert written, name
            checks = [s for s in job["steps"] if "assert_lane_coverage.py" in s.get("run", "")]
            assert [s.get("if") for s in checks] == ["always()"] * len(checks), name
            script = _script(job, "assert_lane_coverage.py")
            for report in written:
                call = re.search(rf'assert_lane_coverage\.py "?{re.escape(report)}"?[^\n]*', script)
                assert call, (name, report)
                # one job builds its arguments in a bash array, ``requirements``
                line = script if "requirements[@]" in call.group(0) else call.group(0)
                assert "--no-skips" in line, (name, report)

    def test_a_failing_check_fails_its_step(self) -> None:
        # A run step stops at the first failing command (bash -e), unless the line takes the
        # failure away. Then the step has to hand it on at its end.
        for name, job in _live_jobs():
            assert not job.get("continue-on-error"), name
            for step in job["steps"]:
                run = str(step.get("run", "")).replace("\\\n", " ").rstrip()
                calls = [
                    line.strip() for line in run.splitlines() if "assert_lane_coverage.py " in line
                ]
                if not calls:
                    continue
                assert not step.get("continue-on-error"), name
                for call in calls:
                    tail = call.split("assert_lane_coverage.py ", 1)[1]
                    bare = re.sub(r'"[^"]*"', "", tail)
                    if not re.search(r"[;&|]", bare):
                        continue
                    assert bare.endswith("|| status=1"), (name, call)
                    assert run.splitlines()[-1].strip() == 'exit "$status"', (name, call)

    def test_every_file_a_job_runs_is_accounted_for(self) -> None:
        for name, job in _live_jobs():
            script = _script(job, "assert_lane_coverage.py")
            named = set(re.findall(rf'--require "[^"=]*=({_FILE})', script))
            named |= set(re.findall(rf'--allow-skip "({_FILE})', script))
            assert _run_by(job) - named == set(), name
