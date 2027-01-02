# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A library sends one file a month, and from some month on with the postal code of a branch. The
column is not in the first file, from which DuckDB takes them."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import SchemaDriftError  # noqa: E402

from .test_duckdb_csv_declared_types import contract, landed, load  # noqa: E402

BEFORE, PREVIEW = "0.7.7", "0.8.0-preview.1"
VERSIONS = [BEFORE, PREVIEW]
FORMATS = ["csv", "parquet"]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    (tmp_path / "in").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def month(number: int, fmt: str, columns: str) -> None:
    how = "FORMAT parquet" if fmt == "parquet" else "HEADER"
    duckdb.connect().execute(
        f"COPY (SELECT {number}::BIGINT AS id, {columns}) TO 'in/m{number:02d}.{fmt}' ({how})"
    )


def library(
    version: str, fmt: str, zip_type: Optional[str] = None, **kwargs: Any
) -> Dict[str, Any]:
    columns = {"id": "bigint", "town": "string", **({"zip": zip_type} if zip_type else {})}
    document = contract(version, columns=columns, streams=[f"in/*.{fmt}"], **kwargs)
    document["builds"][0]["properties"]["source"]["reader"] = {"format": fmt}
    return document


@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_the_column_lands_from_the_month_it_comes_in(work, fmt, version, mode):
    """Before FLUID 0.8 an incremental load adds a column that the contract declares."""
    document = library(version, fmt, mode=mode)
    if (mode, version) == ("incremental_append", "0.7.7"):
        kind = "bigint" if fmt == "csv" else "integer"
        document["exposes"][0]["contract"]["schema"].append({"name": "zip", "type": kind})
    for number in (1, 2, 3):
        month(number, fmt, "'Bern' AS town")
    assert load(document, work) == 0
    assert list(landed()[0]) == ["id", "town"]
    month(4, fmt, "7000 AS zip, 'Chur' AS town")
    month(5, fmt, "'Sion' AS town")
    assert load(document, work) == 0
    types, rows = landed()
    assert list(types) == ["id", "town", "zip"] and types["town"] == "VARCHAR"
    assert rows == [
        ("1", "Bern", None),
        ("2", "Bern", None),
        ("3", "Bern", None),
        ("4", "Chur", "7000"),
        ("5", "Sion", None),
    ]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_a_json_output_goes_on_without_a_column_that_is_not_declared(work, caplog, fmt, version):
    """An append to it takes declared columns only: the new one would stop this run or the next.
    From FLUID 0.8 on it stops the run that brings it."""
    document = library(version, fmt, mode="incremental_append")
    document["builds"][0]["properties"]["sink"] = {"format": "json"}
    document["exposes"][0]["binding"].update(format="json", location={"path": "./out/loans.json"})
    for number, columns in (
        (1, "'Bern' AS town"),
        (2, "'Chur' AS town, 7000 AS zip"),
        (3, "'Sion' AS town"),
    ):
        month(number, fmt, columns)
        code = load(document, work)
        assert code == (1 if version == PREVIEW and number > 1 else 0)
    lines = Path("out/loans.json").read_text(encoding="utf-8").splitlines()
    if version == PREVIEW:
        assert lines == ['{"id":1,"town":"Bern"}']
        return
    assert lines == [
        f'{{"id":{number},"town":"{town}"}}'
        for number, town in ((1, "Bern"), (2, "Chur"), (3, "Sion"))
    ]
    told = [r.getMessage() for r in caplog.records if "duckdb.late_values." in r.getMessage()]
    assert told and all("column 'zip' (a JSON file that is added to takes" in line for line in told)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_an_append_leaves_the_type_of_a_column_that_the_table_has(work, caplog, fmt, version):
    document = library(version, fmt, mode="incremental_append")
    month(1, fmt, "'Bern' AS town, 3000 AS zip")
    assert load(document, work) == 0
    kind = landed()[0]["zip"]
    for number, zip_code in ((2, None), (3, "'CH-7000'"), (4, None)):
        if number == 2:
            Path(f"in/m01.{fmt}").unlink()
        month(number, fmt, "'Chur' AS town" + (f", {zip_code} AS zip" if zip_code else ""))
    code = load(document, work)
    types, rows = landed()
    assert types["zip"] == kind
    if version == PREVIEW:
        assert code == 1 and [row[2] for row in rows] == ["3000"]
        return
    assert code == 0 and [row[2] for row in rows] == ["3000", None, None, None]
    (line,) = [r.getMessage() for r in caplog.records if "duckdb.late_values." in r.getMessage()]
    assert "column 'zip' (it does not fit the table" in line and "7000" not in line


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", FORMATS)
def test_strict_stops_for_it_from_08_on(work, caplog, fmt, version):
    """An earlier contract landed without it, and lands, with a warning."""
    document = library(version, fmt, policy="strict")
    month(1, fmt, "'Bern' AS town")
    assert load(document, work) == 0
    before = landed()
    month(2, fmt, "'Chur' AS town, 7000 AS zip")
    if version == PREVIEW:
        with pytest.raises(SchemaDriftError):
            load(document, work)
        assert landed() == before
        return
    assert load(document, work) == 0
    types, rows = landed()
    assert types == before[0] and len(rows) == len(before[1]) + 1
    (line,) = [r.getMessage() for r in caplog.records if "duckdb.late_values." in r.getMessage()]
    assert "column 'zip' (the schemaPolicy of the contract refuses" in line


@pytest.mark.parametrize("version", VERSIONS)
def test_a_declared_column_of_a_later_file_has_its_declared_type(work, version):
    """Its first value is a number for DuckDB, and 0700 is none."""
    document = library(version, "csv", "string")
    month(1, "csv", "'Bern' AS town")
    month(2, "csv", "'Chur' AS town, '0700' AS zip")
    month(3, "csv", "'Genf' AS town, '1200' AS zip")
    assert load(document, work) == 0
    types, rows = landed()
    assert types["zip"] == "VARCHAR"
    assert [row[2] for row in rows] == [None, "0700", "1200"]


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_month_that_has_a_column_less_stops_as_before(work, capsys, fmt):
    document = library("0.7.7", fmt)
    month(1, fmt, "'Bern' AS town")
    month(2, fmt, "7000 AS zip")
    assert load(document, work) == 1
    assert not Path("out/loans.parquet").exists()
