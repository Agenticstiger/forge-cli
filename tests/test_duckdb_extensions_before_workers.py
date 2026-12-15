# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Under xdist, the DuckDB extensions the suite uses are installed before any worker starts.

INSTALL writes into the folder every DuckDB on the machine shares. On DuckDB 1.5, a connection
that lists the extensions while another process writes one failed ("Could not set lock on file
...tmp-<uuid>.duckdb_extension.info"), and the sandbox lists them on every connection it opens,
so one worker's first INSTALL failed an unrelated test on another. ``tests/conftest.py``
installs them in the xdist controller, in a child process with a deadline. These cases run that
hook with a stand-in ``duckdb`` module the child imports instead of the real one.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List

import pytest

from tests import conftest

pytestmark = pytest.mark.unit

#: A stand-in for the duckdb module: it writes each statement to a file and refuses the
#: extensions it is told to, or takes as long as it is told to.
_STAND_IN = """
import os
import time


class Error(Exception):
    pass


class _Connection:
    def execute(self, sql):
        with open(os.environ["STAND_IN_LOG"], "a", encoding="utf-8") as log:
            log.write(sql + "\\n")
        time.sleep(float(os.environ.get("STAND_IN_SECONDS", "0")))
        if sql.split()[-1] in os.environ.get("STAND_IN_REFUSES", "").split():
            raise Error("no network")


def connect(*args, **kwargs):
    return _Connection()
"""


def _stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env: str) -> Path:
    """Put the stand-in first on the child's path; return the file it writes to, created empty."""
    (tmp_path / "duckdb.py").write_text(_STAND_IN, encoding="utf-8")
    log = tmp_path / "statements.txt"
    log.write_text("", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("STAND_IN_LOG", str(log))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return log


def _ran(log: Path) -> List[str]:
    return log.read_text(encoding="utf-8").splitlines()


def _config(**option: Any) -> SimpleNamespace:
    return SimpleNamespace(option=SimpleNamespace(**option))


def test_the_controller_installs_each_extension_before_the_workers_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _stand_in(tmp_path, monkeypatch)
    conftest.pytest_configure(_config(numprocesses=3))
    assert _ran(log) == [f"INSTALL {name}" for name in conftest._SUITE_DUCKDB_EXTENSIONS]


@pytest.mark.parametrize(
    "config",
    [
        SimpleNamespace(option=SimpleNamespace(numprocesses=3), workerinput={"workerid": "gw0"}),
        _config(numprocesses=0),
        _config(),
    ],
    ids=["a-worker", "no-workers", "no-xdist"],
)
def test_nothing_is_installed_where_no_workers_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: SimpleNamespace
) -> None:
    log = _stand_in(tmp_path, monkeypatch)
    conftest.pytest_configure(config)
    assert _ran(log) == []


def test_the_first_install_that_fails_ends_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the network the first INSTALL fails, and the tests install what they need."""
    first = conftest._SUITE_DUCKDB_EXTENSIONS[0]
    log = _stand_in(tmp_path, monkeypatch, STAND_IN_REFUSES=first)
    conftest.pytest_configure(_config(numprocesses=3))
    assert _ran(log) == [f"INSTALL {first}"]


def test_a_repository_that_does_not_answer_costs_at_most_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stand_in(tmp_path, monkeypatch, STAND_IN_SECONDS="60")
    monkeypatch.setattr(conftest, "_DUCKDB_INSTALL_DEADLINE_S", 1)
    started = time.monotonic()
    conftest.pytest_configure(_config(numprocesses=3))
    assert time.monotonic() - started < 30


def test_without_duckdb_the_run_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "duckdb.py").write_text("raise ImportError('no duckdb')\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    assert conftest.pytest_configure(_config(numprocesses=3)) is None
