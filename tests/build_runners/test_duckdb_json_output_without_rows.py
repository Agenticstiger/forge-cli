# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A JSON output without a row is a file without a byte, which has no columns either. A first
incremental load that found no row stopped at it, and so did every later one. A JSON source without
a record has no columns either."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("duckdb")

from .test_duckdb_csv_declared_types import contract, load, put, records  # noqa: E402

VERSIONS = ["0.7.7", "0.8.0-preview.1"]
FORMATS = ["json", "csv", "parquet"]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _document(version: str, fmt: str, cursor: str = "id", **kwargs: Any) -> Dict[str, Any]:
    document = contract(
        version,
        columns={"id": "bigint", "day": "date"},
        streams=["./in/*.csv"],
        mode="incremental_append",
        **kwargs,
    )
    build, expose = document["builds"][0], document["exposes"][0]
    build["properties"]["source"]["cursor_field"] = cursor
    build["properties"]["sink"] = {"format": fmt}
    expose["binding"].update(format=fmt, location={"path": f"./out/loans.{fmt}"})
    return document


def _source(*ids: int) -> None:
    put("in/a.csv", "id,day\n" + "".join(f"{n},2026-01-{n:02}\n" for n in ids))


def _ids(fmt: str, name: str = "loans") -> List[int]:
    import duckdb

    path = Path(f"out/{name}.{fmt}")
    if fmt == "json":
        return sorted(json.loads(line)["id"] for line in path.read_text().splitlines())
    rows = duckdb.sql(f"SELECT id FROM read_{fmt}{'_auto' if fmt == 'csv' else ''}('{path}')")
    return sorted(row[0] for row in rows.fetchall())


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("cursor", ["id", "day"])
def test_a_first_load_without_a_row_and_the_ones_after_it(
    work: Path, fmt: str, cursor: str, version: str
) -> None:
    document = _document(version, fmt, cursor)
    for ids, held in (
        ((), []),
        ((), []),
        ((1, 2), [1, 2]),
        ((1, 2), [1, 2]),
        ((1, 2, 3), [1, 2, 3]),
    ):
        _source(*ids)
        assert load(document, work) == 0
        assert _ids(fmt) == held


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("files", [1, 2])
def test_a_json_source_without_a_record(work: Path, files: int, fmt: str, version: str) -> None:
    """DuckDB has a column ``json`` for it. An incremental load ended at the column of its position,
    and the one before had put that column into the table for good."""
    document = _document(version, fmt)
    source = document["builds"][0]["properties"]["source"]
    source["streams"] = ["./in/*.ndjson"]
    for ids in ((), (), (1, 2), (), (1, 2, 3)):
        rows = "".join(f'{{"id": {n}, "day": "2026-01-{n:02}"}}\n' for n in ids)
        for number in range(files):
            put(f"in/{number}.ndjson", rows if number == 0 else "")
        held = [] if not Path(f"out/loans.{fmt}").exists() else _ids(fmt)
        assert load(document, work) == 0
        assert _ids(fmt) == (sorted({*held, *ids}))
    if fmt == "parquet":
        import duckdb

        columns = duckdb.sql("DESCRIBE SELECT * FROM 'out/loans.parquet'").fetchall()
        assert [row[:2] for row in columns] == [("id", "BIGINT"), ("day", "DATE")]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("folder", ["", "year=2026/"])
def test_a_full_refresh_from_a_json_source_without_a_record(
    work: Path, folder: str, version: str
) -> None:
    import duckdb

    document = _document(version, "parquet")
    source = document["builds"][0]["properties"]["source"]
    source.update(mode="full_refresh", streams=[f"./in/{'*/' * bool(folder)}a.ndjson"])
    for rows in ('{"id": 1, "day": "2026-01-01"}\n', ""):
        put(f"in/{folder}a.ndjson", rows)
        assert load(document, work) == 0
        columns = duckdb.sql("DESCRIBE SELECT * FROM 'out/loans.parquet'").fetchall()
        assert [row[:2] for row in columns][:2] == [("id", "BIGINT"), ("day", "DATE")]
        assert len(columns) == (3 if folder and rows else 2)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("position", [True, False])
def test_an_empty_file_that_an_earlier_version_left(
    work: Path, version: str, position: Optional[bool]
) -> None:
    """Forge 0.59.0 ended with an error there, and somebody can have taken the rows out."""
    document = _document(version, "json")
    if position:
        _source(1)
        assert load(document, work) == 0
    put("out/loans.json", "")
    _source(1, 2)
    assert load(document, work) == 0, records(work)
    assert _ids("json") == ([2] if position else [1, 2])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_with_late_rows_of_its_own(
    work: Path, caplog: pytest.LogCaptureFixture, fmt: str, version: str
) -> None:
    document = _document(version, fmt, "day")
    source = document["builds"][0]["properties"]["source"]
    source["watermark"] = {"strategy": "high_water_mark", "allowedLateness": "P1D"}
    _source()
    assert load(document, work) == 0 and _ids(fmt) == []
    assert not [m for m in caplog.messages if "late_arrival_split" in m]
    _source(1, 9, 10)
    assert load(document, work) == 0
    assert (_ids(fmt), _ids(fmt, "loans__late_events")) == ([9, 10], [1])


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_a_full_refresh_without_a_row_and_then_an_append(
    work: Path, fmt: str, version: str
) -> None:
    document = _document(version, fmt)
    source = document["builds"][0]["properties"]["source"]
    _source()
    source["mode"] = "full_refresh"
    assert load(document, work) == 0 and _ids(fmt) == []
    source["mode"] = "incremental_append"
    _source(1, 2)
    assert load(document, work) == 0 and _ids(fmt) == [1, 2]
