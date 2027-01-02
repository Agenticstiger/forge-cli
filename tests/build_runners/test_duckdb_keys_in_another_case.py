# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Keys that differ only in case are one column where the contract masks or restricts it: the first
one lands, and the run names the others."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._masking import secret_columns  # noqa: E402
from fluid_build.build_runners.duckdb import _spellings  # noqa: E402
from fluid_build.build_runners.duckdb._spellings import other_spellings, told_by  # noqa: E402

from .test_duckdb_csv_declared_types import put  # noqa: E402
from .test_duckdb_late_values import (  # noqa: E402, F401
    DUCKDB_2,
    MANY,
    OUT,
    VERSIONS,
    _clear,
    _document,
    _files,
    _held,
    _ran,
    _records,
    work,
)

COLUMNS = {"id": "bigint", "mail": "string"}
MODES = ["full_refresh", "incremental_append"]
#: The records of a source with a key in two ways, each of the second one with the same value.
SOURCES: Dict[str, List[Dict[str, Any]]] = {
    "in one record": [{"id": 1, "mail": "a", "Mail": "zebracorn"}, {"id": 2, "mail": "b"}],
    "in two records": [{"id": 1, "mail": "a"}, {"id": 2, "Mail": "zebracorn"}],
    "in three ways": [{"id": 1, "mail": "a", "Mail": "zebracorn", "MAIL": "zebracorn"}],
    "in a later file": [{"id": n, "mail": "a"} for n in range(39)]
    + [{"id": 39, "Mail": "zebracorn"}],
    "beside a number": [{"id": 1, "mail": "a", "mail_1": 5}, {"id": 2, "Mail": "zebracorn"}],
}


def _named(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [m for m in caplog.messages if m.startswith("duckdb.columns.another_spelling")]


def _written(work: Path) -> List[Path]:
    """The files that hold the value of the other key, apart from the source."""
    files = [path for path in work.rglob("*") if path.is_file() and "in" not in path.parts]
    return [path for path in files if b"zebracorn" in path.read_bytes()]


def _restricted(document: Dict[str, Any], *names: str) -> Dict[str, Any]:
    rule = {"principal": "group:readers", "columns": list(names), "access": "deny"}
    document["exposes"][0].setdefault("policy", {})["authz"] = {"columnRestrictions": [rule]}
    return document


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("rule", ["masked", "restricted"])
@pytest.mark.parametrize("case", SOURCES)
def test_a_json_source(
    work: Path, caplog: pytest.LogCaptureFixture, case: str, rule: str, mode: str, version: str
) -> None:
    rows = SOURCES[case]
    _files(rows)
    document = _document(version, "ndjson", COLUMNS, mode=mode, mask=["mail"] * (rule == "masked"))
    if rule == "restricted":
        _restricted(document, "mail")
    assert _ran(document, work) == 0
    types, held = _held()
    assert list(types) == ["id", "mail", *(["mail_1"] if case == "beside a number" else [])]
    first = [row.get("mail") for row in rows]
    if rule == "masked":
        assert [len(row[1] or "") for row in held] == [64 if value else 0 for value in first]
    else:
        assert [row[1] for row in held] == first
    (line,) = _named(caplog)
    assert ("'Mail_1_1'" if case == "beside a number" else "'Mail_1'") in line
    assert "Keys that differ only in case are one column" in line and "zebracorn" not in line
    assert "give this column a rule of its own" in line
    assert _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mode", MODES)
def test_one_json_file_with_the_key_in_its_last_record(
    work: Path, caplog: pytest.LogCaptureFixture, mode: str, version: str
) -> None:
    rows = [{"id": n, "mail": "a"} for n in range(MANY)]
    _records("in/a.ndjson", [*rows, {"id": MANY, "Mail": "zebracorn"}])
    assert _ran(_document(version, "ndjson", COLUMNS, mode=mode, mask=["mail"]), work) == 0
    assert list(_held()[0]) == ["id", "mail"] and len(_held()[1]) == MANY + 1
    assert len(_named(caplog)) == 1 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_an_output_without_types(
    work: Path, caplog: pytest.LogCaptureFixture, fmt: str, version: str
) -> None:
    document = _document(
        version, "ndjson", COLUMNS, mode="incremental_append", mask=["mail"], fmt=fmt
    )
    for start in (0, 100):
        _clear() if start else None
        _files([{**row, "id": row["id"] + start} for row in SOURCES["in a later file"]])
        assert _ran(document, work) == 0
    assert len(Path(f"out/loans.{fmt}").read_text().splitlines()) == 80 + (fmt == "csv")
    assert len(_named(caplog)) == 2 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("header", ["id,mail,Mail", "id,Mail,mail", "id,mail,Mail,MAIL"])
def test_a_csv_source(
    work: Path, caplog: pytest.LogCaptureFixture, header: str, version: str
) -> None:
    """The name of the first one is the one in the source."""
    put("in/a.csv", f"{header}\n1,a{',zebracorn' * (header.count(',') - 1)}\n")
    assert _ran(_document(version, "csv", COLUMNS, mask=["mail"]), work) == 0
    types, held = _held()
    assert list(types) == header.split(",")[:2] and len(held[0][1]) == 64
    assert len(_named(caplog)) == 1 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("files", [1, 2])
@pytest.mark.parametrize("before", ["", "made by somebody\n\n"])
def test_a_csv_header_with_one_name_twice(
    work: Path, caplog: pytest.LogCaptureFixture, before: str, files: int, version: str
) -> None:
    for number in range(files):
        text = f'{before}id;mail;"mail"\n{number};a;zebracorn\n{number + 10};b;zebracorn\n'
        put(f"in/{number}.csv", text)
    assert _ran(_document(version, "csv", COLUMNS, mask=["mail"]), work) == 0
    types, held = _held()
    assert list(types) == ["id", "mail"] and len(held) == 2 * files and len(held[0][1]) == 64
    assert "'mail_1'" in _named(caplog)[0] and _written(work) == []


#: Headers of two CSV files, of which the second one has a name twice, and an option of the read.
LATER_HEADERS = [
    ("id,mail", "id,mail,mail", None),
    ("id,mail,mail_1", "id,mail,mail", None),
    ("id,mail", "id,mail,mail", "union_by_name"),
    ("id,mail,x", "id,x,mail,mail,y", "union_by_name"),
    ("id,mail", "id, mail , mail", None),
]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(("one", "other", "option"), LATER_HEADERS)
def test_a_later_csv_header_with_one_name_twice(
    work: Path, one: str, other: str, option: Optional[str], version: str
) -> None:
    put("in/a.csv", f"{one}\n1{',a' * one.count(',')}\n")
    cells = ["zebracorn" if name.strip().lower() == "mail" else "b" for name in other.split(",")]
    cells[other.replace(" ", "").split(",").index("mail")] = "c"
    put("in/b.csv", f"{other}\n{','.join(['2', *cells[1:]])}\n")
    options = {option: True} if option else None
    assert _ran(_with(_document(version, "csv", COLUMNS, mask=["mail"]), options), work) == 0
    assert "mail_1" not in _held()[0] and len(_held()[1]) == 2
    assert _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["csv", "ndjson", "parquet"])
@pytest.mark.parametrize("spelled", ["mail", "Mail"])
def test_a_column_with_a_number_in_its_name(
    work: Path, caplog: pytest.LogCaptureFixture, spelled: str, kind: str, version: str
) -> None:
    """A second telephone number, say: it is another column, and the contract has no rule for it."""
    if kind == "csv":
        put("in/a.csv", f"id,{spelled},mail_1\n1,a,5\n")
    elif kind == "ndjson":
        _records("in/a.ndjson", [{"id": 1, spelled: "a", "mail_1": 5}])
    else:
        _parquet("in/a.parquet", ["id", spelled, "mail_1"], [1, "a", 5])
    columns = {**COLUMNS, "mail_1": "bigint"}
    assert _ran(_document(version, kind, columns, mask=["mail"]), work) == 0
    assert list(_held()[0]) == ["id", spelled, "mail_1"] and _held()[1][0][2] == 5
    assert _named(caplog) == []


#: Options of a read without which DuckDB ends at the rows: the rows after ``1,a,q``, and how many
#: of them land.
ODD_ROWS = {
    "null_padding": (True, "2,b\n", 2),
    "ignore_errors": (True, "2,b\n3,c,d\n", 2),
    "strict_mode": (False, '2,"b"x,d\n', 2),
    "store_rejects": (True, "2,b\n3,c,d\n", 2),
    "max_line_size": ("5000000", f"2,b,{'r' * 3_000_000}\n", 2),
    "comment": ("#", "# a note\n2,b,d\n", 2),
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("option", ODD_ROWS)
def test_the_options_of_a_read_hold_for_its_header(
    work: Path, caplog: pytest.LogCaptureFixture, option: str, version: str
) -> None:
    value, rows, count = ODD_ROWS[option]
    put("in/a.csv", f"id,mail,mail_1\n1,a,q\n{rows}")
    document = _with(_document(version, "csv", COLUMNS, mask=["mail"]), {option: value})
    assert _ran(document, work) == 0
    types, held = _held()
    assert list(types) == ["id", "mail", "mail_1"] and len(held) == count
    assert _named(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_names_that_duckdb_makes_plain(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    put("in/a.csv", "Id,Mail,Mail 1,MAIL!\n1,a,q,zebracorn\n")
    document = _with(_document(version, "csv", COLUMNS, mask=["mail"]), {"normalize_names": True})
    assert _ran(document, work) == 0
    assert list(_held()[0]) == ["id", "mail", "mail_1"] and _held()[1][0][2] == "q"
    assert "'mail_1_1'" in _named(caplog)[0] and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_a_header_that_cannot_be_read(
    work: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """The column is left out, and nothing of what the engine said is told."""

    def fails(*args: Any) -> Any:
        raise duckdb.Error("Original Line: 1,a,zebracorn")

    monkeypatch.setattr(_spellings, "headers", fails)
    put("in/a.csv", "id,mail,mail_1\n1,a,zebracorn\n")
    assert _ran(_document(version, "csv", COLUMNS, mask=["mail"]), work) == 0
    assert list(_held()[0]) == ["id", "mail"]
    assert "cannot be told from one" in _named(caplog)[0]
    assert "zebracorn" not in caplog.text and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("folder", ["mail_1", "Mail_1"])
def test_a_folder_with_such_a_name(
    work: Path, caplog: pytest.LogCaptureFixture, folder: str, version: str
) -> None:
    put(f"in/{folder}=5/a.csv", "id,mail\n1,a\n")
    document = _document(version, "csv", COLUMNS, mask=["mail"])
    source = document["builds"][0]["properties"]["source"]
    source["streams"] = ["./in/*/*.csv"]
    assert _ran(_with(document, {"hive_partitioning": True}), work) == 0
    assert list(_held()[0]) == ["id", "mail", folder] and _held()[1][0][2] == 5
    assert _named(caplog) == []


def _with(document: Dict[str, Any], options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """``document`` with these options of its CSV reader."""
    if options:
        source = document["builds"][0]["properties"]["source"]
        source["reader"] = {"format": "csv", "options": options}
    return document


def _parquet(path: str, names: Sequence[str], row: Sequence[Any]) -> None:
    pa = pytest.importorskip("pyarrow")
    from pyarrow import parquet

    Path(path).parent.mkdir(exist_ok=True)
    columns = [pa.array([value]) for value in row]
    parquet.write_table(pa.Table.from_arrays(columns, names=list(names)), path)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("names", [["id", "mail", "Mail"], ["id", "mail", "mail"]])
@pytest.mark.parametrize("files", ["one", "a later one", "a later one of two kinds"])
def test_a_parquet_source(
    work: Path, caplog: pytest.LogCaptureFixture, files: str, names: List[str], version: str
) -> None:
    _parquet("in/b.parquet", names, [2, "a", "zebracorn"])
    if files == "a later one":
        _parquet("in/a.parquet", ["id", "mail"], [1, "a"])
    elif files != "one":
        _parquet("in/a.parquet", ["id", "mail", "mail_1"], [1, "a", "q"])
    assert _ran(_document(version, "parquet", COLUMNS, mask=["mail"]), work) == 0
    types, held = _held()
    assert list(types) == ["id", "mail"] and {len(row[1]) for row in held} == {64}
    assert len(_named(caplog)) == 1 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_a_parquet_source_with_objects(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """The fields of an object are no columns."""
    _parquet(
        "in/a.parquet", ["id", "o", "mail", "l", "mail_1"], [1, {"mail": 1}, "a", [{"x": 2}], "q"]
    )
    assert _ran(_document(version, "parquet", COLUMNS, mask=["mail"]), work) == 0
    assert list(_held()[0]) == ["id", "o", "mail", "l", "mail_1"] and _named(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["csv", "parquet", "ndjson"])
def test_a_rule_on_a_column_with_a_number_in_its_name(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    """DuckDB gives its name to the second ``mail``, and another one to it."""
    if kind == "csv":
        put("in/a.csv", "id,mail,mail,mail_1\n1,a,b,zebracorn\n")
    elif kind == "parquet":
        _parquet("in/a.parquet", ["id", "mail", "mail", "mail_1"], [1, "a", "b", "zebracorn"])
    else:
        _records("in/a.ndjson", [{"id": 1, "mail": "a", "Mail": "b", "mail_1": "zebracorn"}])
    columns = {**COLUMNS, "mail_1": "string"}
    assert _ran(_document(version, kind, columns, mask=["mail_1"]), work) == 0
    types, held = _held()
    assert [name.lower() for name in types] == ["id", "mail", "mail_1"] and len(held[0][2]) == 64
    assert "'mail_1_1'" in _named(caplog)[0] and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_a_rule_of_another_output(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    _records("in/a.ndjson", SOURCES["in one record"])
    document = _document(version, "ndjson", COLUMNS)
    other = {**document["exposes"][0], "exposeId": "second"}
    document["exposes"].append(_restricted({"exposes": [other]}, "mail")["exposes"][0])
    document["builds"][0]["outputs"].append("second")
    assert _ran(document, work) == 0
    assert list(_held()[0]) == ["id", "mail"]
    assert len(_named(caplog)) == 1 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", ["parquet", "csv"])
def test_a_column_that_the_file_has_already(
    work: Path, caplog: pytest.LogCaptureFixture, fmt: str, version: str
) -> None:
    """An append keeps the rows of the file as they are, and the run says so."""
    Path("out").mkdir()
    out = f"out/loans.{fmt}"
    duckdb.connect().execute(f"COPY (SELECT 0 AS id, 'x' AS mail, 'y' AS \"Mail_1\") TO '{out}'")
    _records("in/a.ndjson", SOURCES["in one record"])
    document = _document(
        version, "ndjson", COLUMNS, mode="incremental_append", mask=["mail"], fmt=fmt
    )
    assert _ran(document, work) == 0
    (line,) = [m for m in caplog.messages if m.startswith("duckdb.columns.stay_in_the_file")]
    assert "'Mail_1'" in line and "A run with mode full_refresh writes the file without it" in line
    assert len(duckdb.sql(f"SELECT * FROM '{out}'").fetchall()) == 3 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("columns", "fmt"),
    [(None, "parquet"), ({"json": "json"}, "json"), ({"json": "string"}, "csv")],
)
def test_a_restricted_key_of_records_that_land_as_one_map(
    work: Path, caplog: pytest.LogCaptureFixture, columns: Any, fmt: str, version: str
) -> None:
    """The map is a column without a rule."""
    rows = [{"id": n, "mail": "zebracorn", "Mail": "zebracorn", f"k{n}": n} for n in range(90)]
    _records("in/a.ndjson", rows)
    document = _document(version, "ndjson", columns or COLUMNS, fmt=fmt)
    if columns is None:
        _without_columns(document)
    assert _ran(_restricted(document, "mail"), work) == 0
    assert sum("duckdb.json.keys_left_out" in message for message in caplog.messages) == 1
    assert _written(work) == []
    read = {"parquet": "read_parquet", "json": "read_json_auto", "csv": "read_csv_auto"}[fmt]
    rows = duckdb.sql(f"SELECT CAST(to_json(json) AS VARCHAR) FROM {read}('out/loans.{fmt}')")
    texts = [row[0].replace("\\", "") for row in rows.fetchall()]
    assert len(texts) == 90 and all('"id":' in text and '"k' in text for text in texts)
    caplog.clear()
    document = _document(version, "ndjson", columns or COLUMNS, mask=["mail"], fmt=fmt)
    if columns is None:
        _without_columns(document)
    assert _ran(document, work) == 1


def _whole() -> Tuple[List[str], List[Any]]:
    """The columns of an output with each record in one column, and its rows."""
    found = duckdb.sql(f"SELECT * REPLACE (CAST(to_json(json) AS VARCHAR) AS json) FROM '{OUT}'")
    return found.columns, found.fetchall()


def _in_folders(document: Dict[str, Any]) -> Dict[str, Any]:
    document["builds"][0]["properties"]["source"]["streams"] = ["./in/*/*.ndjson"]
    return document


def _without_columns(document: Dict[str, Any]) -> Dict[str, Any]:
    del document["exposes"][0]["contract"]["schema"]
    return document


#: Records of which DuckDB makes one column, and what is left of the first one.
WHOLE_RECORDS: Dict[str, Any] = {
    "maps": ([{"id": n, "mail": "zebracorn", f"k{n}": n} for n in range(90)], {"id": 0, "k0": 0}),
    "an object and a text": ([{"id": 0, "mail": "zebracorn", "Mail": 1}, "a text"], {"id": 0}),
    "a key twice": (
        ['{"id": 0, "mail": 1, "mail": "zebracorn", "x": null}', "5"],
        {"id": 0, "x": None},
    ),
    "a key that is left": (
        [{"id": 0, "mail_1": "a", "o": {"mail": 2}}, 5],
        {"id": 0, "mail_1": "a", "o": {"mail": 2}},
    ),
}


def _lines(path: str, rows: Sequence[Any]) -> None:
    texts = [row if isinstance(row, str) and row[:1] in "{5" else json.dumps(row) for row in rows]
    put(path, "\n".join(texts) + "\n")


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("rule", ["masked", "restricted"])
@pytest.mark.parametrize("columns", [None, {"json": "json"}, {"json": "string"}])
@pytest.mark.parametrize("case", WHOLE_RECORDS)
def test_a_record_that_lands_as_a_whole_beside_a_folder(
    work: Path, caplog: pytest.LogCaptureFixture, case: str, columns: Any, rule: str, version: str
) -> None:
    """The folder ``mail=5`` is the column that the mask needs, and the record has a key too."""
    rows, first = WHOLE_RECORDS[case]
    _lines("in/mail=5/a.ndjson", rows)
    document = _in_folders(_document(version, "ndjson", columns or COLUMNS, mask=["mail"]))
    if rule == "restricted":
        document = _in_folders(_document(version, "ndjson", columns or COLUMNS))
        _restricted(document, "mail")
    if columns is None:
        _without_columns(document)
    assert _ran(document, work) == 0
    names, held = _whole()
    assert names == ["json", "mail"] and len(held) == len(rows)
    found = json.loads(held[0][0])
    assert (json.loads(found) if isinstance(found, str) else found) == first
    assert len(str(held[0][1])) == (64 if rule == "masked" else 1)
    told = sum("duckdb.json.keys_left_out" in message for message in caplog.messages)
    assert told == (case != "a key that is left") and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("rule", "key"),
    [
        ("stra\u00dfe", "STRASSE"),
        ("\u03bf\u03b4\u03bf\u03c2", "\u039f\u0394\u039f\u03a3"),
        ("\u00e9mail", "e\u0301MAIL"),
        ("mail", "MA\u0130L"),
    ],
)
def test_such_a_key_in_any_spelling(work: Path, rule: str, key: str, version: str) -> None:
    _records("in/a.ndjson", [{"id": n, key: "zebracorn", f"k{n}": n} for n in range(90)])
    document = _restricted(_document(version, "ndjson", {"json": "json"}), rule)
    assert _ran(document, work) == 0
    assert len(_whole()[1]) == 90 and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_such_a_key_in_a_record_that_is_no_object(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    _lines("in/a.ndjson", [{"id": 1}, [{"id": 2, "Mail": "zebracorn"}]])
    document = _document(version, "ndjson", {"json": "json"})
    assert _ran(_restricted(document, "mail"), work) == 1
    assert "Write each record as an object" in caplog.text and "zebracorn" not in caplog.text
    document = _restricted(_document(version, "ndjson", {"json": "json"}), "other")
    assert _ran(document, work) == 0 and len(_whole()[1]) == 2


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["ndjson", "csv", "parquet"])
def test_a_folder_with_a_number_in_its_name(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    Path("in/mail_1=5").mkdir(parents=True)
    if kind == "csv":
        put("in/mail_1=5/a.csv", "id,mail\n1,a\n")
    elif kind == "ndjson":
        _records("in/mail_1=5/a.ndjson", [{"id": 1, "mail": "a"}])
    else:
        _parquet("in/mail_1=5/a.parquet", ["id", "mail"], [1, "a"])
    document = _document(version, kind, COLUMNS, mask=["mail"])
    document["builds"][0]["properties"]["source"]["streams"] = [f"./in/*/*.{kind}"]
    assert _ran(document, work) == 0
    assert list(_held()[0]) == ["id", "mail", "mail_1"] and _held()[1][0][2] == 5
    assert _named(caplog) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("rule", ["masked", "restricted"])
@pytest.mark.parametrize("folder", ["mail_1", "Mail_1"])
def test_a_folder_with_the_name_that_the_other_spelling_gets(
    work: Path, caplog: pytest.LogCaptureFixture, folder: str, rule: str, version: str
) -> None:
    """DuckDB 1.5 calls the key ``Mail`` by this name, and gives the folder another number."""
    _lines(f"in/{folder}=5/a.ndjson", [{"id": 1, "mail": "a", "Mail": "zebracorn"}])
    document = _in_folders(_document(version, "ndjson", COLUMNS, mask=["mail"]))
    if rule == "restricted":
        document = _restricted(_in_folders(_document(version, "ndjson", COLUMNS)), "mail")
    assert _ran(document, work) == 0
    assert list(_held()[0])[:2] == ["id", "mail"] and len(_named(caplog)) == 1
    assert _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_a_record_with_another_key_twice(work: Path, version: str) -> None:
    """DuckDB 1.5 reads such a map, and 2.0 ends at it. An object it can cast to one."""
    rows: List[Any] = [{"id": n, "mail": "zebracorn", f"k{n}": n} for n in range(90)]
    _lines("in/a.ndjson", [*rows, '{"id": 90, "x": 1, "x": 2, "mail": "zebracorn"}'])
    document = _without_columns(_document(version, "ndjson", COLUMNS))
    assert _ran(_restricted(document, "mail"), work) == (1 if DUCKDB_2 else 0)
    if not DUCKDB_2:
        assert len(_whole()[1]) == 91 and json.loads(_whole()[1][-1][0])["x"] in (1, 2)
    assert _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("fmt", ["parquet", "csv", "json"])
def test_a_source_that_is_corrected_later(
    work: Path, caplog: pytest.LogCaptureFixture, fmt: str, version: str
) -> None:
    """The file has the column from a run of an earlier release, and this source has no such key."""
    Path("out").mkdir()
    out = f"out/loans.{fmt}"
    duckdb.connect().execute(f"COPY (SELECT 0 AS id, 'x' AS mail, 'y' AS \"Mail_1\") TO '{out}'")
    _records("in/a.ndjson", [{"id": 1, "mail": "a"}])
    columns = {**COLUMNS, "Mail_1": "string"}
    document = _document(
        version, "ndjson", columns, mode="incremental_append", mask=["mail"], fmt=fmt
    )
    assert _ran(document, work) == 0
    (line,) = [m for m in caplog.messages if m.startswith("duckdb.columns.stay_in_the_file")]
    assert "column 'Mail_1'" in line and "mode full_refresh" in line


@pytest.mark.parametrize("version", VERSIONS)
def test_a_row_that_a_check_rejects(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    rows = SOURCES["in one record"] + [{"id": 30, "mail": "c", "Mail": "zebracorn"}]
    _records("in/a.ndjson", rows)
    gate = {"rule": "range", "column": "id", "min": 0, "max": 9, "severity": "error"}
    assert _ran(_document(version, "ndjson", COLUMNS, mask=["mail"], gate=gate), work) == 0
    assert [row[0] for row in _held()[1]] == [1, 2]
    letters = [path.read_text() for path in Path(".fluid").rglob("*.ndjson")]
    assert any('"id": 30' in text for text in letters) and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_each_with_a_rule_of_its_own(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    _records("in/a.ndjson", SOURCES["in one record"])
    assert _ran(_document(version, "ndjson", COLUMNS, mask=["mail", "Mail_1"]), work) == 0
    types, held = _held()
    assert list(types) == ["id", "mail", "Mail_1"] and len(held[0][2]) == 64
    assert _named(caplog) == [] and _written(work) == []


@pytest.mark.parametrize("version", VERSIONS)
def test_columns_without_a_rule(work: Path, caplog: pytest.LogCaptureFixture, version: str) -> None:
    _records("in/a.ndjson", SOURCES["in one record"])
    assert _ran(_document(version, "ndjson", COLUMNS), work) == 0
    assert list(_held()[0]) == ["id", "mail", "Mail_1"] and _named(caplog) == []


#: The columns of a read, the keys of its records where they are others, and the columns that are
#: another spelling of ``mail``, ``\u00e9mail`` or ``stra\u00dfe``.
NAMES = [
    (["id", "mail", "Mail_1"], ["id", "mail", "Mail"], ["Mail_1"]),
    (["id", "Mail", "mail_1"], ["id", "Mail", "mail"], ["mail_1"]),
    (["id", "Mail", "mail_1"], None, []),
    (["id", "mail", "mail_1"], None, []),
    (["Mail_1", "id", "mail"], None, []),
    (["id", "mail", "mail_1", "Mail_1_1"], ["id", "mail", "mail_1", "Mail"], ["Mail_1_1"]),
    (["id", "mail", "Mail_1", "mail_1_1"], ["id", "mail", "Mail", "mail_1"], ["Mail_1"]),
    # Each of the two can be the key Mail.
    (["mail", "Mail_1", "Mail_1_1"], ["mail", "Mail", "Mail_1"], ["Mail_1", "Mail_1_1"]),
    (["id", "MAIL"], None, []),
    (["id", "mail_x", "x_Mail_1"], None, []),
    (["_1", "Mail_", "mail"], None, []),
    (["id", "\u00e9mail", "\u00c9mail"], None, ["\u00c9mail"]),
    (["id", "e\u0301mail"], None, ["e\u0301mail"]),
    (["id", "MA\u0130L"], None, ["MA\u0130L"]),
    (["id", "stra\u00dfe", "STRASSE"], None, ["STRASSE"]),
]


@pytest.mark.parametrize(("names", "keys", "others"), NAMES)
def test_the_names_of_the_others(
    work: Path, names: List[str], keys: Optional[List[str]], others: List[str]
) -> None:
    _records("in/a.ndjson", [dict.fromkeys(keys or names, 1)])
    told = told_by(duckdb.connect(), "json", "SELECT * FROM read_json_auto('in/a.ndjson')")
    assert other_spellings(names, {"mail", "\u00e9mail", "stra\u00dfe"}, told) == others


def test_the_source_is_asked_only_where_a_name_can_be_another_spelling() -> None:
    def told(*args: Any) -> Any:
        raise AssertionError("asked")

    assert other_spellings(["id", "Mail", "mail_x", "v_1", "v_2"], {"mail"}, told) == []
    with pytest.raises(AssertionError, match="asked"):
        other_spellings(["id", "mail", "mail_1"], {"mail"}, told)


@pytest.mark.parametrize("kind", ["sqlite", "mysql", "mariadb"])
def test_a_database_without_two_such_names(kind: str) -> None:
    told = told_by(None, kind, "SELECT * FROM db.main.loans")
    assert other_spellings(["id", "Mail", "mail_1"], {"mail"}, told) == []


@pytest.mark.parametrize(
    ("columns", "others"),
    [
        (["id", "mail", "Mail", "mail_1"], ["Mail_1"]),
        (["id", "mail", "mail_1"], []),
        (["id", "Mail", "mail_1"], []),
    ],
)
def test_a_postgres_table(columns: List[str], others: List[str]) -> None:
    """Postgres can have both names, and says which is which."""
    called = ["id", "mail", "Mail_1", "mail_1_1"] if len(columns) == 4 else columns

    class Server:
        def execute(self, sql: str) -> Any:
            assert sql.startswith("FROM postgres_query('pg_x', ") and "''public''" in sql
            return self

        def fetchall(self) -> Any:
            return [(name,) for name in columns]

    told = told_by(Server(), "postgres", "SELECT * FROM pg_x.public.loans")
    assert other_spellings(called, {"mail"}, told) == others


def test_the_columns_with_a_rule() -> None:
    masking = [{"column": "Mail", "strategy": "hash"}]
    expose = _restricted({"exposes": [{"exposeId": "e"}]}, "Tel", "zip")["exposes"][0]
    expose["policy"]["privacy"] = {"masking": masking}
    assert secret_columns(expose) == {"mail", "tel", "zip"}
    for odd in (
        None,
        {},
        {"policy": None},
        {"policy": {"authz": {"columnRestrictions": [None, {}]}}},
    ):
        assert secret_columns(odd) == frozenset()


def test_fluid_mask(work: Path, capsys: pytest.CaptureFixture) -> None:
    import logging

    import yaml

    import fluid_build.cli as cli_mod
    from fluid_build._contract_loader import CLIError
    from fluid_build.cli.mask_cmd import run

    document = _document(VERSIONS[-1], "ndjson", COLUMNS, mask=["mail"])
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    _records("records/loans.jsonl", SOURCES["in one record"])
    command = ["mask", "contract.fluid.yaml", "--in", "records", "--out", "masked"]
    assert run(cli_mod.build_parser().parse_args(command), logging.getLogger("test")) == 0
    said = " ".join(capsys.readouterr().out.split())
    assert "loans: column 'Mail_1' left out. It is another spelling of a column that" in said
    rows = duckdb.sql("SELECT * FROM 'masked/loans.parquet' ORDER BY id")
    assert rows.columns == ["id", "mail"] and len(rows.fetchall()[0][1]) == 64
    written = json.loads(Path("masked/masking.json").read_text())
    assert written["exposes"]["loans"]["leftOut"] == ["Mail_1"]
    # A record that lands as a whole, in a folder with the name of the masked column.
    _records("mail=5/loans.jsonl", [{"id": n, "mail": "zebracorn", f"k{n}": n} for n in range(90)])
    command = ["mask", "contract.fluid.yaml", "--in", "mail=5", "--out", "other"]
    with pytest.raises(CLIError) as refused:
        run(cli_mod.build_parser().parse_args(command), logging.getLogger("test"))
    assert "holds a key that the contract masks" in str(refused.value.context)
    assert not list(Path("other").rglob("*.parquet"))
