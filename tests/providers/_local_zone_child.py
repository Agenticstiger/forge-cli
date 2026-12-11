# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Judge two rules on the local provider, in a process whose zone the caller set with ``TZ``.

Run as ``python _local_zone_child.py WORKDIR``; prints one JSON document. DuckDB reads the
machine's zone once, when the process starts, so a test that wants another zone needs another
process. It writes two parquet files, with a writer pinned to UTC:

* ``readings.parquet``: ``reading_ts`` TIMESTAMPTZ and ``reading_date`` DATE, the instant
  2026-03-01 20:00 UTC and the date 2026-03-01 (the date of that instant in UTC; in Auckland,
  13 hours ahead, it is already the 2nd);
* ``loaded.parquet`` and ``loaded_tz.parquet``: a TIMESTAMP and a TIMESTAMPTZ column holding
  the same instant, ten minutes ago, the first as its UTC wall clock.

It also says whether ``CURRENT_DATE`` is the date in UTC, on the judge's connection and on a
plain one of the same process.
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, Dict

import duckdb

from fluid_build.providers._duckdb_sandbox import DuckDBAllowlist
from fluid_build.providers.local_validation import LocalValidationProvider


def _write(work: Path) -> None:
    writer = duckdb.connect()
    writer.execute("SET GLOBAL TimeZone = 'UTC'")
    writer.execute("CREATE TABLE r(reading_ts TIMESTAMPTZ, reading_date DATE)")
    writer.execute("INSERT INTO r VALUES (TIMESTAMPTZ '2026-03-01 20:00:00+00', DATE '2026-03-01')")
    writer.execute(f"COPY r TO '{(work / 'readings.parquet').as_posix()}' (FORMAT PARQUET)")
    ten_minutes_ago = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)
    wall_clock = ten_minutes_ago.replace(tzinfo=None).isoformat(sep=" ", timespec="seconds")
    writer.execute("CREATE TABLE n(loaded_at TIMESTAMP)")
    writer.execute(f"INSERT INTO n VALUES (TIMESTAMP '{wall_clock}')")
    writer.execute(f"COPY n TO '{(work / 'loaded.parquet').as_posix()}' (FORMAT PARQUET)")
    writer.execute("CREATE TABLE z(loaded_at TIMESTAMPTZ)")
    writer.execute(f"INSERT INTO z VALUES (TIMESTAMPTZ '{wall_clock}+00')")
    writer.execute(f"COPY z TO '{(work / 'loaded_tz.parquet').as_posix()}' (FORMAT PARQUET)")
    writer.close()


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "zone.check",
        "name": "Zone check",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "readings",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "readings.parquet"},
                },
                "contract": {
                    "schema": [
                        {"name": "reading_ts", "type": "timestamp"},
                        {"name": "reading_date", "type": "date"},
                    ],
                    "dq": {
                        "rules": [
                            {
                                "id": "date_follows",
                                "type": "condition",
                                "check": "reading_date = DATE(reading_ts)",
                            }
                        ]
                    },
                },
            }
        ],
    }


def _freshness(provider: LocalValidationProvider, name: str) -> Dict[str, Any]:
    spec = {
        "exposeId": name,
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"{name}.parquet"},
        },
    }
    rule = {"id": "fresh", "type": "freshness", "selector": "loaded_at", "window": "PT1H"}
    (result,) = provider.run_quality_results(spec, [rule]) or [None]
    return {"passed": bool(result.passed), "actual": str(result.actual)} if result else {}


#: Both sides come from one statement, so they read the same instant.
_TODAY_IS_UTC = "SELECT current_date = CAST(now() AT TIME ZONE 'UTC' AS DATE)"


def main(work: Path) -> Dict[str, Any]:
    _write(work)
    provider = LocalValidationProvider({"base_dir": str(work)})
    connection = provider._connect(allow=DuckDBAllowlist.none())
    try:
        judge_zone = connection.execute("SELECT current_setting('TimeZone')").fetchone()[0]
        judge_today_is_utc = bool(connection.execute(_TODAY_IS_UTC).fetchone()[0])
    finally:
        connection.close()
    plain = duckdb.connect()
    process_zone = plain.execute("SELECT current_setting('TimeZone')").fetchone()[0]
    process_today_is_utc = bool(plain.execute(_TODAY_IS_UTC).fetchone()[0])
    plain.close()
    rules = provider.run_invariants(_contract()) or []
    return {
        "process_zone": process_zone,
        "judge_zone": judge_zone,
        "process_today_is_utc": process_today_is_utc,
        "judge_today_is_utc": judge_today_is_utc,
        "date_rule": [{"id": r.rule_id, "passed": bool(r.passed)} for r in rules],
        "freshness_zoneless": _freshness(provider, "loaded"),
        "freshness_with_zone": _freshness(provider, "loaded_tz"),
    }


if __name__ == "__main__":
    print(json.dumps(main(Path(sys.argv[1]))))
