# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The test matrix runs each Python version as three shards, and nothing falls between them.

``scripts/ci_test_shard.py`` says which tests a shard runs, ``ci.yml`` runs the shards as the
jobs ``Test shard (Python X, first|second|rest)``, and the jobs ``Test (Python X)`` (the checks
that branch protection requires) pass only when every shard of their version did. What this file
holds:

* the split is complete: the node ids that ``first``, ``second`` and ``rest`` collect together
  are exactly the node ids of the whole tree, none twice (collects four times, so CI asks for it
  in one job with ``FLUID_SHARD_UNION_CHECK=1``; run it by hand the same way);
* the workflow and the script agree on the shards, the required names are still carried, and the
  perf budgets and the release-tag fetch are where they have to be;
* the ``Test (Python X)`` script fails when a shard of its version failed, was cancelled, was
  skipped, never started or is not one it knows, and when the jobs cannot be listed, and ignores
  the shards of the other versions (run against a stand-in ``gh``).
"""

from __future__ import annotations

import collections
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CI = REPO_ROOT / ".github" / "workflows" / "ci.yml"

_spec = importlib.util.spec_from_file_location(
    "ci_test_shard", REPO_ROOT / "scripts" / "ci_test_shard.py"
)
shards = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = shards
_spec.loader.exec_module(shards)

#: The checks the repository's rules require. Branch protection and the merge queue name them,
#: and only the repository owner changes those rules, so a change here is a change to them.
REQUIRED_CHECKS = [f"Test (Python {minor})" for minor in ("3.10", "3.11", "3.12", "3.13", "3.14")]

pytestmark = pytest.mark.unit


def _jobs() -> Dict[str, Any]:
    jobs: Dict[str, Any] = yaml.safe_load(CI.read_text("utf-8"))["jobs"]
    return jobs


def _step(job: Dict[str, Any], name: str) -> Dict[str, Any]:
    found = [step for step in job["steps"] if step.get("name") == name]
    assert len(found) == 1, f"{len(found)} steps named {name!r}"
    found_step: Dict[str, Any] = found[0]
    return found_step


# ── the script ───────────────────────────────────────────────────────────────────────────────


def test_every_listed_directory_exists_and_is_listed_once() -> None:
    assert shards.missing_dirs() == []
    for listed in (list(shards.FIRST_SHARD_DIRS), list(shards.SECOND_SHARD_DIRS)):
        assert listed == sorted(listed), "keep the list sorted, so a diff shows one line"
    listed = [*shards.FIRST_SHARD_DIRS, *shards.SECOND_SHARD_DIRS]
    assert len(listed) == len(set(listed)), "a directory is listed twice"
    for path in shards.NEVER_IN_A_SHARD:
        assert not any(path == f"tests/{name}" for name in listed), f"{path} is in no shard"


def test_each_entry_of_tests_is_selected_by_exactly_one_shard() -> None:
    first = shards.pytest_args("first")
    second = shards.pytest_args("second")
    rest = shards.pytest_args("rest")
    entries = sorted(
        entry.name
        for entry in (REPO_ROOT / "tests").iterdir()
        if entry.name != "__pycache__" and f"tests/{entry.name}" not in shards.NEVER_IN_A_SHARD
    )
    assert "tests" in rest and "tests" not in first and "tests" not in second
    for name in entries:
        path = f"tests/{name}"
        runs = [path in first, path in second, f"--ignore={path}" not in rest]
        assert sum(runs) == 1, f"{path} is run by {sum(runs)} shards"


def test_every_shard_leaves_out_what_runs_on_its_own() -> None:
    # Written out, not read from the script: the perf budgets are serial and the import-cycle
    # check starts one interpreter per module, and neither belongs in a parallel shard.
    for shard in shards.SHARDS:
        args = shards.pytest_args(shard)
        assert "--ignore=tests/perf" in args
        assert "--ignore=tests/test_import_cycles.py" in args


def test_an_unknown_shard_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown shard"):
        shards.pytest_args("middle")
    assert shards.main(["ci_test_shard.py", "middle"]) == 2
    assert shards.main(["ci_test_shard.py"]) == 2


def test_the_script_prints_one_argument_per_line(capsys: pytest.CaptureFixture[str]) -> None:
    for shard in shards.SHARDS:
        assert shards.main(["ci_test_shard.py", shard]) == 0
        assert capsys.readouterr().out.splitlines() == shards.pytest_args(shard)


def test_a_listed_directory_that_is_gone_stops_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(shards, "FIRST_SHARD_DIRS", (*shards.FIRST_SHARD_DIRS, "no_such_directory"))
    assert shards.main(["ci_test_shard.py", "rest"]) == 2
    assert "no_such_directory" in capsys.readouterr().err


# ── the workflow ─────────────────────────────────────────────────────────────────────────────


def test_the_workflow_names_the_shards_of_the_script() -> None:
    jobs = _jobs()
    assert jobs["test"]["strategy"]["matrix"]["shard"] == list(shards.SHARDS)
    gate = jobs["test-result"]["steps"][0]["env"]["SHARDS"].split()
    assert gate == list(shards.SHARDS)
    assert jobs["test"]["name"] == (
        "Test shard (Python ${{ matrix.python-version }}, ${{ matrix.shard }})"
    )
    # The check script looks a shard job up by this name.
    assert 'prefix = f"Test shard (Python {py}, "' in _check_script()


def test_the_required_checks_are_carried_by_the_result_job_alone() -> None:
    jobs = _jobs()
    result = jobs["test-result"]
    assert result["name"] == "Test (Python ${{ matrix.python-version }})"
    versions = result["strategy"]["matrix"]["python-version"]
    assert versions == jobs["test"]["strategy"]["matrix"]["python-version"]
    assert [f"Test (Python {minor})" for minor in versions] == REQUIRED_CHECKS
    carriers = [
        job_id
        for job_id, job in jobs.items()
        if str(job.get("name", "")).startswith("Test (Python")
    ]
    assert carriers == ["test-result"]


def test_the_result_job_runs_after_failures_and_asks_for_nothing_else() -> None:
    result = _jobs()["test-result"]
    assert result["needs"] == ["test", "live-databases", "provider-sdk", "credential-pairing"]
    # Without it a job whose `needs` failed is skipped, and a skipped required check passes.
    assert result["if"] == "always()"
    assert result["permissions"] == {"actions": "read"}
    assert result["strategy"]["fail-fast"] is False
    assert "uses" not in str(result["steps"]), "the check runs no third-party action"


def test_the_perf_budgets_run_once_per_version_and_not_under_a_shard_that_skips_them() -> None:
    job = _jobs()["test"]
    perf = _step(job, "Perf budgets (serial)")
    assert perf["if"] == "matrix.shard == 'first'"
    assert "tests/perf" in perf["run"]


def test_the_release_tag_of_the_compat_gate_is_fetched_by_both_shards() -> None:
    fetch = _step(_jobs()["test"], "Fetch the compatibility gate's release tag")
    assert fetch["if"] == "matrix.python-version == '3.12'"


def test_the_test_step_takes_its_arguments_from_the_script() -> None:
    run = _step(_jobs()["test"], "Run tests")
    assert run["env"]["SHARD"] == "${{ matrix.shard }}"
    assert 'ci_test_shard.py "$SHARD"' in run["run"]
    assert '"${shard_args[@]}"' in run["run"]
    assert "--ignore" not in run["run"], "the ignores come from the script"


def test_the_union_check_runs_in_the_shard_that_collects_its_test() -> None:
    """The check lives in this file, and a shard only collects what the script gives it: if
    the job that sets the variable were the other shard, the check would be skipped for ever."""
    here = Path(__file__).resolve().relative_to(REPO_ROOT / "tests")
    owner = "rest"
    if here.parts[0] in shards.FIRST_SHARD_DIRS:
        owner = "first"
    elif here.parts[0] in shards.SECOND_SHARD_DIRS:
        owner = "second"
    union = _step(_jobs()["test"], "Run tests")["env"]["FLUID_SHARD_UNION_CHECK"]
    assert "matrix.python-version == '3.12'" in union
    assert f"matrix.shard == '{owner}'" in union
    assert union.count("matrix.shard") == 1


def test_each_shard_uploads_its_own_junit_file() -> None:
    upload = _step(_jobs()["test"], "Upload test results")
    name = upload["with"]["name"]
    assert "matrix.python-version" in name and "matrix.shard" in name


def _run_tests_step(tmp_path: Path, script_exit: int) -> "subprocess.CompletedProcess[str]":
    """Run the `Run tests` step's script with a stand-in `python`: the shard script exits
    ``script_exit`` after printing two arguments, and pytest only logs what it was given."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stand_in = bin_dir / "python"
    stand_in.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "scripts/ci_test_shard.py" ]; then\n'
        '  echo "tests/one"; echo "--ignore=tests/two"; exit ' + str(script_exit) + "\n"
        "fi\n"
        'echo "$@" >> "$STUB_LOG"\n'
    )
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IXUSR)
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_LOG": str(tmp_path / "pytest-calls.log"),
        "SHARD": "first",
    }
    script = _step(_jobs()["test"], "Run tests")["run"]
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_the_test_step_hands_the_shard_arguments_to_pytest(tmp_path: Path) -> None:
    done = _run_tests_step(tmp_path, script_exit=0)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = (tmp_path / "pytest-calls.log").read_text().splitlines()
    assert calls == [
        "-m pytest -n auto --dist loadscope tests/one --ignore=tests/two --junitxml=junit.xml -q"
    ]


def test_a_failed_shard_script_stops_the_test_step_before_pytest_runs(tmp_path: Path) -> None:
    # With no arguments pytest would run every test under tests/ in this shard.
    done = _run_tests_step(tmp_path, script_exit=2)
    assert done.returncode != 0
    assert not (tmp_path / "pytest-calls.log").exists()


# ── the `Test (Python X)` check, run against a stand-in `gh` ──────────────────────────────────


def _check_script() -> str:
    script: str = _jobs()["test-result"]["steps"][0]["run"]
    return script


_STUB_GH = """\
#!{python}
import json, os, sys
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("STUB_FAIL"):
    sys.stderr.write("HTTP 502\\n")
    sys.exit(1)
for entry in json.load(open(os.environ["STUB_JOBS"])):
    print(json.dumps(entry))
"""


def _run_check(
    tmp_path: Path, jobs: List[List[Any]], py: str = "3.10", fail: bool = False
) -> "subprocess.CompletedProcess[str]":
    """Run the check's script as a runner would, with ``jobs`` as the run's job list."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text(_STUB_GH.format(python=sys.executable))
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    listing = tmp_path / "jobs.json"
    listing.write_text(json.dumps(jobs))
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_JOBS": str(listing),
        "STUB_LOG": str(tmp_path / "calls.log"),
        "GH_TOKEN": "not-a-token",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_RUN_ID": "4242",
        "PY": py,
        "SHARDS": " ".join(shards.SHARDS),
        "JOBS_RETRY_PAUSE": "0",
    }
    if fail:
        env["STUB_FAIL"] = "1"
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", _check_script()],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def _shard_jobs(
    py: str,
    first: Optional[str] = "success",
    second: Optional[str] = "success",
    rest: Optional[str] = "success",
    attempt: int = 1,
) -> List[List[Any]]:
    """The jobs the API lists for the shards of ``py``: ``[name, conclusion, status,
    run_attempt]``. A conclusion of ``"-"`` means the job never started (no entry)."""
    jobs: List[List[Any]] = []
    for shard, conclusion in (("first", first), ("second", second), ("rest", rest)):
        if conclusion == "-":
            continue
        status = "completed" if conclusion else "in_progress"
        jobs.append([f"Test shard (Python {py}, {shard})", conclusion, status, attempt])
    return jobs


def test_the_check_passes_when_every_shard_passed(tmp_path: Path) -> None:
    done = _run_check(tmp_path, _shard_jobs("3.10"))
    assert done.returncode == 0, done.stdout + done.stderr
    calls = [json.loads(line) for line in (tmp_path / "calls.log").read_text().splitlines()]
    assert len(calls) == 1 and calls[0][0] == "api"
    assert "repos/owner/repo/actions/runs/4242/jobs?filter=all&per_page=100" in calls[0]
    assert "--paginate" in calls[0]


@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped", "timed_out", None, "-"])
@pytest.mark.parametrize("which", list(shards.SHARDS))
def test_the_check_fails_for_a_shard_that_did_not_pass(
    tmp_path: Path, which: str, bad: Optional[str]
) -> None:
    ok = {**{shard: "success" for shard in shards.SHARDS}, which: bad}
    done = _run_check(tmp_path, _shard_jobs("3.10", **ok))
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"Test shard (Python 3.10, {which})" in done.stdout
    assert "::error::" in done.stdout


def test_the_check_of_one_version_does_not_read_the_shards_of_another(tmp_path: Path) -> None:
    jobs = _shard_jobs("3.10", rest="failure") + _shard_jobs("3.11")
    assert _run_check(tmp_path, jobs, py="3.11").returncode == 0
    assert _run_check(tmp_path, jobs, py="3.10").returncode == 1


def test_the_check_does_not_read_the_jobs_of_a_longer_version_name(tmp_path: Path) -> None:
    # "3.1" is a prefix of "3.10": the shards of 3.10 must not count as shards of 3.1.
    jobs = _shard_jobs("3.1") + _shard_jobs("3.10", rest="failure")
    done = _run_check(tmp_path, jobs, py="3.1")
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_check_fails_for_a_shard_job_it_does_not_know(tmp_path: Path) -> None:
    jobs = _shard_jobs("3.10") + [["Test shard (Python 3.10, third)", "success", "completed", 1]]
    done = _run_check(tmp_path, jobs)
    assert done.returncode == 1
    assert "third" in done.stdout


def test_the_check_fails_when_a_shard_appears_twice(tmp_path: Path) -> None:
    jobs = _shard_jobs("3.10") + [["Test shard (Python 3.10, first)", "success", "completed", 1]]
    assert _run_check(tmp_path, jobs).returncode == 1


def test_a_shard_that_passed_on_a_re_run_counts_as_passed(tmp_path: Path) -> None:
    # Attempt 1: `first` failed. Attempt 2 ran `first` again and it passed; `rest` was not
    # run again (it passed in attempt 1, and the listing still holds that execution).
    jobs = _shard_jobs("3.10", first="failure") + _shard_jobs("3.10", rest="-", attempt=2)
    done = _run_check(tmp_path, jobs)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_shard_that_failed_on_a_re_run_counts_as_failed(tmp_path: Path) -> None:
    jobs = _shard_jobs("3.10") + _shard_jobs("3.10", first="failure", rest="-", attempt=2)
    done = _run_check(tmp_path, jobs)
    assert done.returncode == 1
    assert "Test shard (Python 3.10, first): failure" in done.stdout


def test_two_jobs_of_one_name_in_the_latest_attempt_fail_the_check(tmp_path: Path) -> None:
    jobs = _shard_jobs("3.10") + _shard_jobs("3.10", first="failure", rest="-", attempt=2)
    jobs += [["Test shard (Python 3.10, first)", "success", "completed", 2]]
    assert _run_check(tmp_path, jobs).returncode == 1


def test_the_check_fails_when_the_run_lists_no_job_of_the_version(tmp_path: Path) -> None:
    done = _run_check(tmp_path, [["Lint & Format", "success", "completed", 1]])
    assert done.returncode == 1
    assert done.stdout.count("missing") == len(shards.SHARDS)


def test_the_check_fails_when_the_jobs_cannot_be_listed(tmp_path: Path) -> None:
    done = _run_check(tmp_path, _shard_jobs("3.10"), fail=True)
    assert done.returncode == 1
    assert "could not list the jobs" in done.stdout
    assert len((tmp_path / "calls.log").read_text().splitlines()) == 3, "tries three times"


# ── the jobs that `Test (Python 3.12)` carries besides the shards ─────────────────────────────


def _carried_step() -> Dict[str, Any]:
    return _step(
        _jobs()["test-result"], "The jobs that count for Python 3.12 besides the shards succeeded"
    )


def _run_carried(needs: Dict[str, str], jobs: str) -> "subprocess.CompletedProcess[str]":
    """Run the step for ``jobs`` with ``needs``, job id to result, as GitHub hands it over."""
    listing = {name: {"result": result, "outputs": {}} for name, result in needs.items()}
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", _carried_step()["run"]],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "NEEDS": json.dumps(listing), "JOBS": jobs},
        timeout=60,
    )


def test_every_job_the_result_waits_for_counts() -> None:
    step = _carried_step()
    # Also after a failed shard, whose step ends the job otherwise.
    assert step["if"] == "always() && matrix.python-version == '3.12'"
    assert step["env"]["NEEDS"] == "${{ toJSON(needs) }}"
    # A job in `needs` alone would be waited for and never judged.
    assert ["test", *step["env"]["JOBS"].split()] == _jobs()["test-result"]["needs"]


def test_the_carried_jobs_pass_when_each_succeeded_whatever_the_shards_did() -> None:
    done = _run_carried({"test": "failure", "one": "success", "two": "success"}, "one two")
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("bad", ["failure", "cancelled", "skipped"])
def test_a_carried_job_that_did_not_succeed_fails_the_check(bad: str) -> None:
    done = _run_carried({"test": "success", "one": bad, "two": "success"}, "one two")
    assert done.returncode == 1, done.stdout + done.stderr
    assert f"::error::one: {bad}" in done.stdout


def test_a_carried_job_that_is_not_needed_fails_the_check() -> None:
    assert _run_carried({"test": "success"}, "one").returncode == 1


# ── the split is complete ────────────────────────────────────────────────────────────────────


def _collect(args: List[str]) -> "collections.Counter[str]":
    """The node ids pytest collects for ``args``, as CI would (same options, same selection)."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_") and key != "FLUID_SHARD_UNION_CHECK"
    }
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-qq",
            "-p",
            "no:randomly",
            "-p",
            "no:cacheprovider",
            *args,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=env,
        timeout=900,
    )
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    return collections.Counter(
        line for line in done.stdout.splitlines() if line.startswith("tests/") and "::" in line
    )


def _assert_union(whole: "collections.Counter[str]", *parts: "collections.Counter[str]") -> None:
    assert whole and parts and all(parts)
    seen: "collections.Counter[str]" = collections.Counter()
    for part in parts:
        both = sorted(set(seen) & set(part))
        assert not both, f"{len(both)} tests run in both shards, for example {both[:10]}"
        seen += part
    missing = sorted(set(whole) - set(seen))
    assert not missing, f"{len(missing)} tests run in neither shard, for example {missing[:10]}"
    extra = sorted(set(seen) - set(whole))
    assert not extra, f"{len(extra)} tests only a shard collects, for example {extra[:10]}"
    assert seen == whole, "a node id is collected a different number of times"


def _ids(*names: str) -> "collections.Counter[str]":
    return collections.Counter(f"tests/{name}.py::test" for name in names)


def test_the_comparison_accepts_a_split_and_names_what_goes_wrong() -> None:
    _assert_union(_ids("a", "b", "c"), _ids("a"), _ids("b", "c"))
    with pytest.raises(AssertionError, match="both shards"):
        _assert_union(_ids("a", "b"), _ids("a", "b"), _ids("b"))
    with pytest.raises(AssertionError, match="neither shard"):
        _assert_union(_ids("a", "b", "c"), _ids("a"), _ids("b"))
    with pytest.raises(AssertionError, match="only a shard collects"):
        _assert_union(_ids("a", "b"), _ids("a"), _ids("b", "c"))
    with pytest.raises(AssertionError):
        _assert_union(_ids("a"), _ids(), _ids("a"))


@pytest.mark.skipif(
    os.environ.get("FLUID_SHARD_UNION_CHECK") != "1",
    reason="collects the suite four times (minutes); CI sets FLUID_SHARD_UNION_CHECK=1 in one job",
)
@pytest.mark.timeout(1800)
def test_the_shards_collect_exactly_the_tests_of_the_whole_tree() -> None:
    """A test directory added tomorrow lands in ``rest``; one that is renamed or listed twice
    shows here. The whole tree is collected as CI did before the split: no path, so
    ``testpaths``, with the two things no parallel run takes left out."""
    whole = _collect([f"--ignore={path}" for path in shards.NEVER_IN_A_SHARD])
    _assert_union(whole, *[_collect(shards.pytest_args(shard)) for shard in shards.SHARDS])


# ── coverage comes from the 3.14 shards ──────────────────────────────────────────────────────


def test_only_the_shards_of_the_coverage_python_measure() -> None:
    step = _step(_jobs()["test"], "Run tests")
    assert step["env"]["MEASURE"] == "${{ matrix.python-version == '3.14' && '1' || '' }}"
    guard = _step(_jobs()["test"], "Coverage measures with sysmon")
    assert guard["if"] == "matrix.python-version == '3.14'"
    upload = _step(_jobs()["test"], "Upload coverage data")
    assert upload["with"]["name"] == "coverage-shard-${{ matrix.shard }}"
    assert upload["with"]["include-hidden-files"] is True
    assert upload["with"]["if-no-files-found"] == "error"


def test_the_gates_read_the_union_of_the_shards() -> None:
    job = _jobs()["coverage-and-audit"]
    assert job["name"] == "Coverage & Audit (Python 3.14)"
    assert job["needs"] == "test"
    combine = _step(job, "Combine the shards' coverage data")
    assert combine["env"]["SHARDS"].split() == list(shards.SHARDS)
    assert not any("pytest" in str(step.get("run", "")) for step in job["steps"])


@pytest.mark.parametrize("absent", [*shards.SHARDS, None], ids=[*shards.SHARDS, "none missing"])
def test_the_combine_step_fails_when_a_shard_left_no_data(
    tmp_path: Path, absent: Optional[str]
) -> None:
    """A missing file would only lower the figures, which the gates may still pass."""
    for shard in shards.SHARDS:
        if shard != absent:
            (tmp_path / f".coverage.shard-{shard}").write_text("data")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stand_in = bin_dir / "python"
    stand_in.write_text('#!/bin/bash\necho "$@" >> "$STUB_LOG"\n')
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.log"
    done = subprocess.run(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-e",
            "-o",
            "pipefail",
            "-c",
            _step(_jobs()["coverage-and-audit"], "Combine the shards' coverage data")["run"],
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "SHARDS": " ".join(shards.SHARDS),
        },
        timeout=60,
    )
    if absent is None:
        assert done.returncode == 0, done.stdout + done.stderr
        assert "-m coverage combine" in log.read_text()
    else:
        assert done.returncode == 1, done.stdout + done.stderr
        assert f"from the {absent} shard" in done.stdout
        assert not log.exists(), "nothing is combined or reported"
