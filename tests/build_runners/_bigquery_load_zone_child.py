# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Child of ``test_bigquery_load_zone``: convert a naive-timestamp Parquet file the way the
BigQuery load does, in the zone this process runs in, and print what the copy holds.

DuckDB reads the machine's zone when a process starts, so each zone is its own process.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import duckdb

from fluid_build.build_runners._bigquery_load import utc_adjusted_copy


def main(work: str) -> None:
    folder = Path(work)
    folder.mkdir(parents=True, exist_ok=True)
    landed = folder / "events.parquet"
    duckdb.sql(
        "COPY (SELECT 1 AS id, TIMESTAMP '2026-03-01 12:00:00' AS created_at) "
        f"TO '{landed}' (FORMAT parquet)"
    )
    schema = [SimpleNamespace(name="created_at", field_type="TIMESTAMP")]
    copy = utc_adjusted_copy(str(landed), schema)
    zone = duckdb.connect().execute("SELECT current_setting('TimeZone')").fetchall()[0][0]
    report = {"process_zone": zone, "copy": copy is not None}
    if copy is not None:
        con = duckdb.connect()
        con.execute("SET TimeZone = 'UTC'")
        row = con.execute(
            "SELECT typeof(created_at), epoch(created_at) FROM read_parquet(?)", [copy]
        ).fetchall()[0]
        report.update(type=row[0], epoch=row[1])
    print(json.dumps(report))


if __name__ == "__main__":
    main(sys.argv[1])
