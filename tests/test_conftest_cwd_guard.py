# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The guard in ``tests/conftest.py`` that stops a test writing under the cwd's ``.fluid``.

Each case copies the conftest next to a throwaway test and runs pytest on it in a scratch
directory, so the checkout is never written to.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

import pytest

CONFTEST = Path(__file__).with_name("conftest.py")

WRITER = """
import os


def test_writes_into_the_cwd():
    os.makedirs(".fluid/agents/run", exist_ok=True)
    with open(".fluid/agents/run/checkpoint.json", "w") as handle:
        handle.write("{}")


def test_bystander():
    assert True
"""

REWRITER = """
def test_rewrites_a_checkpoint_in_place():
    with open(".fluid/agents/run/checkpoint.json", "w") as handle:
        handle.write('{"step": 2}')


def test_bystander():
    assert True
"""

MODULE_FIXTURE_WRITER = """
import os

import pytest


@pytest.fixture(scope="module", autouse=True)
def _writes_before_any_test_starts():
    os.makedirs(".fluid", exist_ok=True)
    with open(".fluid/run-id.txt", "w") as handle:
        handle.write("x")


def test_first():
    assert True


def test_second():
    assert True
"""

CLEAN = """
def test_moves_away_first(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fluid").mkdir()
    (tmp_path / ".fluid" / "run-id.txt").write_text("x")
"""

SCRATCH = """
import os

import pytest

pytestmark = pytest.mark.usefixtures("in_a_scratch_directory")


def test_writes_where_a_run_id_goes():
    assert "FLUID_RUN_ID" not in os.environ
    assert os.listdir(".") == []
    os.makedirs(".fluid")
    with open(".fluid/run-id.txt", "w") as handle:
        handle.write("x")
"""


def _many_writes(count: int) -> str:
    return f"""
import os


def test_writes_many_files():
    os.makedirs(".fluid/agents/run")
    for number in range({count}):
        with open(f".fluid/agents/run/c{{number:02d}}.json", "w") as handle:
            handle.write("{{}}")
"""


def _run(
    tmp_path: Path,
    source: str,
    *extra: str,
    strict: Optional[str] = None,
    environ: Optional[Dict[str, str]] = None,
) -> subprocess.CompletedProcess:
    """Run pytest on ``source`` in ``tmp_path``; ``strict`` is the switch's value (unset: ``None``).

    ``environ`` adds variables to the run's environment.
    """
    # An outer xdist worker's variables would make the inner run think it is one too.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_XDIST")
        and key not in {"PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"}
    }
    env.pop("FLUID_STRICT_CWD_GUARD", None)
    if strict is not None:
        env["FLUID_STRICT_CWD_GUARD"] = strict
    env.update(environ or {})
    shutil.copy(CONFTEST, tmp_path / "conftest.py")
    (tmp_path / "test_probe.py").write_text(source)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:randomly",
            "--rootdir",
            str(tmp_path),
            *extra,
            "test_probe.py",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )


def _who_was_running(report: str) -> str:
    """The lines the report gives under "Last changed while these ran:"."""
    _, _, tail = report.partition("Last changed while these ran:")
    return tail.split("A test must not write", 1)[0]


def test_a_serial_run_names_the_test_that_wrote(tmp_path):
    result = _run(tmp_path, WRITER)
    assert result.returncode != 0
    assert "test_writes_into_the_cwd created or changed paths under" in result.stdout
    assert "test_bystander created or changed" not in result.stdout


def test_a_run_that_moved_away_first_passes(tmp_path):
    result = _run(tmp_path, CLEAN)
    assert result.returncode == 0, result.stdout


def test_a_parallel_run_fails_once_without_a_per_test_report(tmp_path):
    result = _run(tmp_path, WRITER, "-n", "2")
    assert result.returncode != 0
    report = result.stdout + result.stderr
    assert "The run created or changed paths under" in report
    assert "created or changed paths under" not in report.replace("The run created", "")


def test_a_parallel_run_says_which_tests_were_running_when_a_file_changed(tmp_path):
    result = _run(tmp_path, WRITER, "-n", "2")
    report = result.stdout + result.stderr
    assert "Last changed while these ran:" in report
    assert "test_probe.py::test_writes_into_the_cwd (gw" in _who_was_running(report)


def test_a_fixture_of_a_wider_scope_is_named_by_the_test_it_started_with(tmp_path):
    # The per-test check starts after a module's fixtures, so it never sees this write; the
    # end of the run does, and the timeline names the test during which the fixture ran.
    result = _run(tmp_path, MODULE_FIXTURE_WRITER)
    assert result.returncode != 0
    report = result.stdout + result.stderr
    assert "The run created or changed paths under" in report
    assert ".fluid/run-id.txt: test_probe.py::test_first (main)" in _who_was_running(report)


@pytest.mark.parametrize("off", ["0", "false", "No", "OFF"])
def test_with_the_switch_off_a_write_is_reported_and_the_run_passes(tmp_path, off):
    serial_dir = tmp_path / "serial"
    serial_dir.mkdir()
    result = _run(serial_dir, WRITER, strict=off)
    assert result.returncode == 0, result.stdout
    assert "test_writes_into_the_cwd created or changed paths under" in result.stdout
    parallel_dir = tmp_path / "parallel"
    parallel_dir.mkdir()
    parallel = _run(parallel_dir, WRITER, "-n", "2", strict=off)
    assert parallel.returncode == 0, parallel.stdout
    assert "The run created or changed paths under" in parallel.stdout + parallel.stderr


def test_the_switch_set_to_one_is_still_strict(tmp_path):
    result = _run(tmp_path, WRITER, strict="1")
    assert result.returncode != 0
    assert "test_writes_into_the_cwd created or changed paths under" in result.stdout


def _checkpoint_in_an_old_run_folder(root: Path) -> None:
    folder = root / ".fluid" / "agents" / "run"
    folder.mkdir(parents=True)
    (folder / "checkpoint.json").write_text("{}")


def test_a_file_rewritten_in_place_below_a_run_folder_fails_the_run_without_naming_a_test(
    tmp_path,
):
    # Rewriting a file that exists changes no directory's modification time: only the
    # file's own is read, once, when the run ends. The per-test check reads directories.
    _checkpoint_in_an_old_run_folder(tmp_path)
    result = _run(tmp_path, REWRITER)
    assert result.returncode != 0
    report = result.stdout + result.stderr
    assert "The run created or changed paths under" in report
    assert ".fluid/agents/run/checkpoint.json" in report
    assert "created or changed paths under" not in report.replace("The run created", "")


def test_the_check_around_each_test_reads_directories_not_every_file(tmp_path):
    # It runs twice for each of tens of thousands of tests: a `.fluid` of thousands of
    # files must not cost a `stat` apiece each time.
    from tests.conftest import _fluid_dir_state

    _checkpoint_in_an_old_run_folder(tmp_path)
    (tmp_path / ".fluid" / "run-id.txt").write_text("run")
    nested = str(tmp_path / ".fluid" / "agents" / "run" / "checkpoint.json")
    top = str(tmp_path / ".fluid" / "run-id.txt")
    cheap = _fluid_dir_state(str(tmp_path))
    assert top in cheap and nested not in cheap
    assert nested in _fluid_dir_state(str(tmp_path), every_file=True)


def test_a_parallel_run_sees_a_file_rewritten_in_place_too(tmp_path):
    _checkpoint_in_an_old_run_folder(tmp_path)
    result = _run(tmp_path, REWRITER, "-n", "2")
    assert result.returncode != 0
    assert ".fluid/agents/run/checkpoint.json" in result.stdout + result.stderr


def test_a_report_names_every_path_up_to_the_limit(tmp_path):
    # Twelve files and the three folders above them: more than the ten a report once held.
    result = _run(tmp_path, _many_writes(12))
    assert result.returncode != 0
    report = result.stdout + result.stderr
    assert ".fluid/agents/run/c11.json" in report
    assert "... and" not in report


def test_a_longer_report_counts_the_paths_it_leaves_out(tmp_path):
    # Sixty files and the three folders above them: fifty are named, thirteen counted.
    result = _run(tmp_path, _many_writes(60))
    assert result.returncode != 0
    report = result.stdout + result.stderr
    assert "... and 13 more" in report
    assert ".fluid/agents/run/c46.json" in report
    assert ".fluid/agents/run/c47.json" not in report


def test_the_report_says_how_to_stop_writing(tmp_path):
    result = _run(tmp_path, WRITER)
    assert "in_a_scratch_directory" in result.stdout
    assert "monkeypatch.delenv('FLUID_RUN_ID', raising=False)" in result.stdout


def test_the_scratch_directory_fixture_gives_an_empty_directory_and_no_run_id(tmp_path):
    result = _run(tmp_path, SCRATCH, environ={"FLUID_RUN_ID": "carried-in"})
    assert result.returncode == 0, result.stdout
    assert not (tmp_path / ".fluid").exists()


def test_the_report_prefers_the_tests_whose_run_holds_the_moment(tmp_path):
    # Adjacent fast tests all fall within the clock's slack of a file's time; the one that was
    # running at that moment is named alone, and the neighbours only when none was.
    from tests.conftest import _who_was_running as _who_was_running_lines

    timeline = tmp_path / "timeline"
    timeline.mkdir()
    (timeline / "main.log").write_text(
        "1000000000 1010000000 t.py::before\n"
        "1010000000 1020000000 t.py::writer\n"
        "1020000000 1030000000 t.py::after\n"
        "9000000000 9010000000 t.py::far\n"
    )
    inside = tmp_path / "inside.txt"
    inside.write_text("x")
    os.utime(inside, ns=(1015000000, 1015000000))
    gap = tmp_path / "gap.txt"
    gap.write_text("x")
    os.utime(gap, ns=(1031000000, 1031000000))
    lines = _who_was_running_lines(str(timeline), [str(inside), str(gap)], str(tmp_path))
    assert lines[0] == "inside.txt: t.py::writer (main)"
    assert "t.py::after (main)" in lines[1] and "t.py::far" not in lines[1]
