# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a DuckDB build does with a record that fails a quality gate.

``info`` and ``warn`` count it and store it. With ``error``, ``onError`` decides, and
``delivery.dlq.enabled: false`` stops the run unless ``onError`` is ``best_effort``.
"""

from __future__ import annotations

import json
import logging
import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import pytest
import yaml

from fluid_build.build_runners.duckdb import runner as duck
from fluid_build.cli import main
from fluid_build.distortion._apply import safe_message

#: Rows hold this where a gate on ``note`` rejects them: no log line and no record may show it.
MARKER = "tulip-7731"


def _passes(row: Dict[str, Any], gate: Dict[str, Any]) -> bool:
    """The gate, read independently of the SQL the runner builds."""
    if gate["rule"] == "not_null":
        return all(row[c] is not None for c in gate["columns"])
    value = row.get(gate.get("column", ""))
    if gate["rule"] == "range":
        low, high = gate.get("min", float("-inf")), gate.get("max", float("inf"))
        return value is None or low <= value <= high
    if gate["rule"] == "regex":
        return value is None or re.search(gate["pattern"], value) is not None
    return True  # unique: a DuckDB build does not check it


def _gate(rng: random.Random) -> Dict[str, Any]:
    rule = rng.choice(["range", "range", "regex", "not_null", "unique"])
    if rule == "not_null":
        gate: Dict[str, Any] = {"columns": rng.sample(["v", "note"], rng.randint(1, 2))}
    elif rule == "regex":
        gate = {"column": "note", "pattern": rng.choice(["^s", "a", "e$"])}
    elif rule == "range":
        gate = {"column": "v", "min": rng.choice([-20, 0, 5]), "max": rng.choice([50, 100, 600])}
    else:
        gate = {"column": "id"}
    return {"rule": rule, "severity": rng.choice(["error", "error", "warn", "info"]), **gate}


def _write_source(root: Path, rows: List[Dict[str, Any]]) -> None:
    con = duckdb.connect()
    try:
        con.execute("CREATE TABLE t (id INTEGER, v INTEGER, note VARCHAR)")
        con.executemany("INSERT INTO t VALUES (?, ?, ?)", [list(r.values()) for r in rows])
        con.execute(f"COPY t TO '{(root / 'in.parquet').as_posix()}' (FORMAT PARQUET)")
    finally:
        con.close()


def _contract(
    root: Path,
    gates: List[Dict[str, Any]],
    *,
    on_error: Optional[str] = None,
    queue: Optional[bool] = None,
    streams: tuple = ("stock",),
) -> Dict[str, Any]:
    quality: Dict[str, Any] = {"gates": gates}
    if on_error:
        quality["onError"] = on_error
    properties: Dict[str, Any] = {
        "source": {
            "kind": "filesystem",
            "mode": "incremental_append",
            "cursor_field": "id",
            "connection": {"uri": str(root / "in.parquet")},
            "reader": {"format": "parquet"},
            "streams": list(streams),
        },
        "sink": {"format": "parquet"},
        "quality": quality,
    }
    if queue is not None:
        properties["delivery"] = {"dlq": {"enabled": queue}}
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "bronze.garden_stock",
        "name": "Garden stock",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "load",
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": properties,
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
    return duck.execute_duckdb_build(contract["builds"][0], contract, root)


def _ids(path: Path) -> List[int]:
    if not path.exists():
        return []
    con = duckdb.connect()
    try:
        return [r[0] for r in con.execute(f"SELECT id FROM '{path.as_posix()}'").fetchall()]
    finally:
        con.close()


def _dead(root: Path) -> List[int]:
    return [
        json.loads(line)["record"]["id"]
        for found in root.glob(".fluid/dlq/*/*.ndjson")
        for line in found.read_text().splitlines()
    ]


def _position(root: Path) -> Dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.glob(".fluid/runs/*/*/cursors/*")}


def _records(root: Path) -> Dict[str, Dict[str, Any]]:
    return {p.name: json.loads(p.read_text()) for p in root.glob(".fluid/runs/*/*/runs/*.json")}


class TestEveryRecordIsAccountedFor:
    """Generated rows, gates, severities, ``onError`` and queue settings, each over a table and
    a position that an earlier run left."""

    @pytest.mark.parametrize("seed", range(150))
    def test_generated(self, tmp_path: Path, seed: int, caplog) -> None:
        rng = random.Random(seed)
        gates = [_gate(rng) for _ in range(rng.randint(1, 4))]
        on_error = rng.choice(["route_to_dlq", "abort_run", "best_effort", None])
        queue = rng.choice([None, True, False])
        old = [{"id": i, "v": 7, "note": "seeds"} for i in (1, 2)]
        new = [
            {
                "id": i,
                "v": rng.choice([None, -10, 0, 5, 50, 100, 500]),
                "note": rng.choice([None, "spade", "rake", "seeds", MARKER]),
            }
            for i in range(3, rng.randint(4, 20))
        ]
        _write_source(tmp_path, old)
        assert _run(tmp_path, _contract(tmp_path, [])) == 0
        table = tmp_path / "out" / "stock.parquet"
        before, position, seen = table.read_bytes(), _position(tmp_path), set(_records(tmp_path))
        assert position
        _write_source(tmp_path, old + new)

        caplog.clear()
        with caplog.at_level(logging.INFO):
            code = _run(tmp_path, _contract(tmp_path, gates, on_error=on_error, queue=queue))

        (record,) = [r for name, r in _records(tmp_path).items() if name not in seen]
        errors = [g for g in gates if g["severity"] == "error"]
        rejected = [r["id"] for r in new if not all(_passes(r, g) for g in errors)]
        off = queue is False
        stops = on_error == "abort_run" or (off and on_error != "best_effort")
        assert MARKER not in caplog.text and MARKER not in json.dumps(record)
        if rejected and stops:
            assert code != 0 and record["state"] == "failed"
            assert table.read_bytes() == before
            assert _position(tmp_path) == position
            assert not list(tmp_path.glob(".fluid/dlq/*/*"))
            assert f"{len(rejected)} record(s) of stream 'stock' failed" in caplog.text
            return
        # A build with no onError still writes both files and then fails, as before.
        assert code == (1 if rejected and on_error is None else 0)
        landed, dead = _ids(table), _dead(tmp_path)
        dropped = record["facets"].get("quality_dropped_records", 0)
        read = [r["id"] for r in old + new]
        assert sorted(landed) == [i for i in read if i not in rejected]
        assert sorted(dead) == ([] if off else rejected)
        assert dropped == (len(rejected) if off else 0)
        assert len(landed) + len(dead) + dropped == len(read)

        counted = {
            e["gate"]: (e["severity"], e["records"])
            for e in record["facets"].get("quality_gates", [])
        }
        expected = {}
        for index, gate in enumerate(gates):
            failing = sum(not _passes(r, gate) for r in new)
            if failing and (gate["severity"] != "error" or off):
                expected[index] = (gate["severity"], failing)
        assert counted == expected
        for index, (severity, failing) in expected.items():
            level = logging.INFO if severity == "info" else logging.WARNING
            assert any(
                entry.levelno == level
                and f"gate=gates[{index}] " in entry.getMessage()
                and f"failed_records={failing}" in entry.getMessage()
                for entry in caplog.records
            )


class TestAStopBeforeAnyStreamLands:
    def test_the_first_stream_is_not_written_when_the_second_stops(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        def select(con: Any, ctx: Any, stream: str) -> str:
            value = 500 if stream == "beds" else 5
            return f"SELECT 1 AS id, {value} AS v"

        monkeypatch.setattr(duck, "_select_for_stream", select)
        gate = {"rule": "range", "column": "v", "max": 100, "severity": "error"}
        told = {"rule": "range", "column": "v", "max": 3, "severity": "warn"}
        contract = _contract(tmp_path, [gate, told], on_error="abort_run", streams=("pots", "beds"))

        assert _run(tmp_path, contract) != 0

        assert not list(tmp_path.glob("out/*"))
        assert not _position(tmp_path)
        # The gate that only reports is counted in both streams all the same.
        (record,) = _records(tmp_path).values()
        said = record["facets"]["quality_gates"]
        assert [(e["stream"], e["severity"], e["records"]) for e in said] == [
            ("pots", "warn", 1),
            ("beds", "warn", 1),
        ]

    def test_the_reason_survives_the_masked_message(self) -> None:
        reason = duck._gate_stop_reason("stock", 1, [], "abort_run")
        assert safe_message(duck._GateStop(reason)) == reason


class TestAContractThatNamesNoOnError:
    """From 0.7.7 on FLUID's own default holds, ``route_to_dlq``. An older contract keeps the
    result it had: both files are written, then the run fails."""

    GATE = {"rule": "range", "column": "v", "max": 100, "severity": "error"}

    def _run(self, root: Path, version: str, queue: Optional[bool]) -> int:
        rows = [{"id": 1, "v": 5, "note": "a"}, {"id": 2, "v": 500, "note": "a"}]
        _write_source(root, rows)
        contract = _contract(root, [self.GATE], queue=queue)
        contract["fluidVersion"] = version
        return _run(root, contract)

    @pytest.mark.parametrize(
        "version, code",
        [("0.7.1", 1), ("0.7.6", 1), ("0.7.7", 0)],
    )
    def test_the_run_goes_on_from_0_7_7(
        self, tmp_path: Path, version: str, code: int, caplog
    ) -> None:
        assert self._run(tmp_path, version, None) == code
        assert _ids(tmp_path / "out" / "stock.parquet") == [1]
        assert _dead(tmp_path) == [2]
        assert ("names no quality.onError" in caplog.text) is bool(code)

    @pytest.mark.parametrize("version", ["0.7.6", "0.7.7"])
    def test_with_the_queue_off_it_stops_in_every_version(
        self, tmp_path: Path, version: str
    ) -> None:
        assert self._run(tmp_path, version, False) == 1
        assert not list(tmp_path.glob("out/*"))


class TestGatesThatAreNotChecked:
    GATES = [
        {"rule": "unique", "column": "id", "severity": "error"},
        {"rule": "freshness", "severity": "warn"},
        {"rule": "row_count_anomaly", "severity": "info"},
        {"rule": "range", "column": "v", "max": 100, "severity": "error"},
    ]

    def test_the_apply_warns_and_goes_on(self, tmp_path: Path, caplog) -> None:
        _write_source(tmp_path, [{"id": 1, "v": 5, "note": None}])

        with caplog.at_level(logging.WARNING):
            assert _run(tmp_path, _contract(tmp_path, self.GATES)) == 0

        said = [m for m in caplog.messages if "gate_not_checked" in m]
        assert len(said) == 3
        assert "gates[0] unique on id" in said[0]

    def test_validate_notes_them_also_under_strict(self, tmp_path: Path, capsys) -> None:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(tmp_path, self.GATES)))

        main(["validate", str(path), "--offline", "--strict", "--format", "json"])

        found = json.loads(capsys.readouterr().out)
        notes = [i for i in found["issues"] if i["code"] == "ERR_CONTRACT_QUALITY_GATE_UNCHECKED"]
        assert [n["severity"] for n in notes] == ["note"] * 3, found
