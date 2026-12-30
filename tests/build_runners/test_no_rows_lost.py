# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No DuckDB build loses rows without a word.

* A build in ``incremental_dedup`` or ``incremental_merge`` wrote the rows of a run over the
  file and left it empty when nothing was new: both modes are refused now.
* A quality gate put a row with a NULL neither in the table nor in the dead-letter file, and so
  did a failed read of the rejected rows, with exit 0.

The runs a change like this must not touch are here too, over generated sequences and rows.
What a Meltano build does with its DuckDB file is in ``test_meltano_repeated_records.py``.
"""

from __future__ import annotations

import json
import logging
import random
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import pytest
import yaml

from fluid_build.build_runners._acquisition_common import refused_mode
from fluid_build.build_runners.duckdb.runner import _build_quality_predicates, execute_duckdb_build
from fluid_build.cli import main

PRODUCT = "bronze.garden_orders"
VERSIONS = ["0.7.3", "0.7.4", "0.7.5", "0.7.6"]


def _contract(
    engine: str,
    mode: str,
    source: Dict[str, Any],
    *,
    version: str = "0.7.6",
    path: str = "out/orders.parquet",
    fmt: str = "parquet",
    properties: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Garden orders",
        "domain": "sales",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": engine,
                "properties": {
                    "source": {**source, "mode": mode, "cursor_field": "id"},
                    "sink": {"format": fmt},
                    **(properties or {}),
                },
                "outputs": ["orders"],
            }
        ],
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {"platform": "local", "format": fmt, "location": {"path": path}},
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


def _cursors(root: Path) -> Dict[str, Any]:
    return {
        found.name: json.loads(found.read_text())["value"]
        for found in root.glob(".fluid/runs/*/*/cursors/*.json")
    }


# ── DuckDB: incremental_dedup and incremental_merge ──────────────────────


def _csv_source(root: Path, ids: List[int]) -> Dict[str, Any]:
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "orders.csv").write_text("id,item\n" + "".join(f"{i},spade\n" for i in ids))
    return {
        "kind": "filesystem",
        "connection": {"uri": str(root / "src" / "orders.csv")},
        "streams": ["orders"],
    }


def _duck(root: Path, contract: Dict[str, Any]) -> int:
    return execute_duckdb_build(contract["builds"][0], contract, root, state_root=root / ".fluid")


def _ids(path: Path) -> List[int]:
    con = duckdb.connect()
    try:
        return [
            r[0] for r in con.execute(f"SELECT id FROM '{path.as_posix()}' ORDER BY id").fetchall()
        ]
    finally:
        con.close()


class TestDuckdbRefusesDedupAndMerge:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("fmt", ["parquet", "csv"])
    @pytest.mark.parametrize("mode", ["incremental_dedup", "incremental_merge"])
    def test_nothing_is_written_and_the_position_stays(
        self, tmp_path: Path, mode: str, fmt: str, version: str, caplog
    ) -> None:
        path = f"out/orders.{fmt}"
        source = _csv_source(tmp_path, [1, 2])
        first = _contract(
            "duckdb", "incremental_append", source, version=version, path=path, fmt=fmt
        )
        assert _duck(tmp_path, first) == 0
        landed = (tmp_path / path).read_bytes()
        position = _cursors(tmp_path)

        _csv_source(tmp_path, [1, 2, 3])
        with caplog.at_level(logging.ERROR):
            refused = _contract("duckdb", mode, source, version=version, path=path, fmt=fmt)
            assert _duck(tmp_path, refused) != 0

        assert (tmp_path / path).read_bytes() == landed
        assert _cursors(tmp_path) == position
        assert f"the build's mode is {mode}, which a DuckDB build cannot apply" in caplog.text
        assert "incremental_append" in caplog.text and "full_refresh" in caplog.text

    @pytest.mark.parametrize("mode", ["incremental_dedup", "incremental_merge", "dedup", "merge"])
    def test_validate_refuses_it(self, tmp_path: Path, mode: str, capsys) -> None:
        written = _contract("duckdb", mode, _csv_source(tmp_path, [1]))
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(written))

        assert main(["validate", str(path), "--offline", "--format", "json"]) != 0

        found = json.loads(capsys.readouterr().out)
        assert [i for i in found["issues"] if i["code"] == "ERR_CONTRACT_WRITE_MODE"], found

    def test_no_other_engine_or_mode_is_refused(self) -> None:
        for mode in ["full_refresh", "incremental_append", "cdc", "streaming"]:
            assert refused_mode("duckdb", mode) == ""
        for engine in ["meltano", "dlt", "airbyte", "kafka-connect", "debezium"]:
            for mode in ["incremental_dedup", "incremental_merge", "cdc"]:
                assert refused_mode(engine, mode) == ""


class TestDuckdbRunsThatStayAsTheyAre:
    """``full_refresh`` holds the source and ``incremental_append`` every row it has seen, over
    generated sequences of a source that grows, or does not, between runs."""

    @pytest.mark.parametrize("seed", range(12))
    def test_over_generated_sequences(self, tmp_path: Path, seed: int) -> None:
        rng = random.Random(seed)
        mode = rng.choice(["full_refresh", "incremental_append"])
        version = rng.choice(VERSIONS)
        ids = list(range(1, rng.randint(2, 6)))
        for _run in range(5):
            contract = _contract("duckdb", mode, _csv_source(tmp_path, ids), version=version)
            assert _duck(tmp_path, contract) == 0
            assert _ids(tmp_path / "out" / "orders.parquet") == ids
            ids = ids + list(range(ids[-1] + 1, ids[-1] + 1 + rng.choice([0, 0, 1, 3])))


# ── DuckDB quality gates ─────────────────────────────────────────────────


def _gates(rng: random.Random) -> List[Dict[str, Any]]:
    def one() -> Dict[str, Any]:
        rule = rng.choice(["range", "regex", "not_null"])
        if rule == "not_null":
            return {"rule": rule, "columns": rng.sample(["v", "w", "name"], rng.randint(1, 2))}
        if rule == "regex":
            return {"rule": rule, "column": "name", "pattern": rng.choice(["^s", "a", "^$", "z+"])}
        low, high = sorted(rng.sample(range(-5, 120), 2))
        bounds = rng.choice([{"min": low}, {"max": high}, {"min": low, "max": high}])
        return {"rule": rule, "column": rng.choice(["v", "w"]), **bounds}

    return [one() for _ in range(rng.randint(1, 4))]


def _rows(rng: random.Random) -> List[tuple]:
    return [
        (
            i,
            rng.choice([None, -10, 0, 5, 50, 100, 500]),
            rng.choice([None, 1, 99, 101]),
            rng.choice([None, "spade", "rake", "seeds"]),
        )
        for i in range(1, rng.randint(2, 30))
    ]


class TestQualityGates:
    @pytest.mark.parametrize("seed", range(500))
    def test_every_row_is_good_or_bad_never_both(self, seed: int) -> None:
        rng = random.Random(seed)
        good, bad, _ = _build_quality_predicates(_gates(rng))
        rows = _rows(rng)
        con = duckdb.connect()
        con.execute("CREATE TABLE t (id INTEGER, v INTEGER, w INTEGER, name VARCHAR)")
        con.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", rows)
        kept = [r[0] for r in con.execute(f"SELECT id FROM t WHERE {good}").fetchall()]
        refused = [r[0] for r in con.execute(f"SELECT id FROM t WHERE {bad}").fetchall()]
        assert sorted(kept + refused) == [r[0] for r in rows]

    @pytest.mark.parametrize("seed", range(40))
    def test_a_build_lands_every_row_or_dead_letters_it(self, tmp_path: Path, seed: int) -> None:
        rng = random.Random(1000 + seed)
        rows = _rows(rng)
        (tmp_path / "in.csv").write_text(
            "id,v,w,name\n"
            + "".join(",".join("" if x is None else str(x) for x in r) + "\n" for r in rows)
        )
        contract = _contract(
            "duckdb",
            "full_refresh",
            {
                "kind": "filesystem",
                "connection": {"uri": str(tmp_path / "in.csv")},
                "streams": ["orders"],
            },
            properties={"quality": {"gates": _gates(rng), "onError": "route_to_dlq"}},
        )
        assert _duck(tmp_path, contract) == 0

        landed = _ids(tmp_path / "out" / "orders.parquet")
        dead = [
            json.loads(line)["record"]["id"]
            for found in tmp_path.glob(".fluid/dlq/*/*.ndjson")
            for line in found.read_text().splitlines()
        ]
        assert sorted(landed + dead) == [r[0] for r in rows]

    @pytest.mark.parametrize(
        "gate",
        [
            {"rule": "range", "column": "v", "min": 0, "max": 100},
            {"rule": "regex", "column": "v", "pattern": "^[0-9]{1,2}$"},
        ],
    )
    def test_a_null_passes_range_and_regex(self, gate: Dict[str, Any]) -> None:
        good, _, _ = _build_quality_predicates([gate])
        con = duckdb.connect()
        assert con.execute(f"SELECT 1 FROM (SELECT NULL::VARCHAR AS v) WHERE {good}").fetchall()

    def test_not_null_is_the_gate_for_a_missing_value_and_names_it(self) -> None:
        gates = [
            {"rule": "not_null", "columns": ["v"]},
            {"rule": "range", "column": "v", "min": 0},
        ]
        _, bad, reasons = _build_quality_predicates(gates)
        con = duckdb.connect()
        assert con.execute(f"SELECT 1 FROM (SELECT NULL::INTEGER AS v) WHERE {bad}").fetchall()
        assert reasons["v"].startswith("not_null")


class TestRejectedRowsAreReadFirst:
    """When the rows a gate rejects cannot be read, nothing is written: written first, an
    append would add the same rows again in the next run."""

    @pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
    def test_the_run_fails_with_table_and_position_untouched(
        self, tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        from fluid_build.build_runners.duckdb import runner
        from fluid_build.distortion._apply import safe_message

        gates = {"quality": {"gates": [{"rule": "not_null", "columns": ["id"]}]}}
        contract = _contract("duckdb", mode, _csv_source(tmp_path, [1, 2]), properties=gates)
        assert _duck(tmp_path, contract) == 0
        landed = (tmp_path / "out" / "orders.parquet").read_bytes()
        position = _cursors(tmp_path)

        failing = "error('password=hunter2 ' || id) IS NOT NULL"
        monkeypatch.setattr(
            runner, "_build_quality_predicates", lambda gates: ("id < 100", failing, {})
        )
        _csv_source(tmp_path, [1, 2, 3])
        with caplog.at_level(logging.DEBUG):
            assert _duck(tmp_path, contract) != 0

        assert (tmp_path / "out" / "orders.parquet").read_bytes() == landed
        assert _cursors(tmp_path) == position
        assert not list(tmp_path.glob(".fluid/dlq/*/*.ndjson"))
        records = [p.read_text() for p in tmp_path.glob(".fluid/runs/*/*/runs/*.json")]
        said = caplog.text + "".join(records)
        assert "the rows that the quality gates rejected could not be read (" in said
        assert "stream 'orders'" in said and "InvalidInput" in said
        assert "hunter2" not in said
        # A build with a distortion shows the message of the runner too.
        assert safe_message(runner._RejectedRowsUnread("kept")) == "kept"
