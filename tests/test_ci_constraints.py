# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A pull request installs the versions requirements/ci-constraints.txt records.

One dependency release once turned every open pull request red. The composite
action ``.github/actions/ci-constraints`` points pip and uv at the recorded
versions, and these tests hold every install of a workflow that runs on a pull
request, a push or a merge group to it, apart from the ones named below.

The scan reads the workflow files. It does not resolve or install anything.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
ACTION = "./.github/actions/ci-constraints"
_TRIGGERS = {"pull_request", "pull_request_target", "push", "merge_group"}
#: A release installs what a person installing the release gets, so nothing holds it.
_NOT_HELD = {"release.yml"}
_NAMES = ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT", "UV_CONSTRAINT", "UV_BUILD_CONSTRAINT")

_INSTALL = re.compile(
    r"(?:\bpip[\d.]*|\$\{?PIP\}?)\"?(?:\s+-{1,2}[\w-]+(?:=\S+|\s+\d+)?)*\s+(?:install|wheel)\b"
    r"|\buvx\b|\bpipx\b|\buv\s+(?:sync|run|add|tool\s+(?:install|run))\b"
)
#: The step drops the constraint for the commands after this one.
_DROPS = re.compile(
    r"\bunset\b.*\bPIP_CONSTRAINT\b|\s-u\s*PIP_CONSTRAINT\b"
    r"|^(?:export\s+)?PIP_CONSTRAINT=(?:''|\"\"|/dev/null)?$"
)
_WORD = re.compile(r"\"[^\"]*\"|'[^']*'|[^\s\"']+")
_NAMED = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?([<>=!~].*)?$")


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _recorded() -> set:
    text = (REPO / "requirements" / "ci-constraints.txt").read_text(encoding="utf-8")
    return {
        _canonical(line.split("==")[0].split("[")[0])
        for line in text.splitlines()
        if re.match(r"[A-Za-z0-9][^\s;]*==", line)
    }


def _compiled_extras() -> List[str]:
    script = (REPO / "scripts" / "ci" / "compile_requirements.sh").read_text(encoding="utf-8")
    block = script.split("    ci-constraints)\n", 1)[1].split(";;", 1)[0]
    return re.findall(r"--extra (\S+)", block)


def _unrecorded(command: str) -> List[str]:
    """What a held install names that the constraints file does not hold."""
    found = []
    for extras in re.findall(r"(?<![\w-])\.\[([^\]$]*)\]", command):
        found += [f"extra {e}" for e in extras.split(",") if e.strip() not in _compiled_extras()]
    words = [w.strip("\"')") for w in _WORD.findall(command[_INSTALL.search(command).end() :])]
    for word in words:
        named = _NAMED.match(word)
        # An exact pin in the command holds itself.
        if not named or word.isdigit() or (named[2] or "").startswith("=="):
            continue
        if _canonical(named[1]) not in _recorded() | {"data-product-forge"}:
            found.append(named[1])
    return found


#: ``(workflow, job, text of the command)`` for each install that takes versions of its own.
EXCEPTIONS: Dict[Tuple[str, str, str], str] = {
    ("ci.yml", "mcp-sdk-drift", '"mcp==${{'): "one MCP SDK version of the matrix",
    ("ci.yml", "duckdb-floor", '"${SPEC}"'): "the DuckDB floor or line of the matrix",
    ("ci.yml", "live-databases", '"duckdb==${floor}"'): "the DuckDB floor leg",
    ("ci.yml", "sqlglot-floor", '"sqlglot==${floor}"'): "the sqlglot floor",
    ("ci.yml", "security", "--upgrade pip"): "pip-audit reads what a person installs",
    ("ci.yml", "security", '-e ".[dev]"'): "pip-audit reads what a person installs",
    (
        "integration-emulated-heavy.yml",
        "datahub-integration",
        "acryl-datahub==",
    ): "one DataHub client, which pins its dependencies its own way",
    (
        "integration-emulated-heavy.yml",
        "lakekeeper-integration",
        "dbt-core==1.11.17",
    ): "a job that pins an older dbt line than the recorded one",
    (
        "integration-emulated-heavy.yml",
        "lakekeeper-integration",
        "--upgrade pip",
    ): "the same job, which takes no constraint",
    (
        "airflow-dag-load.yml",
        "dag-load",
        '"$RUNNER_TEMP/airflow/bin/python" -m pip install --upgrade pip',
    ): "Airflow's own environment",
    (
        "airflow-dag-load.yml",
        "dag-load",
        '"apache-airflow==${AIRFLOW_VERSION}"',
    ): "Airflow's own environment, under Airflow's constraints file",
}


def _document(path: Path) -> Dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _triggers(document: Dict[str, Any]) -> set:
    # PyYAML reads the key ``on`` as the boolean True.
    on = document.get("on", document.get(True))
    return {on} if isinstance(on, str) else set(on)


def _parts(script: str) -> Iterator[str]:
    joined = re.sub(r"\\\n\s*", " ", script)
    for line in joined.splitlines():
        line = line.strip()
        if line.startswith("#"):  # before the split: a comment may hold `;` or `||`
            continue
        for part in re.split(r";;|;|&&|\|\|", line):
            part = part.strip()
            if part and not part.startswith(("#", "echo ")):
                yield part


def installs(root: Path) -> Iterator[Tuple[str, str, str, bool]]:
    """``(workflow, job, command, held)`` for every install a pull request can run."""
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        document = _document(path)
        if path.name in _NOT_HELD or not _triggers(document) & _TRIGGERS:
            continue
        for name, job in (document.get("jobs") or {}).items():
            held = False
            for step in job.get("steps", []):
                if step.get("uses") == ACTION and "if" not in step:
                    held = True
                dropped = any(n in (step.get("env") or {}) for n in _NAMES)
                for part in _parts(step.get("run", "")):
                    if _DROPS.search(part):
                        dropped = True
                    if "GITHUB_ENV" in part and "PIP_CONSTRAINT" in part:
                        held = False
                    if _INSTALL.search(part):
                        own = re.search(r"(?<![\w$])PIP_CONSTRAINT=", part)
                        yield path.name, name, part, held and not dropped and not own


def floating(root: Path) -> List[str]:
    """Every install that is neither held, hash-locked nor a named exception."""
    found = []
    for workflow, job, command, held in installs(root):
        where = f"{workflow}: {job}"
        if "--require-hashes" in command:
            if held:
                found.append(f"{where}: a hash-locked install under the constraint")
            continue
        if held:
            found += [f"{where}: {name} is not recorded" for name in _unrecorded(command)]
            continue
        # Nothing is resolved, and no build backend is fetched.
        if "--no-deps" in command and "--no-build-isolation" in command:
            continue
        if not any((workflow, job) == key[:2] and key[2] in command for key in EXCEPTIONS):
            found.append(f"{where}: {command}")
    return found


def test_no_composite_action_installs_anything() -> None:
    """The scan reads workflow steps, so an install must not hide in an action."""
    for path in (REPO / ".github" / "actions").glob("**/action.y*ml"):
        for step in _document(path)["runs"].get("steps", []):
            assert not any(map(_INSTALL.search, _parts(step.get("run", "")))), path


def test_every_pull_request_install_is_held_or_named() -> None:
    found = floating(REPO)
    assert not found, "add `uses: " + ACTION + "` before the install:\n" + "\n".join(found)


def test_the_scan_sees_the_installs() -> None:
    """A scan that stopped recognising installs would pass over nothing."""
    assert len(list(installs(REPO))) >= 60


def test_every_exception_still_names_an_install_that_is_not_held() -> None:
    free = [(w, j, c) for w, j, c, held in installs(REPO) if not held]
    for workflow, job, text in EXCEPTIONS:
        assert any((workflow, job) == (w, j) and text in c for w, j, c in free), (job, text)


def _planted(tmp_path: Path, steps: str, trigger: str = "pull_request") -> List[str]:
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    body = textwrap.indent(textwrap.dedent(steps), " " * 6)
    (workflows / "probe.yml").write_text(
        f"on: [{trigger}]\njobs:\n  probe:\n    steps:\n{body}", encoding="utf-8"
    )
    return floating(tmp_path)


_USE = f"- uses: {ACTION}\n"


@pytest.mark.parametrize(
    "steps",
    [
        "- run: pip install -e .\n",
        f"- run: pip install -e .\n{_USE}",
        f"- uses: {ACTION}\n  if: runner.os == 'Linux'\n- run: pip install -e .\n",
        f"{_USE}- run: PIP_CONSTRAINT='' pip install requests\n",
        f'{_USE}- env:\n    PIP_CONSTRAINT: ""\n  run: pip install requests\n',
        f"{_USE}- run: python -m pip install --require-hashes -r requirements/ci-tools.txt\n",
        "- run: |\n    python -m venv v\n    v/bin/pip install -q pytest\n",
        "- run: uvx ruff check\n",
        f"{_USE}- run: |\n    unset PIP_CONSTRAINT\n    pip install requests\n",
        f"{_USE}- run: PIP_CONSTRAINT=/dev/null pip install requests\n",
        "- run: echo go && pip install requests\n",
        "- run: pip --timeout 30 install requests\n",
        "- run: pip install --no-deps requests\n",
        "- run: uv sync\n",
        f"{_USE}- run: pip install a-package-nothing-records\n",
        f"{_USE}- run: pip install -e '.[dev,copilot]'\n",
    ],
    ids=[
        "no action",
        "the action comes later",
        "a condition can skip the action",
        "unset on the command",
        "unset on the step",
        "hash lock under the constraint",
        "a venv's pip",
        "uvx",
        "unset on its own line",
        "another constraints file",
        "after an echo",
        "an option with its value apart",
        "no deps, but an isolated build",
        "uv sync",
        "a package the file does not record",
        "an extra the file does not cover",
    ],
)
def test_the_scan_refuses(tmp_path: Path, steps: str) -> None:
    assert _planted(tmp_path, steps)


@pytest.mark.parametrize("trigger", sorted(_TRIGGERS))
def test_each_trigger_is_scanned(tmp_path: Path, trigger: str) -> None:
    assert _planted(tmp_path, "- run: pip install -e .\n", trigger)


def test_the_scan_accepts_a_held_install(tmp_path: Path) -> None:
    assert _planted(tmp_path, f"{_USE}- run: pip install -e .\n") == []


def test_the_scan_reads_no_install_out_of_a_comment(tmp_path: Path) -> None:
    script = "- run: |\n    # It ended in `|| pip install -e .`; In run 1 that hid a failure.\n    true\n"
    assert _planted(tmp_path, script) == []  # read as a command, it would be an unheld install


@pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("newest", ["false", "true"])
def test_the_action_sets_the_variables_unless_the_run_wants_the_newest(
    tmp_path: Path, newest: str
) -> None:
    (step,) = _document(REPO / ACTION / "action.yml")["runs"]["steps"]
    github_env = tmp_path / "env"
    github_env.touch()
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        check=True,
        env={
            "PATH": os.environ["PATH"],
            "NEWEST": newest,
            "GITHUB_ENV": str(github_env),
            "GITHUB_WORKSPACE": str(REPO),
        },
    )
    written = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    held = str(REPO / "requirements" / "ci-constraints.txt")
    names = ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT", "UV_CONSTRAINT", "UV_BUILD_CONSTRAINT")
    assert written == ({} if newest == "true" else {name: held for name in names})


def test_the_constraints_cover_the_extras_the_jobs_install() -> None:
    """A project dependency the file does not name would float."""
    packaging = pytest.importorskip("packaging.requirements")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        import tomli as tomllib
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    wanted = list(project["dependencies"])
    for extra in _compiled_extras():
        wanted += project["optional-dependencies"][extra]
    missing = {_canonical(packaging.Requirement(line).name) for line in wanted} - _recorded()
    missing -= {"data-product-forge"}  # a self reference names the project
    assert not missing, f"run scripts/ci/compile_requirements.sh ci-constraints: {sorted(missing)}"


def _check_script() -> Any:
    pytest.importorskip("packaging")
    path = REPO / "scripts" / "ci" / "check_constraints.py"
    spec = importlib.util.spec_from_file_location("check_constraints", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_recorded_versions_meet_pyproject() -> None:
    assert _check_script().unmet() == []


@pytest.mark.parametrize(
    "moved",
    ["tool==2.0", "tool>=2", "another-tool"],
    ids=["an exact pin", "a raised floor", "a new dependency"],
)
def test_a_requirement_the_file_does_not_meet_is_named_with_the_command(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    check = _check_script()
    (tmp_path / "scripts" / "ci").mkdir(parents=True)
    (tmp_path / "requirements").mkdir()
    (tmp_path / "scripts" / "ci" / "compile_requirements.sh").write_text(
        "    ci-constraints)\n      uv pip compile --extra dev\n      ;;\n", encoding="utf-8"
    )
    (tmp_path / "requirements" / "ci-constraints.txt").write_text("tool==1.0\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "p"\ndependencies = []\n'
        f'[project.optional-dependencies]\ndev = ["{moved}"]\n',
        encoding="utf-8",
    )
    unmet = check.unmet(tmp_path)
    assert len(unmet) == 1 and moved in unmet[0]
    monkeypatch.setattr(check, "unmet", lambda: unmet)
    assert check.main() == 1
    assert check.COMMAND in capsys.readouterr().out


def test_an_extra_that_only_names_other_extras_is_followed(tmp_path: Path) -> None:
    """``dev`` names other extras of the project. A package one of them asks for, missing
    from the file, would go unheld."""
    check = _check_script()
    (tmp_path / "scripts" / "ci").mkdir(parents=True)
    (tmp_path / "requirements").mkdir()
    (tmp_path / "scripts" / "ci" / "compile_requirements.sh").write_text(
        "    ci-constraints)\n      uv pip compile --extra dev\n      ;;\n", encoding="utf-8"
    )
    (tmp_path / "requirements" / "ci-constraints.txt").write_text("tool==1.0\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "p"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        'dev = ["p[shed,beds]"]\nshed = ["tool>=1"]\nbeds = ["p[paths]"]\n'
        'paths = ["gravel>=2"]\n',
        encoding="utf-8",
    )
    unmet = check.unmet(tmp_path)
    assert len(unmet) == 1 and "gravel>=2" in unmet[0], unmet
