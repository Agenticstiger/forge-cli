"""``fluid schedule-sync`` to a ``file://`` destination: the first sync, and a failure that says why (#1266)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import List, Tuple
from unittest.mock import patch

import pytest

from fluid_build.cli import schedule_sync

pytestmark = pytest.mark.unit

REL = "sales__dev/sales__dev__orders.py"


@pytest.fixture()
def dags_dir(tmp_path: Path) -> Path:
    path = tmp_path / "schedule" / REL
    path.parent.mkdir(parents=True)
    path.write_text("# dag\n", encoding="utf-8")
    return tmp_path / "schedule"


def _main(argv: List[str], capsys) -> Tuple[int, str]:
    from fluid_build.cli import main

    rc = main(argv)
    captured = capsys.readouterr()
    return rc, " ".join((captured.out + captured.err).split())


def _argv(dags_dir: Path, destination: Path, *extra: str) -> List[str]:
    return [
        "schedule-sync",
        "--scheduler",
        "airflow",
        "--dags-dir",
        str(dags_dir),
        "--destination",
        f"file://{destination}",
        "--env",
        "dev",
        *extra,
    ]


@pytest.mark.skipif(shutil.which("rsync") is None, reason="needs rsync")
def test_the_first_sync_to_a_directory_that_does_not_exist_yet_succeeds(
    dags_dir: Path, tmp_path: Path, capsys
):
    destination = tmp_path / "airflow-dags" / "team-a"  # neither level exists
    rc, out = _main(_argv(dags_dir, destination), capsys)
    assert rc == 0, out
    assert (destination / REL).read_text(encoding="utf-8") == "# dag\n"


def test_a_dry_run_creates_nothing(dags_dir: Path, tmp_path: Path, capsys):
    destination = tmp_path / "airflow-dags" / "team-a"
    with patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"):
        rc, out = _main(_argv(dags_dir, destination, "--dry-run"), capsys)
    assert rc == 0, out
    assert not (tmp_path / "airflow-dags").exists()


def test_a_failed_sync_prints_why(dags_dir: Path, tmp_path: Path, capsys):
    def refused(argv, **_kw):
        return subprocess.CompletedProcess(
            argv, 23, stdout="", stderr="rsync: [Receiver] mkdir failed: Permission denied (13)\n"
        )

    with (
        patch.object(schedule_sync, "_which_or_raise", return_value="/usr/bin/rsync"),
        patch.object(schedule_sync.subprocess, "run", side_effect=refused),
    ):
        rc, out = _main(_argv(dags_dir, tmp_path / "airflow-dags"), capsys)
    assert rc != 0
    assert "exit 23" in out and "mkdir failed: Permission denied" in out
