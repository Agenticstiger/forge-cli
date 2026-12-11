# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The workflows behind a required check also run on a merge group.

A merge queue tests each queued pull request once, against the queue's tip, on a
``gh-readonly-queue/...`` ref, and only a workflow with a ``merge_group`` trigger runs there. One
without it never reports its checks, and the queue waits for them for ever. Everything that was
written for a ``pull_request`` event has to hold for that ref too: the base commit comes from
``github.event.merge_group``, and a job that runs only on pull requests is skipped there.

This file does not turn the queue on (that is a repository setting); it keeps the workflows ready
for it, so the setting can be switched on and off without a code change.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

#: The workflows that report a required check of ``main`` (the branch protection's list is not
#: readable offline): the test matrix, lint, type check, import hygiene, license headers, build
#: smoke test, DuckDB end-to-end, security scan, dependency review and the private-profile release
#: gate are jobs of ``ci.yml``; CodeQL is ``codeql.yml``.
REQUIRED = ("ci.yml", "codeql.yml")


def _load(name: str) -> Dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text("utf-8"))


def _triggers(doc: Dict[str, Any]) -> Dict[str, Any]:
    # YAML 1.1 reads the bare key ``on`` as the boolean True.
    return doc.get("on", doc.get(True)) or {}


def _expressions(node: Any, path: Tuple[str, ...] = ()) -> Iterator[Tuple[Tuple[str, ...], str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _expressions(value, (*path, str(key)))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _expressions(value, (*path, str(index)))
    elif isinstance(node, str):
        yield path, node


@pytest.mark.parametrize("name", REQUIRED)
def test_a_workflow_behind_a_required_check_runs_on_a_merge_group(name: str) -> None:
    triggers = _triggers(_load(name))
    assert "pull_request" in triggers, f"{name} no longer runs on pull requests"
    assert "merge_group" in triggers, f"{name} has no merge_group trigger"
    group = triggers["merge_group"] or {}
    assert group.get("types") == ["checks_requested"], group


@pytest.mark.parametrize("name", REQUIRED)
def test_a_pull_request_trigger_filter_does_not_hide_the_workflow_from_the_queue(
    name: str,
) -> None:
    triggers = _triggers(_load(name))
    # ``paths`` and ``branches`` filters are not read on a merge group, so a workflow that
    # relies on them to skip work would run all of it there; none of these may rely on a filter.
    pr = triggers["pull_request"] or {}
    assert "paths" not in pr and "paths-ignore" not in pr


def _pull_request_only_conditions(name: str) -> List[Tuple[str, str]]:
    found: List[Tuple[str, str]] = []
    for job_id, job in (_load(name).get("jobs") or {}).items():
        # A step only for pull requests is fine beside a step for a merge group in the same job.
        paired = any("merge_group" in str(step.get("if", "")) for step in job.get("steps") or [])
        for path, text in _expressions(job, (job_id,)):
            if "github.event.pull_request" not in text and "'pull_request'" not in text:
                continue
            if paired and path[1:2] == ("steps",) and path[-1] == "if":
                continue
            found.append((".".join(path), text))
    return found


def test_every_pull_request_only_expression_names_the_merge_group_too() -> None:
    problems = []
    for name in REQUIRED:
        for path, text in _pull_request_only_conditions(name):
            # Naming the merge group, or being true for every event that is not a pull request.
            if "merge_group" not in text and "!= 'pull_request'" not in text:
                problems.append(f"{name}: {path}: {text.strip()[:120]}")
    assert not problems, "\n".join(problems)


def test_the_secret_scan_diffs_a_merge_group_against_its_base() -> None:
    ci = (WORKFLOWS / "ci.yml").read_text("utf-8")
    assert "github.event.merge_group.base_sha" in ci


def test_dependency_review_runs_on_a_merge_group_between_the_queues_commits() -> None:
    jobs = _load("ci.yml")["jobs"]
    review = jobs["dependency-review"]
    assert "merge_group" in review["if"]
    # One step per event: the action reads the refs from the pull request event by default.
    assert sum("dependency-review-action" in str(step.get("uses")) for step in review["steps"]) == 2
    text = yaml.safe_dump(review)
    assert (
        "github.event.merge_group.base_sha" in text and "github.event.merge_group.head_sha" in text
    )
