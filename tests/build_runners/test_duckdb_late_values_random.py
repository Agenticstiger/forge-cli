# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Random JSON files whose values change after the first ones, against what is in them.

Each value of the source lands as it is, or the run names its column, or it stops and writes
nothing. Each case has a fixed seed. ``FLUID_LATE_VALUES_CASES=2000`` runs more of them.
"""

from __future__ import annotations

import contextlib
import json
import os
import random
import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import SchemaDriftError  # noqa: E402
from fluid_build.providers._duckdb_sandbox import duckdb_version  # noqa: E402

from .test_duckdb_csv_declared_types import contract, load, put  # noqa: E402

CASES = int(os.environ.get("FLUID_LATE_VALUES_CASES", "30"))
#: DuckDB 1.5.0 takes the types of one JSON file from all of its records.
LOOKS_AT_EVERY_RECORD = duckdb_version(duckdb) < (1, 5, 1)
OUT = Path("out/loans.parquet")
Value = Callable[[int], Any]

#: What a column holds, by the number of its row.
VALUES: Dict[str, Value] = {
    "whole": lambda n: n,
    "negative": lambda n: -n,
    "large": lambda n: 2**53 + 1 + 2 * n,
    "fraction": lambda n: n + 0.25,
    "nought": float,
    "text": lambda n: f"t{n}",
    "digits": lambda n: f"{n:05d}",
    "day": lambda n: f"2026-{1 + n % 12:02d}-{1 + n % 28:02d}",
    "moment": lambda n: f"2026-01-{1 + n % 28:02d}T{n % 24:02d}:30:00",
    "zulu": lambda n: f"2026-01-{1 + n % 28:02d}T{n % 24:02d}:30:00Z",
    "time": lambda n: f"{n % 24:02d}:10:00",
    "true": lambda n: n % 3 == 0,
    "null": lambda n: None,
    "object": lambda n: {"k": n, "t": "a"},
    "object, more": lambda n: {"k": n, "t": "a", "z": n},
    "object, fraction": lambda n: {"k": 0.5, "t": "b"},
    "object, large": lambda n: {"k": 2**53 + 1 + 2 * n, "t": "b"},
    "object, others": lambda n: {"k": "x", "t": n},
    "object, mixed": lambda n: {"k": n if n % 2 else "x", "t": "a"},
    "object, moment": lambda n: {"k": n, "t": f"2026-01-05T{n % 24:02d}:00:00Z"},
    "object, nulls": lambda n: {"k": None, "t": None},
    "no fields": lambda n: {},
    "list": lambda n: [n, n + 1],
    "list, fraction": lambda n: [n, 0.5],
    "list, texts": lambda n: ["a", "b"],
    "no list": lambda n: [],
    "objects": lambda n: [{"k": n}, {"k": 1, "t": "x"}],
    "objects, more": lambda n: [{"k": n, "t": "x", "z": 1}],
    "objects, mixed": lambda n: [{"k": n, "t": 5, "z": 1}],
    "keys": lambda n: {f"u{n % 50}": n},
    "mixed": lambda n: n if n % 2 else f"m{n}",
    "deep": lambda n: {"a": {"b": {"c": n}}},
    "deep, more": lambda n: {"a": {"b": {"c": n, "d": "x"}, "e": 1.5}},
}
#: What comes late more often than any other kind.
LATER = {
    "whole": ["fraction", "nought", "large", "negative", "text"],
    "large": ["fraction", "negative"],
    "text": ["whole", "day", "object"],
    "day": ["moment", "text"],
    "moment": ["zulu", "day"],
    "zulu": ["moment", "day"],
    "time": ["moment", "day"],
    "object": [name for name in VALUES if name.startswith("object, ")] + ["no fields"],
    "object, moment": ["object, more"],
    "list": ["list, fraction", "list, texts", "no list"],
    "objects": ["objects, more", "objects, mixed", "no list"],
    "deep": ["deep, more"],
    "null": list(VALUES),
}
ALL = sorted(VALUES)


class Case:
    """The files of one or two loads into one table, and the rows that are in them."""

    def __init__(self, seed: int) -> None:
        chance = random.Random(seed)
        self.columns = {f"c{i}": chance.choice(ALL) for i in range(chance.randrange(1, 5))}
        self.later = {
            name: chance.choice(LATER.get(kind, ALL) if chance.random() < 0.75 else ALL)
            for name, kind in self.columns.items()
            if chance.random() < 0.6
        }
        self.new = chance.choice(ALL) if chance.random() < 0.35 else None
        self.sizes = chance.choice([[1] * 40, [1] * 40, [2] * 34, [3, 2], [20_520]])
        self.loads = chance.choice([1, 2])
        self.row = 0
        if self.sizes == [3, 2] or (len(self.sizes) == 1 and LOOKS_AT_EVERY_RECORD):
            # Nothing comes late here. DuckDB itself has doubles for large numbers beside a fraction,
            # or of both signs, which a Parquet file holds as doubles.
            def small(kind: str) -> str:
                return {"large": "whole", "object, large": "object"}.get(kind, kind)

            self.columns = {name: small(kind) for name, kind in self.columns.items()}
            self.later = {name: small(kind) for name, kind in self.later.items()}

    def __str__(self) -> str:
        return f"{self.columns} later {self.later} new {self.new} {self.sizes} x{self.loads}"

    def files(self) -> Tuple[List[str], Dict[int, Dict[str, Any]]]:
        """The text of each file of the next load, and its rows by their number."""
        texts, rows = [], {}
        last = self.row + sum(self.sizes)
        for size in self.sizes:
            lines = []
            for _ in range(size):
                self.row += 1
                kinds = {**self.columns, **(self.later if self.row == last else {})}
                row = {name: VALUES[kind](self.row) for name, kind in kinds.items()}
                if self.new and self.row == last:
                    row["new"] = VALUES[self.new](self.row)
                rows[self.row] = json.loads(json.dumps(row), parse_float=Decimal)
                lines.append(json.dumps({"id": self.row, **row}) + "\n")
            texts.append("".join(lines))
        return texts, rows


def _plain(value: Any) -> Any:
    """A value of the source or of the table without what two spellings of it can differ in."""
    if isinstance(value, dict):
        # A field that is not there, and one without a value, are the same in a table.
        return {name: _plain(part) for name, part in value.items() if _plain(part) is not None}
    if isinstance(value, list):
        return [_plain(part) for part in value]
    if isinstance(value, str) and re.match(r"\d{4}-\d\d-\d\d[T ]\d\d:", value):
        in_utc = re.sub(r"(Z|\+00(:00)?)$", "", value.replace("T", " "))
        return in_utc.removesuffix(" 00:00:00")  # a date in a column of times
    return value


def _same(held: Any, source: Any) -> bool:
    """Whether ``held``, a value of the table as JSON, is the one of the source. A column of text
    has a number, a list or an object as its text."""
    if isinstance(source, str) and isinstance(held, (int, Decimal)) and str(held) == source:
        return True  # a number in quotes among numbers
    if isinstance(held, str) and not isinstance(source, str) and source is not None:
        try:
            held = json.loads(held, parse_float=Decimal)
        except ValueError:
            return False
    if isinstance(held, dict) and isinstance(source, dict):
        mine, theirs = _plain(held), _plain(source)
        return mine.keys() == theirs.keys() and all(_same(mine[n], theirs[n]) for n in mine)
    if isinstance(held, list) and isinstance(source, list):
        return len(held) == len(source) and all(map(_same, held, source))
    if isinstance(held, bool) or isinstance(source, bool):
        return held is source
    if source == {}:
        return held in ({}, None)
    return bool(_plain(held) == _plain(source))


def _held() -> Dict[int, Dict[str, Any]]:
    if not OUT.exists():
        return {}
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    rows = con.execute(f"SELECT to_json(t) FROM read_parquet('{OUT}') AS t").fetchall()
    found = [json.loads(row[0], parse_float=Decimal) for row in rows]
    assert len({row["id"] for row in found}) == len(found), "a row is there twice"
    return {row.pop("id"): row for row in found}


def _wrong(held: Dict[int, Dict[str, Any]], truth: Dict[int, Dict[str, Any]]) -> Dict[str, str]:
    """The columns with a value that is another one than in the source, and one of them."""
    wrong: Dict[str, str] = {}
    for number, row in truth.items():
        for name in {*row, *held[number]}:
            there, source = held[number].get(name), row.get(name)
            if not _same(there, source):
                wrong.setdefault(name, f"row {number}: {there!r} and not {source!r}")
    return wrong


@pytest.mark.parametrize("version", ["0.7.7", "0.8.0-preview.1"])
@pytest.mark.parametrize("seed", range(CASES))
def test_each_value_lands_or_is_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    seed: int,
    version: str,
) -> None:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    case = Case(seed)
    mode = "incremental_append" if case.loads == 2 else "full_refresh"
    document = contract(version, columns={"id": "bigint"}, streams=["./in/*.ndjson"], mode=mode)
    truth: Dict[int, Dict[str, Any]] = {}
    for number in range(case.loads):
        texts, rows = case.files()
        for path in Path("in").glob("*") if number else ():
            path.unlink()
        for at, text in enumerate(texts):
            put(f"in/{number}-{at:02}.ndjson", text)
        before = OUT.read_bytes() if OUT.exists() else None
        code: Optional[int] = None
        with contextlib.suppress(SchemaDriftError):  # a run that stops: nothing is written
            code = load(document, tmp_path)
        if code != 0:
            assert (OUT.read_bytes() if OUT.exists() else None) == before, case
            return
        truth.update(rows)
        held = _held()
        assert held.keys() == truth.keys(), case
        told = {n for text in caplog.messages for n in re.findall(r"[ (]'(\w+)'", text)}
        assert version == "0.7.7" or not any("left_out" in text for text in caplog.messages), case
        wrong = {name: why for name, why in _wrong(held, truth).items() if name not in told}
        assert not wrong, f"{case}: {wrong}"
