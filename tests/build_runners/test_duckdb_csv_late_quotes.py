# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A CSV file whose first text in quotes comes after the rows DuckDB samples. DuckDB takes it for
a file without quotes (duckdb/duckdb#17599), so a text with a comma ended the load and one with
quotes landed with all of them. The same for a CSV file the build wrote and reads back."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb._late_csv import csv_as_written  # noqa: E402

from .test_duckdb_csv_declared_types import contract, load, put  # noqa: E402

VERSIONS = ["0.7.7", "0.8.0-preview.1"]
#: One more than DuckDB samples.
MANY = 20_481
TEXTS = ["Bern, CH", 'say "hi"', "Bern\nCH", '"', " a ", ""]
COLUMNS = {"id": "bigint", "note": "string"}


def csv_read(con: Any, select: str) -> str:
    return csv_as_written(con, select, lambda sql: con.execute(f"DESCRIBE {sql}").fetchall())[0]


def csv_text(rows: List[List[Any]], header: bool = True) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerows([["id", "note"]] * header + rows)
    return out.getvalue()


def plain(count: int = MANY, first: int = 0) -> List[List[Any]]:
    return [[first + n, "a"] for n in range(count)]


def parquet(path: str = "out/loans.parquet") -> Dict[int, Optional[str]]:
    con = duckdb.connect()
    try:
        return dict(con.execute(f"SELECT id, note FROM read_parquet('{path}')").fetchall())
    finally:
        con.close()


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("text", TEXTS)
def test_a_text_in_quotes_lands_as_it_does_at_the_top(work: Path, version: str, text: str) -> None:
    for name, rows in (("late", plain() + [[90001, text]]), ("early", [[90001, text]] + plain(3))):
        put("loans.csv", csv_text(rows))
        assert load(contract(version, columns=COLUMNS), work) == 0, name
        landed = parquet()
        assert len(landed) == len(rows) and landed[90001] == (text or None), name


@pytest.mark.parametrize("version", VERSIONS)
def test_also_in_a_later_file_and_in_a_column_of_numbers(work: Path, version: str) -> None:
    put("in/a.csv", csv_text(plain(3)))
    put("in/b.csv", 'id,note\n"90001","Bern, CH"\n')
    assert load(contract(version, columns=COLUMNS, streams=["in/*.csv"]), work) == 0
    assert parquet() == {0: "a", 1: "a", 2: "a", 90001: "Bern, CH"}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("text", TEXTS)
def test_late_in_one_of_several_files(work: Path, caplog, version: str, text: str) -> None:
    put("in/a.csv", csv_text(plain(3)))
    put("in/b.csv", csv_text(plain(first=100) + [[90001, text]]))
    put("in/c.csv", csv_text(plain(3, first=50)))
    assert load(contract(version, columns=COLUMNS, streams=["in/*.csv"]), work) == 0
    landed = parquet()
    assert len(landed) == MANY + 7 and landed[90001] == (text or None)
    assert not [r for r in caplog.records if "not_checked" in r.getMessage()]


def test_several_files_are_read_as_they_were_where_nothing_is_gained(tmp_path: Path) -> None:
    con = duckdb.connect()
    select = f"SELECT * FROM read_csv_auto('{tmp_path.as_posix()}/*.csv')"
    first = csv_text(plain(3))
    texts = {
        "no quotes": csv_text(plain(3)),
        "seen": csv_text([[1, 'say "hi"'], [2, "Bern, CH"]]),
        "the other quotes": "id,note\n1,'Bern, CH'\n2,'a \"b\"'\n",
    }
    for text in texts.values():
        (tmp_path / "a.csv").write_text(first, encoding="utf-8")
        (tmp_path / "b.csv").write_text(text, encoding="utf-8")
        assert csv_read(con, select) == select


@pytest.mark.parametrize("version", VERSIONS)
def test_an_open_quote_lands_as_before(work: Path, version: str) -> None:
    """Read with the usual quote, the rest of the file would be one text, or no text at all."""
    for end in ("", '90003,d"\n'):
        put("loans.csv", csv_text(plain()) + '90001,"abc\n90002,b\n' + end)
        assert load(contract(version, columns=COLUMNS), work) == 0
        landed = parquet()
        assert landed[90001] == '"abc' and landed[90002] == "b"


@pytest.mark.parametrize("version", VERSIONS)
def test_the_contract_says_it_first(work: Path, version: str) -> None:
    put("loans.csv", csv_text(plain()) + '90001,"abc"\n')
    document = contract(version, columns=COLUMNS, options={"quote": ""})
    assert load(document, work) == 0
    assert parquet()[90001] == '"abc"'


@pytest.mark.parametrize(
    ("text", "changed"),
    [
        (csv_text(plain(3)), False),
        (csv_text(plain()), False),
        (csv_text(plain() + [[1, "Bern, CH"]]), True),
        (csv_text([[1, "Bern, CH"]] + plain()), False),  # seen: DuckDB knows the quote
        (csv_text(plain()) + '1,5" pipe\n', False),  # it reads the same
        (csv_text(plain()) + '1,"say \\"hi\\""\n', False),  # a backslash is no usual escape
        (csv_text([[1, "a"]]) + '2,"abc\n' + csv_text(plain(), header=False), False),
        (csv_text(plain() + [[1, "Bern, CH"]], header=False), True),
    ],
    ids=["short", "none", "late", "early", "inch", "backslash", "open at the top", "no header"],
)
def test_the_quote_is_named_only_where_the_file_reads_with_it(
    tmp_path: Path, text: str, changed: bool
) -> None:
    (tmp_path / "it's.csv").write_text(text, encoding="utf-8")
    path = (tmp_path / "it's.csv").as_posix().replace("'", "''")
    con = duckdb.connect()
    for select in (f"SELECT * FROM read_csv_auto('{path}')", f"SELECT * FROM read_csv('{path}')"):
        read = csv_read(con, select)
        assert (read != select) is changed
        assert csv_read(con, f"{select[:-1]}, all_varchar = true)") == (
            f"{read[:-1]}, all_varchar = true)"
        )


class TestWhatTheBuildReadsBack:
    def _document(self, version: str, sink: str, **source: Any) -> Dict[str, Any]:
        document = contract(version, columns=COLUMNS, streams=["in/loans.ndjson"])
        properties = document["builds"][0]["properties"]
        properties["source"].update(source)
        properties["sink"] = {"format": sink}
        document["exposes"][0]["binding"].update(
            format=sink, location={"path": f"./out/loans.{sink}"}
        )
        return document

    def _rows(self, sink: str) -> Dict[int, Any]:
        with open(f"out/loans.{sink}", encoding="utf-8", newline="") as file:
            rows = list(csv.DictReader(file) if sink == "csv" else map(json.loads, file))
        return {int(row["id"]): row["note"] for row in rows}

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("text", TEXTS[:3])
    def test_an_append_leaves_the_earlier_rows_alone(
        self, work: Path, version: str, text: str
    ) -> None:
        kept = {"mode": "incremental_append", "cursor_field": "id"}
        for month in (1, 2, 3):
            rows = plain(first=100_000 * month) + ([[190_001, text]] if month == 1 else [])
            lines = (json.dumps({"id": n, "note": note}) for n, note in rows)
            put("in/loans.ndjson", "\n".join(lines) + "\n")
            assert load(self._document(version, "csv", **kept), work) == 0
            landed = self._rows("csv")
            assert landed[190_001] == text and len(landed) == MANY * month + 1

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("sink", ["csv", "json"])
    @pytest.mark.parametrize("count", [1, MANY])
    def test_the_split_of_late_rows_changes_no_value(
        self, work: Path, version: str, sink: str, count: int
    ) -> None:
        """The file was read with guessed types and written again: ``10.50`` became ``10.5``."""
        texts = ["10.50", "00123", "1e3", "TRUE", "2026-01-31T10:00:00Z", 'say "hi"']
        rows = [{"id": n, "note": "a", "event_at": "2026-01-31T10:00:00"} for n in range(count)]
        rows += [{**rows[0], "id": 90_000 + n, "note": text} for n, text in enumerate(texts)]
        rows += [{**rows[0], "id": 99_999, "event_at": "2026-01-01T10:00:00"}]
        put("in/loans.ndjson", "".join(json.dumps(row) + "\n" for row in rows))
        late = {"watermark": {"strategy": "high_water_mark", "allowedLateness": "P7D"}}
        document = self._document(version, sink, **late)
        document["exposes"][0]["contract"]["schema"].append(
            {"name": "event_at", "type": "timestamp"}
        )
        assert load(document, work) == 0
        landed = self._rows(sink)
        assert 99_999 not in landed and len(landed) == count + len(texts)
        assert [landed[90_000 + n] for n in range(len(texts))] == texts
        assert Path(f"out/loans__late_events.{sink}").read_text("utf-8").count("99999") == 1
