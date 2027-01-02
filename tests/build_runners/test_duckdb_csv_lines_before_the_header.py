# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Lines before the header of a CSV file, such as the name of a report. DuckDB leaves them out, and
DuckDB 2.0 leaves as many out of a later file that has none: its header and its first rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest

duckdb = pytest.importorskip("duckdb")

from .test_duckdb_csv_declared_types import load, put, records  # noqa: E402
from .test_duckdb_late_values import (  # noqa: E402, F401
    BEFORE,
    DUCKDB_2,
    OUT,
    PREVIEW,
    VERSIONS,
    _document,
    _held,
    _ran,
    work,
)


def _files(*lines: int, rows: int = 3) -> List[int]:
    """One file for each number, with so many lines before its header, and the ids in them."""
    for number, before in enumerate(lines):
        text = "".join(f"report {line}\n" for line in range(before)) + "id,v\n"
        text += "".join(f"{10 * number + row},{row}\n" for row in range(rows))
        put(f"in/{number}.csv", text)
    return [10 * number + row for number in range(len(lines)) for row in range(rows)]


def _told(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [m for m in caplog.messages if m.startswith("duckdb.csv.lines_left_out")]


@pytest.mark.parametrize("columns", [{"id": "bigint"}, {"id": "bigint", "v": "string"}])
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
@pytest.mark.parametrize("lines", [(2, 0), (1, 0, 3), (3, 3), (4, 1, 0), (0, 2)])
def test_from_0_8_on_each_file_is_read_with_its_own(
    work: Path, caplog: pytest.LogCaptureFixture, lines: Any, mode: str, columns: Dict[str, str]
) -> None:
    ids = _files(*lines)
    assert _ran(_document(PREVIEW, "csv", columns, mode=mode), work) == 0
    types, held = _held()
    assert [row[0] for row in held] == ids and _told(caplog) == []
    assert types == {"id": "BIGINT", "v": "VARCHAR" if "v" in columns else "BIGINT"}


@pytest.mark.parametrize("lines", [(2, 0), (1, 0, 3), (4, 1, 0)])
def test_before_0_8_a_warning_names_the_file(
    work: Path, caplog: pytest.LogCaptureFixture, lines: Any
) -> None:
    ids = _files(*lines)
    assert _ran(_document(BEFORE, "csv"), work) == 0
    held = [row[0] for row in _held()[1]]
    if held == ids:
        assert _told(caplog) == [] and not DUCKDB_2
        return
    (line,) = _told(caplog)
    bare = f"{lines.index(0)}.csv'"
    assert bare in line and f"{lines[0]} line(s) at the start are left out" in line
    assert line.count(".csv'") == 1 and set(held) < set(ids)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("lines", [(0, 0), (2, 2), (2, 3)])
def test_nothing_is_said_where_no_row_is_lost(
    work: Path, caplog: pytest.LogCaptureFixture, lines: Any, version: str
) -> None:
    ids = _files(*lines)
    assert _ran(_document(version, "csv"), work) == 0
    assert [row[0] for row in _held()[1]] == ids and _told(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_lines_that_the_contract_names(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """They are left out of each file."""
    _files(2, 2)
    document = _document(version, "csv")
    reader = {"format": "csv", "options": {"skip": 2, "header": True}}
    document["builds"][0]["properties"]["source"]["reader"] = reader
    assert _ran(document, work) == 0 and _told(caplog) == []
    assert [row[0] for row in _held()[1]] == [0, 1, 2, 10, 11, 12]


def test_beside_what_comes_late_in_the_files(work: Path) -> None:
    """A fraction, a number with a nought, and a column of the later file."""
    put("in/a.csv", "report\n\nid,v,z\n1,5,7\n2,6,8\n")
    put("in/b.csv", "id,v,z,more\n3,3.7,007,x\n4,8,9,y\n")
    assert _ran(_document(PREVIEW, "csv"), work) == 0
    types, held = _held()
    assert types == {"id": "BIGINT", "v": "DOUBLE", "z": "VARCHAR", "more": "VARCHAR"}
    assert held == [
        (1, 5.0, "7", None),
        (2, 6.0, "8", None),
        (3, 3.7, "007", "x"),
        (4, 8.0, "9", "y"),
    ]


def test_a_second_load(work: Path) -> None:
    document = _document(PREVIEW, "csv", mode="incremental_append")
    ids = _files(2, 0)
    assert load(document, work) == 0
    put("in/2.csv", "id,v\n20,1\n")
    assert load(document, work) == 0 and [row[0] for row in _held()[1]] == [*ids, 20]


REPORT = "Report of loans\n\n"
LATER = {
    "a last line": f"{REPORT}id,code\n3,13\nTotal\n",
    "a line with a comma": "Loans, February\n\nid,code\n3,13\n",
    "as many fields": "Total,2\nBy,alice\nid,code\n3,13\n",
    "one column": f"{REPORT}id\n3\n4\n",
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("columns", [{"id": "bigint"}, {"id": "bigint", "code": "bigint"}])
@pytest.mark.parametrize("later", LATER)
def test_a_later_file_whose_header_duckdb_does_not_find(
    work: Path, later: str, columns: Dict[str, str], version: str
) -> None:
    """Its first lines and its header are no rows."""
    put("in/a.csv", f"{REPORT}id,code\n1,11\n2,12\n")
    put("in/b.csv", LATER[later])
    assert _ran(_document(version, "csv", columns), work) in (1, "drift") and not OUT.exists()


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", [{}, {"code": "date"}])
def test_dates_that_a_later_file_writes_otherwise(
    work: Path, declared: Dict[str, str], version: str
) -> None:
    put("in/a.csv", f"{REPORT}id,code\n1,13/01/2026\n2,14/01/2026\n")
    put("in/b.csv", f"{REPORT}id,code\n3,2026-01-15\n")
    assert _ran(_document(version, "csv", {"id": "bigint", **declared}), work) == 0
    types, held = _held()
    assert types["code"] == "DATE" and [row[1].day for row in held] == [13, 14, 15]


def test_a_file_that_cannot_be_read_with_its_own(work: Path) -> None:
    """Its dates would be texts. With as many lines in each file they are dates."""
    later = "id,code\n3,2026-01-15\n4,2026-01-16\n5,2026-01-17\n"
    put("in/a.csv", f"{REPORT}id,code\n1,13/01/2026\n2,14/01/2026\n")
    put("in/b.csv", later)
    code = _ran(_document(PREVIEW, "csv"), work)
    if DUCKDB_2:
        assert code == 1 and not OUT.exists()
        assert "file 'in/b.csv': 2 line(s) at the start are left out" in records(work)
        assert "Write as many lines in each file, as the later ones" in records(work)
        put("in/b.csv", REPORT + later)
        assert _ran(_document(PREVIEW, "csv"), work) == 0
    assert [row[1].day for row in _held()[1]] == [13, 14, 15, 16, 17]


@pytest.mark.parametrize("columns", [{"id": "bigint"}, {"n": "bigint"}])
def test_a_later_file_with_other_columns(work: Path, columns: Dict[str, str]) -> None:
    put("in/a.csv", f"{REPORT}id,code\n1,11\n2,12\n")
    put("in/b.csv", "x,y\n3,a\n4,b\n5,c\n")
    assert _ran(_document(PREVIEW, "csv", columns), work) == 1 and not OUT.exists()
