# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``release.yml`` tries every signing three times, and none can fail unseen.

The transparency log once answered 500 on and off for six hours, and one release needed
twelve attempts. Only a real release runs these steps, so they are walked here the way the
runner takes them, with one, two or three tries failing. The shell steps among them run
under bash, with ``sleep`` replaced.
"""

from __future__ import annotations

import os
import re
import subprocess
from itertools import pairwise
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

RELEASE = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"

#: Every job with a step that signs, the id of that step's first try, and its inputs.
INPUTS = {
    ("attest", "attest-wheel"): {"subject-path": "dist/*.whl"},
    ("attest", "attest-sdist"): {"subject-path": "dist/*.tar.gz"},
    ("publish-testpypi", "publish"): {
        "repository-url": "https://test.pypi.org/legacy/",
        "attestations": True,
    },
    ("publish-pypi", "publish"): {"attestations": True},
    ("attest-image", "attest-image"): {
        "subject-name": "${{ steps.image.outputs.name }}",
        "subject-digest": "${{ needs.docker.outputs.digest }}",
        "push-to-registry": True,
        "create-storage-record": False,
    },
}
SIGNINGS = list(INPUTS)
SIGNERS = ("actions/attest", "pypa/gh-action-pypi-publish")

_CONDITION = re.compile(r"^steps\.([\w-]+)\.outcome == 'failure'$")


def _jobs() -> Dict[str, Dict[str, Any]]:
    return yaml.safe_load(RELEASE.read_text(encoding="utf-8"))["jobs"]


def _tries(first: str) -> List[str]:
    return [first, f"{first}-2", f"{first}-3"]


def _walk(job: str, fails: List[str]) -> Tuple[Dict[str, str], bool]:
    """The outcome of each step of ``job`` when the steps ``fails`` fail, and whether the job
    ends green. A step without an id goes by its name."""
    outcomes: Dict[str, str] = {}
    for step in _jobs()[job]["steps"]:
        key = step.get("id") or step["name"]
        if "if" in step:
            condition = _CONDITION.match(step["if"])
            assert condition, step["if"]
            if outcomes[condition[1]] != "failure":
                outcomes[key] = "skipped"
                continue
        outcomes[key] = "failure" if key in fails else "success"
        if key in fails and not step.get("continue-on-error"):
            return outcomes, False
    return outcomes, True


def _value(expression: str, outcomes: Dict[str, str], outputs: Dict[str, str]) -> str:
    """What the runner makes of a ``${{ }}`` of ``||``, ``&&`` and ``==`` over the steps:
    ``||`` gives its first true operand and ``&&`` its last."""

    def operand(text: str) -> str:
        found = re.fullmatch(r"steps\.([\w-]+)\.(outcome == 'success'|outputs\.bundle-path)", text)
        assert found, text
        if found[2].startswith("outcome"):
            return "true" if outcomes[found[1]] == "success" else ""
        return outputs.get(found[1], "") if outcomes[found[1]] != "skipped" else ""

    for alternative in expression.strip()[len("${{") : -len("}}")].split("||"):
        values = [operand(part.strip()) for part in alternative.split("&&")]
        if all(values):
            return values[-1]
    return ""


def _bash(script: str, cwd: Path, **env: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True
    )


class TestEverySigningGetsThreeTries:
    def test_no_step_that_signs_is_left_out(self) -> None:
        found = [
            (name, step.get("id"))
            for name, job in _jobs().items()
            for step in job["steps"]
            if step.get("uses", "").startswith(SIGNERS)
        ]
        assert found == [(job, one) for job, first in SIGNINGS for one in _tries(first)]

    @pytest.mark.parametrize("failing", [0, 1, 2, 3])
    @pytest.mark.parametrize(("job", "first"), SIGNINGS)
    def test_the_job_is_green_when_one_try_passes(self, job: str, first: str, failing: int) -> None:
        tries = _tries(first)
        outcomes, green = _walk(job, tries[:failing])
        assert green is (failing < 3)
        wanted = ["failure"] * failing + ["success", "skipped", "skipped"]
        assert [outcomes[one] for one in tries] == wanted[:3]

    @pytest.mark.parametrize(("job", "first"), SIGNINGS)
    def test_the_tries_are_one_step_and_only_the_last_can_fail_the_job(
        self, job: str, first: str
    ) -> None:
        by_id = {step.get("id"): step for step in _jobs()[job]["steps"]}
        one, two, three = (by_id[name] for name in _tries(first))
        assert re.search(r"@[0-9a-f]{40}$", one["uses"])
        assert one["uses"] == two["uses"] == three["uses"]
        assert one["with"] == two["with"] == three["with"] == INPUTS[job, first]
        assert one["continue-on-error"] is two["continue-on-error"] is True
        assert "continue-on-error" not in three

    def test_nothing_else_in_the_release_may_fail_and_go_on(self) -> None:
        first_two = {(job, one) for job, first in SIGNINGS for one in _tries(first)[:2]}
        jobs = _jobs()
        assert not [name for name, job in jobs.items() if "continue-on-error" in job]
        assert {
            (name, step.get("id"))
            for name, job in jobs.items()
            for step in job["steps"]
            if "continue-on-error" in step
        } == first_two


class TestBetweenTwoTries:
    @pytest.mark.parametrize(("job", "first"), SIGNINGS)
    def test_it_waits_and_leaves_nothing_the_next_one_stops_at(
        self, job: str, first: str, tmp_path: Path
    ) -> None:
        """A minute, then five. The upload does not run over attestation files of its last try,
        and takes everything else in ``dist/``."""
        fake = tmp_path / "bin" / "sleep"
        fake.parent.mkdir()
        fake.write_text('#!/bin/sh\necho "$1" >> "$SLEPT"\n', encoding="utf-8")
        fake.chmod(0o755)
        dist = tmp_path / "dist"
        dist.mkdir()
        files = {"pkg-1.0-py3-none-any.whl", "pkg-1.0.tar.gz"}
        steps = _jobs()[job]["steps"]
        ids = [step.get("id") for step in steps]
        for before, after in pairwise(_tries(first)):
            at = ids.index(before) + 1
            wait = steps[at]
            assert wait["if"] == f"steps.{before}.outcome == 'failure'"
            assert ids[at + 1] == after
            for name in files:
                (dist / name).touch()
                (dist / f"{name}.publish.attestation").touch()
            path = f"{fake.parent}{os.pathsep}{os.environ['PATH']}"
            done = _bash(wait["run"], tmp_path, PATH=path, SLEPT=str(tmp_path / "slept"))
            assert done.returncode == 0, done.stderr
            if first == "publish":
                assert {p.name for p in dist.iterdir()} == files
        assert (tmp_path / "slept").read_text().split() == ["60", "300"]

    @pytest.mark.parametrize("wheel", [0, 1, 2])
    @pytest.mark.parametrize("sdist", [0, 1, 2])
    def test_the_release_gets_the_bundle_of_the_try_that_passed(
        self, wheel: int, sdist: int, tmp_path: Path
    ) -> None:
        """``actions/attest`` names its bundle before it signs, so a failed try names a file
        that is not there."""
        outcomes, green = _walk(
            "attest", _tries("attest-wheel")[:wheel] + _tries("attest-sdist")[:sdist]
        )
        assert green
        signings = _tries("attest-wheel") + _tries("attest-sdist")
        outputs = {name: str(tmp_path / f"{name}.json") for name in signings}
        for name in signings:
            if outcomes[name] == "success":
                Path(outputs[name]).write_text(name, encoding="utf-8")
        (tmp_path / "dist").mkdir()
        for name in ("pkg-1.0-py3-none-any.whl", "pkg-1.0.tar.gz"):
            (tmp_path / "dist" / name).touch()

        (collect,) = [
            s for s in _jobs()["attest"]["steps"] if s["name"] == "Collect the provenance bundles"
        ]
        env = {name: _value(text, outcomes, outputs) for name, text in collect["env"].items()}
        done = _bash(collect["run"], tmp_path, **env)
        assert done.returncode == 0, done.stderr
        published = {p.name: p.read_text() for p in (tmp_path / "provenance").iterdir()}
        assert published == {
            "pkg-1.0-py3-none-any.whl.intoto.jsonl": _tries("attest-wheel")[wheel],
            "pkg-1.0.tar.gz.intoto.jsonl": _tries("attest-sdist")[sdist],
        }
