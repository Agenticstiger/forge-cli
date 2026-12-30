# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Meltano build into a local DuckDB file holds what its tap sends from the start.

The built-in writer replaces its table. A tap that was given the position of the last run sent
only a part of its source, and the table then held nothing else. It is given none now, in every
mode. No rule about adding to the table can stand in for that: a Singer tap never says which
rows it sent before, so an equal row may be a new one or the old one again.

A build with a Singer target keeps its position: the target writes for itself.
"""

from __future__ import annotations

import json
import logging
import os
import random
import stat
import sys
import textwrap
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import pytest
import yaml

from fluid_build.build_runners.meltano import runner
from fluid_build.build_runners.meltano.runner import (
    execute_meltano_build,
    write_records_to_duckdb,
)
from fluid_build.cli import main

POSITION_MODES = ["incremental_append", "incremental_dedup", "cdc"]
MODES = ["full_refresh", "incremental_merge", *POSITION_MODES]

# Reads from a position when it is given one, as a tap does; says in ``given`` whether it was.
_TAP = textwrap.dedent("""\
    import argparse, json, sys

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--state")
    parser.add_argument("--catalog")
    parser.add_argument("--discover", action="store_true")
    args = parser.parse_args()
    if args.discover:
        sys.exit(1)
    path = json.load(open(args.config))["source_file"]
    source = json.load(open(path))
    with open(path + ".given", "a") as given:
        given.write("yes\\n" if args.state else "no\\n")
    how = source["how"]
    for stream, rows in source["streams"].items():
        print(json.dumps({"type": "SCHEMA", "stream": stream, "schema": {}}))
        since = len(rows) - {">": 0, ">=": 1, "window": 3}.get(how, len(rows)) if args.state else 0
        for record in rows[max(since, 0):]:
            print(json.dumps({"type": "RECORD", "stream": stream, "record": record}))
    if source.get("state") is not None:
        print(json.dumps({"type": "STATE", "value": source["state"]}))
    """)

#: What taps emit as STATE, whichever way they read.
STATES: Dict[str, Optional[Dict[str, Any]]] = {
    "none": None,
    "bookmarks": {"bookmarks": {"orders": {"replication_key_value": 3}}},
    "a version only": {"bookmarks": {"orders": {"version": 7}, "plants": {"version": 7}}},
    "empty": {},
    "a position elsewhere": {"bookmarks": {}, "last_id": 1},
    "no bookmarks": {"last": 2},
    "another name": {"bookmarks": {"shop_orders": {"v": 1}}},
}


@pytest.fixture
def tap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``tap-shop`` on PATH; the path of its source file."""
    binary = tmp_path / "bin" / "tap-shop"
    binary.parent.mkdir()
    binary.write_text(f"#!{sys.executable}\n{_TAP}")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{binary.parent}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "source.json"


def _contract(tap: Path, mode: str, streams: List[str], platform: str = "local") -> Dict[str, Any]:
    source = {
        "kind": "shop",
        "mode": mode,
        "cursor_field": "id",
        "connection": {"source_file": str(tap)},
        "streams": streams,
    }
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "bronze.garden_orders",
        "name": "Garden orders",
        "domain": "sales",
        "metadata": {"layer": "Bronze", "owner": {"team": "garden"}},
        "builds": [
            {
                "id": "ingest",
                "pattern": "acquisition",
                "engine": "meltano",
                "properties": {"source": source, "meltano": {"tap": "tap-shop"}},
                "outputs": ["orders"],
            }
        ],
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {
                    "platform": platform,
                    "format": "parquet" if platform == "local" else f"{platform}_table",
                    "location": {"path": "out/orders.duckdb"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }


def _run(
    root: Path,
    tap: Path,
    streams: Dict[str, List[Dict[str, Any]]],
    *,
    mode: str,
    how: str = ">",
    state: Optional[Dict[str, Any]] = None,
    platform: str = "local",
) -> int:
    tap.write_text(json.dumps({"streams": streams, "how": how, "state": state}))
    contract = _contract(tap, mode, list(streams), platform)
    return execute_meltano_build(contract["builds"][0], contract, root, state_root=root / ".fluid")


def _table(path: Path, table: str = "orders") -> List[Dict[str, Any]]:
    con = duckdb.connect(str(path), read_only=True)
    try:
        cursor = con.execute(f"SELECT * FROM bronze.{table}")
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        con.close()


def _multiset(rows: List[Dict[str, Any]]) -> Counter:
    return Counter(tuple(sorted((k, str(v)) for k, v in row.items())) for row in rows)


def _change(rng: random.Random, rows: List[Dict[str, Any]]) -> None:
    """A source that gains rows, also equal ones, changes one and loses one."""
    for _ in range(rng.choice([0, 1, 1, 3])):
        row = {"id": rng.randint(1, 9), "item": rng.choice(["spade", "rake"])}
        rows.extend([dict(row) for _copy in range(rng.choice([1, 1, 2]))])
    if rows and rng.random() < 0.4:
        rows[rng.randrange(len(rows))]["item"] = rng.choice(["seeds", "spade"])
    if len(rows) > 1 and rng.random() < 0.3:
        del rows[rng.randrange(len(rows))]


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in tap is a script with a shebang")
class TestTheTableHoldsTheWholeSource:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("seed", range(12))
    def test_after_every_run_whatever_the_tap_keeps(
        self, tmp_path: Path, tap: Path, mode: str, seed: int
    ) -> None:
        rng = random.Random(f"{mode}{seed}")
        how = rng.choice([">", ">=", "window", "full table"])
        state = STATES[rng.choice(sorted(STATES))]
        streams = {"orders": [{"id": 1, "item": "spade"}], "plants": [{"id": 1, "item": "fern"}]}
        for _ in range(4):
            assert _run(tmp_path, tap, streams, mode=mode, how=how, state=state) == 0
            for name, rows in streams.items():
                found = _table(tmp_path / "out" / "orders.duckdb", name)
                assert _multiset(found) == _multiset(rows), (name, how, state, found, rows)
            for rows in streams.values():
                _change(rng, rows)
        assert Path(f"{tap}.given").read_text().split() == ["no"] * 4

    @pytest.mark.parametrize("mode", MODES)
    def test_one_warning_where_the_mode_asks_for_an_increment(
        self, tmp_path: Path, tap: Path, mode: str, caplog
    ) -> None:
        with caplog.at_level(logging.WARNING):
            assert _run(tmp_path, tap, {"orders": [{"id": 1}]}, mode=mode) == 0
        said = [r for r in caplog.records if "meltano.whole_source" in r.getMessage()]
        assert len(said) == (1 if mode in POSITION_MODES else 0)
        if said:
            assert said[0].levelno == logging.WARNING
            assert "rows that the source no longer has are not in the table" in said[0].getMessage()


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in tap is a script with a shebang")
class TestASingerTargetKeepsThePosition:
    @staticmethod
    def _with_a_target(monkeypatch: pytest.MonkeyPatch) -> None:
        from fluid_build.build_runners import _credentials

        monkeypatch.setattr(runner, "_resolve_target_binary", lambda *a, **k: "target-snowflake")
        monkeypatch.setattr(runner, "invoke_target", lambda *a, **k: {"exit_code": 0, "stderr": ""})
        monkeypatch.setattr(_credentials, "make_destination", lambda *a, **k: {})

    @pytest.mark.parametrize("local", MODES)
    def test_a_build_that_moves_to_a_target_starts_at_the_beginning(
        self, tmp_path: Path, tap: Path, local: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The new table holds nothing yet: with the position of the runs into the local file, it
        # would lack every row before.
        self._with_a_target(monkeypatch)
        streams = {"orders": [{"id": 1}]}
        state = {"bookmarks": {"orders": {"last": 1}}}
        for mode, platform in [(local, "local"), *[("incremental_append", "snowflake")] * 2]:
            assert _run(tmp_path, tap, streams, mode=mode, state=state, platform=platform) == 0
        assert Path(f"{tap}.given").read_text().split() == ["no", "no", "yes"]

    def test_a_position_kept_before_goes_with_a_run_that_sends_none(
        self, tmp_path: Path, tap: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._with_a_target(monkeypatch)
        streams = {"orders": [{"id": 1}]}
        state = {"bookmarks": {"orders": {"last": 1}}}
        to_snowflake = {"mode": "incremental_append", "platform": "snowflake"}
        assert _run(tmp_path, tap, streams, state=state, **to_snowflake) == 0  # keeps one
        assert _run(tmp_path, tap, streams, state=None, mode="full_refresh") == 0
        assert _run(tmp_path, tap, streams, state=state, **to_snowflake) == 0
        assert Path(f"{tap}.given").read_text().split() == ["no", "no", "no"]

    @pytest.mark.parametrize("mode", POSITION_MODES)
    def test_the_tap_is_given_it(
        self, tmp_path: Path, tap: Path, mode: str, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        self._with_a_target(monkeypatch)
        streams = {"orders": [{"id": 1}]}
        state = {"bookmarks": {"orders": {"last": 1}}}

        with caplog.at_level(logging.WARNING):
            for _ in range(2):
                code = _run(tmp_path, tap, streams, mode=mode, state=state, platform="snowflake")
                assert code == 0

        assert Path(f"{tap}.given").read_text().split() == ["no", "yes"]
        assert "meltano.whole_source" not in caplog.text


class TestValidate:
    def _issues(
        self, tmp_path: Path, mode: str, capsys, *flags: str, platform: str = "local"
    ) -> tuple:
        path = tmp_path / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(_contract(tmp_path / "s.json", mode, ["orders"], platform)))
        capsys.readouterr()
        code = main(["validate", str(path), "--offline", "--format", "json", *flags])
        found = json.loads(capsys.readouterr().out).get("issues", [])
        return code, [i for i in found if i["code"] == "ERR_CONTRACT_WRITE_MODE"]

    @pytest.mark.parametrize("mode", POSITION_MODES)
    def test_says_it_as_a_note_that_strict_passes(self, tmp_path: Path, mode: str, capsys) -> None:
        code, found = self._issues(tmp_path, mode, capsys, "--strict")
        assert code == 0
        assert [i["severity"] for i in found] == ["note"]
        assert "reads the whole source" in found[0]["message"]

    @pytest.mark.parametrize("mode", ["full_refresh", "incremental_merge"])
    def test_says_nothing_where_no_increment_is_asked(
        self, tmp_path: Path, mode: str, capsys
    ) -> None:
        assert self._issues(tmp_path, mode, capsys) == (0, [])

    def test_says_nothing_for_a_singer_target(self, tmp_path: Path, capsys) -> None:
        _, found = self._issues(tmp_path, "incremental_append", capsys, platform="snowflake")
        assert found == []


class TestAFailedRunLeavesTheFile:
    def test_a_table_that_cannot_be_made_again_stays(self, tmp_path: Path) -> None:
        path = tmp_path / "out.duckdb"
        write_records_to_duckdb({"orders": [{"id": 1, "qty": 5}]}, duckdb_path=path)
        unreadable = [{"id": 1, "qty": 5}, {"id": 2, "qty": "n/a"}]
        with pytest.raises(duckdb.Error):
            write_records_to_duckdb({"orders": unreadable}, duckdb_path=path)
        assert _table(path) == [{"id": 1, "qty": 5}]

    def test_the_streams_before_the_one_that_fails_stay_too(self, tmp_path: Path) -> None:
        path = tmp_path / "out.duckdb"
        first = {"orders": [{"id": 1}], "plants": [{"id": 1}]}
        write_records_to_duckdb(first, duckdb_path=path)
        with pytest.raises(duckdb.Error):
            write_records_to_duckdb(
                {"orders": [{"id": 2}], "plants": [{"id": 1}, {"id": "x"}]}, duckdb_path=path
            )
        assert _table(path) == [{"id": 1}] and _table(path, "plants") == [{"id": 1}]


class TestEveryColumnIsWritten:
    @pytest.mark.parametrize("seed", range(40))
    def test_over_generated_records(self, tmp_path: Path, seed: int) -> None:
        rng = random.Random(seed)
        records = [
            {"id": i, **{n: f"{n}{i}" for n in rng.sample("abcde", rng.randint(0, 5))}}
            for i in range(rng.randint(1, 8))
        ]
        path = tmp_path / "out.duckdb"

        write_records_to_duckdb({"orders": records}, duckdb_path=path)

        names = list(dict.fromkeys(k for record in records for k in record))
        found = sorted(_table(path), key=lambda r: r["id"])
        assert list(found[0]) == names  # in the order the records first name them
        assert found == [{n: record.get(n) for n in names} for record in records]

    @pytest.mark.parametrize(
        "values,held",
        [
            (["a", 1], ["a", "1"]),
            ([1, "a"], ["1", "a"]),
            ([True, 0.5], ["true", "0.5"]),
            ([[1], 5], ["[1]", "5"]),
            ([None, "007", 8], [None, "007", "8"]),
        ],
    )
    def test_a_key_the_first_record_lacks_is_text_when_nothing_else_holds_it(
        self, tmp_path: Path, values: List[Any], held: List[Any]
    ) -> None:
        path = tmp_path / "out.duckdb"
        records = [{"id": 0}] + [{"id": i, "k": v} for i, v in enumerate(values, start=1)]
        write_records_to_duckdb({"orders": records}, duckdb_path=path)
        found = sorted(_table(path), key=lambda r: r["id"])
        assert [r["k"] for r in found] == [None, *held]

    @pytest.mark.parametrize("seed", range(150))
    def test_such_a_key_never_fails_the_run(self, tmp_path: Path, seed: int) -> None:
        rng = random.Random(seed)
        values = [None, True, 0, 7, 2**62, 0.5, 1e-7, "", "007", "x", [1], {"a": 1}]
        records = [{"id": 0}]
        records += [{"id": i, "k": rng.choice(values)} for i in range(1, rng.randint(2, 6))]
        write_records_to_duckdb({"orders": records}, duckdb_path=tmp_path / "out.duckdb")
        assert len(_table(tmp_path / "out.duckdb")) == len(records)
