# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A CSV file without a byte has no column either. It is a file without rows: DuckDB, which is given
the types of the declared columns, ended at it, and an incremental load at the column of its
position."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb._late_csv import files_with_a_byte, is_on  # noqa: E402

from .test_duckdb_csv_declared_types import load, put, records  # noqa: E402
from .test_duckdb_late_values import (  # noqa: E402, F401
    MANY,
    OUT,
    PREVIEW,
    VERSIONS,
    _clear,
    _document,
    _held,
    _ran,
    work,
)

COLUMNS = {"id": "bigint", "v": "string"}
FORMATS = ["parquet", "csv", "json"]


def _source(*texts: str) -> None:
    for number, text in enumerate(texts):
        put(f"in/{number:02}.csv", text)


def _rows(*ids: int) -> str:
    return "id,v\n" + "".join(f"{n},{n:03}\n" for n in ids)


def _ids(fmt: str) -> List[int]:
    path = f"out/loans.{fmt}"
    if fmt == "json" and not Path(path).read_text():
        return []
    read = {"json": "read_json_auto", "csv": "read_csv_auto", "parquet": "read_parquet"}[fmt]
    return sorted(row[0] for row in duckdb.sql(f"SELECT id FROM {read}('{path}')").fetchall())


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("columns", [COLUMNS, {"id": "bigint"}, None])
@pytest.mark.parametrize("place", [0, 1, 2])
def test_one_of_several_files(
    work: Path, place: int, columns: Dict[str, str], version: str
) -> None:
    texts = [_rows(1, 2), _rows(3)]
    texts.insert(place, "")
    _source(*texts)
    document = _document(version, "csv", columns)
    if columns is None:
        del document["exposes"][0]["contract"]["schema"]
    assert _ran(document, work) == 0, records(work)
    types, held = _held()
    assert list(types) == ["id", "v"] and [row[0] for row in held] == [1, 2, 3]
    assert [row[1] for row in held] == ["001", "002", "003"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("files", [1, 2])
def test_a_source_without_a_byte(work: Path, files: int, fmt: str, version: str) -> None:
    document = _document(version, "csv", COLUMNS, mode="incremental_append", fmt=fmt)
    held: List[int] = []
    for ids in ((), (), (1, 2), (), (1, 2, 3)):
        _source(*[_rows(*ids) if ids else "", ""][:files])
        assert load(document, work) == 0, records(work)
        held = sorted({*held, *ids})
        assert _ids(fmt) == held


@pytest.mark.parametrize("version", VERSIONS)
def test_a_full_refresh_from_it(work: Path, version: str) -> None:
    for text in (_rows(1), ""):
        _source(text)
        assert load(_document(version, "csv", COLUMNS), work) == 0
        assert _held()[0] == {"id": "BIGINT", "v": "VARCHAR"}
    assert _held()[1] == []


@pytest.mark.parametrize("version", VERSIONS)
def test_a_late_fraction_beside_it(work: Path, version: str) -> None:
    rows = "".join(f"{n},5\n" for n in range(MANY))
    _source(f"id,v\n{rows}{MANY},3.7\n", "")
    assert _ran(_document(version, "csv"), work) == 0
    assert _held()[0]["v"] == "DOUBLE" and _held()[1][-1] == (MANY, 3.7)


@pytest.mark.parametrize("version", VERSIONS)
def test_in_the_folders_of_a_partition(work: Path, version: str) -> None:
    put("in/year=2025/a.csv", "")
    put("in/year=2026/a.csv", _rows(1))
    put("in/year=2027/a.csv", _rows(2))
    document = _document(version, "csv", {**COLUMNS, "year": "string"})
    document["builds"][0]["properties"]["source"]["streams"] = ["./in/*/a.csv"]
    assert _ran(document, work) == 0, records(work)
    assert _held()[1] == [(1, "001", "2026"), (2, "002", "2027")]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
@pytest.mark.parametrize(
    ("names", "stream"),
    [
        (["a1", "a[1]", "e"], "./in/*.csv"),
        (["a*", "ab", "e"], "./in/*.csv"),
        (["a?", "ab", "a0"], "./in/*.csv"),
        (["d1/x", "d[1]/x", "e/x"], "./in/*/*.csv"),
    ],
)
def test_a_name_that_is_a_pattern_for_another_one(
    work: Path, names: List[str], stream: str, mode: str, version: str
) -> None:
    """Each file is read once: the last one of ``names`` is the empty one."""
    for number, name in enumerate(names):
        put(f"in/{name}.csv", _rows(number) if number < 2 else "")
    document = _document(version, "csv", COLUMNS, mode=mode)
    document["builds"][0]["properties"]["source"]["streams"] = [stream]
    assert _ran(document, work) == 0, records(work)
    assert _held()[1] == [(0, "000"), (1, "001")]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("options", [None, {"files_to_sniff": -1}])
def test_an_empty_file_after_the_tenth(
    work: Path, caplog: pytest.LogCaptureFixture, options: Any, version: str
) -> None:
    """Also where each file is read by name, as the first one has a line before its header."""
    for number in range(12):
        text = (
            "" if number == 11 else "Report\n" * (number != 10) + _rows(2 * number, 2 * number + 1)
        )
        put(f"in/{number:02}.csv", text)
    document = _document(version, "csv", COLUMNS)
    if options:
        reader = {"format": "csv", "options": options}
        document["builds"][0]["properties"]["source"]["reader"] = reader
    assert _ran(document, work) == 0, records(work)
    types, held = _held()
    assert list(types) == ["id", "v"] and len(held) in (
        (22,) if version == PREVIEW else (20, 21, 22)
    )
    told = [m for m in caplog.messages if "lines_left_out" in m]
    assert all("10.csv" in line and "11.csv" not in line for line in told)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("columns", [None, COLUMNS, {**COLUMNS, "day": "string"}])
def test_the_type_of_a_folder_column_stays(work: Path, columns: Any, version: str) -> None:
    """Each folder counts for it, also that of a file which is not read."""
    put("in/year=2025/day=2026-1-1/a.csv", _rows(1))
    put("in/year=2026/day=2026-1-2/a.csv", _rows(2))
    put("in/year=unknown/day=x/b.csv", "")
    document = _document(version, "csv", columns or COLUMNS)
    if columns is None:
        del document["exposes"][0]["contract"]["schema"]
    document["builds"][0]["properties"]["source"]["streams"] = ["./in/*/*/*.csv"]
    assert _ran(document, work) == 0, records(work)
    types, held = _held()
    assert types["year"] == types["day"] == "VARCHAR"
    last = dict(zip(types, held[-1], strict=True))
    assert (last["year"], last["day"]) == ("2026", "2026-1-2")


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("columns", [COLUMNS, {**COLUMNS, "year": "string"}])
def test_an_empty_file_outside_of_the_folders(
    work: Path, caplog: pytest.LogCaptureFixture, columns: Dict[str, str], version: str
) -> None:
    """It is no file that lacks the column of the others."""
    put("in/year=2026/a.csv", _rows(1))
    put("in/x/e.csv", "")
    document = _document(version, "csv", columns)
    document["builds"][0]["properties"]["source"]["streams"] = ["./in/*/*.csv"]
    assert _ran(document, work) == 0, records(work)
    year = "2026" if "year" in columns else 2026
    assert _held()[1] == [(1, "001", year)]
    assert not [message for message in caplog.messages if "not_checked" in message]


@pytest.mark.parametrize(
    ("files", "named"),
    [
        ({"a": "x", "b": "", "c": "x"}, "['a.csv', 'c.csv']"),
        ({"a": "x", "b": ""}, "'a.csv'"),
        ({"a'[1]": "x", "b": "", "c": ""}, "'a''[[]1].csv'"),
        ({"a*": "x", "ab": "", "a?": "x"}, "['a[*].csv', 'a[?].csv']"),
        ({"a": "x", "b": "x"}, "'*.csv'"),
        ({"a": "", "b": ""}, None),
        ({}, "'*.csv'"),
        ({f"{n:02}": "" if n == 11 else "x" for n in range(12)}, "'*.csv'"),
    ],
    ids=["two", "one", "odd", "patterns", "no empty one", "all", "no file", "after the tenth"],
)
def test_the_files_that_are_read(work: Path, files: Dict[str, str], named: Any) -> None:
    for name, text in files.items():
        put(f"{name}.csv", text)
    options = ", delim=',', note=')]', types={'v': 'VARCHAR'})"
    select = files_with_a_byte(duckdb.connect(), f"SELECT * FROM read_csv_auto('*.csv'{options}")
    if named is None:
        assert select is None
    else:
        plain = select.replace("./", "")
        assert plain == f"SELECT * FROM read_csv_auto({named}{options}"


def test_the_options_of_a_read_of_files_with_quotes_in_their_names() -> None:
    """A pattern that can take a quote in two ways would try every way, and each quote more would
    double the time."""
    files = ", ".join(["'a''b.csv'", "'c, ''d''.csv'", "'e.csv'"])
    select = f"SELECT * FROM read_csv_auto([{files}], union_by_name=true)"
    assert is_on(select, "union_by_name") and not is_on(select, "skip")
    assert not is_on("SELECT * FROM read_csv(['a" + "''" * 200 + "b'", "skip")
