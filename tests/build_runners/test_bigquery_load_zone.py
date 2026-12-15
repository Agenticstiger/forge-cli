# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The BigQuery load reads a naive timestamp as UTC, in whatever zone the machine is in.

Before a file is loaded, each column the table declares ``TIMESTAMP`` that the file holds as a
naive timestamp is rewritten as ``TIMESTAMPTZ``, read as UTC. The zone is pinned the way every
other connection that lands rows pins it (``pin_session_zone_to_utc``, once connected and before
the sandbox locks the configuration), and not as a start-up ``TimeZone`` option: a DuckDB whose
zone support is an ICU extension tries to load it while it connects, which the sandbox does not
allow, and the connection fails.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

pytestmark = pytest.mark.unit

duckdb = pytest.importorskip("duckdb")

CHILD = Path(__file__).with_name("_bigquery_load_zone_child.py")
ZONES = ["UTC", "America/New_York", "Asia/Tokyo"]
INSTANT = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc).timestamp()


def test_the_zone_is_pinned_before_the_lock_and_is_no_start_up_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fluid_build.build_runners import _bigquery_load
    from fluid_build.providers import _duckdb_sandbox

    seen: List[Dict[str, Any]] = []
    real = _duckdb_sandbox.secure_duckdb_connect

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(_duckdb_sandbox, "secure_duckdb_connect", spy)
    landed = tmp_path / "events.parquet"
    duckdb.sql(
        "COPY (SELECT 1 AS id, TIMESTAMP '2026-03-01 12:00:00' AS created_at) "
        f"TO '{landed}' (FORMAT parquet)"
    )

    copy = _bigquery_load.utc_adjusted_copy(
        str(landed), [SimpleNamespace(name="created_at", field_type="TIMESTAMP")]
    )

    assert copy is not None and Path(copy).is_file()
    (kwargs,) = seen
    assert "TimeZone" not in (kwargs.get("config") or {})
    assert callable(kwargs.get("before_lock"))


@pytest.mark.skipif(os.name == "nt", reason="the machine's zone comes from TZ on POSIX")
@pytest.mark.parametrize("zone", ZONES)
def test_a_naive_timestamp_is_read_as_utc_in_every_zone(zone: str, tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, str(CHILD), str(tmp_path / "work")],
        capture_output=True,
        text=True,
        env={**os.environ, "TZ": zone},
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-800:]
    report = json.loads(done.stdout.strip().splitlines()[-1])
    if report["process_zone"] != zone:
        pytest.skip(f"this DuckDB does not take its zone from TZ ({report['process_zone']})")

    assert report["copy"] is True
    assert report["type"] == "TIMESTAMP WITH TIME ZONE"
    assert report["epoch"] == INSTANT
