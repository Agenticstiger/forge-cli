# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A CSV file, a JSON file and an SQLite table of a parcel service, read with the types the
contract declares. From FLUID 0.8 on every declared column; before it, only a column the schema
gate refuses today, so what landed before lands the same."""

from __future__ import annotations

import json
import logging
import random
import re
import sqlite3
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import SchemaDriftError  # noqa: E402
from fluid_build.build_runners.duckdb import _declared_types, _late_read  # noqa: E402
from fluid_build.providers._duckdb_sandbox import duckdb_version  # noqa: E402

from .test_duckdb_csv_declared_types import (  # noqa: E402
    contract,
    landed,
    load,
    put,
    records,
)

VERSIONS = ["0.7.6", "0.7.7", "0.8.0-preview.1"]
BEFORE = VERSIONS[:2]
KINDS = ["csv", "json", "sqlite"]
UUID = "550e8400-e29b-41d4-a716-446655440000"
DUCKDB_2 = duckdb_version(duckdb) >= (2, 0, 0)
#: The type of a JSON field without any value: DuckDB 2.0's and 1.5's.
NO_TYPE = ['"NULL"', "JSON"]


def extension(name: str) -> None:
    probe = duckdb.connect()
    try:
        probe.execute("SET autoinstall_known_extensions=false")
        probe.execute(f"LOAD {name}")
    except duckdb.Error:
        pytest.skip(f"DuckDB's {name} extension is not installed here")
    finally:
        probe.close()


def table(path: str, ddl: str, rows: List[Tuple[Any, ...]]) -> None:
    Path(path).unlink(missing_ok=True)
    db = sqlite3.connect(path)
    with db:
        db.execute(f"CREATE TABLE parcels ({ddl})")
        db.executemany(f"INSERT INTO parcels VALUES ({', '.join('?' * len(rows[0]))})", rows)
    db.close()


def sqlite_contract(version: str, columns: Dict[str, str], **kwargs: Any) -> Dict[str, Any]:
    extension("sqlite")
    document = contract(version, columns=columns, streams=["parcels"], **kwargs)
    source = document["builds"][0]["properties"]["source"]
    source["kind"] = "sqlite"
    source["connection"] = {"uri": "./parcels.db"}
    return document


def parcels(
    kind: str,
    version: str,
    columns: Dict[str, str],
    cells: List[Dict[str, Any]],
    *,
    ddl: str = "",
    **kwargs: Any,
) -> Dict[str, Any]:
    """The source of ``kind`` holding ``cells``, and the contract that loads it. A cell of a
    CSV file is written as it is; a number in JSON is written as its text says."""
    names = list(cells[0])
    if kind == "sqlite":
        table("parcels.db", ddl, [tuple(row[n] for n in names) for row in cells])
        return sqlite_contract(version, columns, **kwargs)
    if kind == "csv":

        def cell(value: Any) -> str:
            text = "" if value is None else str(value)
            return '"' + text.replace('"', '""') + '"' if set('",') & set(text) else text

        lines = [",".join(cell(row[n]) for n in names) for row in cells]
        put("parcels.csv", "\n".join([",".join(names), *lines]) + "\n")
        return contract(version, columns=columns, streams=["./parcels.csv"], **kwargs)
    put("parcels.ndjson", "".join(json.dumps(row) + "\n" for row in cells))
    return contract(version, columns=columns, streams=["./parcels.ndjson"], **kwargs)


def said(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, where: Path) -> str:
    out = capsys.readouterr()
    return " ".join((out.out + out.err + caplog.text + records(where)).split())


def lines(caplog: pytest.LogCaptureFixture, what: str) -> List[str]:
    return [r.getMessage() for r in caplog.records if what in r.getMessage()]


def _nulls(name: str, count: int, first: int = 0) -> str:
    """``count`` records with an ``id``, and ``name`` null in each of them."""
    return "".join(f'{{"id": {n}, "{name}": null}}\n' for n in range(first, first + count))


def nothing_landed(where: Path) -> bool:
    return not (where / "out" / "loans.parquet").exists()


#: name -> (declared, policy, CSV text, JSON value, (SQLite type, value), landed type, value)
STOPPED_BEFORE: Dict[str, Tuple[Any, ...]] = {
    "decimal": ("decimal(12,2)", None, "10.50", 10.5, ("REAL", 10.5), "DECIMAL(12,2)", "10.50"),
    "whole_double": ("double", None, "10", 10, ("INTEGER", 10), "DOUBLE", "10.0"),
    "strict_integer": ("integer", "strict", "7", 7, ("INTEGER", 7), "INTEGER", "7"),
    "int64": ("int64", None, "7", 7, ("INTEGER", 7), "BIGINT", "7"),
    "float64": ("float64", None, "1.5", 1.5, ("REAL", 1.5), "DOUBLE", "1.5"),
    "number_as_text": ("string", None, "1067", 1067, ("INTEGER", 1067), "VARCHAR", "1067"),
    "uuid": ("uuid", None, UUID, UUID, ("TEXT", UUID), "UUID", UUID),
    "json": ("json", None, '{"a":1}', {"a": 1}, ("TEXT", '{"a":1}'), "JSON", '{"a":1}'),
    "json_of_a_word": ("json", None, '"abc"', "abc", ("TEXT", '"abc"'), "JSON", '"abc"'),
}


class TestWhatStoppedNowLandsAsDeclared:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    @pytest.mark.parametrize("case", sorted(STOPPED_BEFORE))
    def test_the_column_has_the_declared_type(
        self, work: Path, case: str, kind: str, version: str
    ) -> None:
        declared, policy, text, value, (sql, stored), duck, shown = STOPPED_BEFORE[case]
        cells = {"csv": text, "json": value, "sqlite": stored}
        document = parcels(
            kind,
            version,
            {"id": "integer", "v": declared},
            [{"id": 1, "v": cells[kind]}],
            ddl=f"id INTEGER, v {sql}",
            policy=policy,
        )
        assert load(document, work) == 0
        types, rows = landed()
        assert (types["v"], rows[0][1]) == (duck, shown)

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_decimal_with_no_precision_lands_as_before(
        self, work: Path, kind: str, version: str
    ) -> None:
        document = parcels(
            kind,
            version,
            {"id": "integer", "v": "numeric"},
            [{"id": 1, "v": 1.5}],
            ddl="id INTEGER, v REAL",
        )
        assert load(document, work) == 0
        assert landed()[0]["v"] == "DOUBLE"


class TestBeforeFluid08OnlyTheRefusedColumnChanges:
    @pytest.mark.parametrize("version", BEFORE)
    @pytest.mark.parametrize("kind", KINDS)
    def test_the_others_keep_their_guess(self, work: Path, kind: str, version: str) -> None:
        """``id`` and ``weight`` pass the gate as guessed (BIGINT for ``integer``)."""
        document = parcels(
            kind,
            version,
            {"id": "integer", "weight": "double", "price": "decimal(8,2)"},
            [{"id": 1, "weight": 1.5, "price": 2.5}],
            ddl="id INTEGER, weight REAL, price REAL",
        )
        assert load(document, work) == 0
        assert landed()[0] == {"id": "BIGINT", "weight": "DOUBLE", "price": "DECIMAL(8,2)"}

    @pytest.mark.parametrize("kind", KINDS)
    def test_a_contract_that_lands_reads_as_the_source_says(self, work: Path, kind: str) -> None:
        document = parcels(
            kind,
            "0.7.7",
            {"id": "integer", "weight": "float"},
            [{"id": 1, "weight": 1.5}],
            ddl="id INTEGER, weight REAL",
        )
        assert load(document, work) == 0
        assert landed()[0] == {"id": "BIGINT", "weight": "DOUBLE"}

    @pytest.mark.parametrize("sql", ["DATE", "TIMESTAMP"])
    def test_a_date_of_a_table_is_not_spelled_anew(self, work: Path, sql: str) -> None:
        """The scanner gives a DATE column its own spelling, so its text is not the table's."""
        document = parcels(
            "sqlite",
            "0.7.7",
            {"id": "integer", "sent_on": "string"},
            [{"id": 1, "sent_on": "2003-01-14"}],
            ddl=f"id INTEGER, sent_on {sql}",
        )
        with pytest.raises(SchemaDriftError):
            load(document, work)
        assert nothing_landed(work)

    def test_a_second_stream_of_a_run_that_passes_is_left_alone(self, work: Path) -> None:
        """The gate looks at the first stream: a run it passes reads every stream as before."""
        columns = {"id": "integer", "v": "integer"}
        document = contract("0.7.7", columns=columns, streams=["one.csv", "two.csv"])
        put("one.csv", "id,v\n1,1\n")
        put("two.csv", "id,v\n2,2.5\n")
        assert load(document, work) == 0
        assert sorted(landed(str(p))[0]["v"] for p in work.glob("out/*.parquet")) == [
            "BIGINT",
            "DOUBLE",
        ]

    def test_a_masked_column_is_masked_as_before(self, work: Path) -> None:
        document = contract("0.7.7", columns={"id": "integer", "zip": "string", "v": "int64"})
        rule = {"column": "zip", "strategy": "mask", "params": {"keepLast": 2}}
        document["exposes"][0]["policy"] = {"privacy": {"masking": [rule]}}
        put("loans.csv", "id,zip,v\n1,80331,1\n")
        assert load(document, work) == 0
        assert landed()[1][0][1] == "***31"


class TestAValueTheTypeWouldChangeStops:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_fraction_for_a_whole_number(
        self, work: Path, capsys, caplog, kind: str, version: str
    ) -> None:
        document = parcels(
            kind,
            version,
            {"id": "integer", "v": "integer"},
            [{"id": 1, "v": 1}, {"id": 2, "v": 31.4159}],
            ddl="id INTEGER, v REAL",
            policy="strict",
        )
        assert load(document, work) == 1
        assert nothing_landed(work)
        text = said(capsys, caplog, work)
        assert "column 'v', declared integer" in text and "31.4159" not in text

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_column_called_n(self, work: Path, capsys, caplog, kind: str, version: str) -> None:
        """The row was counted under that name, and the message was DuckDB's own."""
        document = parcels(
            kind,
            version,
            {"id": "integer", "n": "integer"},
            [{"id": 1, "n": 1}, {"id": 2, "n": 31.4159}],
            ddl="id INTEGER, n REAL",
            policy="strict",
        )
        assert load(document, work) == 1
        text = said(capsys, caplog, work)
        assert "row 2, column 'n', declared integer" in text and "31.4159" not in text

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_number_too_big(self, work: Path, capsys, caplog, kind: str, version: str) -> None:
        document = parcels(
            kind,
            version,
            {"id": "integer", "v": "integer"},
            [{"id": 1, "v": 99999999999}],
            ddl="id INTEGER, v INTEGER",
            policy="strict",
        )
        assert load(document, work) == 1
        assert nothing_landed(work)
        text = said(capsys, caplog, work)
        assert "'v'" in text and "99999999999" not in text

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_word_for_a_number(self, work: Path, capsys, caplog, kind: str, version: str) -> None:
        document = parcels(
            kind,
            version,
            {"id": "integer", "v": "integer"},
            [{"id": 1, "v": "Ada Lovelace"}],
            ddl="id INTEGER, v TEXT",
        )
        try:
            assert load(document, work) == 1
        except SchemaDriftError:
            pass
        assert nothing_landed(work)
        assert "Lovelace" not in said(capsys, caplog, work)

    @pytest.mark.parametrize("version", VERSIONS)
    def test_a_number_that_is_neither_yes_nor_no(self, work: Path, version: str) -> None:
        for kind in ("json", "sqlite"):
            document = parcels(
                kind,
                version,
                {"id": "integer", "v": "boolean"},
                [{"id": 1, "v": 2}],
                ddl="id INTEGER, v INTEGER",
            )
            assert load(document, work) == 1
            assert nothing_landed(work)

    @pytest.mark.parametrize("version", VERSIONS)
    def test_text_that_is_no_json(self, work: Path, version: str) -> None:
        document = parcels(
            "csv", version, {"id": "integer", "v": "json"}, [{"id": 1, "v": "not json"}]
        )
        assert load(document, work) == 1
        assert nothing_landed(work)


class TestJsonFiles:
    @pytest.mark.parametrize("name", ["parcels.ndjson", "parcels.json", "parcels.ndjson.gz"])
    def test_missing_keys_nested_values_and_dates_are_kept(self, work: Path, name: str) -> None:
        rows = [
            {"id": 1, "v": 10.5, "tags": ["a"], "at": {"depot": "north"}, "due": "2026-01-02"},
            {"id": 2},
        ]
        if name.endswith(".json"):
            put(name, json.dumps(rows))
        elif name.endswith(".gz"):
            import gzip

            with gzip.open(name, "wt", encoding="utf-8") as handle:
                handle.write("".join(json.dumps(r) + "\n" for r in rows))
        else:
            put(name, "".join(json.dumps(r) + "\n" for r in rows))
        columns = {"id": "integer", "v": "decimal(12,2)", "due": "date"}
        document = contract("0.8.0-preview.1", columns=columns, streams=[name])
        assert load(document, work) == 0
        types, landed_rows = landed()
        con = duckdb.connect()
        guess = con.execute(f"DESCRIBE SELECT * FROM read_json_auto('{name}')").fetchall()
        con.close()
        assert types == {
            **{r[0]: r[1] for r in guess},
            "id": "INTEGER",
            "v": "DECIMAL(12,2)",
            "due": "DATE",
        }
        assert landed_rows[0][:2] == ("1", "10.50") and landed_rows[1][1:] == (None,) * 4

    @pytest.mark.parametrize("version", VERSIONS)
    def test_a_number_too_long_for_the_reader_stops(
        self, work: Path, capsys, caplog, version: str
    ) -> None:
        put("parcels.ndjson", '{"id": 1, "v": 12345678901234567.89}\n')
        columns = {"id": "integer", "v": "decimal(38,2)"}
        document = contract(version, columns=columns, streams=["parcels.ndjson"])
        assert load(document, work) == 1
        assert nothing_landed(work)
        assert "column 'v', declared decimal(38,2)" in said(capsys, caplog, work)

    @pytest.mark.parametrize("version", VERSIONS)
    def test_and_one_an_sqlite_table_holds_as_a_double(self, work: Path, version: str) -> None:
        document = parcels(
            "sqlite",
            version,
            {"id": "integer", "v": "decimal(38,2)"},
            [{"id": 1, "v": 12345678901234567.89}],
            ddl="id INTEGER, v REAL",
        )
        assert load(document, work) == 1
        assert nothing_landed(work)

    def test_a_number_written_as_text_keeps_every_digit(self, work: Path) -> None:
        put("parcels.ndjson", '{"id": 1, "v": "12345678901234567.89"}\n{"id": 2, "v": "0.1"}\n')
        columns = {"id": "integer", "v": "decimal(38,2)"}
        document = contract("0.8.0-preview.1", columns=columns, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        assert [r[1] for r in landed()[1]] == ["12345678901234567.89", "0.10"]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_a_column_that_is_not_refused_reads_as_the_guess_does(
        self, work: Path, version: str
    ) -> None:
        """An offset in a timestamp that no type was declared for is not dropped."""
        put("parcels.ndjson", '{"id": 1, "at": "2026-01-02T03:04:05+02:00", "v": 1}\n')
        columns = {"id": "integer", "v": "int64"}
        document = contract(version, columns=columns, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        con = duckdb.connect()
        con.execute("SET TimeZone='UTC'")
        con.execute("COPY (SELECT * FROM read_json_auto('parcels.ndjson')) TO 'plain.parquet'")
        con.close()
        assert landed()[1][0][1] == landed("plain.parquet")[1][0][1]

    @pytest.mark.parametrize("columns", [{"id": "integer"}, {"id": "integer", "late": "string"}])
    def test_a_key_that_first_comes_late_is_not_dropped(
        self, work: Path, columns: Dict[str, str]
    ) -> None:
        """DuckDB ends its read of one file at it, so the run reads every record there."""
        many = "".join(f'{{"id": {n}}}\n' for n in range(30_000))
        put("parcels.ndjson", many + '{"id": 30000, "late": "zebracorn"}\n')
        document = contract("0.8.0-preview.1", columns=columns, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        types, rows = _file("out/loans.parquet")
        assert types["late"] == "VARCHAR" and len(rows) == 30_001
        assert sorted(row[1] for row in rows if row[1] is not None) == ["zebracorn"]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_fields_that_come_only_in_the_first_records_stop_nothing(
        self, work: Path, version: str
    ) -> None:
        """Over the whole file they are in so few records that DuckDB makes one map of each. Its
        one column was taken for a key that first comes late."""
        few = {f"f{n}": n for n in range(25)}
        rows = [
            {"id": n, "sent": "2026-01-31", **(few if n < 2_100 else {})} for n in range(90_000)
        ]
        put("parcels.ndjson", "".join(json.dumps(row) + "\n" for row in rows))
        columns = {"id": "integer", "sent": "string"}
        assert load(contract(version, columns=columns, streams=["parcels.ndjson"]), work) == 0
        types, landed_rows = _file("out/loans.parquet")
        assert len(types) == 27 and types["sent"] == "VARCHAR" and len(landed_rows) == 90_000

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("declared", [None, "string", "date"])
    @pytest.mark.parametrize("layout", ["rows", "files"])
    def test_a_field_that_is_null_at_first_keeps_its_later_values(
        self, work: Path, version: str, declared: Optional[str], layout: str
    ) -> None:
        """DuckDB 2.0 samples 20,480 records, or 32 files. A field that is null in all of them
        was null in every row, and the values after them were lost without a word."""
        late = '{"id": 90001, "returned": "2026-01-31"}\n{"id": 90002, "returned": null}\n'
        if layout == "rows":
            put("parcels.ndjson", _nulls("returned", 20_480) + late)
        else:
            for number in range(32):
                put(f"in/p{number:02d}.ndjson", _nulls("returned", 2, first=2 * number))
            put("in/p32.ndjson", late)
        streams = ["parcels.ndjson" if layout == "rows" else "in/*.ndjson"]
        columns = {"id": "bigint", **({"returned": declared} if declared else {})}
        assert load(contract(version, columns=columns, streams=streams), work) == 0
        held = dict(_file("out/loans.parquet")[1])
        assert str(held.pop(90001)).strip('"') == "2026-01-31"
        assert len(held) == (20_481 if layout == "rows" else 65)
        assert set(held.values()) == {None}

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("declared", [True, False])
    @pytest.mark.parametrize("sizes", [[1] * 33, [1, 20_481]], ids=["33 files", "a long file"])
    def test_a_field_that_first_comes_in_a_later_file_is_kept(
        self, work: Path, version: str, declared: bool, sizes: List[int]
    ) -> None:
        """DuckDB samples 32 files, and 20,480 records of each. What a later record had more was
        left out of every row with DuckDB 2.0, without a word; 1.5 stopped."""
        count = 0
        for number, size in enumerate(sizes):
            rows = [{"id": count + n} for n in range(size)]
            count += size
            put(f"in/p{number:02d}.ndjson", "".join(json.dumps(row) + "\n" for row in rows))
        last = json.dumps({"id": count, "returned": "zebracorn", "box": {"kg": 3.75}}) + "\n"
        with open(f"in/p{len(sizes) - 1:02d}.ndjson", "a", encoding="utf-8") as file:
            file.write(last)
        columns = {"id": "bigint", **({"returned": "string"} if declared else {})}
        assert load(contract(version, columns=columns, streams=["in/*.ndjson"]), work) == 0
        rows = _file("out/loans.parquet")[1]
        assert len(rows) == count + 1
        assert [row for row in rows if "zebracorn" in row] == [(count, "zebracorn", {"kg": 3.75})]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_many_new_fields_in_the_last_file_leave_the_table_a_table(
        self, work: Path, version: str
    ) -> None:
        """DuckDB makes one column of records of which most fields are rare."""
        late = {f"new{number}": f"zebracorn {number}" for number in range(30)}
        for number in range(40):
            row = {"id": number, "place": "garden", **(late if number == 39 else {})}
            put(f"in/p{number:02d}.ndjson", json.dumps(row) + "\n")
        columns = {"id": "integer", "place": "string", "new7": "string"}
        assert load(contract(version, columns=columns, streams=["in/*.ndjson"]), work) == 0
        types, rows = _file("out/loans.parquet")
        assert set(types) == {"id", "place", *late} and len(rows) == 40
        last = dict(zip(types, max(rows), strict=True))
        assert last == {"id": 39, "place": "garden", **late}

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize(
        ("first", "late", "declared", "lands"),
        [
            ('"x"', "5", "string", ["x", "5"]),
            ('"x"', "5", None, ["x", "5"]),
            ("5", "-3", "bigint", [5, -3]),
            ("5", "-3", None, [5, -3]),
        ],
    )
    def test_a_late_value_of_another_kind_leaves_a_column_of_several_files_its_type(
        self, work: Path, version: str, first: str, late: str, declared: Optional[str], lands: Any
    ) -> None:
        """A text in quotes, or a DOUBLE where Parquet has no HUGEINT, is another value in a
        pipeline that runs today."""
        for number in range(40):
            value = late if number == 39 else first
            put(f"in/p{number:02d}.ndjson", f'{{"id": {number}, "v": {value}}}\n')
        columns = {"id": "bigint", **({"v": declared} if declared else {})}
        assert load(contract(version, columns=columns, streams=["in/*.ndjson"]), work) == 0
        types, rows = _file("out/loans.parquet")
        assert types["v"] == ("VARCHAR" if lands[0] == "x" else "BIGINT")
        assert [row[1] for row in sorted(rows)[-2:]] == lands

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("declared", [None, "bigint", "string"])
    @pytest.mark.parametrize("late", ["0.5", "12345678901234567890"])
    def test_a_late_number_changes_no_large_one_of_several_files(
        self, work: Path, version: str, declared: Optional[str], late: str
    ) -> None:
        """One such number makes a double of the column, and a double holds no 9007199254740993."""
        held = {number: str(9007199254740993 + 2 * number) for number in range(39)}
        for number in range(40):
            row = f'{{"id": {number}, "no": {held.get(number, late)}}}\n'
            put(f"in/p{number:02d}.ndjson", row)
        columns = {"id": "bigint", **({"no": declared} if declared else {})}
        code = load(contract(version, columns=columns, streams=["in/*.ndjson"]), work)
        if code:
            assert nothing_landed(work)
            return
        rows = {row[0]: row[1] for row in _file("out/loans.parquet")[1]}
        assert {number: str(rows[number]) for number in held} == held

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("among", ["small", "null", "absent"])
    @pytest.mark.parametrize(
        ("landed", "small", "late", "fits"),
        [
            ("9007199254740993", "7", "5.0", "5"),
            ("9007199254740993", "7", "3.7", None),
            ("9007199254740993", "7", '"none"', None),
            ("9007199254740993", "7", "true", None),
            ("9007199254740993", "7", "-3", "-3"),
            ('"2026-01-01"', '"2026-01-02"', '"2026-01-02T10:00:00"', None),
            ('"x"', '"y"', "5", "5"),
            ("[1]", "[2]", '["z"]', None),
            ('{"a": 1}', '{"a": 2}', '{"a": "z", "b": 1}', None),
        ],
    )
    def test_an_append_of_several_files_leaves_the_rows_of_an_earlier_run(
        self,
        work: Path,
        caplog,
        version: str,
        landed: str,
        small: str,
        late: str,
        fits: Optional[str],
        among: str,
    ) -> None:
        """A type that one later value gives the column would be that of the earlier rows too, and a
        double holds no 9007199254740993. A value that the table can hold as it is lands."""
        if among == "null" and not DUCKDB_2:
            pytest.skip("DuckDB 1.5 gives a field without a value the type JSON, as ever")
        for number in range(3):
            put(f"in/a{number}.ndjson", f'{{"id": {number}, "v": {landed}}}\n')
        document = contract(
            version, columns={"id": "bigint"}, streams=["in/*.ndjson"], mode="incremental_append"
        )
        assert load(document, work) == 0
        before = _file("out/loans.parquet")
        for number in range(3):
            (work / f"in/a{number}.ndjson").unlink()
        caplog.clear()
        value = {"small": f', "v": {small}', "null": ', "v": null', "absent": ""}[among]
        for number in range(40):
            row = f', "v": {late}' if number == 39 else value
            put(f"in/b{number:02d}.ndjson", f'{{"id": {100 + number}{row}}}\n')
        code = load(document, work)
        types, rows = _file("out/loans.parquet")
        assert types == before[0]
        assert [row for row in rows if row[0] < 100] == before[1]
        assert len(rows) == (3 if code else 43)
        told = lines(caplog, "duckdb.late_values.left_out")
        if code and among == "absent" and not DUCKDB_2:
            return  # 1.5 ends its read at a field that the first files do not have
        if fits:
            assert code == 0 and told == []
            assert str(dict(rows)[139]) == fits
        elif code == 0:  # before FLUID 0.8 the run goes on, and says what it leaves out
            assert version in BEFORE and len(told) == 1 and "column 'v'" in told[0]

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
    @pytest.mark.parametrize("more", [{}, {"note": "string"}], ids=["not declared", "declared"])
    def test_a_full_refresh_and_an_append_take_a_late_field(
        self, work: Path, caplog, version: str, mode: str, more: Dict[str, str]
    ) -> None:
        """Before FLUID 0.8 an append adds only a column that the contract declares. DuckDB 1.5
        ended at the field, and there it lands."""
        for number in range(40):
            late = ', "note": "late"' if number == 39 else ""
            put(f"in/p{number:02d}.ndjson", f'{{"id": {number}{late}}}\n')
        columns = {"id": "bigint", **more}
        document = contract(version, columns=columns, streams=["in/*.ndjson"], mode=mode)
        before = version in BEFORE and DUCKDB_2
        taken = bool(more) or mode == "full_refresh" or not before
        assert load(document, work) == 0
        assert sorted(_file("out/loans.parquet")[1])[-1] == ((39, "late") if taken else (39,))
        assert len(lines(caplog, "duckdb.late_values.left_out")) == (0 if taken else 1)

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize(
        ("first", "late"),
        [
            ({"kg": None, "sent": True}, {"kg": 3.75, "sent": True}),
            ([None], [3.75]),
            ([{"kg": None}], [{"kg": 3.75}]),
        ],
        ids=["of an object", "in a list", "of an object in a list"],
    )
    def test_also_one_inside_of_another(
        self, work: Path, version: str, first: Any, late: Any
    ) -> None:
        many = "".join(json.dumps({"id": n, "box": first}) + "\n" for n in range(20_480))
        put("parcels.ndjson", many + json.dumps({"id": 90001, "box": late}) + "\n")
        document = contract(version, columns={"id": "bigint"}, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        assert "3.75" in str(dict(_file("out/loans.parquet")[1])[90001])

    @pytest.mark.parametrize("version", VERSIONS)
    def test_and_so_it_does_where_late_rows_are_split_off(self, work: Path, version: str) -> None:
        """A JSON output is read and written again then."""
        early = "".join(
            f'{{"id": {n}, "event_at": "2026-01-31T10:00:00", "returned": null}}\n'
            for n in range(20_480)
        )
        kept = '{"id": 90001, "event_at": "2026-01-31T10:00:00", "returned": "2026-02-01"}\n'
        late = '{"id": 90002, "event_at": "2026-01-01T10:00:00", "returned": null}\n'
        put("parcels.ndjson", early + kept + late)
        columns = {"id": "bigint", "event_at": "timestamp", "returned": "string"}
        document = contract(version, columns=columns, streams=["parcels.ndjson"])
        build = document["builds"][0]["properties"]
        build["source"]["watermark"] = {"strategy": "high_water_mark", "allowedLateness": "P7D"}
        build["sink"] = {"format": "json"}
        binding = document["exposes"][0]["binding"]
        binding.update(format="json", location={"path": "./out/loans.json"})
        assert load(document, work) == 0
        with open("out/loans.json", encoding="utf-8") as file:
            landed_rows = {row["id"]: row.get("returned") for row in map(json.loads, file)}
        assert 90002 not in landed_rows and len(landed_rows) == 20_481
        assert {n for n, value in landed_rows.items() if value} == {90001}

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("count", [3, 20_500])
    @pytest.mark.parametrize("policy", [None, "strict"])
    @pytest.mark.parametrize(
        ("declared", "lands"),
        [
            ("string", "VARCHAR"),
            ("date", "DATE"),
            ("timestamp", "TIMESTAMP"),
            ("bigint", "BIGINT"),
            ("double", "DOUBLE"),
            ("boolean", "BOOLEAN"),
            ("decimal(12,2)", "DECIMAL(12,2)"),
            ("array<string>", None),
            (None, None),
        ],
    )
    def test_a_field_without_any_value_fits_every_declared_type(
        self,
        work: Path,
        version: str,
        count: int,
        policy: Optional[str],
        declared: Optional[str],
        lands: Optional[str],
    ) -> None:
        """No order is returned in the first month. DuckDB 2.0's own type for such a column fits
        no declared one: the gate stopped the load, or ``fluid test`` was red after it."""
        put("parcels.ndjson", _nulls("returned", count))
        columns = {"id": "bigint", **({"returned": declared} if declared else {})}
        if policy and not declared:
            pytest.skip("strict refuses a column that is not declared")
        if declared == "array<string>" and not DUCKDB_2:
            pytest.skip("DuckDB 1.5 gives such a field the type JSON, which is no array")
        document = contract(version, columns=columns, streams=["parcels.ndjson"], policy=policy)
        assert load(document, work) == 0
        types, rows = _file("out/loans.parquet")
        assert types["id"] == "BIGINT" and types["returned"] in ([lands] if lands else NO_TYPE)
        assert len(rows) == count and {row[1] for row in rows} == {None}

    @pytest.mark.parametrize("version", VERSIONS)
    def test_the_other_columns_of_such_a_file_are_read_as_before(
        self, work: Path, version: str
    ) -> None:
        many = "".join(
            f'{{"id": {n}, "sent": "2026-01-{n % 28 + 1:02d}", "box": {{"kg": {n}.5}}, "note": null}}\n'
            for n in range(20_500)
        )
        put("parcels.ndjson", many)
        document = contract(version, columns={"id": "bigint"}, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        con = duckdb.connect()
        con.execute("COPY (SELECT * FROM read_json_auto('parcels.ndjson')) TO 'plain.parquet'")
        con.close()
        assert _file("out/loans.parquet") == _file("plain.parquet")

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("declared", ["string", "date"])
    def test_an_append_takes_a_file_that_holds_such_a_column(
        self, work: Path, version: str, declared: str
    ) -> None:
        """An earlier release wrote it with DuckDB's own type. It has no row that could change."""
        document = contract(
            version,
            columns={"id": "bigint", "returned": declared},
            streams=["parcels.ndjson"],
            mode="incremental_append",
        )
        put("parcels.ndjson", _nulls("returned", 3))
        con = duckdb.connect()
        Path("out").mkdir()
        con.execute(
            "COPY (SELECT range AS id, NULL AS returned FROM range(-3, 0)) TO 'out/loans.parquet'"
        )
        con.close()
        if not DUCKDB_2:
            pytest.skip("DuckDB 1.5 writes such a column as INTEGER")
        assert load(document, work) == 0
        put("parcels.ndjson", '{"id": 7, "returned": "2026-01-31"}\n')
        assert load(document, work) == 0
        rows = dict(_file("out/loans.parquet")[1])
        assert sorted(rows) == [-3, -2, -1, 0, 1, 2, 7]
        assert {n: str(value) for n, value in rows.items() if value} == {7: "2026-01-31"}

    @pytest.mark.parametrize("version", BEFORE)
    def test_a_second_look_that_fails_says_so(
        self, work: Path, caplog, monkeypatch, version: str
    ) -> None:
        def fails(*_args: Any, **_options: Any) -> str:
            raise duckdb.IOException("the address of zebracorn did not answer")

        monkeypatch.setattr(_late_read, "json_read", fails)
        put("parcels.ndjson", _nulls("returned", 3))
        document = contract(version, columns={"id": "bigint"}, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        (line,) = lines(caplog, "later_values_not_checked")
        assert "parcels.ndjson" in line and "IOException" in line and "zebracorn" not in line

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize(
        "later",
        [[9, 1, 2, 3], [1, 2], [1, 2, 3, 4], [1, 3, 2]],
        ids=["one more first", "one fewer", "one more last", "another order"],
    )
    def test_a_file_that_changes_between_its_two_reads_stops(
        self, work: Path, capsys, caplog, monkeypatch, later: List[int], version: str
    ) -> None:
        def rows(numbers: List[int]) -> List[Dict[str, Any]]:
            return [{"id": n, "amount": n + 7000.5, "note": f"parcel {n}"} for n in numbers]

        columns = {"id": "integer", "amount": "decimal(12,2)", "note": "string"}
        document = parcels("json", version, columns, rows([1, 2, 3]))
        put("later.ndjson", "".join(json.dumps(row) + "\n" for row in rows(later)))
        real = _declared_types._typed_json

        def second_read_is_later(*args: Any) -> Any:
            sql, taken = real(*args)
            text = "parcels.ndjson', records=true, columns="
            assert sql.count(text) == 1
            return sql.replace(text, text.replace("parcels", "later")), taken

        monkeypatch.setattr(_declared_types, "_typed_json", second_read_is_later)
        assert load(document, work) == 1
        assert nothing_landed(work)
        shown = said(capsys, caplog, work)
        assert "the file changed while it was read: ./parcels.ndjson." in shown
        assert "7001.5" not in shown and "7002.5" not in shown

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("year", ["bigint", "integer"])
    @pytest.mark.parametrize("read", ["year=2026/a.ndjson", "*/a.ndjson"], ids=["one", "pattern"])
    def test_a_column_named_by_a_folder_that_the_gate_passes(
        self, work: Path, read: str, year: str, version: str
    ) -> None:
        for folder in ("year=2025", "year=2026") if "*" in read else ("year=2026",):
            Path("in", folder).mkdir(parents=True)
            put(f"in/{folder}/a.ndjson", '{"id": 1, "paid": 10.5}\n')
        columns = {"id": "integer", "paid": "decimal(12,2)", "year": year}
        document = contract(version, columns=columns, streams=[f"./in/{read}"])

        assert load(document, work) == 0
        types, rows = landed()
        duck = "INTEGER" if year == "integer" and version not in BEFORE else "BIGINT"
        assert (types["paid"], types["year"]) == ("DECIMAL(12,2)", duck)
        assert {row[list(types).index("year")] for row in rows} >= {"2026"}

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize(
        ("declared", "duck"),
        [("double", "DOUBLE"), ("decimal(18,2)", "DECIMAL(18,2)"), ("string", "VARCHAR")],
    )
    def test_a_half_after_many_whole_numbers_is_no_change_of_the_file(
        self, work: Path, declared: str, duck: str, version: str
    ) -> None:
        """The reader rounds a half to the even number, and a cast of its text away from nought."""
        late = ("0.5", "1.5", "2.5", "-0.5", "-2.5", "3.7", "1e3", "12345678901.5")
        rows = [f'{{"id": {n}, "kg": {n % 7}}}' for n in range(20_480)]
        rows += [f'{{"id": {90_001 + n}, "kg": {value}}}' for n, value in enumerate(late)]
        put("parcels.ndjson", "\n".join(rows) + "\n")
        document = contract(
            version, columns={"id": "bigint", "kg": declared}, streams=["parcels.ndjson"]
        )
        assert load(document, work) == 0
        types, landed_rows = _file("out/loans.parquet")
        assert types["kg"] == duck
        held = {row[0]: float(row[1]) for row in landed_rows}
        assert [held[90_001 + n] for n in range(len(late))] == [float(value) for value in late]
        assert held[20_479] == 20_479 % 7

    def test_case_twins_are_left_to_the_gate(self, work: Path) -> None:
        put("parcels.ndjson", '{"a": 1, "A": 2}\n')
        document = contract("0.8.0-preview.1", columns={"a": "integer"}, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        assert landed()[1] == [("1", "2")]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_the_row_is_that_of_a_large_file(
        self, work: Path, capsys, caplog, version: str
    ) -> None:
        put(
            "parcels.ndjson",
            "".join(
                f'{{"id": {n}, "v": {3.5 if n == 212345 else n}}}\n' for n in range(1, 230_001)
            ),
        )
        columns = {"id": "integer", "v": "int64"}
        assert load(contract(version, columns=columns, streams=["parcels.ndjson"]), work) == 1
        assert "data row 212345, column 'v'" in said(capsys, caplog, work)


class TestBooleans:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_nought_and_one(self, work: Path, version: str, kind: str) -> None:
        cells = [{"id": 1, "v": 0}, {"id": 2, "v": 1}]
        document = parcels(
            kind, version, {"id": "integer", "v": "boolean"}, cells, ddl="id INTEGER, v INTEGER"
        )
        assert load(document, work) == 0
        types, rows = landed()
        assert (types["v"], [r[1] for r in rows]) == ("BOOLEAN", ["false", "true"])

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_seven_is_neither(self, work: Path, version: str, kind: str) -> None:
        cells = [{"id": 1, "v": 0}, {"id": 2, "v": 1}, {"id": 3, "v": 7}]
        document = parcels(
            kind, version, {"id": "integer", "v": "boolean"}, cells, ddl="id INTEGER, v INTEGER"
        )
        assert load(document, work) == 1
        assert nothing_landed(work)


class TestAFailedJudgementShowsNoValue:
    @pytest.mark.parametrize("version", VERSIONS)
    def test_an_sqlite_value_the_scanner_cannot_read(
        self, work: Path, capsys, caplog, version: str
    ) -> None:
        cells = [{"id": 1, "v": 1}, {"id": 2, "v": "zebracorn"}]
        document = parcels(
            "sqlite", version, {"id": "integer", "v": "int64"}, cells, ddl="id INTEGER, v INTEGER"
        )
        with caplog.at_level(logging.DEBUG):
            try:
                assert load(document, work) == 1
            except SchemaDriftError:
                pass
        assert nothing_landed(work)
        assert "zebracorn" not in said(capsys, caplog, work)

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("before", [0, 30_000])
    def test_a_broken_line_of_a_json_file(
        self, work: Path, capsys, caplog, version: str, before: int
    ) -> None:
        many = "".join(f'{{"id": {n}, "v": 1}}\n' for n in range(before))
        put("parcels.ndjson", many + '{"id": 1, "v": 1}\n{"id": 2, "v": zebracorn\n')
        columns = {"id": "integer", "v": "int64"}
        document = contract(version, columns=columns, streams=["parcels.ndjson"])
        with caplog.at_level(logging.DEBUG):
            try:
                assert load(document, work) == 1
            except SchemaDriftError:
                pass
        assert nothing_landed(work)
        assert "zebracorn" not in said(capsys, caplog, work)


class TestARoundedDecimalIsCounted:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_one_line_says_how_many(
        self, work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
    ) -> None:
        document = parcels(
            kind,
            version,
            {"id": "integer", "v": "decimal(12,2)"},
            [{"id": 1, "v": 10.555}, {"id": 2, "v": 10.5}, {"id": 3, "v": 0.001}],
            ddl="id INTEGER, v REAL",
        )
        assert load(document, work) == 0
        (line,) = lines(caplog, "declared_types.rounded")
        assert "column 'v', declared decimal(12,2), values rounded: 2" in line
        assert "10.5" not in line

    def test_without_a_decimal_the_file_is_not_judged(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: List[Any] = []
        monkeypatch.setattr(_declared_types, "_judged", lambda *a: asked.append(a) or {})
        put("loans.csv", "id,v\nA,1.5\n")
        assert load(contract(columns={"id": "string", "v": "double"}), work) == 0
        assert asked == []


class TestEvolveAllBeforeFluid08:
    @pytest.mark.parametrize("version", BEFORE)
    @pytest.mark.parametrize("kind", KINDS)
    def test_lands_the_guess_and_names_the_columns_once(
        self, work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
    ) -> None:
        document = parcels(
            kind,
            version,
            {"id": "int64", "v": "decimal(12,2)", "name": "string"},
            [{"id": 1, "v": 10.5, "name": "Ada Lovelace"}],
            ddl="id INTEGER, v REAL, name TEXT",
            policy="evolve_all",
        )
        assert load(document, work) == 0
        assert landed()[0] == {"id": "BIGINT", "v": "DOUBLE", "name": "VARCHAR"}
        (line,) = lines(caplog, "not_as_declared")
        assert "column 'v' lands as DOUBLE, declared decimal(12,2)" in line
        assert "'id'" not in line and "'name'" not in line and "Ada" not in line

    def test_one_warning_for_each_stream(self, work: Path, caplog) -> None:
        columns = {"id": "integer", "v": "decimal(12,2)"}
        document = contract(
            "0.7.7", columns=columns, streams=["one.csv", "two.csv"], policy="evolve_all"
        )
        put("one.csv", "id,v\n1,1.5\n")
        put("two.csv", "id,v\n2,2.5\n")
        assert load(document, work) == 0
        assert len(lines(caplog, "not_as_declared")) == 2


class TestTwoMonthsInARow:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", ["csv", "json"])
    @pytest.mark.parametrize("declared", ["double", "decimal(12,2)"])
    @pytest.mark.parametrize("months", [(10, 10.5), (10.5, 10)])
    @pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
    def test_whole_numbers_and_decimals(
        self,
        work: Path,
        mode: str,
        months: Tuple[float, float],
        declared: str,
        kind: str,
        version: str,
    ) -> None:
        columns = {"id": "integer", "v": declared}
        cells: List[Dict[str, Any]] = []
        for number, value in enumerate(months, start=1):
            cells.append({"id": number, "v": value})
            document = parcels(kind, version, columns, cells[-1:], mode=mode)
            assert load(document, work) == 0, number
        types, rows = landed()
        assert types["v"] == declared.upper()
        kept = months if mode == "incremental_append" else months[-1:]
        assert [float(r[1]) for r in rows] == [float(v) for v in kept]


class TestAnIncrementalCursorDeclaredAsText:
    """Compared as text, 10 comes before 9: the second month would leave rows out."""

    def _month(self, kind: str, version: str, declared: str, numbers: List[Any]) -> Dict[str, Any]:
        document = parcels(
            kind,
            version,
            {"parcel_no": declared, "item": "string"},
            [{"parcel_no": n, "item": "soap"} for n in numbers],
            ddl="parcel_no INTEGER, item TEXT",
        )
        source = document["builds"][0]["properties"]["source"]
        source.update(mode="incremental_append", cursor_field="parcel_no")
        return document

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_stops_where_the_source_holds_numbers(
        self, work: Path, capsys, caplog, kind: str, version: str
    ) -> None:
        assert load(self._month(kind, version, "string", [8, 9]), work) == 1
        assert nothing_landed(work)
        shown = said(capsys, caplog, work)
        assert "the cursor_field 'parcel_no' is declared string, but" in shown
        assert "holds numbers: as text, 10 comes before 9." in shown
        assert "Declare 'parcel_no' as a number type, such as bigint." in shown

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", KINDS)
    def test_and_loads_every_row_with_a_number_type(
        self, work: Path, kind: str, version: str
    ) -> None:
        assert load(self._month(kind, version, "bigint", [8, 9]), work) == 0
        assert load(self._month(kind, version, "bigint", [8, 9, 10, 11]), work) == 0
        assert [row[0] for row in landed()[1]] == ["10", "11", "8", "9"]

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", ["csv", "json"])
    def test_dates_with_the_year_first_sort_as_text(
        self, work: Path, kind: str, version: str
    ) -> None:
        first, second = ["2026-12-09", "2026-12-10"], ["2026-12-10", "2027-01-02"]
        assert load(self._month(kind, version, "string", first), work) == 0
        assert load(self._month(kind, version, "string", second), work) == 0
        assert [row[0] for row in landed()[1]] == ["2026-12-09", "2026-12-10", "2027-01-02"]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_dates_with_the_day_first_do_not(
        self, work: Path, capsys, caplog, version: str
    ) -> None:
        assert load(self._month("csv", version, "string", ["30-12-2026", "31-12-2026"]), work) == 1
        assert nothing_landed(work)
        assert "holds dates or times that sort otherwise as text." in said(capsys, caplog, work)

    @pytest.mark.parametrize("version", VERSIONS)
    def test_a_source_that_holds_text_warns_of_the_rows_it_leaves_out(
        self, work: Path, caplog, version: str
    ) -> None:
        for month in ([8, 9], [8, 9, 10, 11]):
            document = self._month("csv", version, "string", month)
            document["builds"][0]["properties"]["source"]["reader"] = {
                "format": "csv",
                "options": {"all_varchar": True},
            }
            assert load(document, work) == 0
        assert [row[0] for row in landed()[1]] == ["8", "9"]
        (line,) = lines(caplog, "duckdb.cursor.rows_left_out")
        assert "rows=2" in line


class TestAWholeNumberInADoubleColumn:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("declared", ["double", "float64"])
    @pytest.mark.parametrize("kind", KINDS)
    def test_stops_where_the_double_is_another_number(
        self, work: Path, capsys, caplog, kind: str, declared: str, version: str
    ) -> None:
        def with_number(number: int) -> Dict[str, Any]:
            cells = [{"id": 1, "v": 7}, {"id": 2, "v": number}]
            ddl = "id INTEGER, v INTEGER"
            return parcels(kind, version, {"id": "bigint", "v": declared}, cells, ddl=ddl)

        assert load(with_number(2**53 + 1), work) == 1
        assert nothing_landed(work)
        shown = said(capsys, caplog, work)
        assert "column 'v', declared " + declared in shown
        assert str(2**53 + 1) not in shown
        assert load(with_number(2**53 + 2), work) == 0
        assert landed()[0]["v"] == "DOUBLE"


class TestAnAppendOntoGuessedRows:
    def test_stops_where_the_earlier_rows_would_change(self, work: Path, capsys, caplog) -> None:
        """``evolve_all`` landed a postal code as a number; the policy is then tightened."""
        columns = {"id": "integer", "zip": "string"}
        cells = [{"id": 1, "zip": "80331"}]
        document = parcels(
            "csv", "0.7.7", columns, cells, policy="evolve_all", mode="incremental_append"
        )
        assert load(document, work) == 0
        before = (work / "out" / "loans.parquet").read_bytes()
        cursors = {p: p.read_text() for p in (work / ".fluid").rglob("cursors/*.json")}
        cells = [*cells, {"id": 2, "zip": "70173"}]
        document = parcels("csv", "0.7.7", columns, cells, mode="incremental_append")
        assert load(document, work) == 1
        assert (work / "out" / "loans.parquet").read_bytes() == before
        assert {p: p.read_text() for p in (work / ".fluid").rglob("cursors/*.json")} == cursors
        text = said(capsys, caplog, work)
        assert "column 'zip' is read as VARCHAR, as declared, but the file holds it as BIGINT" in (
            text
        )
        # As a number of its own: the seconds of a run can hold the same digits.
        assert not re.search(r"(?<!\d)70173(?!\d)", text)

    @pytest.mark.parametrize("kind", ["json", "sqlite"])
    def test_of_0_8_too(self, work: Path, capsys, caplog, kind: str) -> None:
        columns = {"id": "integer", "v": "string"}
        ddl = "id INTEGER, v INTEGER"
        cells = [{"id": 1, "v": 80331}]
        document = parcels(
            kind, "0.7.7", columns, cells, ddl=ddl, policy="evolve_all", mode="incremental_append"
        )
        assert load(document, work) == 0
        cells = [*cells, {"id": 2, "v": 70173}]
        document = parcels(
            kind,
            "0.8.0-preview.1",
            columns,
            cells,
            ddl=ddl,
            policy="evolve_all",
            mode="incremental_append",
        )
        assert load(document, work) == 1
        assert "would change the earlier rows" in said(capsys, caplog, work)
        assert len(landed()[1]) == 1

    def test_a_wider_whole_number_column_takes_the_rows(self, work: Path) -> None:
        """Guessed BIGINT in the first month, read as ``integer`` in the second."""
        columns = {"id": "integer", "v": "integer"}
        document = parcels("json", "0.7.7", columns, [{"id": 1, "v": 1}], mode="incremental_append")
        assert load(document, work) == 0
        cells = [{"id": 1, "v": 1}, {"id": 2, "v": 2}]
        document = parcels("json", "0.8.0-preview.1", columns, cells, mode="incremental_append")
        assert load(document, work) == 0
        assert landed() == ({"id": "BIGINT", "v": "BIGINT"}, [("1", "1"), ("2", "2")])


class TestTheSourceIsNotReadMoreOften:
    def _requests(self, work: Path, document: Dict[str, Any]) -> int:
        seen: List[str] = []

        class Counting(SimpleHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                seen.append(format % args)

        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Counting, directory="served"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            source = document["builds"][0]["properties"]["source"]
            source["kind"] = "http"
            source["connection"] = {"uri": f"http://127.0.0.1:{server.server_address[1]}/p.csv"}
            assert load(document, work) == 0
        finally:
            server.shutdown()
            server.server_close()
        return len(seen)

    def test_a_contract_of_0_7_that_lands(
        self, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        extension("httpfs")
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            monkeypatch.delenv(name, raising=False)
        put("served/p.csv", "id,v\n1,1.5\n")
        columns = {"id": "integer", "v": "double"}
        with_types = self._requests(work, contract("0.7.7", columns=columns, streams=["p"]))
        monkeypatch.setattr(
            _declared_types, "select_as_declared", lambda con, ctx, stream, sql, *a: sql
        )
        plain = self._requests(work, contract("0.7.7", columns=columns, streams=["p"]))
        assert with_types <= plain


# ── A generated table of contracts before FLUID 0.8 ──────────────────────

_VALUES = {
    "whole": ["1", "7", "1067"],
    "fraction": ["1.5", "10.555", "0.1"],
    "word": ["north", "Ada"],
    "zeros": ["007", "01067"],
    "day": ["2026-01-02", "2026-03-04"],
}
_TYPES = ["integer", "bigint", "double", "decimal(12,2)", "string", "date", "int64", "float"]


def _generated(seed: int) -> Tuple[Dict[str, str], Optional[str], str, Dict[str, str]]:
    pick = random.Random(seed)
    kinds = [pick.choice(sorted(_VALUES)) for _ in range(pick.randint(1, 3))]
    names = [f"c{i}" for i in range(len(kinds))]
    columns = {n: pick.choice(_TYPES) for n in names}
    policy = pick.choice([None, "strict", "evolve_safe", "evolve_all", "discover_and_freeze"])
    rows = [",".join(pick.choice(_VALUES[k]) for k in kinds) for _ in range(3)]
    overrides = {"onTypeChange": "fail"} if pick.random() < 0.2 else {}
    return columns, policy, "\n".join([",".join(names), *rows]) + "\n", overrides


@pytest.mark.parametrize("seed", range(30))
def test_what_the_plain_guess_lands_stays(work: Path, seed: int) -> None:
    """Where the gate passes the guess, the file is that of the guess. Where it refuses, the run
    stops or lands with nothing left that the gate refuses."""
    from fluid_build.build_runners._acquisition_common import gate_baseline

    columns, policy, text, overrides = _generated(seed)
    put("loans.csv", text)
    document = contract("0.7.7", columns=columns, policy=policy)
    expose = document["exposes"][0]
    if overrides:
        expose["contract"]["evolutionOverrides"] = overrides
    compared = gate_baseline(expose["contract"])
    assert compared is not None
    con = duckdb.connect()
    described = con.execute("DESCRIBE SELECT * FROM read_csv_auto('loans.csv')").fetchall()
    con.execute("COPY (SELECT * FROM read_csv_auto('loans.csv')) TO 'plain.parquet'")
    con.close()
    refused = _declared_types._gate_plan(compared, expose, described).has_failure
    try:
        code = load(document, work)
    except SchemaDriftError:
        assert refused and nothing_landed(work)
        return
    if not refused:
        assert code == 0 and _file("out/loans.parquet") == _file("plain.parquet")
    elif code:
        assert nothing_landed(work)
    else:
        types = _file("out/loans.parquet")[0]
        now = [(name, types[name]) for name, *_ in described]
        plan = _declared_types._gate_plan(compared, expose, now)
        for decision in plan.decisions:
            if decision.action.value == "fail":
                # Refused for its name alone: read as declared, under another spelling.
                duck = _declared_types._type_of(
                    decision.column, columns[decision.column], _map_type()
                )
                assert types[decision.column] == duck


def _file(path: str) -> Tuple[Dict[str, str], List[Tuple[Any, ...]]]:
    """``({column: type}, rows)`` of a landed file, however many columns it has."""
    con = duckdb.connect()
    try:
        read = con.execute(f"SELECT * FROM read_parquet('{path}')")
        types = {d[0]: str(d[1]) for d in read.description}
        rows = sorted(read.fetchall(), key=repr)
    finally:
        con.close()
    return types, rows


def _map_type() -> Any:
    from fluid_build.build_runners.duckdb.runner import _json_column_type

    return _json_column_type


def test_no_value_is_logged(work: Path, capsys, caplog) -> None:
    document = contract("0.7.7", columns={"id": "integer", "name": "string", "v": "int64"})
    put("loans.csv", "id,name,v\n1,Ada Lovelace,7\n")
    with caplog.at_level(logging.DEBUG):
        assert load(document, work) == 0
    assert "Ada Lovelace" not in said(capsys, caplog, work)


# ── Columns that folders name ────────────────────────────────────────────

FOLDER_KINDS = ["csv", "json", "parquet"]


def filed(kind: str, folder: str, *, own: str = "1 AS id") -> None:
    """One record, ``own``, in a file of ``kind`` under ``in/<folder>``."""
    Path("in", folder).mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    try:
        options = {"csv": "(FORMAT csv, HEADER)", "json": "(FORMAT json)", "parquet": ""}[kind]
        con.execute(f"COPY (SELECT {own}) TO 'in/{folder}/a.{kind}' {options}")
    finally:
        con.close()


def filed_contract(
    kind: str, version: str, columns: Dict[str, str], stream: str, **kwargs: Any
) -> Dict[str, Any]:
    return contract(version, columns=columns, streams=[f"./in/{stream}/a.{kind}"], **kwargs)


def row_of(types: Dict[str, str], rows: List[Tuple[Any, ...]], *names: str) -> List[Any]:
    return [rows[0][list(types).index(name)] for name in names]


FOLDERS = "year=2026/month=01/day=2026-01-02/depot=north"
#: declared -> (column, its type, its value), of a folder whose guess the gate refuses.
REFUSED_FOLDERS = {
    "year_as_text": ("year", "string", "VARCHAR", "2026"),
    "month_as_number": ("month", "integer", "INTEGER", "1"),
    "month_as_bigint": ("month", "bigint", "BIGINT", "1"),
    "day_as_text": ("day", "string", "VARCHAR", "2026-01-02"),
}


class TestAColumnAFolderNamesIsReadAsDeclared:
    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("read", [FOLDERS, "year=*/month=*/day=*/depot=*", "*/*/*/*"])
    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    @pytest.mark.parametrize("case", sorted(REFUSED_FOLDERS))
    def test_what_stopped_lands(
        self, work: Path, case: str, kind: str, read: str, version: str
    ) -> None:
        column, declared, duck, value = REFUSED_FOLDERS[case]
        filed(kind, FOLDERS)
        columns = {"id": "bigint" if kind != "parquet" else "integer", column: declared}
        assert load(filed_contract(kind, version, columns, read), work) == 0
        types, rows = landed()
        assert (types[column], row_of(types, rows, column)) == (duck, [value])

    @pytest.mark.parametrize("version", BEFORE)
    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_before_0_8_the_other_folders_keep_their_type(
        self, work: Path, kind: str, version: str
    ) -> None:
        filed(kind, FOLDERS)
        columns = {"id": "integer", "month": "integer", "year": "integer", "day": "date"}
        assert load(filed_contract(kind, version, columns, FOLDERS), work) == 0
        types, rows = landed()
        assert (types["year"], types["month"], types["day"]) == ("BIGINT", "INTEGER", "DATE")
        assert types["depot"] == "VARCHAR"

    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_from_0_8_every_declared_one_is(self, work: Path, kind: str) -> None:
        filed(kind, FOLDERS)
        columns = {
            "id": "integer",
            "year": "integer",
            "month": "string",
            "day": "date",
            "depot": "string",
        }
        document = filed_contract(kind, "0.8.0-preview.1", columns, FOLDERS)
        assert load(document, work) == 0
        types, rows = landed()
        assert [types[n] for n in columns] == ["INTEGER", "INTEGER", "VARCHAR", "DATE", "VARCHAR"]
        assert row_of(types, rows, *columns) == ["1", "2026", "01", "2026-01-02", "north"]

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("declared", ["integer", "bigint", "decimal(8,2)"])
    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_a_word_stops_a_number_column(
        self, work: Path, capsys, caplog, kind: str, declared: str, version: str
    ) -> None:
        filed(kind, "depot=zebracorn")
        columns = {"id": "integer", "depot": declared}
        document = filed_contract(kind, version, columns, "depot=zebracorn")
        assert load(document, work) == 1
        assert nothing_landed(work)
        shown = said(capsys, caplog, work)
        assert "a value that does not fit its declared type:" in shown
        assert f"data row 1, column 'depot', declared {declared}." in shown

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_a_fraction_stops_a_whole_number_column(
        self, work: Path, capsys, caplog, kind: str, version: str
    ) -> None:
        filed(kind, "share=1.5")
        columns = {"id": "integer", "share": "integer"}
        assert load(filed_contract(kind, version, columns, "share=1.5"), work) == 1
        assert nothing_landed(work)
        assert "column 'share', declared integer." in said(capsys, caplog, work)

    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_a_key_in_capitals(self, work: Path, kind: str) -> None:
        filed(kind, "Year=2026")
        columns = {"id": "integer", "year": "string"}
        document = filed_contract(kind, "0.8.0-preview.1", columns, "Year=2026")
        assert load(document, work) == 0
        types, rows = landed()
        assert (types["Year"], row_of(types, rows, "Year")) == ("VARCHAR", ["2026"])

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_the_folder_wins_over_a_column_of_the_file(
        self, work: Path, kind: str, version: str
    ) -> None:
        filed(kind, "year=2026", own="1 AS id, 1999 AS year")
        columns = {"id": "integer", "year": "string"}
        assert load(filed_contract(kind, version, columns, "year=2026"), work) == 0
        types, rows = landed()
        assert (types["year"], row_of(types, rows, "year")) == ("VARCHAR", ["2026"])

    @pytest.mark.parametrize("version", VERSIONS)
    def test_types_for_the_columns_of_a_csv_file_beside_them(
        self, work: Path, version: str
    ) -> None:
        filed("csv", "year=2026", own="1 AS id, 10.5 AS paid")
        columns = {"id": "integer", "paid": "decimal(12,2)", "year": "string"}
        assert load(filed_contract("csv", version, columns, "year=2026"), work) == 0
        types, rows = landed()
        assert (types["paid"], types["year"]) == ("DECIMAL(12,2)", "VARCHAR")
        assert row_of(types, rows, "paid", "year") == ["10.50", "2026"]

    @pytest.mark.parametrize("version", VERSIONS)
    def test_the_other_columns_of_a_parquet_file_are_not_touched(
        self, work: Path, version: str
    ) -> None:
        filed("parquet", "year=2026", own="1 AS id, 10.5::DOUBLE AS paid")
        columns = {"id": "integer", "paid": "double", "year": "string"}
        assert load(filed_contract("parquet", version, columns, "year=2026"), work) == 0
        types = landed()[0]
        assert (types["id"], types["paid"], types["year"]) == ("INTEGER", "DOUBLE", "VARCHAR")

    def test_the_csv_options_that_turn_the_folders_off_win(self, work: Path) -> None:
        filed("csv", "year=2026")
        columns = {"id": "integer", "year": "string"}
        document = filed_contract(
            "csv", "0.8.0-preview.1", columns, "year=2026", options={"hive_partitioning": False}
        )
        assert load(document, work) == 0
        assert list(_file("out/loans.parquet")[0]) == ["id"]

    @pytest.mark.parametrize("version", BEFORE)
    def test_a_column_hive_types_names_is_left_alone(self, work: Path, version: str) -> None:
        filed("csv", "year=2026")
        columns = {"id": "integer", "year": "string"}
        options = {"hive_types": {"year": "BIGINT"}}
        document = filed_contract("csv", version, columns, "year=2026", options=options)
        with pytest.raises(SchemaDriftError):
            load(document, work)

    @pytest.mark.parametrize("version", VERSIONS)
    @pytest.mark.parametrize("kind", FOLDER_KINDS)
    def test_an_incremental_load_over_folders(self, work: Path, kind: str, version: str) -> None:
        columns = {"id": "integer", "month": "bigint"}
        for month, number in (("09", 1), ("10", 2)):
            filed(kind, f"month={month}", own=f"{number} AS id")
            document = filed_contract(kind, version, columns, "month=*", mode="incremental_append")
            document["builds"][0]["properties"]["source"]["cursor_field"] = "month"
            assert load(document, work) == 0, month
        types, rows = landed()
        assert types["month"] == "BIGINT"
        assert [row_of(types, [row], "month") for row in rows] == [["9"], ["10"]]


class TestAWholeNumberTheGuessAlreadyHolds:
    def _column(self, last: str, *, many: int = 30_000) -> str:
        return "".join(f'{{"id": {n}}}\n' for n in range(many)) + f'{{"id": {last}}}\n'

    def _reads(self, monkeypatch: pytest.MonkeyPatch) -> List[str]:
        reads: List[str] = []
        real = _declared_types._typed_json

        def seen(*args: Any) -> Any:
            sql, taken = real(*args)
            reads.append(sql)
            return sql, taken

        monkeypatch.setattr(_declared_types, "_typed_json", seen)
        return reads

    @pytest.mark.parametrize("declared", ["bigint", "int64"])
    def test_is_not_read_as_text(
        self, work: Path, monkeypatch: pytest.MonkeyPatch, declared: str
    ) -> None:
        reads = self._reads(monkeypatch)
        put("parcels.ndjson", self._column("7"))
        document = contract(columns={"id": declared}, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        assert _file("out/loans.parquet")[0] == {"id": "BIGINT"}
        assert reads and not any("columns=" in sql for sql in reads)

    @pytest.mark.parametrize("declared", ["bigint", "int64"])
    def test_a_late_fraction_still_stops(self, work: Path, capsys, caplog, declared: str) -> None:
        put("parcels.ndjson", self._column("3.7"))
        document = contract(columns={"id": declared}, streams=["parcels.ndjson"])
        assert load(document, work) == 1
        assert nothing_landed(work)
        assert "data row 30001, column 'id'" in said(capsys, caplog, work)

    def test_a_late_three_point_nought_lands_as_three(self, work: Path) -> None:
        put("parcels.ndjson", self._column("3.0"))
        document = contract(columns={"id": "bigint"}, streams=["parcels.ndjson"])
        assert load(document, work) == 0
        types, rows = _file("out/loans.parquet")
        assert types == {"id": "BIGINT"}
        assert rows.count((3,)) == 2

    def test_a_narrower_type_is_still_judged(self, work: Path, capsys, caplog) -> None:
        put("parcels.ndjson", self._column("3000000000"))
        document = contract(columns={"id": "integer"}, streams=["parcels.ndjson"])
        assert load(document, work) == 1
        assert "column 'id', declared integer" in said(capsys, caplog, work)

    def test_a_pattern_is_still_judged(self, work: Path, capsys, caplog) -> None:
        """DuckDB takes the types of a pattern from its first 32 files."""
        for number in range(40):
            last = "3.7" if number == 39 else "3"
            put(f"in/p{number:02}.ndjson", f'{{"id": 1}}\n{{"id": {last}}}\n')
        document = contract(columns={"id": "bigint"}, streams=["./in/*.ndjson"])
        assert load(document, work) == 1
        assert nothing_landed(work)
