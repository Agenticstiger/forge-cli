# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every test file that needs the real ``tofu`` runs in a CI job that installs it.

Such a test skips where ``tofu`` is missing, and the test matrix, which collects every file,
installs none. So a file that no job with OpenTofu runs is green on every pull request and
proves nothing: eleven files stood like that. ``scripts/ci/assert_lane_coverage.py`` catches a
lane that only skipped, and cannot see a file that no lane names.

A job with OpenTofu runs a file when it names it, by path or by glob, or when it selects the
``unit`` marker and the file carries it. Read from the workflows and from each file's syntax
tree; nothing is collected or run.
"""

from __future__ import annotations

import ast
import re
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Set

import pytest
import yaml

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_WORKFLOWS = _ROOT / ".github" / "workflows"

#: The files that no job runs, each with the reason. Prefer a lane in ``iac-tests.yml``.
_RUN_BY_HAND = {
    "tests/integration/test_iac_cross_account_localstack.py": (
        "needs a second LocalStack Pro with Lake Formation, and FLUID_IAC_LIVE_XACCT=1"
    ),
    "tests/iac/test_iac_aws_dbt_athena_e2e.py": (
        "needs a LocalStack with Athena, dbt-athena-community, and FLUID_IAC_LIVE_LOCALSTACK=1"
    ),
}

#: The fixtures of ``tests/iac/conftest.py`` that give a test the binary, or a project it
#: applies.
_TOFU_FIXTURES = {"tofu_binary", "tofu_env", "localstack_project", "gcp_emulator_project"}
#: The fixtures that sign in to a Snowflake account. No job has one, so a test that takes one
#: of them (the ``*_live`` files) is run by hand.
_ACCOUNT_FIXTURES = {"sf_connection", "live_db"}

_TEST_PATH = re.compile(r"tests/[\w./*-]+\.py")
#: What the unit job of ``iac-tests.yml`` selects.
_UNIT_SELECTION = '-m "unit and not slow"'


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    elif isinstance(node, str):
        yield node


def _installs_tofu(job: Dict[str, Any]) -> bool:
    return any(
        str(step.get("uses", "")).startswith("opentofu/setup-opentofu@")
        or "opentofu/opentofu/releases/download" in str(step.get("run", ""))
        for step in job.get("steps") or []
    )


def _commands(job: Dict[str, Any]) -> List[str]:
    """The strings of *job* that say what its steps run: their scripts, without the shell's
    comments, and the values of its matrix. A step's ``name`` runs nothing."""
    scripts = [str(step.get("run", "")) for step in job.get("steps") or []]
    lines = [line for script in scripts for line in script.splitlines()]
    matrix = (job.get("strategy") or {}).get("matrix") or {}
    lanes = [lane.get("tests", "") for lane in matrix.get("lane") or []]
    return [line for line in lines if not line.lstrip().startswith("#")] + lanes


def _jobs_with_tofu(workflows: Iterable[Path]) -> List[Dict[str, Any]]:
    jobs = [
        job
        for path in workflows
        for job in (yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}).values()
    ]
    return [job for job in jobs if _installs_tofu(job)]


def _named(jobs: Iterable[Dict[str, Any]]) -> Set[str]:
    return {path for job in jobs for line in _commands(job) for path in _TEST_PATH.findall(line)}


def _needs_tofu(tree: ast.Module) -> bool:
    """Whether a test file looks for the binary: it calls ``tofu_path()`` or
    ``which("tofu")``, takes the answer (``_TOFU``) from another test module, or has a
    function that takes one of ``_TOFU_FIXTURES`` and no account."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name == "tofu_path":
                return True
            if name == "which" and node.args and getattr(node.args[0], "value", None) == "tofu":
                return True
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name.strip("_").lower() == "tofu" for alias in node.names):
                return True
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            takes = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}
            if takes & _TOFU_FIXTURES and not takes & _ACCOUNT_FIXTURES:
                return True
    return False


def _marks(node: ast.AST) -> Set[str]:
    """The names behind ``pytest.mark.`` in *node*."""
    return {
        each.attr
        for each in ast.walk(node)
        if isinstance(each, ast.Attribute) and getattr(each.value, "attr", None) == "mark"
    }


def _selected_as_unit(tree: ast.Module) -> bool:
    """Whether ``unit and not slow`` selects every test of the file. A file with a ``slow`` mark
    anywhere does not count: its test with ``tofu`` may be the slow one."""
    module = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(target, "id", None) == "pytestmark" for target in node.targets)
    ]
    return any("unit" in _marks(node) for node in module) and "slow" not in _marks(tree)


def _run_nowhere(root: Path, workflows: Iterable[Path]) -> List[str]:
    jobs = _jobs_with_tofu(workflows)
    named = _named(jobs)
    unit = any(_UNIT_SELECTION in line for job in jobs for line in _commands(job))
    missing = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        name = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        if "tofu" not in text.lower():
            continue  # parsing every test file takes seconds
        tree = ast.parse(text)
        if not _needs_tofu(tree) or any(fnmatch(name, pattern) for pattern in named):
            continue
        if not (unit and _selected_as_unit(tree)):
            missing.append(name)
    return missing


def test_every_file_that_needs_tofu_runs_in_a_job_that_installs_it() -> None:
    missing = _run_nowhere(_ROOT, _WORKFLOWS.glob("*.yml"))
    new = [name for name in missing if name not in _RUN_BY_HAND]
    assert not new, (
        f"no CI job with OpenTofu runs {', '.join(new)}, so its tests skip on every pull request. "
        "Name each file in a lane of iac-tests.yml (`tests` and `require`)."
    )
    assert sorted(_RUN_BY_HAND) == missing, "a file in _RUN_BY_HAND runs in a job now, or is gone"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "tests" / "iac").mkdir(parents=True)
    return tmp_path


def _run(repo: Path, test: str, run: str = "", lane: str = "", tofu: bool = True) -> List[str]:
    """What the guard says about one test file and one workflow with one job."""
    (repo / "tests" / "iac" / "test_garden.py").write_text(test, encoding="utf-8")
    install = [{"uses": "opentofu/setup-opentofu@a1320f8"}] if tofu else []
    job: Dict[str, Any] = {"steps": [*install, {"name": "tests/iac/test_garden.py", "run": run}]}
    if lane:
        job["strategy"] = {"matrix": {"lane": [{"name": "a lane", "tests": lane}]}}
    workflow = repo / "ci.yml"
    workflow.write_text(yaml.safe_dump({"jobs": {"garden": job}}), encoding="utf-8")
    return _run_nowhere(repo, [workflow])


_INTEGRATION = "pytestmark = pytest.mark.integration\nTOFU = runner.tofu_path()\n"
_UNIT = "pytestmark = [pytest.mark.unit, pytest.mark.provider]\nTOFU = shutil.which('tofu')\n"
_MISSING = ["tests/iac/test_garden.py"]


@pytest.mark.parametrize(
    "run, lane, tofu, missing",
    [
        ("pytest tests/iac/test_garden.py -q", "", True, []),
        ("pytest \\\n  tests/iac/test_gar*.py \\\n  -q", "", True, []),
        ('pytest "${tests[@]}"', "tests/iac/test_a.py tests/iac/test_garden.py", True, []),
        ("pytest tests/iac/test_garden.py -q", "", False, _MISSING),
        ("# pytest tests/iac/test_garden.py", "", True, _MISSING),
        ("pytest tests/iac/test_garden_wall.py", "", True, _MISSING),
        ('pytest -m "unit and not slow"', "", True, _MISSING),
        ("pytest tests/iac -q", "", True, _MISSING),
    ],
)
def test_a_job_runs_the_files_it_names(repo, run, lane, tofu, missing) -> None:
    assert _run(repo, _INTEGRATION, run, lane, tofu) == missing


@pytest.mark.parametrize(
    "test, run, missing",
    [
        (_UNIT, 'pytest -m "unit and not slow" -q', []),
        (_UNIT, "pytest tests/iac/test_other.py", _MISSING),
        (
            _UNIT + "@pytest.mark.slow\ndef test_a(): ...\n",
            'pytest -m "unit and not slow"',
            _MISSING,
        ),
        (
            _INTEGRATION + "@pytest.mark.unit\ndef test_a(): ...\n",
            'pytest -m "unit and not slow"',
            _MISSING,
        ),
    ],
)
def test_the_unit_selection_runs_the_files_marked_unit(repo, test, run, missing) -> None:
    assert _run(repo, test, run) == missing


@pytest.mark.parametrize(
    "test, needs",
    [
        ("from tests.iac.test_fern import _TOFU\n", True),
        ("from fluid_build.iac.runner import tofu_path\nFOUND = tofu_path()\n", True),
        ("monkeypatch.setattr(runner, 'tofu_path', lambda: '/usr/bin/tofu')\n", False),
        ("shutil.which('git')\nshutil.which('tofu-tool')\n", False),
        ("def test_a(tofu_binary, tmp_path): ...\n", True),
        ("def test_a(*, tofu_env): ...\n", True),
        ("def test_a(localstack_project): ...\n", True),
        ("def test_a(sf_connection, tofu_env): ...\n", False),
        ("def test_a(live_db, tofu_env): ...\ndef test_b(tofu_env): ...\n", True),
        ("def test_a(tofu_environment): ...\n", False),
    ],
)
def test_a_file_needs_tofu_when_it_looks_for_it(test: str, needs: bool) -> None:
    assert _needs_tofu(ast.parse(test)) is needs
