# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the dead-letter file of a DuckDB build cannot take is found before the table is written.

Found afterwards, the run failed with the position unmoved, and the next ``incremental_append``
added the same rows again. And a gate that does not fit its column still says so in DuckDB's
words.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List

import duckdb
import pytest

from fluid_build.build_runners._dlq import DLQWriter
from fluid_build.build_runners.duckdb.runner import execute_duckdb_build


def _source(root: Path, select: str) -> Path:
    path = root / "in.parquet"
    duckdb.connect().execute(f"COPY ({select}) TO '{path.as_posix()}' (FORMAT PARQUET)")
    return path


def _rows(*values: int) -> str:
    listed = ", ".join(f"({i}, {v})" for i, v in enumerate(values, start=1))
    return f"SELECT * FROM (VALUES {listed}) t(id, v)"


def _contract(
    root: Path,
    gate: Dict[str, Any],
    *,
    dlq: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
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
                        "mode": "incremental_append",
                        "cursor_field": "id",
                        "connection": {"uri": str(root / "in.parquet")},
                        "reader": {"format": "parquet"},
                        "streams": ["stock"],
                    },
                    "sink": {"format": "parquet"},
                    "quality": {"gates": [gate], "onError": "route_to_dlq", "dlq": dlq or {}},
                },
                "outputs": ["stock"],
            }
        ],
        "exposes": [
            {
                "exposeId": "stock",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "out/stock.parquet"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


def _run(root: Path, contract: Dict[str, Any]) -> int:
    return execute_duckdb_build(contract["builds"][0], contract, root, state_root=root / ".fluid")


def _landed(root: Path) -> List[int]:
    table = root / "out" / "stock.parquet"
    if not table.is_file():
        return []
    found = duckdb.connect().execute(f"SELECT id FROM '{table.as_posix()}' ORDER BY id")
    return [r[0] for r in found.fetchall()]


def _dead(root: Path) -> List[Dict[str, Any]]:
    return [
        json.loads(line)["record"]
        for path in sorted(root.glob(".fluid/dlq/*/*.ndjson"))
        for line in path.read_text().splitlines()
    ]


def _position(root: Path) -> List[Any]:
    return [json.loads(p.read_text())["value"] for p in root.glob(".fluid/runs/*/*/cursors/*.json")]


AT_MOST_100 = {"rule": "range", "column": "v", "max": 100}


class TestTheGateSaysWhatIsWrong:
    def test_in_the_words_of_duckdb(self, tmp_path: Path, caplog) -> None:
        _source(tmp_path, _rows(5, 500))
        contract = _contract(tmp_path, {"rule": "regex", "column": "v", "pattern": "^5"})

        with caplog.at_level(logging.ERROR):
            assert _run(tmp_path, contract) != 0

        assert "No function matches" in caplog.text and "regexp_matches" in caplog.text
        assert _landed(tmp_path) == [] and _position(tmp_path) == []


class TestMoreRejectedRowsThanTheLimit:
    def test_an_append_that_stops_there_has_every_good_row_once(self, tmp_path: Path) -> None:
        cap = {"maxRecordsBeforeAbort": 1}
        _source(tmp_path, _rows(5, 6))
        assert _run(tmp_path, _contract(tmp_path, AT_MOST_100, dlq=cap)) == 0
        position = _position(tmp_path)

        _source(tmp_path, _rows(5, 6, 7, 500, 600, 700))
        for _twice in range(2):
            assert _run(tmp_path, _contract(tmp_path, AT_MOST_100, dlq=cap)) != 0
            assert _landed(tmp_path) == [1, 2]
            assert _position(tmp_path) == position
        # The first of them are in the file of each run, as they were: the limit and one more.
        assert [r["id"] for r in _dead(tmp_path)] == [4, 5, 4, 5]

        raised = {"maxRecordsBeforeAbort": 10}
        assert _run(tmp_path, _contract(tmp_path, AT_MOST_100, dlq=raised)) == 0
        assert _landed(tmp_path) == [1, 2, 3]

    def test_at_the_limit_the_rows_and_the_table_are_written(self, tmp_path: Path) -> None:
        _source(tmp_path, _rows(5, 500, 600))
        contract = _contract(tmp_path, AT_MOST_100, dlq={"maxRecordsBeforeAbort": 2})
        assert _run(tmp_path, contract) == 0
        assert _landed(tmp_path) == [1] and [r["id"] for r in _dead(tmp_path)] == [2, 3]


class TestARejectedRowWithNestedValues:
    def test_reaches_the_file_and_the_run_goes_on(self, tmp_path: Path) -> None:
        nested = (
            "[DATE '2026-01-02'] AS days, "
            "{'on': DATE '2026-01-02', 'price': 1.50::DECIMAL(4,2), 'mark': '\\x41'::BLOB} AS box, "
            "[{'at': TIMESTAMP '2026-01-02 03:04:05', 'for': [INTERVAL 1 DAY]}] AS visits, "
            "MAP {DATE '2026-01-02': [DATE '2026-02-03']} AS by_day"
        )
        _source(
            tmp_path,
            f"SELECT 1 AS id, 5 AS v, {nested} UNION ALL SELECT 2, 500, {nested}",
        )
        contract = _contract(tmp_path, AT_MOST_100)

        assert _run(tmp_path, contract) == 0
        assert _run(tmp_path, contract) == 0

        assert _landed(tmp_path) == [1]
        assert {r["id"] for r in _dead(tmp_path)} == {2}
        record = _dead(tmp_path)[0]
        assert record["days"] == ["2026-01-02"]
        assert record["box"] == {"on": "2026-01-02", "price": "1.50", "mark": "41"}
        assert record["visits"] == [{"at": "2026-01-02T03:04:05", "for": ["1 day, 0:00:00"]}]
        assert record["by_day"] == {"2026-01-02": ["2026-02-03"]}


class TestAFileThatCannotBeWritten:
    """The run stops while the table is as it was."""

    def _run_twice(self, tmp_path: Path, dlq: Dict[str, Any]) -> None:
        _source(tmp_path, _rows(5, 6))
        assert _run(tmp_path, _contract(tmp_path, AT_MOST_100)) == 0
        position = _position(tmp_path)

        _source(tmp_path, _rows(5, 6, 7, 500))
        for _twice in range(2):
            assert _run(tmp_path, _contract(tmp_path, AT_MOST_100, dlq=dlq)) != 0
            assert _landed(tmp_path) == [1, 2]
            assert _position(tmp_path) == position

    def test_because_its_folder_cannot_be_made(self, tmp_path: Path) -> None:
        in_the_way = tmp_path / "dead-letters"
        in_the_way.write_text("a file where the folder goes")
        self._run_twice(tmp_path, {"sink": {"location": str(in_the_way)}})

    def test_because_it_cannot_be_opened(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refused(self: DLQWriter, stream: str) -> None:
            raise PermissionError("not writable")

        monkeypatch.setattr(DLQWriter, "_handle_for", refused)
        self._run_twice(tmp_path, {})
