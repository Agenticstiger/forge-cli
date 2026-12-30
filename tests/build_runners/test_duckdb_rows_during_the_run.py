# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A record that arrives in the source while a DuckDB build runs is never nowhere.

The source grows before each statement of a run in turn, by one record a gate rejects and one it
takes. The run after that reads the source as it is then.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import duckdb
import pytest

from fluid_build.build_runners.duckdb import runner as duck

GATE = {"rule": "range", "column": "v", "min": 0, "severity": "error"}
BAD, GOOD = (4, -7, "north"), (5, 30, "south")
#: ``(sink, mode, onError, queue on)``. A single file is written through a temp file and a
#: partitioned table without one; each takes every setting. The others share those two ways.
CASES = [
    *(
        (sink, "incremental_append", on_error, queue)
        for sink in ("parquet", "partitioned")
        for on_error in ("route_to_dlq", "abort_run", "best_effort", None)
        for queue in (True, False)
    ),
    ("csv", "incremental_append", "route_to_dlq", True),
    ("csv", "incremental_append", "abort_run", True),
    ("parquet", "full_refresh", "route_to_dlq", True),
    ("parquet", "full_refresh", "abort_run", True),
]


def _add_source(root: Path, name: str, rows: List[tuple]) -> None:
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE t (id INTEGER, v INTEGER, region VARCHAR)")
        con.executemany("INSERT INTO t VALUES (?, ?, ?)", [list(r) for r in rows])
        con.execute(f"COPY t TO '{(root / 'in' / name).as_posix()}' (FORMAT PARQUET)")
    finally:
        con.close()


def _contract(
    root: Path, mode: str, sink: str, on_error: Optional[str], queue: bool
) -> Dict[str, Any]:
    quality: Dict[str, Any] = {"gates": [GATE]}
    if on_error:
        quality["onError"] = on_error
    fmt = "csv" if sink == "csv" else "parquet"
    platform, location = "local", {"path": f"out/stock.{fmt}"}
    if sink == "partitioned":
        platform = "aws"
        location = {"path": "out/stock", "database": "shop", "table": "stock"}
        location["partitionBy"] = ["region"]
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "bronze.garden_stock",
        "name": "Garden stock",
        "builds": [
            {
                "id": "load",
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": mode,
                        "cursor_field": "id",
                        "connection": {"uri": str(root / "in" / "*.parquet")},
                        "reader": {"format": "parquet"},
                        "streams": ["stock"],
                    },
                    "sink": {"format": fmt},
                    "quality": quality,
                    "delivery": {"dlq": {"enabled": queue}},
                },
                "outputs": ["stock"],
            }
        ],
        "exposes": [
            {
                "exposeId": "stock",
                "kind": "table",
                "binding": {"platform": platform, "format": fmt, "location": location},
                "contract": {
                    "schema": [
                        {"name": "id", "type": "integer"},
                        {"name": "v", "type": "integer"},
                        {"name": "region", "type": "string"},
                    ]
                },
            }
        ],
    }


class _Counting:
    """A connection that calls ``before`` ahead of each statement."""

    def __init__(self, con: Any, before: Callable[[], None]) -> None:
        self._con, self._before = con, before

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        self._before()
        return self._con.execute(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)


def _run(root: Path, contract: Dict[str, Any], arrives_before: Optional[int] = None) -> tuple:
    """``(exit code, statements run)``; the two records arrive before that statement."""
    seen = [0]

    def before() -> None:
        if seen[0] == arrives_before:
            _add_source(root, "b.parquet", [BAD, GOOD])
        seen[0] += 1

    connect = duck.secure_duckdb_connect
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            duck, "secure_duckdb_connect", lambda *a, **k: _Counting(connect(*a, **k), before)
        )
        code = duck.execute_duckdb_build(contract["builds"][0], contract, root)
    return code, seen[0]


def _table(root: Path, sink: str) -> List[int]:
    pattern = {"partitioned": "stock/*/*.parquet", "csv": "stock.csv"}.get(sink, "stock.parquet")
    if not list((root / "out").glob(pattern)):
        return []
    reader = "read_csv_auto" if sink == "csv" else "read_parquet"
    con = duckdb.connect()
    try:
        found = con.execute(f"SELECT id FROM {reader}('{(root / 'out' / pattern).as_posix()}')")
        return sorted(r[0] for r in found.fetchall())
    finally:
        con.close()


def _dead(root: Path) -> List[int]:
    return [
        json.loads(line)["record"]["id"]
        for found in root.glob(".fluid/dlq/*/*.ndjson")
        for line in found.read_text().splitlines()
    ]


def _position(root: Path) -> Optional[int]:
    for found in root.glob(".fluid/runs/*/*/cursors/*.json"):
        return int(json.loads(found.read_text())["value"])
    return None


def _dropped(root: Path) -> int:
    return sum(
        json.loads(p.read_text())["facets"].get("quality_dropped_records", 0)
        for p in root.glob(".fluid/runs/*/*/runs/*.json")
    )


class TestARecordThatArrivesDuringARun:
    @pytest.mark.parametrize("sink, mode, on_error, queue", CASES)
    def test_is_never_nowhere(
        self, tmp_path: Path, sink: str, mode: str, on_error: Optional[str], queue: bool
    ) -> None:
        stops = on_error == "abort_run" or (not queue and on_error != "best_effort")
        drops = not queue and not stops
        first = [(1, 10, "north"), (3, 20, "south")]
        if not stops:
            first.append((2, -5, "north"))
        for earlier in (False, True):  # a first write, and over an earlier run's table

            def setup(name: str) -> tuple:
                root = tmp_path / name
                (root / "in").mkdir(parents=True)
                _add_source(root, "a.parquet", first)
                contract = _contract(root, mode, sink, on_error, queue)
                if earlier:
                    _run(root, contract)
                return root, contract

            # Counted on a run that nothing disturbs: one that stops runs fewer statements.
            _, statements = _run(*setup(f"{int(earlier)}-clean"))
            arrived = 0
            for at in range(statements):
                root, contract = setup(f"{int(earlier)}-{at}")
                before = _table(root, sink)
                code, _ = _run(root, contract, arrives_before=at)
                said = f"sink={sink} earlier={earlier} before statement {at} of {statements}"
                if (root / "in" / "b.parquet").exists():
                    arrived += 1
                    self._check(root, contract, sink, first, stops, drops, code, before, said)
            assert arrived > 3

    def _check(
        self,
        root: Path,
        contract: Dict[str, Any],
        sink: str,
        first: List[tuple],
        stops: bool,
        drops: bool,
        code: int,
        before: List[int],
        said: str,
    ) -> None:
        if stops and code and sink != "partitioned":
            assert _table(root, sink) == before, said
        second, _ = _run(root, contract)

        table, dead = _table(root, sink), _dead(root)
        assert BAD[0] not in table, said
        if stops:
            assert second != 0 and not dead, said
            position = _position(root)
            assert position is None or position < BAD[0], said
            held = [r[0] for r in first if position is not None and r[0] <= position]
            assert set(held) <= set(table), said
        elif drops:
            assert {r[0] for r in first if r[1] >= 0} | {GOOD[0]} <= set(table), said
            assert _dropped(root) >= sum(r[1] < 0 for r in first) + 1, said
        else:
            assert {r[0] for r in first} | {BAD[0], GOOD[0]} <= set(table) | set(dead), said
