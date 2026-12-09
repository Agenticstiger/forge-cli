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
from typing import Dict, List, Optional, Tuple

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


#: A requirement of ``duckdb`` in a string literal (``"duckdb>=1.5.0,<2"``), as the
#: engine specs write it.
_DUCKDB_LITERAL = re.compile(r"""["'](duckdb\s*(?:\[[^\]]*\])?\s*[<>=!~][^"']*)["']""")

#: Versions a requirement must not admit: DuckDB 2.x is not supported yet.
_UNSUPPORTED = ("2.0.0", "2.0.0rc1", "2.0.0.dev1", "2.0.1", "2.1.0", "2.9.9", "3.0.0", "10.0.0")

#: Versions below the sandbox's floor, which a requirement must not admit either.
_BELOW_THE_FLOOR = ("1.0.0", "1.2.2", "1.4.3", "1.4.4")

_ENGINE_SPECS = (
    REPO_ROOT / "fluid_build" / "forge" / "core" / "pipeline_systems" / "_engine_specs.py"
)


def _requirement_or_none(spec: str) -> Optional[Requirement]:
    try:
        requirement = Requirement(spec)
    except InvalidRequirement:
        return None
    return requirement if canonicalize_name(requirement.name) == "duckdb" else None


def _duckdb_requirements() -> List[Tuple[str, Requirement]]:
    """Every ``duckdb`` requirement pyproject.toml, ``requirements/*.in`` and the engine
    specs name."""
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    sources: Dict[str, List[str]] = {"dependencies": list(project.get("dependencies", []))}
    for extra, specs in project.get("optional-dependencies", {}).items():
        sources[f"extra {extra}"] = list(specs)
    for path in sorted((REPO_ROOT / "requirements").glob("*.in")):
        sources[f"requirements/{path.name}"] = [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith(("#", "-"))
        ]
    sources[_ENGINE_SPECS.name] = _DUCKDB_LITERAL.findall(_ENGINE_SPECS.read_text(encoding="utf-8"))
    found: List[Tuple[str, Requirement]] = []
    for where, specs in sources.items():
        for spec in specs:
            requirement = _requirement_or_none(spec)
            if requirement is not None:
                found.append((where, requirement))
    return found


def _admits(requirement: Requirement, versions: Tuple[str, ...]) -> List[str]:
    return [v for v in versions if requirement.specifier.contains(Version(v), prereleases=True)]


@pytest.mark.parametrize(
    "spec",
    [
        "duckdb",
        "duckdb>=1.0",
        "duckdb>=1.5.0",
        "duckdb>=1.5.0,!=2.0.*",
        "duckdb>=1.5.0,<2.1",
        "duckdb>=1.5.0,<3",
        "duckdb>=2.1",
        "duckdb>=2",
        "duckdb==2.0.1",
        "duckdb~=2.0",
    ],
)
def test_the_scan_catches_a_requirement_that_reaches_duckdb_2(spec):
    assert _admits(Requirement(spec), _UNSUPPORTED), spec


@pytest.mark.parametrize("spec", ["duckdb>=1.5.0,<2", "duckdb>=1.5,<2", "duckdb>=1.5.6,<2"])
def test_the_scan_accepts_the_supported_range(spec):
    requirement = Requirement(spec)
    assert not _admits(requirement, _UNSUPPORTED)
    assert not _admits(requirement, _BELOW_THE_FLOOR)


def test_every_duckdb_requirement_stays_below_2():
    """DuckDB 2.x is not supported yet, so no requirement may admit it, whichever way it is
    bounded (a ``<2`` cap, not a ``!=2.0.*`` that leaves 2.1 and 3.0 open). Lift the bound
    with a release that passes ``test_a_dot_dot_after_a_link_is_checked_as_written``."""
    found = _duckdb_requirements()
    assert found, "found no duckdb requirement; the scan is broken"
    assert {where for where, _ in found} >= {"extra local", "requirements/verify-image.in"}
    assert _ENGINE_SPECS.name in {where for where, _ in found}
    reachable = [
        f"{where}: {requirement} admits {', '.join(admitted)}"
        for where, requirement in found
        if (admitted := _admits(requirement, _UNSUPPORTED))
    ]
    assert not reachable, f"these requirements reach DuckDB 2.x: {reachable}"


def test_every_duckdb_requirement_starts_at_the_sandbox_floor():
    from fluid_build.providers._duckdb_sandbox import MIN_DUCKDB_VERSION

    assert MIN_DUCKDB_VERSION == (1, 5, 0)  # the floor the lock and the lane below name
    below = [
        f"{where}: {requirement} admits {', '.join(admitted)}"
        for where, requirement in _duckdb_requirements()
        if (admitted := _admits(requirement, _BELOW_THE_FLOOR))
    ]
    assert not below, f"these requirements admit a DuckDB the sandbox refuses: {below}"


def test_the_install_hint_names_the_supported_range():
    from fluid_build.providers._duckdb_sandbox import SUPPORTED_DUCKDB_SPEC

    requirement = Requirement(SUPPORTED_DUCKDB_SPEC)
    assert not _admits(requirement, _UNSUPPORTED)
    assert not _admits(requirement, _BELOW_THE_FLOOR)
    assert requirement.specifier.contains(Version("1.5.6"))
