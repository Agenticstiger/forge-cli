# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``at``, ``order`` and ``end`` are usual names of columns, and words of SQL. A load whose cursor
had such a name wrote its rows and failed after it, so the next try wrote them once more."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._masking import DEFAULT_SALT_ENV  # noqa: E402

from .test_duckdb_csv_declared_types import contract, load  # noqa: E402

VERSIONS = ["0.7.7", "0.8.0-preview.1"]
WORDS = ["at", "order", "end"]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    (tmp_path / "in").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(DEFAULT_SALT_ENV, "made-up-salt-for-a-test-0123456789abcdef")
    return tmp_path


def _document(version: str, columns: Dict[str, str], cursor: str) -> Dict[str, Any]:
    document = contract(
        version, columns=columns, streams=["./in/*.ndjson"], mode="incremental_append"
    )
    document["builds"][0]["properties"]["source"]["cursor_field"] = cursor
    return document


def _source(rows: List[Dict[str, Any]]) -> None:
    Path("in/a.ndjson").write_text("".join(json.dumps(row) + "\n" for row in rows))


def _ids(path: str = "out/loans.parquet") -> List[int]:
    return [row[0] for row in duckdb.sql(f"SELECT id FROM '{path}' ORDER BY id").fetchall()]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("word", WORDS)
def test_as_the_cursor(work: Path, word: str, version: str) -> None:
    document = _document(version, {"id": "bigint", word: "timestamp"}, word)
    rows = [{"id": n, word: f"2026-01-{n:02}T10:00:00"} for n in (1, 2, 3)]
    for count in (1, 1, 3):
        _source(rows[:count])
        assert load(document, work) == 0
        assert _ids() == list(range(1, count + 1))


@pytest.mark.parametrize("word", WORDS)
@pytest.mark.parametrize("kind", ["timestamp", "string"])
def test_as_the_cursor_of_a_place_whose_position_is_gone(work: Path, kind: str, word: str) -> None:
    """From FLUID 0.8 on the run goes on after the greatest value there."""
    document = _document("0.8.0-preview.1", {"id": "bigint", word: kind}, word)
    rows = [{"id": n, word: f"2026-01-{n:02}T10:00:00"} for n in (1, 2, 3)]
    _source(rows[:2])
    assert load(document, work) == 0
    shutil.rmtree(".fluid")
    _source(rows)
    assert load(document, work) == 0 and _ids() == [1, 2, 3]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("word", WORDS)
def test_with_late_rows_of_its_own(work: Path, word: str, version: str) -> None:
    document = _document(version, {"id": "bigint", word: "timestamp"}, word)
    source = document["builds"][0]["properties"]["source"]
    source["watermark"] = {"strategy": "high_water_mark", "allowedLateness": "PT1H"}
    _source(
        [{"id": n, word: f"2026-01-01T{hour}:00:00"} for n, hour in ((1, 12), (2, 10), (3, 12))]
    )
    assert load(document, work) == 0
    assert (_ids(), _ids("out/loans__late_events.parquet")) == ([1, 3], [2])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("word", WORDS)
@pytest.mark.parametrize(
    "gate",
    [
        {"rule": "not_null", "columns": ["{word}"]},
        {"rule": "range", "column": "{word}", "min": 1, "max": 9},
        {"rule": "regex", "column": "{word}", "pattern": "^[0-9]$"},
    ],
    ids=["not_null", "range", "regex"],
)
def test_in_a_check(work: Path, gate: Dict[str, Any], word: str, version: str) -> None:
    kind = "string" if gate["rule"] == "regex" else "bigint"
    document = _document(version, {"id": "bigint", word: kind}, "id")
    said = json.loads(json.dumps(gate).replace("{word}", word))
    document["builds"][0]["properties"]["quality"] = {
        "gates": [{**said, "severity": "error"}],
        "onError": "route_to_dlq",
    }
    bad = {"not_null": None, "range": 10, "regex": "x"}[gate["rule"]]
    good = "5" if kind == "string" else 5
    _source([{"id": 1, word: good}, {"id": 2, word: bad}, {"id": 3, word: good}])
    assert load(document, work) == 0
    assert _ids() == [1, 3]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("word", WORDS)
def test_under_a_mask_and_as_a_partition(work: Path, word: str, version: str) -> None:
    document = _document(version, {"id": "bigint", word: "string"}, "id")
    expose = document["exposes"][0]
    expose["policy"] = {"privacy": {"masking": [{"column": word, "strategy": "hash"}]}}
    _source([{"id": 1, word: "a"}])
    assert load(document, work) == 0
    (held,) = duckdb.sql(f"SELECT \"{word}\" FROM 'out/loans.parquet'").fetchall()
    assert len(held[0]) == 64
