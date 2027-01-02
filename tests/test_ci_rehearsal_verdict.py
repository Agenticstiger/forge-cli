# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the preview rehearsal and the compatibility gate promise.

The nightly rehearsal (``.github/workflows/preview-rehearsal.yml``): its shards are those of
``ci.yml``, it can read and nothing more, it is no required check, and it is green when
exactly the listed tests fail. The list (``tests/preview_known_red.txt``) has a reason for
each entry. The compatibility gate: ``ci.yml`` fetches the release the gate names, in one
constant.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import quoteattr

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO / ".github" / "workflows"
REHEARSAL = WORKFLOWS / "preview-rehearsal.yml"
CI = WORKFLOWS / "ci.yml"
GATE = REPO / "tests" / "fragments" / "test_compat_gate.py"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


shards = _load("ci_test_shard_for_rehearsal", REPO / "scripts" / "ci_test_shard.py")
rehearsal = _load("rehearsal_verdict", REPO / "scripts" / "ci" / "rehearsal_verdict.py")
KNOWN_RED = Path("tests") / "preview_known_red.txt"


def _document(path: Path) -> Dict[str, Any]:
    document: Dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    return document


def _jobs(path: Path = REHEARSAL) -> Dict[str, Any]:
    jobs: Dict[str, Any] = _document(path)["jobs"]
    return jobs


def _step(job: Dict[str, Any], name: str) -> Dict[str, Any]:
    found = [step for step in job["steps"] if step.get("name") == name]
    assert len(found) == 1, f"{len(found)} steps named {name!r}"
    step: Dict[str, Any] = found[0]
    return step


def _scripts() -> List[str]:
    """The shell of every step, without its comment lines."""
    return [
        "\n".join(
            line for line in step.get("run", "").splitlines() if not line.lstrip().startswith("#")
        )
        for job in _jobs().values()
        for step in job["steps"]
    ]


# ── the workflow ────────────────────────────────────────────────────────────


def test_it_runs_at_night_or_by_hand_and_so_is_no_required_check() -> None:
    document = _document(REHEARSAL)
    triggers = document.get("on", document.get(True))  # PyYAML reads ``on`` as True
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    (schedule,) = triggers["schedule"]
    assert re.fullmatch(r"\d+ \d+ \* \* \*", schedule["cron"]), "once a day"
    for job in _jobs().values():
        assert not job["name"].startswith("Test (Python"), "that name is a required check"


def test_it_reads_and_nothing_more() -> None:
    assert _document(REHEARSAL)["permissions"] == {"contents": "read"}
    for name, job in _jobs().items():
        assert "permissions" not in job, name
    text = REHEARSAL.read_text(encoding="utf-8")
    assert "secrets." not in text and "github.token" not in text
    for job in _jobs().values():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


def test_each_action_is_pinned_and_each_job_has_a_time_limit() -> None:
    for name, job in _jobs().items():
        assert 0 < job["timeout-minutes"] <= 60, name
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]


def test_the_shards_are_those_of_ci_and_there_is_no_second_list_of_tests() -> None:
    job = _jobs()["rehearse"]
    assert job["strategy"]["matrix"]["shard"] == list(shards.SHARDS)
    assert job["strategy"]["fail-fast"] is False
    run = _step(job, "Run tests")["run"]
    assert 'ci_test_shard.py "$SHARD"' in run and '"${shard_args[@]}"' in run
    named = [word for script in _scripts() for word in re.findall(r"\btests/[\w./-]+", script)]
    # tests/perf runs apart in ci.yml too; the other names are where a constant is read and
    # the list the verdict judges by.
    assert sorted(set(named)) == [
        "tests/fragments/test_compat_gate.py",
        "tests/perf",
        KNOWN_RED.as_posix(),
    ]


def test_the_shards_install_and_fetch_as_those_of_ci_do() -> None:
    ours, theirs = _jobs()["rehearse"], _jobs(CI)["test"]
    for name in ("Install dependencies",):
        assert _step(ours, name)["run"] == _step(theirs, name)["run"]
    fetch = "Fetch the compatibility gate's release tags"
    assert _step(ours, fetch)["run"] == _step(theirs, fetch)["run"]


def test_the_shards_take_the_recorded_versions_although_the_run_is_scheduled() -> None:
    env = _jobs()["rehearse"]["env"]
    for name in ("PIP_CONSTRAINT", "PIP_BUILD_CONSTRAINT"):
        assert env[name].endswith("/requirements/ci-constraints.txt")


def test_the_rehearsal_commits_nothing() -> None:
    for script in _scripts():
        assert not re.search(r"\bgit\s+(commit|push|add|tag)\b", script), script
    for name, job in _jobs().items():
        for step in job["steps"]:
            assert "create-pull-request" not in step.get("uses", ""), name


def test_the_verdict_runs_after_red_shards_and_judges_only_a_whole_run() -> None:
    verdict = _jobs()["verdict"]
    assert verdict["needs"] == "rehearse"
    assert verdict["if"] == "${{ !cancelled() }}"
    whole = _step(verdict, "Every shard ran to its end")
    assert whole["env"]["SHARDS_RESULT"] == "${{ needs.rehearse.result }}"
    steps = [step.get("name") for step in verdict["steps"]]
    assert steps.index("Every shard ran to its end") < steps.index(
        "Exactly the listed tests are red"
    )
    assert "|| true" not in str(verdict)
    for job in _jobs().values():
        assert "continue-on-error" not in str(job)


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize(("code", "passes"), [(0, True), (1, True), (2, False), (5, False)])
def test_a_shard_passes_on_red_tests_and_on_nothing_else(
    tmp_path: Path, code: int, passes: bool
) -> None:
    """pytest exits 1 for failed tests; 2 to 5 mean the run is not whole."""
    fake = tmp_path / "bin" / "python"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\n[ "$1" = "-m" ] && exit {code}\necho tests\n', encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    done = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _step(_jobs()["rehearse"], "Run tests")["run"]],
        cwd=tmp_path,
        env={"PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}", "SHARD": "rest"}
        | {"HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert (done.returncode == 0) is passes, done.stdout + done.stderr


# ── the compatibility gate ──────────────────────────────────────────────────


@pytest.mark.skipif(os.name != "posix" or not shutil.which("bash"), reason="needs bash")
def test_ci_fetches_both_releases_the_gate_names(tmp_path: Path) -> None:
    """The newest release stands in one constant of the gate, and the step reads it."""
    constants = {
        target.id: node.value.value
        for node in ast.parse(GATE.read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    step = _step(_jobs(CI)["test"], "Fetch the compatibility gate's release tags")
    assert step["if"] == "matrix.python-version == '3.12'"
    fake = tmp_path / "git"
    fake.write_text('#!/bin/sh\necho "$@" > "$SEEN"\n', encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    env_file = tmp_path / "env"

    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=REPO,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "SEEN": str(tmp_path / "seen"),
            "GITHUB_ENV": str(env_file),
        },
        check=True,
    )

    fetched = (tmp_path / "seen").read_text(encoding="utf-8")
    for tag in (constants["RELEASE_TAG"], constants["LAST_RELEASE_TAG"]):
        assert f"+refs/tags/{tag}:refs/tags/{tag}" in fetched
    assert "FLUID_COMPAT_GATE_REQUIRED=1" in env_file.read_text(encoding="utf-8")


# ── the list of known red tests ─────────────────────────────────────────────


def _known() -> Dict[str, str]:
    known: Dict[str, str] = rehearsal.read_known(REPO / KNOWN_RED)
    return known


def test_each_listed_test_has_a_reason() -> None:
    known = _known()
    assert known, "with nothing red, the rehearsal has done its work: remove it"
    for test, reason in known.items():
        assert len(reason) > 20 and not reason.startswith("TODO"), f"{test}: say why it is red"


def test_each_listed_test_exists() -> None:
    """A renamed or removed test would leave the list naming nothing."""
    defined: Dict[Path, set] = {}
    missing = []
    for test in _known():
        module, *rest = test.partition("[")[0].split("::")
        path = REPO / module
        if not path.is_file():
            missing.append(test)
            continue
        if path not in defined:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            defined[path] = {
                node.name
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            }
        if not set(rest) <= defined[path]:
            missing.append(test)
    assert not missing, f"{KNOWN_RED} names no test with: {missing}"


def test_a_list_without_a_reason_or_with_a_test_twice_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "known.txt"
    for text in ("tests/test_a.py::test_x\n", "# reason: r\na::b\n\nc::d\n", "# reason: r\na\na\n"):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(rehearsal.Problem):
            rehearsal.read_known(path)


# ── the verdict ─────────────────────────────────────────────────────────────


def _case(classname: str, name: str, what: Optional[str] = None) -> str:
    inner = f'<{what} message="m"/>' if what else ""
    return f"<testcase classname={quoteattr(classname)} name={quoteattr(name)}>{inner}</testcase>"


_GREEN = _case("tests.test_a", "test_green")
_RED = _case("tests.test_a.TestX", "test_known[a::b.c]", "failure")


def _run(tmp_path: Path, rest: str, known: Optional[str] = None) -> Path:
    """A checkout with two test modules and a results folder of a whole run."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    for module in ("test_a", "test_b"):
        (root / "tests" / f"{module}.py").write_text("", encoding="utf-8")
    (root / "tests" / KNOWN_RED.name).write_text(
        known
        or "# The header.\n\n# reason: it expects a released contract\ntests/test_a.py::TestX::test_known[a::b.c]\n",
        encoding="utf-8",
    )
    results = tmp_path / "results"
    results.mkdir()
    for filename in rehearsal.expected_results():
        body = rest if filename == "rest.xml" else _GREEN.replace("test_green", filename)
        (results / filename).write_text(
            f"<testsuites><testsuite>{body}</testsuite></testsuites>", encoding="utf-8"
        )
    return root


_KNOWN = ("--known", KNOWN_RED.as_posix())


def _verdict(root: Path, capsys: pytest.CaptureFixture[str], *extra: str) -> tuple:
    argv = ["verdict", str(root.parent / "results"), *_KNOWN, *extra]
    code = rehearsal.main(argv, root=root)
    return code, capsys.readouterr().out


@pytest.fixture(autouse=True)
def _no_summary_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


def test_the_expected_results_are_one_per_shard_and_the_perf_budgets() -> None:
    assert rehearsal.expected_results() == ["first.xml", "second.xml", "rest.xml", "perf.xml"]
    scripts = " ".join(_scripts())
    assert "results/${SHARD}.xml" in scripts and "results/perf.xml" in scripts


def test_green_when_exactly_the_listed_tests_are_red(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    root = _run(tmp_path, _GREEN + _RED)

    code, _ = _verdict(root, capsys)

    assert code == 0
    assert "Exactly the listed tests are red." in (tmp_path / "summary.md").read_text("utf-8")


@pytest.mark.parametrize(
    ("body", "name", "said"),
    [
        (_RED + _case("tests.test_b", "test_new", "failure"), "tests/test_b.py::test_new", None),
        (_RED + _case("tests.test_b", "test_new", "error"), "tests/test_b.py::test_new", None),
        # A module that cannot be collected.
        (_RED + _case("", "tests.test_b", "error"), "tests/test_b.py", None),
        (_case("tests.test_a.TestX", "test_known[a::b.c]"), "test_known", "passed"),
        (_case("tests.test_a.TestX", "test_known[a::b.c]", "skipped"), "test_known", "skipped"),
        (_GREEN, "test_known", "did not run"),
    ],
    ids=["one-more", "setup-error", "collection-error", "now-green", "now-skipped", "gone"],
)
def test_red_for_one_more_or_one_fewer_with_the_names_in_the_summary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    name: str,
    said: Optional[str],
) -> None:
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    root = _run(tmp_path, body)

    code, _ = _verdict(root, capsys)

    text = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert code == 1
    assert name in text
    assert ("On the list and not red" if said else "Red and not on the list") in text
    if said:
        assert f"({said})" in text


def test_a_run_that_is_not_whole_is_red(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _run(tmp_path, _RED)
    for filename, text in (("second.xml", None), ("perf.xml", "<testsuites/>")):
        path = tmp_path / "results" / filename
        kept = path.read_text(encoding="utf-8")
        path.unlink() if text is None else path.write_text(text, encoding="utf-8")

        code, out = _verdict(root, capsys)

        assert code == 2 and filename in out
        path.write_text(kept, encoding="utf-8")


def test_the_printed_list_keeps_the_reasons_and_is_what_a_run_accepts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _run(tmp_path, _RED + _case("tests.test_b", "test_new", "failure"))
    listed = root / KNOWN_RED
    proposed = tmp_path / "proposed.txt"

    _verdict(root, capsys, "--proposed", str(proposed))
    assert rehearsal.main(["list", str(tmp_path / "results"), *_KNOWN], root=root) == 0
    printed = capsys.readouterr().out

    assert printed == proposed.read_text(encoding="utf-8")
    assert printed.startswith("# The header.\n")
    listed.write_text(printed, encoding="utf-8")
    assert rehearsal.read_known(listed) == {
        "tests/test_a.py::TestX::test_known[a::b.c]": "it expects a released contract",
        "tests/test_b.py::test_new": rehearsal.NO_REASON,
    }
    assert _verdict(root, capsys)[0] == 0


@pytest.mark.slow
def test_the_ids_of_a_real_junit_file_are_the_ids_pytest_takes(tmp_path: Path) -> None:
    """A class, a parameter with ``::`` and ``.``, a setup error and a module that fails to
    import, written by this pytest and read back."""
    tests = tmp_path / "tests" / "sub"
    tests.mkdir(parents=True)
    (tests / "test_ids.py").write_text(
        "import pytest\n"
        "class TestX:\n"
        "    @pytest.mark.parametrize('v', ['a::b.c/d'])\n"
        "    def test_param(self, v):\n"
        "        assert False\n"
        "@pytest.fixture\n"
        "def broken():\n"
        "    raise RuntimeError\n"
        "def test_setup(broken):\n"
        "    pass\n",
        encoding="utf-8",
    )
    (tests / "test_broken.py").write_text("import no_such_module_here\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    junit = tmp_path / "junit.xml"
    subprocess.run(
        [sys.executable, "-m", "pytest", "tests/sub", "-q", "-p", "no:cacheprovider"]
        + ["-p", "no:randomly", "--continue-on-collection-errors", f"--junitxml={junit}"],
        cwd=tmp_path,
        capture_output=True,
        timeout=300,
    )
    import xml.etree.ElementTree as ElementTree

    ids = {
        rehearsal.node_id(c.get("classname", ""), c.get("name", ""), tmp_path)
        for c in ElementTree.parse(junit).getroot().iter("testcase")
    }

    assert ids == {
        "tests/sub/test_ids.py::TestX::test_param[a::b.c/d]",
        "tests/sub/test_ids.py::test_setup",
        "tests/sub/test_broken.py",
    }


@pytest.mark.slow
def test_a_marked_test_and_an_unknown_version_are_read_as_written(tmp_path: Path) -> None:
    """``own_version`` holds for the marked test alone, and no version is made up."""
    step = next(
        step
        for job in _jobs().values()
        for step in job["steps"]
        if "FLUID_TRY_AS" in step.get("env", {})
    )
    preview = step["env"]["FLUID_TRY_AS"]
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = own_version: x\n", encoding="utf-8")
    (tmp_path / "test_reading.py").write_text(
        "import pytest\n"
        "from fluid_build.util import safe_yaml\n"
        "def read(version):\n"
        "    text = f'{{fluidVersion: \"{version}\", id: library.loans}}'\n"
        "    return safe_yaml.load_yaml_safe(text)['fluidVersion']\n"
        "def test_1_is_read_as_the_preview():\n"
        f"    assert read('0.7.7') == {preview!r}\n"
        "    assert read('0.7.99') == '0.7.99'\n"
        "@pytest.mark.own_version\n"
        "def test_2_keeps_its_version():\n"
        "    assert read('0.7.7') == '0.7.7'\n"
        "def test_3_after_it():\n"
        f"    assert read('0.7.7') == {preview!r}\n",
        encoding="utf-8",
    )
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(tmp_path), "-q", "-p", "no:cacheprovider"]
        + ["-p", "no:randomly", "-p", "tests._infrastructure.try_preview"],
        cwd=REPO,
        env={**os.environ, "FLUID_TRY_AS": preview},
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert "3 passed" in run.stdout
