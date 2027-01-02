# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What comes late in the files of a source is added beside the read of them, and changes nothing
that this read has right: no row, no position, no hash of a masked value, no type of a column."""

from __future__ import annotations

import csv
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import SchemaDriftError  # noqa: E402
from fluid_build.build_runners._masking import DEFAULT_SALT_ENV  # noqa: E402
from fluid_build.build_runners.duckdb import _late_read, _late_values  # noqa: E402
from fluid_build.build_runners.duckdb._late_values import JSON_ENDS, _joined, beside  # noqa: E402
from fluid_build.providers._duckdb_sandbox import duckdb_version  # noqa: E402
from fluid_build.providers._duckdb_types import text_of, tree_of  # noqa: E402

from .test_duckdb_csv_declared_types import contract, load, put, records  # noqa: E402

BEFORE, PREVIEW = "0.7.7", "0.8.0-preview.1"
VERSIONS = [BEFORE, PREVIEW]
#: More rows than DuckDB takes the types of a file from.
MANY = 20_600
OUT = Path("out/loans.parquet")
#: 1.5 stops where a file has a field that the first ones have not, and 2.0 leaves it out.
DUCKDB_2 = duckdb_version(duckdb) >= (2, 0, 0)


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(DEFAULT_SALT_ENV, "made-up-salt-for-a-test-0123456789abcdef")
    return tmp_path


def _document(
    version: str,
    kind: str,
    columns: Optional[Dict[str, str]] = None,
    cursor: str = "id",
    fmt: str = "parquet",
    gate: Optional[Dict[str, Any]] = None,
    mask: Sequence[str] = (),
    **kwargs: Any,
) -> Dict[str, Any]:
    document = contract(
        version, columns=columns or {"id": "bigint"}, streams=[f"./in/*.{kind}"], **kwargs
    )
    build, expose = document["builds"][0], document["exposes"][0]
    source = build["properties"]["source"]
    if "cursor_field" in source:
        source["cursor_field"] = cursor
    if fmt != "parquet":
        build["properties"]["sink"] = {"format": fmt}
        expose["binding"].update(format=fmt, location={"path": f"./out/loans.{fmt}"})
    if gate:
        build["properties"]["quality"] = {"gates": [gate], "onError": "route_to_dlq"}
    if mask:
        rules = [{"column": name, "strategy": "hash"} for name in mask]
        expose["policy"] = {"privacy": {"masking": rules}}
    return document


def _records(path: str, rows: Sequence[Dict[str, Any]]) -> None:
    put(path, "".join(json.dumps(row) + "\n" for row in rows))


def _files(rows: Sequence[Dict[str, Any]], start: str = "p") -> None:
    """One record in each file: DuckDB takes the types of several JSON files from the first 32."""
    for number, row in enumerate(rows):
        _records(f"in/{start}{number:02}.ndjson", [row])


def _clear() -> None:
    for path in Path("in").iterdir():
        path.unlink()


def _ran(document: Dict[str, Any], work: Path) -> Any:
    try:
        return load(document, work)
    except SchemaDriftError:
        return "drift"


def _held(path: Path = OUT) -> Tuple[Dict[str, str], List[Tuple[Any, ...]]]:
    con = duckdb.connect()
    types = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()
    rows = con.execute(f"SELECT * FROM read_parquet('{path}') ORDER BY id").fetchall()
    return {row[0]: row[1] for row in types}, rows


def _told(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [m for m in caplog.messages if m.startswith("duckdb.late_values.left_out")]


# ── A column that something stands on ────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
def test_a_cursor_that_only_a_later_file_has_still_stops_the_load(
    work: Path, kind: str, version: str
) -> None:
    """Read beside the others it is null for them, and ``k > 5`` would leave their rows out for
    good."""
    if kind == "csv":
        put("in/a.csv", "id,v,k\n1,1,4\n2,1,5\n")
    else:
        _records("in/a.ndjson", [{"id": 1, "v": 1, "k": 4}, {"id": 2, "v": 1, "k": 5}])
    document = _document(version, kind, cursor="k", mode="incremental_append")
    assert load(document, work) == 0
    before = _held()
    _clear()
    if kind == "csv":
        put("in/a.csv", "id,v\n3,1\n")
        put("in/b.csv", "id,v,k\n4,1,6\n")
    else:
        _files([{"id": 3 + n, "v": 1, **({"k": 6} if n == 39 else {})} for n in range(40)])
    assert _ran(document, work) not in (0, None)
    assert _held() == before
    (position,) = [path for path in Path(".fluid").rglob("*.json") if "cursors" in path.parts]
    assert json.loads(position.read_text())["value"] == "5"


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", ["parquet", "csv"])
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
def test_a_masked_value_keeps_its_hash(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, fmt: str, version: str
) -> None:
    """``5`` beside a later ``3.7`` would be hashed as ``5.0``."""

    def source(last: Any) -> None:
        if kind == "csv":
            rows = "".join(f"{n},5\n" for n in range(MANY))
            put("in/a.csv", f"id,v\n{rows}{MANY},{last}\n")
        else:
            _files([{"id": n, "v": 5 if n < 39 else last} for n in range(40)])

    document = _document(version, kind, mask=["v"], fmt=fmt)
    hashes = []
    for last in (5, 3.7):
        source(last)
        code = _ran(document, work)
        if last == 3.7 and version == PREVIEW:
            assert code == 1  # the contract does not declare it, so its text is not what is read
            return
        assert code == 0
        if fmt == "csv":
            with Path("out/loans.csv").open(newline="") as file:
                hashes.append(next(iter(csv.DictReader(file)))["v"])
        else:
            hashes.append(_held()[1][0][1])
        assert len(_told(caplog)) == (1 if last == 3.7 else 0)
    assert hashes[0] == hashes[1] and len(hashes[0]) == 64
    assert "column 'v' (it has a cursor, a mask, a partition or a check" in _told(caplog)[0]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_check_sees_the_values_that_it_saw(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    put("in/a.csv", "id,v\n" + "".join(f"{n},5\n" for n in range(MANY)) + f"{MANY},007\n")
    gate = {"rule": "range", "column": "v", "min": 0, "max": 9, "severity": "error"}
    code = _ran(_document(version, "csv", gate=gate), work)
    if version == PREVIEW:
        assert code == 1 and not OUT.exists()
    else:
        assert code == 0 and len(_told(caplog)) == 1
        types, rows = _held()
        assert types["v"] == "BIGINT" and len(rows) == MANY + 1


@pytest.mark.parametrize("policy", ["strict", "discover_and_freeze"])
def test_the_schema_policy_of_an_earlier_contract_stops_no_run_that_landed(
    work: Path, caplog: pytest.LogCaptureFixture, policy: str
) -> None:
    put("in/a.csv", "id,v\n1,1\n")
    put("in/b.csv", "id,v,c\n2,2,x\n")
    columns = {"id": "bigint", "v": "bigint"}
    assert _ran(_document(BEFORE, "csv", columns, policy=policy), work) == 0
    assert list(_held()[0]) == ["id", "v"]
    (line,) = _told(caplog)
    assert "column 'c' (the schemaPolicy of the contract refuses" in line
    assert _ran(_document(PREVIEW, "csv", columns, policy=policy), work) == "drift"


# ── Names and values ─────────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mask", [(), ("name", "mail")])
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_a_row_without_a_header_is_no_name_of_a_column(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    version: str,
    mask: Tuple[str, ...],
    mode: str,
) -> None:
    """DuckDB takes the one row of such a file for its header. A masked value would be in clear, as
    the name of a column."""
    put("in/part-1.csv", "id,name,mail\n1,n1,m1@example.org\n2,n2,m2@example.org\n")
    put("in/part-2.csv", "3,Ruth Secretword,ruth@example.org\n")
    columns = {"id": "bigint", "name": "string", "mail": "string"}
    code = _ran(_document(version, "csv", columns, mask=mask, mode=mode), work)
    if code == 0:
        assert list(_held()[0]) == ["id", "name", "mail"]
    said = capsys.readouterr().out + records(work) + caplog.text
    assert "Ruth" not in said and "ruth@" not in said


@pytest.mark.parametrize("version", VERSIONS)
def test_a_name_from_the_source_forges_no_line(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    key = "x\n2027-01-01 00:00:00 ERROR fluid: forged \x1b[2Jline"
    rows = [{"id": n, "o": {"k": 1}} for n in range(39)]
    _files([*rows, {"id": 39, "o": {"k": "text", key: 1}, key: 2}])
    _ran(_document(version, "ndjson"), work)
    said = "".join(caplog.messages) + records(work)
    assert "\n2027-01-01 00:00:00 ERROR" not in said and "\x1b" not in said


# ── Types ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "second", "lands"),
    [
        ("true", "5", ["true", "5"]),
        ("9007199254740993", "1.5", ["9007199254740993", "1.5"]),
        ("2026-01-05", "n/a", ["2026-01-05", "n/a"]),
        ("5", "007", ["5", "007"]),
        ("5", "3.7", ["5.0", "3.7"]),
        ("5", "-3", ["5", "-3"]),
    ],
)
def test_a_column_of_two_later_files_holds_the_values_of_both(
    work: Path, first: str, second: str, lands: List[str], version: str
) -> None:
    put("in/a.csv", "id\n1\n")
    put("in/b.csv", f"id,z\n2,{first}\n")
    put("in/c.csv", f"id,z\n3,{second}\n")
    assert _ran(_document(version, "csv"), work) == 0
    rows = duckdb.sql(f"SELECT z::VARCHAR FROM '{OUT}' ORDER BY id").fetchall()
    assert [row[0] for row in rows] == [None, *lands]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "second"),
    [("DATE '2026-01-01'", "5"), ("true", "5"), ("9007199254740993::BIGINT", "1.5::DOUBLE")],
)
def test_a_column_that_two_parquet_files_have_in_two_types_is_told(
    work: Path, caplog: pytest.LogCaptureFixture, first: str, second: str, version: str
) -> None:
    con = duckdb.connect()
    Path("in").mkdir()
    for name, columns in (
        ("a", "1::BIGINT AS id"),
        ("b", f"2::BIGINT AS id, {first} AS z"),
        ("c", f"3::BIGINT AS id, {second} AS z"),
    ):
        con.execute(f"COPY (SELECT {columns}) TO 'in/{name}.parquet' (FORMAT parquet)")
    code = _ran(_document(version, "parquet"), work)
    if version == PREVIEW:
        assert code == 1 and not OUT.exists()
    else:
        assert code == 0 and list(_held()[0]) == ["id"] and len(_held()[1]) == 3
        assert "column 'z' (its later values have another type" in _told(caplog)[0]


@pytest.mark.parametrize("version", VERSIONS)
def test_fields_beside_a_map_land(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """With every record DuckDB has one map for the whole record, or an object for the map. The
    first read has every key of it."""
    rows = [{"id": n, "tags": {f"t{n % 60}": 1}, "v": 5} for n in range(400)]
    rows[-1].update({f"f{n}": n for n in range(30)}, v=3.7)
    for number in range(40):
        _records(f"in/p{number:02}.ndjson", rows[number * 10 : number * 10 + 10])
    assert _ran(_document(version, "ndjson"), work) == 0 and _told(caplog) == []
    types, held = _held()
    assert types["tags"] == "MAP(VARCHAR, BIGINT)" and types["v"] == "DOUBLE"
    assert list(types)[3:] == [f"f{n}" for n in range(30)]
    assert held[-1] == (399, {"t39": 1}, 3.7, *range(30)) and held[0][1] == {"t0": 1}


@pytest.mark.parametrize("version", VERSIONS)
def test_a_column_that_two_parquet_files_have_as_whole_numbers(work: Path, version: str) -> None:
    con = duckdb.connect()
    Path("in").mkdir()
    for name, more in (("a", ""), ("b", ", 7::INTEGER AS z"), ("c", f", {2**53 + 1}::BIGINT AS z")):
        con.execute(f"COPY (SELECT 1::BIGINT AS id{more}) TO 'in/{name}.parquet' (FORMAT parquet)")
    assert _ran(_document(version, "parquet"), work) == 0
    found = duckdb.sql(f"SELECT typeof(z), z FROM '{OUT}' WHERE z IS NOT NULL ORDER BY z")
    assert found.fetchall() == [("BIGINT", 7), ("BIGINT", 2**53 + 1)]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_field_lands_beside_a_column_with_two_kinds_of_values(work: Path, version: str) -> None:
    rows: List[Dict[str, Any]] = [
        {"id": n, "m": 1 if n % 2 else "x", "w": n, "o": {"a": 1}} for n in range(40)
    ]
    rows[39].update(late=7, o={"a": 1, "b": 2})
    _files(rows)
    assert _ran(_document(version, "ndjson"), work) == 0
    types, held = _held()
    assert types == {
        "id": "BIGINT",
        "m": "JSON",
        "w": "BIGINT",
        "o": "STRUCT(a BIGINT, b BIGINT)",
        "late": "BIGINT",
    }
    assert held[39] == (39, "1", 39, {"a": 1, "b": 2}, 7)
    assert held[38] == (38, '"x"', 38, {"a": 1, "b": None}, None)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_one_file_with_a_later_field_lands(
    work: Path, caplog: pytest.LogCaptureFixture, mode: str, version: str
) -> None:
    """DuckDB ends the read of one file at a field that its first 20,480 records do not have. An
    incremental load of an earlier contract leaves it out, as the contract does not declare it.
    DuckDB 1.5.0 takes the types of one file from all of its records, so there none comes late."""
    adds = version == PREVIEW or mode == "full_refresh" or duckdb.__version__ == "1.5.0"
    rows = [{"id": n, "v": 5, "o": {"a": 1}} for n in range(MANY)]
    document = _document(version, "ndjson", mode=mode)
    for run in (0, 1):
        last = {"id": MANY + run, "v": 5, "o": {"a": 1, "b": 2}, "z": 7}
        _records("in/a.ndjson", [*rows, last])
        assert _ran(document, work) == 0
        types, held = _held()
        again = run if mode == "incremental_append" else 0
        assert len(held) == MANY + 1 + again
        if not adds:
            assert types == {"id": "BIGINT", "v": "BIGINT", "o": "STRUCT(a BIGINT)"}
            assert held[-1] == (MANY + run, 5, {"a": 1})
            assert all(f"column '{name}' (only later" in _told(caplog)[run] for name in "oz")
            continue
        assert types == {
            "id": "BIGINT",
            "v": "BIGINT",
            "o": "STRUCT(a BIGINT, b BIGINT)",
            "z": "BIGINT",
        }
        assert held[-1] == (MANY + run, 5, {"a": 1, "b": 2}, 7)
        assert held[0] == (0, 5, {"a": 1, "b": None}, None)
    assert not adds or _told(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("there", ["code", "nothing"])
def test_an_append_takes_a_number_into_a_column_of_text(
    work: Path, caplog: pytest.LogCaptureFixture, there: str, version: str
) -> None:
    _records("in/a.ndjson", [{"id": 1, **({"code": "A0"} if there == "code" else {})}])
    document = _document(version, "ndjson", mode="incremental_append")
    assert load(document, work) == 0
    _clear()
    rows = [{"id": 100 + n, **({"code": 4711, "extra": 1} if n == 39 else {})} for n in range(40)]
    _files(rows)
    assert _ran(document, work) == 0
    types, held = _held()
    adds = version == PREVIEW  # before FLUID 0.8 a load adds only a declared column
    if adds:
        assert _told(caplog) == [] and types["extra"] == "BIGINT" and held[-1][2] == 1
    else:
        assert "extra" not in types and "'extra' (only later records or files" in _told(caplog)[0]
    if there == "code" or adds:
        assert types["code"] == ("VARCHAR" if there == "code" else "BIGINT")
        assert str(held[-1][1]) == "4711"


TIMES = [
    ("2026-01-05", "2026-01-05 10:00:00", "2026-01-05"),
    ("2026-01-05", "2026-01-05T10:00:00+02:00", "2026-01-05"),
    ("2026-01-05", "2026-01-05 00:00:00", None),
    ("2026-01-05 08:00:00", "2026-01-05 10:00:00+02:00", "2026-01-05 10:00:00"),
    ("2026-01-05 08:00:00", "2026-01-05", None),
    ("2026-01-05 08:00:00", "2026-01-05 10:00:00+00", None),
    ("08:00:00", "2026-01-05 10:00:00", "10:00:00"),
    ("08:00:00", "10:00:00.5", None),
    ("2026-01-05 08:00:00+00", "2026-01-05 10:00:00", None),
]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("first", "last", "lands"), TIMES)
def test_a_late_time_that_a_csv_column_keeps_a_part_of(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    first: str,
    last: str,
    lands: Optional[str],
    version: str,
) -> None:
    """``lands``: the part. In a column of dates DuckDB drops the time without a word."""
    put("in/a.csv", "id,v\n" + "".join(f"{n},{first}\n" for n in range(MANY)) + f"{MANY},{last}\n")
    code = _ran(_document(version, "csv"), work)
    if lands and version == PREVIEW:
        assert code == 1 and not OUT.exists()
        return
    assert code == 0
    told = _told(caplog)
    if lands:
        assert "column 'v' (its later values have another type" in told[0] and last not in told[0]
        held = duckdb.sql(f"SELECT v::VARCHAR FROM '{OUT}' WHERE id = {MANY}").fetchall()
        assert held == [(lands,)]
    else:
        assert told == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("options", "text", "lands"),
    [
        ({"dateformat": "%d %B %Y"}, "05 January 2026", "2026-01-05"),
        ({"timestampformat": "%d/%m/%Y %H:%M %z"}, "05/01/2026 10:00 +0200", "2026-01-05 08:00:00"),
        ({"filename": True}, "3.7", "3.7"),
        ({"filename": "source"}, "3.7", "3.7"),
        ({"normalize_names": True}, "3.7", "3.7"),
        ({"ignore_errors": True}, "3.7", "3.7"),
        ({"sample_size": -1}, "3.7", "3.7"),
        ({"all_varchar": True}, "3.7", "3.7"),
    ],
    ids=lambda value: next(iter(value)) if isinstance(value, dict) else "",
)
def test_with_an_option_of_the_reader(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    options: Dict[str, Any],
    text: str,
    lands: str,
    version: str,
) -> None:
    """``filename`` adds a column that is not in the file, and with a format the contract says how
    each date of the column is written."""
    first = "5" if text == "3.7" else text
    rows = "".join(f"{n},{first}\n" for n in range(MANY))
    put("in/a.csv", f"Id,My V\n{rows}{MANY},{text}\n")
    document = _document(version, "csv")
    document["builds"][0]["properties"]["source"]["reader"] = {"format": "csv", "options": options}
    assert _ran(document, work) == 0
    assert [m for m in caplog.messages if "late" in m] == []
    column = list(_held()[0])[1]
    held = duckdb.sql(f"SELECT \"{column}\"::VARCHAR FROM '{OUT}' WHERE id = {MANY}").fetchall()
    assert held == [(lands,)]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_late_word_in_a_csv_column_of_times_with_an_offset(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """Before DuckDB 2.0 it is null there, without a word. From 2.0 on the read stops."""
    rows = "".join(f"{n},2026-01-05 08:00:00+02\n" for n in range(MANY))
    put("in/a.csv", f"id,v\n{rows}{MANY},n/a\n")
    code = _ran(_document(version, "csv"), work)
    if code == 0:
        assert version == BEFORE and "column 'v'" in _told(caplog)[0]
    else:
        assert not OUT.exists()


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "later", "lands"),
    [
        ("5::BIGINT", "3.7::DOUBLE", [("DOUBLE", "5.0"), ("DOUBLE", "3.7")]),
        ("5::BIGINT", "7::INTEGER", [("BIGINT", "5"), ("BIGINT", "7")]),
        ("5::BIGINT", "3.70::DECIMAL(9,2)", [("BIGINT", "5"), ("BIGINT", "4")]),
        ("DATE '2026-01-05'", "TIMESTAMP '2026-01-05 10:00:00'", [("DATE", "2026-01-05")] * 2),
        ("true", "7::INTEGER", [("BOOLEAN", "true")] * 2),
        ("{'a': 1::BIGINT}", "{'a': 2::BIGINT, 'b': 3.5::DOUBLE}", None),
    ],
)
def test_the_types_of_later_parquet_files(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    first: str,
    later: str,
    lands: Optional[List[Tuple[str, str]]],
    version: str,
) -> None:
    """DuckDB reads each file with the types of the first one: ``3.7`` was 4, without a word."""
    con = duckdb.connect()
    Path("in").mkdir()
    for number, value in enumerate((first, later), 1):
        columns = f"{number}::BIGINT AS id, {value} AS v"
        con.execute(f"COPY (SELECT {columns}) TO 'in/{number}.parquet' (FORMAT parquet)")
    code = _ran(_document(version, "parquet"), work)
    loses = lands is not None and lands[0][0] in ("DATE", "BOOLEAN")
    loses = loses or "DECIMAL" in later
    if loses and version == PREVIEW:
        assert code == 1 and not OUT.exists()
        assert "write these files anew with one type" in " ".join(records(work).split())
        return
    assert code == 0 and len(_told(caplog)) == (1 if loses else 0)
    found = con.execute(f"SELECT typeof(v), v::VARCHAR FROM '{OUT}' ORDER BY id").fetchall()
    assert found == (
        lands
        or [
            ("STRUCT(a BIGINT, b DOUBLE)", v) for v in ("{'a': 1, 'b': NULL}", "{'a': 2, 'b': 3.5}")
        ]
    )


@pytest.mark.parametrize("version", VERSIONS)
def test_the_right_values_of_an_object_stay_beside_a_late_field(work: Path, version: str) -> None:
    """Over all records ``m`` is JSON, which has a text in quotes, and ``t`` a text."""
    rows = [{"id": n, "o": {"m": "x", "t": "2026-01-05T10:00:00+02:00"}} for n in range(39)]
    _files([*rows, {"id": 39, "o": {"m": 5, "t": "2026-01-05T10:00:00", "order": 7}}])
    code = _ran(_document(version, "ndjson"), work)
    if not DUCKDB_2:
        assert code == 1
        return
    assert code == 0
    asked = 'typeof(o), o.m, epoch(o.t), o."order"'
    held = duckdb.sql(f"SELECT {asked} FROM '{OUT}' WHERE id > 37 ORDER BY id").fetchall()
    said = 'STRUCT(m VARCHAR, t TIMESTAMP WITH TIME ZONE, "order" BIGINT)'
    # A time without an offset is one in UTC for the JSON reader.
    assert held == [(said, "x", 1767600000.0, None), (said, "5", 1767607200.0, 7)]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "there",
    [
        {"t": "2026-01-04T08:00:00+00:00", "m": "y"},
        {"m": "y", "t": "2026-01-04T08:00:00+00:00", "b": 1, "only": "here"},
    ],
    ids=["another order", "another field"],
)
def test_an_append_of_an_object_with_a_late_field(
    work: Path, caplog: pytest.LogCaptureFixture, there: Dict[str, Any], version: str
) -> None:
    """The value that is compared with the table is the one that lands: text beside JSON."""
    if not DUCKDB_2:
        pytest.skip("the read of such files stops before DuckDB 2.0")
    _records("in/a.ndjson", [{"id": 1, "o": there}])
    document = _document(version, "ndjson", mode="incremental_append")
    assert load(document, work) == 0
    _clear()
    rows = [{"id": 100 + n, "o": {"m": "x", "t": "2026-01-05T10:00:00+02:00"}} for n in range(39)]
    _files([*rows, {"id": 200, "o": {"m": 5, "t": "2026-01-05T10:00:00", "b": 7}}])
    assert _ran(document, work) == 0
    if version == BEFORE and "b" not in there:  # neither the contract nor the table has it
        assert "b" not in _held()[0]["o"].split() and len(_told(caplog)) == 1
        assert len(_held()[1]) == 41
        return
    assert _told(caplog) == []
    asked = f"SELECT o.m, epoch(o.t), o.b FROM '{OUT}' ORDER BY id"
    held = duckdb.sql(asked).fetchall()
    assert held[0] == ("y", 1767513600.0, there.get("b"))
    assert held[1:] == [*[("x", 1767600000.0, None)] * 39, ("5", 1767607200.0, 7)]


@pytest.mark.parametrize("version", VERSIONS)
def test_objects_in_a_list_that_need_both_reads_are_told(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    rows = [{"id": n, "l": [{"m": "x"}]} for n in range(39)]
    _files([*rows, {"id": 39, "l": [{"m": 5, "more": 7}]}])
    code = _ran(_document(version, "ndjson"), work)
    if code != 0:
        assert (version == PREVIEW or not DUCKDB_2) and not OUT.exists()
        return
    assert "column 'l' (its later values have another type" in _told(caplog)[0]
    assert _held()[1][38][1] == [{"m": "x"}]


@pytest.mark.parametrize("version", VERSIONS)
def test_an_append_to_a_column_of_text_writes_each_number_as_it_is(
    work: Path, version: str
) -> None:
    _records("in/a.ndjson", [{"id": 1, "v": "A0"}])
    document = _document(version, "ndjson", mode="incremental_append")
    assert load(document, work) == 0
    _clear()
    _files([{"id": 100 + n, "v": 9007199254740993 if n < 39 else 3.7} for n in range(40)])
    assert _ran(document, work) == 0
    types, held = _held()
    assert types["v"] == "VARCHAR"
    assert [row[1] for row in held] == ["A0", *["9007199254740993"] * 39, "3.7"]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_time_without_an_offset_after_others_with_one(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """Over all records DuckDB takes the column for text, and the read has it right as it is."""
    rows = [{"id": n, "at": f"2026-01-{n % 28 + 1:02}T10:00:00Z"} for n in range(39)]
    _files([*rows, {"id": 39, "at": "2026-02-01T10:00:00"}])
    code = _ran(_document(version, "ndjson"), work)
    assert _told(caplog) == []
    if code == 1:  # 1.5.0 takes the Z for a part of the pattern, and ends there, as before
        assert duckdb_version(duckdb) < (1, 5, 1) and not OUT.exists()
        return
    types, held = _held()
    assert types["at"] == ("TIMESTAMP WITH TIME ZONE" if DUCKDB_2 else "TIMESTAMP")
    assert code == 0 and len(held) == 40


@pytest.mark.parametrize("version", VERSIONS)
def test_a_large_whole_number_is_not_read_as_a_double(work: Path, version: str) -> None:
    """Over every record DuckDB has doubles for it. The first read stops at the field ``z``, and so
    does the run."""
    rows = [{"id": n, "n": 1} for n in range(20_480)]
    last = [{"id": 30_001, "n": 8.0}, {"id": 30_002, "n": 9007199254740993}]
    _records("in/a.ndjson", [*rows, *last, {"id": 30_003, "n": 2, "z": 1}])
    code = _ran(_document(version, "ndjson"), work)
    if duckdb_version(duckdb) < (1, 5, 1):  # it looks at every record, and makes them doubles
        assert code == 0 and _held()[0]["n"] == "DOUBLE"
    else:
        assert code == 1 and not OUT.exists()


@pytest.mark.parametrize(
    ("first", "every", "joined"),
    [
        ("BIGINT", "DOUBLE", "DOUBLE"),
        ("BIGINT", "HUGEINT", "BIGINT"),
        ("BIGINT", "VARCHAR", None),
        ("DATE", "TIMESTAMP", None),
        ("DATE", "VARCHAR", "DATE"),
        ("TIME", "VARCHAR", None),
        ("VARCHAR", "JSON", "VARCHAR"),
        ('"NULL"', "DATE", "DATE"),
        ("STRUCT(a BIGINT)", "STRUCT(a BIGINT, b DATE)", "STRUCT(a BIGINT, b DATE)"),
        ("STRUCT(a BIGINT)", "STRUCT(a DOUBLE, b DATE)", "STRUCT(a DOUBLE, b DATE)"),
        ("STRUCT(a BIGINT)", "STRUCT(a VARCHAR, b DATE)", None),
        ("STRUCT(a BIGINT, c DATE)", "STRUCT(a BIGINT)", None),
        ('STRUCT(a "NULL")[]', 'STRUCT(a BIGINT, b "NULL")[]', "STRUCT(a BIGINT)[]"),
        ("STRUCT(a VARCHAR)[]", "STRUCT(a JSON)[]", "STRUCT(a VARCHAR)[]"),
        ("STRUCT(a VARCHAR)[]", "STRUCT(a JSON, b DATE)[]", None),
        ("STRUCT(a VARCHAR)", "STRUCT(a JSON, b DATE)", "STRUCT(a VARCHAR, b DATE)"),
        ("MAP(VARCHAR, BIGINT)", "MAP(VARCHAR, DOUBLE)", "MAP(VARCHAR, DOUBLE)"),
        ("STRUCT(a BIGINT)", "MAP(VARCHAR, BIGINT)", None),
    ],
)
def test_what_the_types_of_every_record_add(first: str, every: str, joined: Optional[str]) -> None:
    found = _joined(tree_of(first), tree_of(every), ends=JSON_ENDS)
    assert (text_of(found) if found is not None else None) == joined


# ── Two reads, row by row ────────────────────────────────────────────────


def test_rows_that_are_not_in_step_stop() -> None:
    con = duckdb.connect()
    first = "SELECT * FROM (VALUES (1, 'a'), (2, 'b')) AS r(id, v)"
    types = {"id": "INTEGER", "v": "VARCHAR"}
    for rows in (
        "(2, 'b', 8), (1, 'a', 7)",
        "(1, 'a', 7)",
        "(1, 'a', 7), (2, 'b', 8), (3, 'c', 9)",
    ):
        second = f"SELECT * FROM (VALUES {rows}) AS r(id, v, more)"
        sql, _ = beside(first, types, second, {**types, "more": "INTEGER"}, {"more": "INTEGER"})
        with pytest.raises(duckdb.Error, match="do not hold the same rows"):
            con.execute(sql).fetchall()


def test_an_address_that_fails_once_is_looked_at_again(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bare read was kept for the run, and the fraction landed rounded without a word."""
    put("in/a.csv", "id,v\n" + "".join(f"{n},5\n" for n in range(MANY)) + f"{MANY},3.7\n")
    described = _late_read.describe
    failed: List[str] = []

    def once(con: Any, ctx: Any, sql: str) -> Any:
        if not failed:
            failed.append(sql)
            raise duckdb.IOException("HTTP 404")
        return described(con, ctx, sql)

    monkeypatch.setattr(_late_read, "describe", once)
    assert _ran(_document(PREVIEW, "csv"), work) == 0
    assert failed and _held()[1][-1][1] == 3.7


@pytest.mark.parametrize("version", VERSIONS)
def test_a_look_that_fails_is_told(
    work: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    put("in/a.csv", "id,v\n1,1\n")
    put("in/b.csv", "id,v,c\n2,2,x\n")

    def fails(*_args: Any, **_options: Any) -> Any:
        raise duckdb.IOException("the address of zebracorn did not answer")

    monkeypatch.setattr(_late_values, "_look", fails)
    code = _ran(_document(version, "csv"), work)
    if version == PREVIEW:
        said = " ".join(records(work).split())
        assert code == 1 and not OUT.exists()
        assert "could not be looked at (IOException)" in said and "zebracorn" not in said
        return
    (line,) = [m for m in caplog.messages if "later_values_not_checked" in m]
    assert code == 0 and "IOException" in line and "zebracorn" not in line


def test_many_late_columns_cost_one_look(work: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One read of the file for each of forty columns made a minute of some seconds."""
    rows = [{"id": n, **{f"c{k}": n for k in range(40)}} for n in range(MANY)]
    rows.append({"id": MANY, **{f"c{k}": 0.5 for k in range(40)}})
    _records("in/a.ndjson", rows)
    asked: List[int] = []
    look = _late_values._look

    def counted(*args: Any) -> Any:
        asked.append(len(args[4]))
        return look(*args)

    monkeypatch.setattr(_late_values, "_look", counted)
    assert _ran(_document(PREVIEW, "ndjson"), work) == 0
    assert asked in ([40], [])  # 1.5.0 looks at every record of one file itself
    assert set(_held()[0].values()) == {"BIGINT", "DOUBLE"} and _held()[1][-1][1] == 0.5


def test_a_wide_file_has_its_late_quotes_too(work: Path) -> None:
    names = [f"c{k}" for k in range(520)]
    put(
        "in/a.csv",
        ",".join(["id", *names])
        + "\n"
        + "".join(f"{n}{',a' * 520}\n" for n in range(MANY))
        + f'{MANY},"b, c"{",a" * 519}\n',
    )
    assert _ran(_document(PREVIEW, "csv"), work) == 0
    assert duckdb.sql(f"SELECT c0 FROM '{OUT}' ORDER BY id DESC LIMIT 1").fetchall() == [("b, c",)]


def test_a_plain_file_over_http_is_fetched_once_more(work: Path) -> None:
    probe = duckdb.connect()
    try:
        probe.execute("SET autoinstall_known_extensions=false")
        probe.execute("LOAD httpfs")
    except duckdb.Error:
        pytest.skip("DuckDB's httpfs extension is not installed here")
    put("served/p.csv", "id,v\n" + "".join(f"{n},5\n" for n in range(MANY)))
    seen: List[str] = []

    class Served(SimpleHTTPRequestHandler):
        def send_head(self) -> Any:
            seen.append(self.command)
            return super().send_head()

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Served, directory=str(work / "served")))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        document = contract(PREVIEW, columns={"id": "bigint"}, streams=["p"])
        source = document["builds"][0]["properties"]["source"]
        address = f"http://127.0.0.1:{server.server_address[1]}/p.csv"
        source.update(kind="http", connection={"uri": address}, reader={"format": "csv"})
        assert load(document, work) == 0
    finally:
        server.shutdown()
        server.server_close()
    assert seen.count("GET") <= 6  # five of them as before


# ── Forge's own files ────────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", ["csv", "json"])
@pytest.mark.parametrize(
    "times",
    [
        ["2026-01-01T12:00:00+00:00", "2026-01-01T14:00:00+08:00", "2026-01-01T04:00:00-08:00"],
        ["27/01/2026", "20/01/2026", "28/01/2026"],
        ["27.01.2026", "20.01.2026", "28.01.2026"],
    ],
    ids=["offsets", "slashes", "dots"],
)
def test_the_split_takes_the_late_rows_and_changes_no_value(
    work: Path, times: List[str], fmt: str, version: str
) -> None:
    """A cast to a time knows neither an offset nor 27.01.2026. The second row is the late one."""
    rows = [{"id": n, "moment": at, "w": "10.50"} for n, at in enumerate(times, 1)]
    _records("in/a.ndjson", rows)
    columns = {"id": "bigint", "moment": "timestamp", "w": "string"}
    document = _document(version, "ndjson", columns, fmt=fmt, policy="evolve_all")
    source = document["builds"][0]["properties"]["source"]
    source["watermark"] = {"strategy": "high_water_mark", "allowedLateness": "PT1H"}
    source["watermark"]["allowedLateness"] = "PT1H" if "T" in times[0] else "P2D"
    source["cursor_field"] = "moment"
    # 1.5.0 has a time with an offset in a JSON file as a text.
    plain = "T" in times[0] and duckdb_version(duckdb) >= (1, 5, 1)
    if _ran(document, work) != 0:  # from 0.8 on a date in another spelling is no timestamp
        assert version == PREVIEW and not plain
        return

    def held(path: str) -> List[Dict[str, Any]]:
        if fmt == "json":
            return [json.loads(line) for line in Path(path).read_text().splitlines()]
        with Path(path).open(newline="") as file:
            return list(csv.DictReader(file))

    main = held(f"out/loans.{fmt}")
    if fmt == "json" and not plain:  # a text there, as before: no row is late
        assert [(int(row["id"]), row["moment"], row["w"]) for row in main] == [
            (number, text, "10.50") for number, text in enumerate(times, 1)
        ]
        return
    late = held(f"out/loans__late_events.{fmt}")
    assert [int(row["id"]) for row in late] == [2]
    assert [int(row["id"]) for row in main] == [1, 3]
    assert {row["w"] for row in [*main, *late]} == {"10.50"}
