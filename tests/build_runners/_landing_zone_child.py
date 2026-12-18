# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Land one build with the duckdb runner, in a process whose zone the caller set with ``TZ``.

Run as ``python _landing_zone_child.py WORKDIR FORMAT``; prints one JSON document. DuckDB reads
the machine's zone once, when the process starts, so a test that wants another zone needs
another process. The source file holds one column of instants written with three different
offsets, one of plain wall-clock times, and one of dates.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import duckdb
import yaml

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build

SOURCE = (
    "id,seen_at,wall_clock,seen_on\n"
    "1,2026-03-01T12:00:00+00:00,2026-03-01 12:00:00,2026-03-01\n"
    "2,2026-06-30T23:30:00-04:00,2026-06-30 23:30:00,2026-06-30\n"
    "3,2026-12-31T23:59:59+09:00,2026-12-31 23:59:59,2026-12-31\n"
)


def _contract(work: Path, fmt: str) -> dict:
    text = (
        'fluidVersion: "0.7.5"\n'
        "kind: DataProduct\n"
        "id: bronze.visits\n"
        "name: Visits\n"
        "builds:\n"
        "  - id: ingest\n"
        "    pattern: acquisition\n"
        "    engine: duckdb\n"
        "    properties:\n"
        "      source:\n"
        "        kind: filesystem\n"
        "        mode: full_refresh\n"
        f"        connection: {{uri: {work / 'visits.csv'}}}\n"
        "        reader: {format: csv}\n"
        "        streams: [visits]\n"
        f"      sink: {{format: {fmt}}}\n"
        "    outputs: [visits]\n"
        "exposes:\n"
        "  - exposeId: visits\n"
        "    kind: table\n"
        "    binding:\n"
        "      platform: local\n"
        f"      format: {fmt}\n"
        f"      location: {{path: ./out/visits.{fmt}}}\n"
        "    contract:\n"
        "      schema:\n"
        "        - {name: id, type: INTEGER}\n"
        "        - {name: seen_at, type: TIMESTAMP}\n"
        "        - {name: wall_clock, type: TIMESTAMP}\n"
        "        - {name: seen_on, type: DATE}\n"
    )
    return yaml.safe_load(text)


def main() -> None:
    work, fmt = Path(sys.argv[1]), sys.argv[2]
    work.mkdir(parents=True, exist_ok=True)
    (work / "visits.csv").write_text(SOURCE, encoding="utf-8")
    contract = _contract(work, fmt)
    code = execute_duckdb_build(contract["builds"][0], contract, work)
    landed = work / "out" / f"visits.{fmt}"
    plain = duckdb.connect()
    process_zone = plain.execute("SELECT current_setting('TimeZone')").fetchall()[0][0]
    plain.close()
    print(
        json.dumps(
            {
                "code": code,
                "process_zone": process_zone,
                "sha256": (
                    hashlib.sha256(landed.read_bytes()).hexdigest() if landed.exists() else None
                ),
                "text": (
                    landed.read_text(encoding="utf-8") if fmt == "csv" and landed.exists() else None
                ),
            }
        )
    )


if __name__ == "__main__":
    main()
