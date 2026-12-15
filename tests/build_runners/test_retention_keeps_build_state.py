# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid retention sweep`` ages a build's run records and leaves its resume state alone.

A build keeps three kinds of file under ``runs/<product>/<build>/``: its run records
(``runs/<run-id>.json``), and the cursor and watermark of each stream (``cursors/`` and
``watermarks/``) that the next run resumes from. The records are history and age out at the
``runState`` horizon. A cursor is what stops the next run reading the whole source again, so a
build that runs less often than the horizon must keep it: deleting it made the next run a
first run, and an append build then loaded every row a second time.

Every test seeds a state root, ages the files with ``os.utime`` and runs the real sweep.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from fluid_build.cli.ops import _cli
from fluid_build.cli.ops.retention import sweep_with_summary
from fluid_build.providers.local.iceberg_publish import PUBLISH_RECORD_SUFFIX

pytestmark = pytest.mark.unit

DAY = 24 * 3600


def _aged(path: Path, days: float, body: str = "{}") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    then = time.time() - days * DAY
    os.utime(path, (then, then))
    return path


def _in_build(state: Path, product: str, relative: str, days: float, build: str = "ingest") -> Path:
    """A file inside a build's folder, ``days`` old."""
    return _aged(state / "runs" / product / build / relative, days)


def _policy(state: Path, product: str, body: dict) -> None:
    folder = state / "policies" / product
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "retention.json").write_text(json.dumps(body), encoding="utf-8")


def test_a_cursor_older_than_the_horizon_survives_and_its_run_record_goes(tmp_path: Path) -> None:
    cursor = _in_build(tmp_path, "bronze.a", "cursors/orders.json", days=40)
    watermark = _in_build(tmp_path, "bronze.a", "watermarks/orders.json", days=40)
    record = _in_build(tmp_path, "bronze.a", "runs/run-1.json", days=40)

    summary = sweep_with_summary(tmp_path)

    assert cursor.exists(), "a build that runs every 60 days still resumes from its cursor"
    assert watermark.exists()
    assert not record.exists(), "a run record is history: it goes at the runState horizon"
    assert summary.deleted_paths == [str(record)]
    assert summary.by_category["run_state"] == 1


def test_a_short_declared_horizon_never_reaches_a_builds_resume_state(tmp_path: Path) -> None:
    _policy(tmp_path, "bronze.a", {"runState": "PT1H"})
    cursor = _in_build(tmp_path, "bronze.a", "cursors/orders.json", days=400)
    watermark = _in_build(tmp_path, "bronze.a", "watermarks/orders.json", days=400)
    record = _in_build(tmp_path, "bronze.a", "runs/run-1.json", days=1)

    sweep_with_summary(tmp_path)

    assert cursor.exists() and watermark.exists()
    assert not record.exists()


def test_every_build_of_a_product_keeps_its_own_state(tmp_path: Path) -> None:
    kept = [
        _in_build(tmp_path, "bronze.a", "cursors/orders.json", days=90, build=build)
        for build in ("ingest", "backfill")
    ]
    gone = [
        _in_build(tmp_path, "bronze.a", "runs/run-1.json", days=90, build=build)
        for build in ("ingest", "backfill")
    ]

    sweep_with_summary(tmp_path)

    assert all(path.exists() for path in kept)
    assert not any(path.exists() for path in gone)


def test_the_record_of_an_iceberg_publish_goes_at_the_run_state_horizon(tmp_path: Path) -> None:
    """The folder that holds a publish record is named after its build and is no build."""
    publish = _in_build(
        tmp_path, "bronze.a", "runs/run-1.json", days=40, build=f"ingest{PUBLISH_RECORD_SUFFIX}"
    )
    fresh = _in_build(
        tmp_path, "bronze.a", "runs/run-2.json", days=2, build=f"ingest{PUBLISH_RECORD_SUFFIX}"
    )

    sweep_with_summary(tmp_path)

    assert not publish.exists()
    assert fresh.exists()


def test_a_temp_file_an_interrupted_record_write_left_goes_with_the_records(tmp_path: Path) -> None:
    leftover = _in_build(tmp_path, "bronze.a", "runs/run-1.json.tmp-0123abcd", days=40)

    sweep_with_summary(tmp_path)

    assert not leftover.exists()


def test_what_the_sweep_does_not_know_is_a_record_is_never_deleted(tmp_path: Path) -> None:
    """The streaming apply lock, a note an operator left, a file beside the builds, a loose file:
    none is a run record, so none is aged, however old."""
    lock = _in_build(tmp_path, "bronze.a", "apply.lock", days=400)
    note = _in_build(tmp_path, "bronze.a", "notes.txt", days=400)
    odd = _in_build(tmp_path, "bronze.a", "cursors/old/orders.json", days=400)
    beside = _aged(tmp_path / "runs" / "bronze.a" / "README", days=400)
    loose = _aged(tmp_path / "runs" / "loose.json", days=400)

    summary = sweep_with_summary(tmp_path)

    assert all(path.exists() for path in (lock, note, odd, beside, loose))
    assert summary.deleted_paths == []


def test_run_logs_and_lineage_are_still_aged_whole(tmp_path: Path) -> None:
    """Only ``runs/`` holds state a build resumes from; ``logs/`` and ``lineage/`` are history."""
    log = _aged(tmp_path / "logs" / "bronze.a" / "ingest" / "build.log", days=100, body="x\n")
    lineage = _aged(tmp_path / "lineage" / "bronze.a" / "events.json", days=400)

    sweep_with_summary(tmp_path)

    assert not log.exists() and not lineage.exists()


def test_the_command_does_not_list_a_cursor_among_the_deleted_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / ".fluid"
    _in_build(state, "bronze.a", "cursors/orders.json", days=40)
    _in_build(state, "bronze.a", "runs/run-1.json", days=40)

    args = SimpleNamespace(state_root=str(state), json=True)
    assert _cli._run_retention_sweep(args, logger=None) == 0  # type: ignore[arg-type]

    report = json.loads(capsys.readouterr().out)
    assert [Path(p).name for p in report["deleted_paths"]] == ["run-1.json"]
    assert (state / "runs" / "bronze.a" / "ingest" / "cursors" / "orders.json").exists()
