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

CLEAN = """
def test_moves_away_first(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".fluid").mkdir()
    (tmp_path / ".fluid" / "run-id.txt").write_text("x")
"""


def _run(tmp_path: Path, source: str, *extra: str) -> subprocess.CompletedProcess:
    # An outer xdist worker's variables would make the inner run think it is one too.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PYTEST_XDIST")
        and key not in {"PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST"}
    }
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


def test_a_serial_run_names_the_test_that_wrote(tmp_path):
    result = _run(tmp_path, WRITER)
    assert result.returncode != 0
    assert "test_writes_into_the_cwd created or changed paths under" in result.stdout
    assert "test_bystander created or changed" not in result.stdout


def test_a_run_that_moved_away_first_passes(tmp_path):
    result = _run(tmp_path, CLEAN)
    assert result.returncode == 0, result.stdout


def test_a_parallel_run_fails_once_and_blames_no_test(tmp_path):
    result = _run(tmp_path, WRITER, "-n", "2")
    assert result.returncode != 0
    report = result.stdout + result.stderr
    assert "The run created or changed paths under" in report
    assert "created or changed paths under" not in report.replace("The run created", "")
