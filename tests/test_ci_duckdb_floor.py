# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``duckdb-floor`` CI job runs what differs between DuckDB versions.

pyproject.toml takes ``duckdb>=1.5.0,<2``, and that job is the only one that
installs the floor itself. Its test list is written out, and a written-out
list drifts: the MCP SDK job's had come to name 3 of the 12 MCP test files
when it was replaced by ``-k mcp``. So the list must hold every file the
DuckDB end-to-end job runs, and every test file that branches on the
installed DuckDB version.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from ._ci_workflow import REPO_ROOT, files_matching
from ._ci_workflow import files_run_by as _files_run_by

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover - the 3.10 leg; ``tomli`` is in the [dev] extra there
    import tomli as tomllib  # type: ignore[no-redef]

pytestmark = pytest.mark.unit

#: How a test reads the installed DuckDB version (the compat and sandbox tests
#: derive their ``_DUCKDB_2`` flag from one of these).
_READS_THE_VERSION = re.compile(r"duckdb\.__version__|\bduckdb_version\(|\bMIN_DUCKDB_VERSION\b")


def test_the_floor_runs_every_suite_the_duckdb_end_to_end_job_runs():
    end_to_end = _files_run_by("duckdb-integration")
    assert end_to_end, "found no test file in the DuckDB end-to-end job's pytest step"
    missing = sorted(end_to_end - _files_run_by("duckdb-floor"))
    assert not missing, f"add to the duckdb-floor job in ci.yml: {missing}"


def test_the_floor_runs_every_test_that_branches_on_the_duckdb_version():
    branching = files_matching(_READS_THE_VERSION, besides=Path(__file__))
    assert branching, "found no test that reads the DuckDB version; the scan is broken"
    missing = sorted(branching - _files_run_by("duckdb-floor"))
    assert not missing, f"add to the duckdb-floor job in ci.yml: {missing}"


def test_every_file_the_floor_names_exists():
    absent = sorted(p for p in _files_run_by("duckdb-floor") if not (REPO_ROOT / p).is_file())
    assert not absent, f"the duckdb-floor job names files that do not exist: {absent}"


def _duckdb_requirements() -> List[Tuple[str, Requirement]]:
    """Every ``duckdb`` requirement pyproject.toml and the verify image's source name."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    sources: Dict[str, List[str]] = {"dependencies": list(project.get("dependencies", []))}
    for extra, specs in project.get("optional-dependencies", {}).items():
        sources[f"extra {extra}"] = list(specs)
    image = (REPO_ROOT / "requirements" / "verify-image.in").read_text(encoding="utf-8")
    sources["requirements/verify-image.in"] = [
        line.strip()
        for line in image.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", "-"))
    ]
    found: List[Tuple[str, Requirement]] = []
    for where, specs in sources.items():
        for spec in specs:
            try:
                requirement = Requirement(spec)
            except InvalidRequirement:
                continue
            if canonicalize_name(requirement.name) == "duckdb":
                found.append((where, requirement))
    return found


def test_every_duckdb_requirement_stays_below_2():
    """DuckDB 2.0 collapses ``..`` before it checks ``allowed_directories``, so a path that
    goes through a symlink and ``..`` is read where the link leads. 1.5.x refuses it.
    Lift the bound with a release that checks the path as written."""
    found = _duckdb_requirements()
    assert found, "found no duckdb requirement; the scan is broken"
    from_two = (Version("2.0.0"), Version("2.0.0rc1"))
    reachable = [
        f"{where}: {requirement}"
        for where, requirement in found
        if any(requirement.specifier.contains(v, prereleases=True) for v in from_two)
    ]
    assert not reachable, f"these requirements reach DuckDB 2.x: {reachable}"
