# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a build lands does not depend on the zone of the machine that ran it.

DuckDB takes its session zone from the machine. A ``TIMESTAMP WITH TIME ZONE`` is written to a
CSV file as text in that zone's offset (``2026-03-01 07:00:00-05``, where UTC writes
``2026-03-01 12:00:00+00``), so the same contract over the same input landed a file with another
sha256 on a machine in another zone, and every digest over the output differed with it.

The duckdb runner and the local provider now set the session zone of the connection that lands
rows to UTC before the sandbox locks it (``pin_session_zone_to_utc``). DuckDB reads the machine's
zone when a process starts, so each zone runs in a child process whose ``TZ`` is set
(``_landing_zone_child.py``).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="the machine's zone comes from TZ on POSIX"),
]

duckdb = pytest.importorskip("duckdb")

CHILD = Path(__file__).with_name("_landing_zone_child.py")
ZONES = ["UTC", "America/New_York", "Asia/Tokyo"]


def _land(zone: str, fmt: str, work: Path) -> Dict[str, Any]:
    done = subprocess.run(
        [sys.executable, str(CHILD), str(work), fmt],
        capture_output=True,
        text=True,
        env={**os.environ, "TZ": zone},
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-800:]
    report = json.loads(done.stdout.strip().splitlines()[-1])
    if report["process_zone"] != zone:
        pytest.skip(f"this DuckDB does not take its zone from TZ ({report['process_zone']})")
    assert report["code"] == 0
    return report


@pytest.mark.parametrize("fmt", ["csv", "parquet"])
def test_a_landed_file_has_the_same_bytes_in_every_zone(fmt: str, tmp_path: Path) -> None:
    digests = {
        zone: _land(zone, fmt, tmp_path / zone.replace("/", "_"))["sha256"] for zone in ZONES
    }

    assert len(set(digests.values())) == 1, digests


@pytest.mark.parametrize("zone", ZONES)
def test_a_csv_holds_the_instants_in_utc(zone: str, tmp_path: Path) -> None:
    text = _land(zone, "csv", tmp_path)["text"]

    assert text.splitlines() == [
        "id,seen_at,wall_clock,seen_on",
        "1,2026-03-01 12:00:00+00,2026-03-01 12:00:00,2026-03-01",
        "2,2026-07-01 03:30:00+00,2026-06-30 23:30:00,2026-06-30",
        "3,2026-12-31 14:59:59+00,2026-12-31 23:59:59,2026-12-31",
    ]


# ── The local provider lands through its own connection ─────────────────

LOCAL_CHILD = """
import json, tempfile
import duckdb
from fluid_build.providers.local import LocalProvider

plain = duckdb.connect()
provider = LocalProvider(project=tempfile.mkdtemp(), region="local")
con = provider._connect()
zone = "SELECT current_setting('TimeZone')"
print(json.dumps({
    "process_zone": plain.execute(zone).fetchall()[0][0],
    "provider_zone": con.execute(zone).fetchall()[0][0],
    "cursor_zone": con.cursor().execute(zone).fetchall()[0][0],
}))
"""


@pytest.mark.parametrize("zone", ZONES)
def test_the_local_provider_connects_in_utc_in_every_zone(zone: str) -> None:
    done = subprocess.run(
        [sys.executable, "-I", "-c", LOCAL_CHILD],
        capture_output=True,
        text=True,
        env={**os.environ, "TZ": zone},
        timeout=300,
    )
    assert done.returncode == 0, done.stderr[-800:]
    report = json.loads(done.stdout.strip().splitlines()[-1])
    if report["process_zone"] != zone:
        pytest.skip(f"this DuckDB does not take its zone from TZ ({report['process_zone']})")

    assert report["provider_zone"] == "UTC" and report["cursor_zone"] == "UTC"
