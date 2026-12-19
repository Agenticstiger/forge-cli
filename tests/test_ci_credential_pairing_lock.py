# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The credential pairing job installs from its hash-locked file only.

The job imports dlt, psycopg2, the Snowflake connector, boto3 and the Databricks SDK.
It installed them, and the project's extras, by name with no hashes. It now installs
``requirements/ci-credential-pairing.txt`` with ``--require-hashes`` and then the
project itself with ``--no-deps --no-build-isolation``, so nothing reaches the job
that the lock does not name with a hash.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from tests.ci_guards.dbt_ceiling import is_pip_install, parse_commands

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
LOCK = REPO / "requirements" / "ci-credential-pairing.txt"
SOURCE = REPO / "requirements" / "ci-credential-pairing.in"
JOB = "credential-pairing"


def _pip_installs() -> List[List[str]]:
    workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    installs: List[List[str]] = []
    for step in workflow["jobs"][JOB]["steps"]:
        if "run" in step:
            installs.extend(argv for argv in parse_commands(step["run"]) if is_pip_install(argv))
    return installs


def _pins(text: str) -> Dict[str, Version]:
    """``name==version`` lines, as the lock and the source write them."""
    pins: Dict[str, Version] = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._\[\],-]*)==([^\s;\\]+)", line)
        if match:
            pins[canonicalize_name(Requirement(match.group(1)).name)] = Version(match.group(2))
    return pins


def test_the_job_installs_the_lock_with_hashes_and_the_project_without_its_dependencies():
    installs = _pip_installs()
    assert len(installs) == 2, installs
    lock, project = installs
    assert "--require-hashes" in lock
    assert lock[lock.index("-r") + 1] == "requirements/ci-credential-pairing.txt"
    assert {"--no-deps", "--no-build-isolation"} <= set(project)
    assert project[-2:] == ["-e", "."], project


def test_the_lock_keeps_dbt_core_below_2():
    # The dbt ceiling guard reads install commands, and this job names no package any
    # more: the ceiling it held for the job now lives in the lock.
    assert _pins(LOCK.read_text("utf-8"))["dbt-core"] < Version("2")


def test_every_exact_pin_of_the_source_is_the_version_the_lock_holds():
    exact = _pins(SOURCE.read_text("utf-8"))
    locked = _pins(LOCK.read_text("utf-8"))
    assert exact, "the source pins nothing exactly"
    for name, version in exact.items():
        assert locked.get(name) == version, (name, version, locked.get(name))


def test_the_lock_holds_the_build_tools_the_project_install_uses():
    # --no-build-isolation builds the project with what is installed: the lock must
    # hold every requirement of pyproject's build system.
    pyproject = (REPO / "pyproject.toml").read_text("utf-8")
    requires = re.search(r"\[build-system\]\s*requires\s*=\s*\[([^\]]*)\]", pyproject)
    assert requires
    locked = _pins(LOCK.read_text("utf-8"))
    for spec in re.findall(r'"([^"]+)"', requires.group(1)):
        requirement = Requirement(spec)
        version = locked.get(canonicalize_name(requirement.name))
        assert version is not None and requirement.specifier.contains(version), spec
