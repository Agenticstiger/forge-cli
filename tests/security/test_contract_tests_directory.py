# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract-test action's files stay in a project directory.

An action's declared files are granted to its SQL when they are inside the working
directory. A home directory, a system temp directory or the filesystem root is not a
project, so it does not count as one: the operator lists such a directory.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from fluid_build.contract_tests import LocalProviderError, _action_allowlist, apply_action
from fluid_build.providers._duckdb_sandbox import OPERATOR_DIRS_ENV, DuckDBSandboxError

pytestmark = pytest.mark.unit


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The working directory, which is also ``$HOME``, with one file in it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv(OPERATOR_DIRS_ENV, raising=False)
    (tmp_path / "visits.csv").write_text("day,visits\nmon,3\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _reads(path: Any) -> Dict[str, Any]:
    return {"visits": {"path": str(path), "format": "csv"}}


@pytest.mark.parametrize("written", ["visits.csv", "*.csv", "{home}/visits.csv"])
def test_a_home_directory_is_not_a_project(home, written):
    with pytest.raises(DuckDBSandboxError, match=OPERATOR_DIRS_ENV):
        _action_allowlist(_reads(written.format(home=home)), {})


def test_an_output_in_a_home_directory_is_refused(home):
    with pytest.raises(DuckDBSandboxError, match=OPERATOR_DIRS_ENV):
        _action_allowlist({}, {"path": "out.csv", "format": "csv"})


def test_the_action_reports_it_and_runs_no_sql(home):
    pytest.importorskip("duckdb")
    action = {
        "id": "count_visits",
        "resource_type": "sql",
        "sql": "SELECT count(*) AS n FROM visits",
        "inputs": _reads("visits.csv"),
        "outputs": {"path": "out.csv", "format": "csv"},
    }
    with pytest.raises(LocalProviderError, match="Action 'count_visits'") as refused:
        apply_action(action, SimpleNamespace(dry_run=False))
    assert "The working directory is your home directory" in str(refused.value)
    assert not (home / "out.csv").exists()


def test_the_operator_can_list_it(home, monkeypatch):
    monkeypatch.setenv(OPERATOR_DIRS_ENV, str(home))
    allow = _action_allowlist(_reads("visits.csv"), {})
    assert [Path(path).name for path in allow.paths] == ["visits.csv"]


def test_a_project_below_a_home_directory_is_unchanged(home, monkeypatch):
    project = home / "library"
    project.mkdir()
    (project / "loans.csv").write_text("loan_id\n1\n", encoding="utf-8")
    monkeypatch.chdir(project)
    allow = _action_allowlist(_reads("loans.csv"), {"path": "out.csv", "format": "csv"})
    assert "loans.csv" in {Path(path).name for path in allow.paths}
    with pytest.raises(DuckDBSandboxError):
        _action_allowlist(_reads("../visits.csv"), {})


def test_an_action_that_declares_no_file_still_runs_there(home):
    assert _action_allowlist({}, {}).paths == ()
