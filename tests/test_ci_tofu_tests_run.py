# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every test file that needs the real ``tofu`` runs in a CI job that installs it.

Such a test skips where ``tofu`` is missing, and the test matrix, which collects every file,
installs none. So a file that no job with OpenTofu runs is green on every pull request and
proves nothing: eleven files stood like that. ``scripts/ci/assert_lane_coverage.py`` catches a
lane that only skipped, and cannot see a file that no lane names.

A job with OpenTofu runs a file when it names it, by path or by glob, or when it selects the
``unit`` marker and the file carries it. Read from the workflows and from the syntax trees of
the files and of the test modules they take names from; nothing is collected or run.
"""

from __future__ import annotations

import ast
import re
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, NamedTuple, Optional, Set, Tuple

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
#: The fixtures that sign in to a Snowflake account, and what ``conftest.py`` says of having one.
#: No job has one, so a test that takes one of them (the ``*_live`` files) is run by hand.
_ACCOUNT = {"sf_connection", "live_db", "LIVE_SNOWFLAKE_ENABLED", "LIVE_SKIP_REASON"}

_TEST_PATH = re.compile(r"tests/[\w./*-]+\.py")
_FROM = re.compile(r"^from (\.*)([\w.]*) import (.*)", re.MULTILINE)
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


def _looks_for_tofu(tree: ast.AST) -> bool:
    """Whether *tree* looks for the binary itself: it calls ``tofu_path()`` or ``which("tofu")``,
    or has a function that takes one of ``_TOFU_FIXTURES`` and no account."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name == "tofu_path":
                return True
            if name == "which" and node.args and getattr(node.args[0], "value", None) == "tofu":
                return True
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            takes = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}
            if takes & _TOFU_FIXTURES and not takes & _ACCOUNT:
                return True
    return False


class _Module(NamedTuple):
    """What the top level of a test module names."""

    tree: ast.Module
    #: The statements that give a name its value here.
    given: Dict[str, List[ast.stmt]]
    #: The names taken from another test module: its file, and the name there.
    taken: Dict[str, Tuple[Path, str]]
    #: The test modules imported whole.
    modules: Dict[str, Path]


class _Reader:
    """Which test files need the binary, by their own text or by a name from another test module.

    A skip mark is often shared: ``from .test_fern import _SKIP``, or ``test_fern._SKIP``, says
    nothing of ``tofu``, and what ``_SKIP`` is there does. So a name is followed to the statement
    that gives it its value, and on through the names that statement reads."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._modules: Dict[Path, _Module] = {}
        self._mention: Dict[Path, bool] = {}

    def needs_tofu(self, path: Path) -> bool:
        if not self._mentions(path):
            return False
        module = self._module(path)
        taken = [(path, name) for name in module.taken]
        whole = [read for read in self._reads(path, module.tree) if read[0] != path]
        return _looks_for_tofu(module.tree) or self._come_from_tofu([*taken, *whole])

    def tree(self, path: Path) -> ast.Module:
        return self._module(path).tree

    def _mentions(self, path: Path) -> bool:
        """Whether the text of *path*, or of a test module it takes names from, says ``tofu``.

        Only such a file is parsed: parsing them all takes most of a minute."""
        if path not in self._mention:
            text = path.read_text(encoding="utf-8")
            self._mention[path] = "tofu" in text.lower()
            for dots, module, names in () if self._mention[path] else _FROM.findall(text):
                whole = [f"{module}.{name}".strip(".") for name in re.findall(r"\w+", names)]
                sources = {self._file_of(path, len(dots), each) for each in [module, *whole]}
                if any(self._mentions(source) for source in sources if source is not None):
                    self._mention[path] = True
        return self._mention[path]

    def _reads(self, path: Path, tree: ast.AST) -> Iterator[Tuple[Path, str]]:
        """The names *tree*, of the module *path*, reads: each with the module that gives it."""
        module = self._module(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and (node.id in module.given or node.id in module.taken):
                yield path, node.id
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id in module.modules:
                    yield module.modules[node.value.id], node.attr

    def _come_from_tofu(self, names: Iterable[Tuple[Path, str]]) -> bool:
        """Whether one of *names*, each with its module, gets its value, however far back, from a
        look for the binary."""
        left, seen = list(names), set()
        while left:
            path, name = left.pop()
            if name in _ACCOUNT or (path, name) in seen:
                continue
            seen.add((path, name))
            module = self._module(path)
            if name in module.taken:
                left.append(module.taken[name])
            for statement in module.given.get(name, ()):
                if _looks_for_tofu(statement):
                    return True
                left.extend(self._reads(path, statement))
        return False

    def _module(self, path: Path) -> _Module:
        if path not in self._modules:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            given: Dict[str, List[ast.stmt]] = {}
            taken: Dict[str, Tuple[Path, str]] = {}
            modules: Dict[str, Path] = {}
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    given.setdefault(node.name, []).append(node)
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    for each in ast.walk(node):
                        if isinstance(each, ast.Name) and isinstance(each.ctx, ast.Store):
                            given.setdefault(each.id, []).append(node)
                elif isinstance(node, ast.ImportFrom):
                    source = self._file_of(path, node.level, node.module or "")
                    for alias in node.names:
                        whole = f"{node.module or ''}.{alias.name}".strip(".")
                        imported = self._file_of(path, node.level, whole)
                        if imported is not None:
                            modules[alias.asname or alias.name] = imported
                        elif source is not None:
                            taken[alias.asname or alias.name] = (source, alias.name)
            self._modules[path] = _Module(tree, given, taken, modules)
        return self._modules[path]

    def _file_of(self, path: Path, level: int, module: str) -> Optional[Path]:
        """The test module that ``from`` *level* dots *module* names in *path*, if it is one."""
        parts = module.split(".") if module else []
        if level:
            folder = path.parents[level - 1]
        elif parts[:1] == ["tests"]:
            folder = self._root
        else:
            return None
        found = folder.joinpath(*parts).with_suffix(".py") if parts else folder / "__init__.py"
        return found if found.is_file() else None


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
    reader = _Reader(root)
    missing = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        name = path.relative_to(root).as_posix()
        if any(fnmatch(name, pattern) for pattern in named):
            continue
        if reader.needs_tofu(path) and not (unit and _selected_as_unit(reader.tree(path))):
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
    assert _looks_for_tofu(ast.parse(test)) is needs


_FERN = """
from fluid_build.iac import runner
from .conftest import LIVE_SNOWFLAKE_ENABLED
_TOFU = runner.tofu_path()
_SKIP = pytest.mark.skipif(_TOFU is None, reason="tofu not on PATH")
_LIVE = pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason="no account")
NAMES = ["fern"]
def soil(): return NAMES
def init_or_skip(): return _TOFU or pytest.skip("tofu not on PATH")
"""


@pytest.mark.parametrize(
    "test, needs",
    [
        ("from .test_fern import _SKIP\n", True),
        ("from tests.iac.test_fern import _TOFU as FOUND\n", True),
        ("from .test_fern import init_or_skip\n", True),
        ("from .test_moss import MARK\n", True),
        ("from ._stand_in import SKIP_REASON\n", True),
        ("from . import test_fern\npytestmark = test_fern._SKIP\n", True),
        ("from tests.iac import _stand_in as here\nREADY = here.READY\n", True),
        ("from . import test_fern as fern\nNAMES = fern.NAMES\n", False),
        ("from .test_fern import NAMES, soil\n", False),
        ("from .test_fern import _LIVE\n", False),
        ("from .test_gone import _SKIP\nfrom somewhere import _SKIP as OTHER\n", False),
    ],
)
def test_a_name_from_another_test_module_is_followed(repo: Path, test: str, needs: bool) -> None:
    folder = repo / "tests" / "iac"
    (folder / "test_fern.py").write_text(_FERN, encoding="utf-8")
    (folder / "test_moss.py").write_text("from .test_fern import _SKIP as MARK\n", encoding="utf-8")
    (folder / "_stand_in.py").write_text(
        "READY, SKIP_REASON = ready()\ndef ready(): return shutil.which('tofu'), ''\n",
        encoding="utf-8",
    )
    (folder / "conftest.py").write_text(
        "LIVE_SNOWFLAKE_ENABLED = tofu_path() is not None\n", encoding="utf-8"
    )
    garden = folder / "test_garden.py"
    garden.write_text(test, encoding="utf-8")
    assert _Reader(repo).needs_tofu(garden) is needs
    assert (_MISSING[0] in _run(repo, test)) is needs
