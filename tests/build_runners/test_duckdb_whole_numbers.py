# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whole numbers of both signs in a JSON file, and those of 2**63 and more. DuckDB has a type for them
that a Parquet file does not have, and wrote ``DOUBLE``: 9007199254740993 landed as 9007199254740992.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from .test_duckdb_csv_declared_types import contract, load, put, records  # noqa: E402
from .test_duckdb_late_values import (  # noqa: E402, F401
    BEFORE,
    DUCKDB_2,
    MANY,
    OUT,
    PREVIEW,
    VERSIONS,
    _clear,
    _document,
    _files,
    _held,
    _ran,
    _records,
    work,
)

LARGE, OVER = 2**53 + 1, 2**63
SHAPES: Dict[str, Callable[[int], Any]] = {
    "plain": lambda n: n,
    "a list": lambda n: [n, 1],
    "an object": lambda n: {"a": n, "b": "x"},
    "a list of objects": lambda n: [{"a": n}],
    "an object in an object": lambda n: {"a": {"b": [n]}},
}


def _rounded(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [m for m in caplog.messages if m.startswith("duckdb.whole_numbers.rounded")]


def _source(*values: Any) -> None:
    _records("in/a.ndjson", [{"id": n, "v": value} for n, value in enumerate(values)])


def _values() -> List[Any]:
    return [row[1] for row in _held()[1]]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("shape", SHAPES)
def test_both_signs(work: Path, caplog: pytest.LogCaptureFixture, shape: str, version: str) -> None:
    made = SHAPES[shape]
    _source(made(LARGE), made(-5))
    assert _ran(_document(version, "ndjson"), work) == 0
    said = _held()[0]["v"]
    if version == PREVIEW:
        assert "BIGINT" in said and "DOUBLE" not in said and "HUGEINT" not in said
        assert _values() == [made(LARGE), made(-5)] and _rounded(caplog) == []
        return
    assert "DOUBLE" in said and _values()[0] != made(LARGE)
    (line,) = _rounded(caplog)
    way_out = "bigint" if shape == "plain" else "json"
    assert f"column 'v', rows with another value: 1: declare it as {way_out}. DuckDB" in line


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("shape", SHAPES)
def test_small_numbers_land_without_a_word(
    work: Path, caplog: pytest.LogCaptureFixture, shape: str, version: str
) -> None:
    made = SHAPES[shape]
    _source(made(5), made(-1))
    assert _ran(_document(version, "ndjson"), work) == 0 and _rounded(caplog) == []
    assert ("BIGINT" if version == PREVIEW else "DOUBLE") in _held()[0]["v"]
    assert _values() == [made(5), made(-1)]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("files", ["one", "a pattern"])
def test_a_number_that_does_not_fit_stops_the_stream(work: Path, files: str, shape: str) -> None:
    made = SHAPES[shape]
    _source(made(-5), made(7), made(OVER))
    document = _document(PREVIEW, "ndjson")
    if files == "one":
        document["builds"][0]["properties"]["source"]["streams"] = ["./in/a.ndjson"]
    assert _ran(document, work) == 1 and not OUT.exists()
    said = " ".join(records(work).split())
    place = "./in/a.ndjson, data row 3" if files == "one" else "./in/*.ndjson"
    way_out = "decimal(38,0) or as string" if shape == "plain" else "json"
    assert f"a whole number that does not fit a BIGINT: {place}, column 'v'. Nothing of" in said
    assert f"Declare the column as {way_out}." in said and str(OVER) not in said


def test_every_record_is_judged_and_not_the_first_ones(work: Path) -> None:
    _source(*([5, -5] * (MANY // 2)), OVER)
    assert _ran(_document(PREVIEW, "ndjson"), work) == 1 and not OUT.exists()
    assert "a whole number that does not fit a BIGINT" in records(work)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("declared", "last", "held"),
    [
        ("bigint", LARGE, LARGE),
        ("decimal(38,0)", OVER, Decimal(OVER)),
        ("string", OVER, str(OVER)),
    ],
)
def test_the_way_out_of_the_messages(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    declared: str,
    last: int,
    held: Any,
    version: str,
) -> None:
    _source(-5, last)
    document = _document(version, "ndjson", {"id": "bigint", "v": declared})
    assert _ran(document, work) == 0 and _rounded(caplog) == [] and _values()[1] == held


@pytest.mark.parametrize("version", VERSIONS)
def test_the_way_out_for_an_object(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    _source({"a": -5}, {"a": OVER + 1})
    document = _document(version, "ndjson", {"id": "bigint", "v": "json"})
    assert _ran(document, work) == 0 and _rounded(caplog) == []
    assert _values()[1] == f'{{"a":{OVER + 1}}}'


@pytest.mark.parametrize("version", VERSIONS)
def test_the_way_out_beside_a_later_value_of_another_kind(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """A later fraction does not fit a bigint, and the two warnings say the same."""
    values = [LARGE, *[-1] * 38, 2.5]
    _files([{"id": n, "v": value} for n, value in enumerate(values)])
    code = _ran(_document(version, "ndjson"), work)
    said = "declare it as decimal(38,9) or as string"
    if version == PREVIEW:
        assert code == 1 and said in records(work)
    else:
        assert code == 0 and said in _rounded(caplog)[0]
        assert any("late_values.left_out" in m and said in m for m in caplog.messages)
    document = _document(version, "ndjson", {"id": "bigint", "v": "decimal(38,9)"})
    assert _ran(document, work) == 0
    assert [_values()[0], _values()[-1]] == [Decimal(LARGE), Decimal("2.5")]


def test_the_way_out_of_a_cursor(work: Path) -> None:
    """It cannot be a text."""
    _records("in/a.ndjson", [{"id": -5}, {"id": OVER}])
    for columns, code in (({"n": "string"}, 1), ({"id": "decimal(38,0)"}, 0)):
        document = _document(PREVIEW, "ndjson", columns, mode="incremental_append")
        assert _ran(document, work) == code
        if code:
            assert "Declare the column as decimal(38,0)." in records(work)
    assert _held()[1] == [(Decimal(-5),), (Decimal(OVER),)]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_row_that_a_check_puts_aside_needs_the_same_way_out(work: Path, version: str) -> None:
    _source(-5, OVER * 2 - 1)
    gate = {"rule": "range", "column": "v", "max": 100, "severity": "error"}
    code = _ran(_document(version, "ndjson", gate=gate), work)
    assert code == (1 if version == PREVIEW else 0)
    document = _document(version, "ndjson", {"id": "bigint", "v": "decimal(38,0)"}, gate=gate)
    assert _ran(document, work) == 0 and _values() == [Decimal(-5)]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("field", ["v", "o"])
def test_an_append_to_a_column_without_a_value(
    work: Path, caplog: pytest.LogCaptureFixture, field: str, version: str
) -> None:
    """DuckDB 1.5 has it as JSON in the file, which holds each digit, and a DOUBLE does not."""
    inside = (lambda value: {"a": value}) if field == "o" else (lambda value: value)
    document = _document(version, "ndjson", mode="incremental_append")
    _records("in/a.ndjson", [{"id": n, field: inside(None)} for n in (1, 2)])
    assert _ran(document, work) == 0
    _records("in/a.ndjson", [{"id": 3, field: inside(LARGE)}, {"id": 4, field: inside(-1)}])
    assert _ran(document, work) == 0
    rows = duckdb.sql(f"SELECT CAST(to_json({field}) AS VARCHAR) FROM '{OUT}' ORDER BY id")
    texts = [row[0] for row in rows.fetchall()]
    if not DUCKDB_2 or version == PREVIEW:
        assert str(LARGE) in texts[2] and _rounded(caplog) == []


@pytest.mark.parametrize(("part", "warned"), [("a", False), ("b", True)])
def test_an_append_to_an_object_with_a_part_as_json(
    work: Path, caplog: pytest.LogCaptureFixture, part: str, warned: bool
) -> None:
    """A part of two kinds is JSON in the file and keeps each digit, the other one is a number."""
    document = _document(BEFORE, "ndjson", mode="incremental_append")
    _records("in/a.ndjson", [{"id": 1, "o": {"a": 1, "b": 1}}, {"id": 2, "o": {"a": "x", "b": 2}}])
    assert _ran(document, work) == 0
    rows = [{"id": n, "o": {"a": 3, "b": 3, part: value}} for n, value in ((3, LARGE), (4, -1))]
    _records("in/a.ndjson", rows)
    assert _ran(document, work) == 0
    assert len(_rounded(caplog)) == int(warned)
    held = duckdb.sql(f"SELECT CAST(to_json(o) AS VARCHAR) FROM '{OUT}' WHERE id = 3").fetchall()
    assert (str(LARGE) in held[0][0]) != warned


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("beside", [str(LARGE), 0.9007199254740993, 2**53])
def test_digits_beside_an_empty_key(
    work: Path, caplog: pytest.LogCaptureFixture, beside: Any, version: str
) -> None:
    """A text, a fraction and a number that a ``DOUBLE`` holds do not change."""
    _source({"": -1, "ref": beside}, {"": 5, "ref": beside})
    assert _ran(_document(version, "ndjson"), work) == 0 and _rounded(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "made", [lambda n: {"": n}, lambda n: {"": n, "z": 1}, lambda n: [{"z": 1, "": n}]]
)
def test_an_object_with_an_empty_key(
    work: Path, caplog: pytest.LogCaptureFixture, made: Callable[[int], Any], version: str
) -> None:
    """DuckDB 1.5 has a type for it that no SQL names, and DuckDB 2.0 takes it for a map."""

    def held() -> List[Any]:
        rows = duckdb.sql(f"SELECT to_json(v) FROM '{OUT}' ORDER BY id").fetchall()
        return [json.loads(row[0]) for row in rows]

    _source(made(5), made(-1))
    assert _ran(_document(version, "ndjson"), work) == 0 and _rounded(caplog) == []
    assert held() == [made(5), made(-1)]
    _source(made(LARGE), made(-1))
    code = _ran(_document(version, "ndjson"), work)
    if version != PREVIEW:
        assert code == 0 and "declare it as json" in _rounded(caplog)[0]
    elif DUCKDB_2:
        assert code == 0 and held() == [made(LARGE), made(-1)]
    else:
        assert code == 1 and "can be another one as a DOUBLE" in records(work)
        assert "Declare the column as json." in records(work)
    document = _document(version, "ndjson", {"id": "bigint", "v": "json"})
    assert _ran(document, work) == 0
    assert [json.loads(value) for value in _values()] == [made(LARGE), made(-1)]


def test_the_way_out_under_evolve_all(work: Path, caplog: pytest.LogCaptureFixture) -> None:
    """It lands what it reads, also of a declared column, and only a contract before FLUID 0.8."""
    _source(-5, LARGE)
    columns = {"id": "bigint", "v": "bigint"}
    assert _ran(_document(BEFORE, "ndjson", columns, policy="evolve_all"), work) == 0
    (line,) = _rounded(caplog)
    assert "declare it as bigint. Set schemaPolicy to evolve_safe too" in line
    caplog.clear()
    assert _ran(_document(BEFORE, "ndjson", columns, policy="evolve_safe"), work) == 0
    assert _rounded(caplog) == [] and _values() == [-5, LARGE]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_a_file_that_holds_each_digit(
    work: Path, caplog: pytest.LogCaptureFixture, fmt: str, version: str
) -> None:
    _source(-5, LARGE, OVER + 1)
    assert _ran(_document(version, "ndjson", fmt=fmt), work) == 0 and _rounded(caplog) == []
    text = Path(f"out/loans.{fmt}").read_text()
    assert str(LARGE) in text and str(OVER + 1) in text


def test_an_append_to_a_table_of_whole_numbers(work: Path) -> None:
    """Whether the numbers of one load have both signs says nothing about the type of a column."""
    document = _document(PREVIEW, "ndjson", mode="incremental_append")
    _source(5, LARGE)
    assert load(document, work) == 0 and _held()[0]["v"] == "BIGINT"
    _source(5, LARGE, -7, LARGE + 2)
    assert load(document, work) == 0
    assert _held()[0]["v"] == "BIGINT" and _values() == [5, LARGE, -7, LARGE + 2]


@pytest.mark.parametrize("late", [7, LARGE])
def test_an_append_to_a_table_of_an_earlier_version(work: Path, late: int) -> None:
    """Its column is DOUBLE, and stays so: the append says what it would change."""
    _source(5, -1)
    assert load(_document(BEFORE, "ndjson", mode="incremental_append"), work) == 0
    assert _held()[0]["v"] == "DOUBLE"
    _source(5, -1, -3, late)
    code = _ran(_document(PREVIEW, "ndjson", mode="incremental_append"), work)
    assert _held()[0]["v"] == "DOUBLE"
    assert (code, _values()) == ((0, [5, -1, -3, 7]) if late == 7 else (1, [5, -1]))


def test_the_position_keeps_each_digit(work: Path) -> None:
    """As DOUBLE it was one less, and the next load took the last row once more."""
    document = _document(PREVIEW, "ndjson", mode="incremental_append", cursor="k")
    for keys in ((-3, LARGE), (-3, LARGE, LARGE + 1)):
        _records("in/a.ndjson", [{"id": n, "k": key} for n, key in enumerate(keys)])
        assert load(document, work) == 0
        assert [row[1] for row in _held()[1]] == list(keys)


def test_a_position_of_an_earlier_version(work: Path) -> None:
    def keys(*numbers: int) -> None:
        _records("in/a.ndjson", [{"id": n, "k": key} for n, key in enumerate(numbers)])

    keys(-3, 40)
    assert load(_document(BEFORE, "ndjson", mode="incremental_append", cursor="k"), work) == 0
    keys(-3, 40, 41)
    assert load(_document(PREVIEW, "ndjson", mode="incremental_append", cursor="k"), work) == 0
    assert [row[1] for row in _held()[1]] == [-3, 40, 41]


def test_a_masked_number_keeps_its_hash(work: Path, caplog: pytest.LogCaptureFixture) -> None:
    """It is the one of its text, which has each digit."""
    hashes = []
    for version, values in (
        (BEFORE, (LARGE, 6)),
        (BEFORE, (LARGE, -6)),
        (PREVIEW, (LARGE, -6)),
        (PREVIEW, (LARGE, OVER)),
    ):
        _source(*values)
        assert _ran(_document(version, "ndjson", mask=["v"]), work) == 0
        hashes.append(_values()[0])
    assert len(hashes[0]) == 64 and len(set(hashes)) == 1 and _rounded(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_the_name_of_a_folder_has_each_digit(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    _source(-5, LARGE, OVER)
    document = _document(version, "ndjson")
    location = {"path": "./out/loans", "database": "sales", "table": "loans", "partitionBy": ["v"]}
    document["exposes"][0]["binding"].update(platform="aws", location=location)
    assert _ran(document, work) == 0 and _rounded(caplog) == []
    folders = {path.parent.name for path in Path("out/loans").rglob("*.parquet")}
    assert folders == {"v=-5", f"v={LARGE}", f"v={OVER}"}


def test_each_stream_is_told(work: Path, caplog: pytest.LogCaptureFixture) -> None:
    _source(-5, LARGE)
    document = contract(BEFORE, columns={"id": "bigint"}, streams=["s1", "s2"])
    source = document["builds"][0]["properties"]["source"]
    source.update(connection={"uri": "./in/a.ndjson"})
    document["exposes"][0]["binding"]["location"]["path"] = "./out/"
    assert _ran(document, work) == 0
    assert [line.split(" ")[1] for line in _rounded(caplog)] == ["stream=s1", "stream=s2"]


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 reads such a column as DOUBLE")
@pytest.mark.parametrize("version", VERSIONS)
def test_a_csv_file(work: Path, caplog: pytest.LogCaptureFixture, version: str) -> None:
    put("in/a.csv", f"id,v\n1,5\n2,{OVER + 1}\n")
    code = _ran(_document(version, "csv"), work)
    if version == PREVIEW:
        assert code == 1 and "a whole number that does not fit a BIGINT" in records(work)
    else:
        (line,) = _rounded(caplog)
        assert code == 0 and "declare it as decimal(38,0) or as string" in line
    _clear()
    put("in/a.csv", f"id,v\n1,5\n2,{OVER + 1}\n")
    columns = {"id": "bigint", "v": "decimal(38,0)"}
    assert _ran(_document(version, "csv", columns), work) == 0
    assert _values() == [Decimal(5), Decimal(OVER + 1)]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_new_column_of_two_parquet_files(work: Path, version: str) -> None:
    """Without a sign in one file, and with one in the next."""
    Path("in").mkdir()
    columns = {
        "a": "1::BIGINT AS id",
        "b": "2::BIGINT AS id, 5::UBIGINT AS v",
        "c": "3::BIGINT AS id, -5::BIGINT AS v",
    }
    for name, listed in columns.items():
        duckdb.connect().execute(f"COPY (SELECT {listed}) TO 'in/{name}.parquet' (FORMAT parquet)")
    assert _ran(_document(version, "parquet"), work) == 0
    assert _held()[0]["v"] == ("BIGINT" if version == PREVIEW else "DOUBLE")
    assert _values() == [None, 5, -5]
