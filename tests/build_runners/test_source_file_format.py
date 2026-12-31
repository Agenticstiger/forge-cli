# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A source without ``reader.format`` is read by the ending of its file name. A JSON or Parquet
file was read as a CSV before, so no usable row landed and the run still succeeded."""

from __future__ import annotations

import gzip
import io
import json
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._source_format import source_file_format  # noqa: E402
from fluid_build.build_runners.dlt.runner import (  # noqa: E402
    _make_filesystem_source,
    _read_json,
    _rows_loaded,
    _warn_no_row_landed,
    execute_dlt_build,
)
from tests._dlt_stand_in import stand_in_for_dlt  # noqa: E402

from .test_duckdb_csv_declared_types import (  # noqa: E402
    PREVIEW,
    contract,
    landed,
    load,
    put,
    records,
    work,  # noqa: F401 - a fixture
)

COLUMNS = {"id": "bigint", "email": "string"}
PEOPLE = [{"id": 1, "email": "a@example.org"}, {"id": 2, "email": "b@example.org"}]
ROWS = [("1", "a@example.org"), ("2", "b@example.org")]
LIST = json.dumps(PEOPLE)
LINES = "".join(json.dumps(row) + "\n" for row in PEOPLE)
CSV = "id,email\n1,a@example.org\n2,b@example.org\n"


def people(
    stream: str,
    version: str = "0.7.4",
    *,
    reader: Optional[Dict[str, Any]] = None,
    columns: Optional[Dict[str, str]] = None,
    streams: Optional[List[str]] = None,
) -> Dict[str, Any]:
    document = contract(version, columns=columns or COLUMNS, streams=streams or [stream])
    if reader is not None:
        document["builds"][0]["properties"]["source"]["reader"] = reader
    return document


def put_parquet(path: str) -> None:
    put("in.csv", CSV)
    con = duckdb.connect()
    try:
        con.execute(f"COPY (SELECT * FROM read_csv_auto('in.csv')) TO '{path}' (FORMAT parquet)")
    finally:
        con.close()


@pytest.mark.parametrize("version", ["0.7.4", PREVIEW])
@pytest.mark.parametrize(
    "name,text",
    [
        ("people.json", LIST),
        ("people.ndjson", LINES),
        ("people.jsonl", LINES),
        ("PEOPLE.JSON", LIST),
    ],
)
def test_a_json_file_lands_its_rows(work: Path, version: str, name: str, text: str) -> None:
    put(name, text)
    assert load(people(f"./{name}", version), work) == 0, records(work)
    assert landed()[1] == ROWS


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("people.json.gz", LIST),
        ("PEOPLE.JSON.GZ", LIST),
        ("people.ndjson.GZ", LINES),
        ("people.csv.gz", CSV),
        ("PEOPLE.CSV.GZ", CSV),
    ],
)
def test_a_compressed_file_lands_its_rows(work: Path, name: str, text: str) -> None:
    Path(name).write_bytes(gzip.compress(text.encode("utf-8")))
    assert load(people(f"./{name}"), work) == 0, records(work)
    assert landed()[1] == ROWS


def test_a_compression_the_contract_names_wins_over_the_ending(work: Path) -> None:
    put("PEOPLE.CSV.GZ", CSV)
    source = people("./PEOPLE.CSV.GZ", reader={"format": "csv", "options": {"compression": "none"}})
    assert load(source, work) == 0, records(work)
    assert landed()[1] == ROWS


@pytest.mark.parametrize("name", ["people.parquet", "people.pq"])
def test_a_parquet_file_lands_its_rows(work: Path, name: str) -> None:
    put_parquet(name)
    assert load(people(f"./{name}"), work) == 0, records(work)
    assert landed()[1] == ROWS


def test_reader_options_without_a_format_leave_the_ending_to_decide(work: Path) -> None:
    put("people.json", LIST)
    assert load(people("./people.json", reader={"options": {}}), work) == 0, records(work)
    assert landed()[1] == ROWS


def test_each_stream_is_read_by_its_own_ending(work: Path) -> None:
    put("people.json", LIST)
    put("others.csv", CSV)
    streams = ["./people.json", "./others.csv"]
    assert load(people("", PREVIEW, streams=streams), work) == 0, records(work)
    for name in ("people.json", "others.csv"):
        assert landed(f"out/{name}.parquet")[1] == ROWS


def test_the_address_of_the_source_decides_for_the_stream(work: Path) -> None:
    put("people.json", LIST)
    document = people("people")
    document["builds"][0]["properties"]["source"]["connection"] = {"uri": "./people.json"}
    assert load(document, work) == 0, records(work)
    assert landed()[1] == ROWS


@pytest.mark.parametrize("name", ["people.json", "people.parquet", "people.avro"])
def test_the_format_the_contract_names_wins(work: Path, name: str) -> None:
    put(name, CSV)
    assert load(people(f"./{name}", reader={"format": "csv"}), work) == 0, records(work)
    assert landed()[1] == ROWS


@pytest.mark.parametrize("version", ["0.7.4", PREVIEW])
@pytest.mark.parametrize("name", ["people.csv", "people.tsv", "people.txt", "people", "p.dat"])
def test_any_other_file_is_read_as_csv(work: Path, version: str, name: str) -> None:
    put(name, CSV)
    assert load(people(f"./{name}", version), work) == 0, records(work)
    assert landed()[1] == ROWS


@pytest.mark.parametrize("name", ["people.csv", "people.dat"])
def test_a_csv_still_gets_the_declared_types(work: Path, name: str) -> None:
    put(name, "id,zip\n1,01067\n")
    columns = {"id": "integer", "zip": "string"}
    assert load(people(f"./{name}", PREVIEW, columns=columns), work) == 0, records(work)
    assert landed() == ({"id": "INTEGER", "zip": "VARCHAR"}, [("1", "01067")])


@pytest.mark.parametrize("ending", ["avro", "orc", "xlsx", "avro.gz"])
def test_an_ending_the_engine_cannot_read_stops_the_build(work: Path, ending: str) -> None:
    put("people.csv", CSV)
    put(f"more.{ending}", CSV)
    streams = ["./people.csv", f"./more.{ending}"]
    assert load(people("", streams=streams), work) == 1
    said = records(work)
    assert f"./more.{ending} ends in .{ending.split('.')[0]}, a format that is not read" in said
    assert "source.reader.format" in said
    assert not (work / "out").exists()


@pytest.mark.parametrize(
    "address,fmt",
    [
        ("./people.json", "json"),
        ("people.NDJSON", "json"),
        ("people.jsonl.zst", "json"),
        ("people.json.bz2", "json"),
        ("people.parquet", "parquet"),
        ("people.PQ", "parquet"),
        ("people.csv.gz", "csv"),
        ("people.tsv", "csv"),
        ("people.txt", "csv"),
        ("./data/*.json", "json"),
        ("./data/*", "csv"),
        ("./data.json/people", "csv"),
        ("people.gz", "csv"),
        ("people.dat", "csv"),
        ("people", "csv"),
        ("people.avro", "avro"),
        ("people.orc", "orc"),
        ("people.xlsx", "xlsx"),
        ("https://example.org/people.json?x=1", "json"),
        ("HTTP://example.org/people.parquet#part", "parquet"),
        ("https://example.org/export?file=people.json", "csv"),
        ("https://example.org/people.csv?as=.json", "csv"),
        ("https://example.json", "csv"),
        ("s3://bucket/path/people.json", "json"),
    ],
)
def test_the_format_of_a_file(address: str, fmt: str) -> None:
    assert source_file_format(None, address) == fmt
    assert source_file_format("", address) == fmt
    assert source_file_format("ndjson", address) == "ndjson"


def stand_in_for_dlt_files(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """The functions put between dlt's files and their reader."""
    maps: List[Any] = []

    class Files:
        def __or__(self, reader: str) -> str:
            return reader

        def add_map(self, function: Any) -> None:
            maps.append(function)

    stand_in_for_dlt(monkeypatch, transformer=lambda name: lambda function: name)
    module = ModuleType("dlt.sources.filesystem")
    vars(module).update(
        filesystem=lambda **_: Files(),
        read_csv=lambda: "csv",
        read_jsonl=lambda: "jsonl",
        read_parquet=lambda: "parquet",
    )
    monkeypatch.setitem(sys.modules, "dlt.sources", ModuleType("dlt.sources"))
    monkeypatch.setitem(sys.modules, "dlt.sources.filesystem", module)
    return maps


@pytest.mark.parametrize(
    "uri,marked",
    [("in/P.CSV.GZ", True), ("in/*.json.GZ", True), ("in/p.csv.gz", False), ("in/P.CSV", False)],
)
def test_dlt_is_told_of_a_compressed_file_named_in_capitals(
    monkeypatch: pytest.MonkeyPatch, uri: str, marked: bool
) -> None:
    maps = stand_in_for_dlt_files(monkeypatch)
    _make_filesystem_source({"uri": uri}, {})
    found = [function({"file_name": "P.CSV.GZ", "encoding": None}) for function in maps]
    assert found == ([{"file_name": "P.CSV.GZ", "encoding": "gzip"}] if marked else [])


@pytest.mark.parametrize(
    "uri,reader,read_with",
    [
        ("in/people.json", {}, "_read_jsonl"),
        ("in/people.json.gz", {}, "_read_jsonl"),
        ("in/people.dat", {"format": "json"}, "_read_jsonl"),
        ("in/people.ndjson", {}, "jsonl"),
        ("in/people.json", {"format": "ndjson"}, "jsonl"),
        ("in/people.parquet", {"format": None, "options": {}}, "parquet"),
        ("in/people.dat", {}, "csv"),
        ("in/people.json", {"format": "csv"}, "csv"),
    ],
)
def test_dlt_reads_a_file_by_its_ending(
    monkeypatch: pytest.MonkeyPatch, uri: str, reader: Dict[str, Any], read_with: str
) -> None:
    stand_in_for_dlt_files(monkeypatch)
    assert _make_filesystem_source({"uri": uri}, reader) == read_with


def test_dlt_refuses_an_ending_it_cannot_read(monkeypatch: pytest.MonkeyPatch) -> None:
    stand_in_for_dlt_files(monkeypatch)
    with pytest.raises(ValueError, match=r"ends in \.avro.*source\.reader\.format"):
        _make_filesystem_source({"uri": "in/people.avro"}, {})


def warnings_of(caplog: pytest.LogCaptureFixture, what: str) -> List[str]:
    """The text of each warning the source check ``what`` gave."""
    return [
        record.getMessage().split(f".source.{what} ", 1)[1]
        for record in caplog.records
        if record.levelno == logging.WARNING and f".source.{what} " in record.getMessage()
    ]


UNNAMED = (
    "The name of {} does not say its format, so it is read as CSV. Say the format in "
    "source.reader.format."
)
MISPLACED = (
    "source.connection.format is not read for a file source: name the format in "
    "source.reader.format."
)
NO_ROW = "No row landed from {}, which has {} bytes. If it holds only a header, nothing is missing."


@pytest.mark.parametrize("name", ["people", "people.dat", "people.dat.gz"])
def test_a_name_that_says_no_format_is_read_as_csv_and_warned_of(
    work: Path, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    data = gzip.compress(CSV.encode("utf-8")) if name.endswith(".gz") else CSV.encode("utf-8")
    Path(name).write_bytes(data)
    assert load(people(f"./{name}"), work) == 0, records(work)
    assert landed()[1] == ROWS
    assert warnings_of(caplog, "format") == [UNNAMED.format(f"./{name}")]


@pytest.mark.parametrize(
    "name,reader",
    [("people.csv", None), ("people.json", None), ("p.dat", {"format": "csv"})],
)
def test_no_warning_where_the_format_is_said(
    work: Path, caplog: pytest.LogCaptureFixture, name: str, reader: Optional[Dict[str, Any]]
) -> None:
    put(name, LIST if name.endswith(".json") else CSV)
    assert load(people(f"./{name}", reader=reader), work) == 0, records(work)
    assert warnings_of(caplog, "format") == []
    assert warnings_of(caplog, "no_row_landed") == []


def with_connection_format(document: Dict[str, Any], word: str) -> Dict[str, Any]:
    document["builds"][0]["properties"]["source"]["connection"] = {"format": word}
    return document


@pytest.mark.parametrize(
    "name,word,reader",
    [
        ("people.csv", "csv", None),
        ("people.csv", "parquet", None),
        ("people.csv", "xlsx", None),
        ("people.json", "csv", None),
        ("people.json", "ndjson", None),
        ("people.csv", "parquet", {"format": "csv"}),
        ("people.dat", "CSV", None),
        ("people", "tsv", None),
        ("people.dat", "txt", None),
    ],
)
def test_a_format_in_the_wrong_place_is_warned_of_once(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    name: str,
    word: str,
    reader: Optional[Dict[str, Any]],
) -> None:
    put(name, LINES if name.endswith(".json") else CSV)
    document = with_connection_format(people(f"./{name}", reader=reader), word)
    assert load(document, work) == 0, records(work)
    assert landed()[1] == ROWS
    assert warnings_of(caplog, "format") == [MISPLACED]


def test_a_word_that_is_no_format_leaves_the_name_to_be_warned_of(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    put("people.dat", CSV)
    document = with_connection_format(people("./people.dat"), "delimited")
    assert load(document, work) == 0, records(work)
    assert warnings_of(caplog, "format") == [MISPLACED, UNNAMED.format("./people.dat")]


@pytest.mark.parametrize(
    "name,word,said",
    [
        (
            "people.dat",
            "json",
            "says json, is not read for a file source. Write " "source.reader.format: json.",
        ),
        (
            "people",
            "jsonl",
            "says jsonl, is not read for a file source. Write " "source.reader.format: ndjson.",
        ),
        (
            "people.dat",
            "pq",
            "says pq, is not read for a file source. Write " "source.reader.format: parquet.",
        ),
        (
            "people.dat",
            "xlsx",
            "is not read for a file source, says xlsx. An acquisition build "
            "does not read xlsx: give it a CSV, JSON or Parquet file.",
        ),
    ],
)
def test_another_format_in_the_wrong_place_stops_the_build(
    work: Path, name: str, word: str, said: str
) -> None:
    put("first.csv", CSV)
    put(name, CSV)
    document = with_connection_format(people("", streams=["./first.csv", f"./{name}"]), word)
    assert load(document, work) == 1
    start = f"./{name}: the name does not say the format, and source.connection.format, which "
    assert start + said in records(work)
    assert not (work / "out").exists()


def incremental(name: str, columns: Dict[str, str]) -> Dict[str, Any]:
    return contract(
        "0.7.4",
        columns=columns,
        streams=[f"./{name}"],
        mode="incremental_append",
    )


def test_an_incremental_run_warns_until_it_has_a_position(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    put("people.csv", "id,email\n")
    document = incremental("people.csv", {"id": "string", "email": "string"})
    source = document["builds"][0]["properties"]["source"]
    source["reader"] = {"format": "csv", "options": {"header": True}}
    assert load(document, work) == 0, records(work)
    assert warnings_of(caplog, "no_row_landed") == [NO_ROW.format("./people.csv", 9)]


def test_an_incremental_run_that_finds_nothing_new_does_not_warn(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    put("people.csv", CSV)
    document = incremental("people.csv", COLUMNS)
    assert load(document, work) == 0, records(work)
    assert load(document, work) == 0, records(work)
    assert warnings_of(caplog, "no_row_landed") == []


@pytest.mark.parametrize("queue", [True, False])
@pytest.mark.parametrize("text,warned", [(CSV, False), ("id,email\n", True)])
def test_rows_that_were_all_rejected_are_not_warned_of(
    work: Path, caplog: pytest.LogCaptureFixture, text: str, warned: bool, queue: bool
) -> None:
    put("people.csv", text)
    document = people(
        "./people.csv",
        reader={"format": "csv", "options": {"header": True}},
        columns={"id": "string", "email": "string"} if warned else COLUMNS,
    )
    gate = {"rule": "regex", "column": "email", "pattern": "^nobody$", "severity": "error"}
    properties = document["builds"][0]["properties"]
    properties["quality"] = {"gates": [gate], "onError": "route_to_dlq" if queue else "best_effort"}
    properties["delivery"] = {"dlq": {"enabled": queue}}
    assert load(document, work) == 0, records(work)
    assert landed()[1] == []
    assert bool(warnings_of(caplog, "no_row_landed")) is warned


@pytest.mark.parametrize("version", ["0.7.4", PREVIEW])
@pytest.mark.parametrize("name", ["people.csv", "people.dat"])
def test_a_file_of_which_no_row_landed_is_warned_of(
    work: Path, caplog: pytest.LogCaptureFixture, version: str, name: str
) -> None:
    put(name, "id,email\n")
    document = people(
        f"./{name}",
        version,
        reader={"format": "csv", "options": {"header": True}},
        columns={"id": "string", "email": "string"},
    )
    assert load(document, work) == 0, records(work)
    assert landed()[1] == []
    assert warnings_of(caplog, "no_row_landed") == [NO_ROW.format(f"./{name}", 9)]


def test_one_warning_for_a_file_that_several_streams_read(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    put("people.json", "[]")
    document = people("", streams=["one", "two"])
    document["builds"][0]["properties"]["source"]["connection"] = {"uri": "./people.json"}
    load(document, work)
    assert warnings_of(caplog, "no_row_landed") == [NO_ROW.format("./people.json", 2)]


def test_dlt_gives_the_same_warnings_and_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stand_in_for_dlt_files(monkeypatch)
    assert _make_filesystem_source({"uri": "in/p.dat", "format": "csv"}, {}) == "csv"
    assert warnings_of(caplog, "format") == [MISPLACED]
    with pytest.raises(ValueError, match="source.connection.format, which says json"):
        _make_filesystem_source({"uri": "in/p.dat", "format": "json"}, {})


def test_dlt_warns_that_no_row_landed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    (tmp_path / "p.csv").write_text("id\n", encoding="utf-8")
    _warn_no_row_landed("p.csv", tmp_path, "full_refresh")
    (tmp_path / "empty.csv").write_text("", encoding="utf-8")
    _warn_no_row_landed("empty.csv", tmp_path, "full_refresh")
    _warn_no_row_landed("https://user@example.org/p.csv?token=x", tmp_path, "full_refresh")
    for mode in ("incremental_append", "cdc"):
        _warn_no_row_landed("p.csv", tmp_path, mode)
    assert warnings_of(caplog, "no_row_landed") == [
        NO_ROW.format("p.csv", 3),
        "No row landed from https://example.org/p.csv. If it holds only a header, nothing "
        "is missing.",
    ]


@pytest.mark.parametrize(
    "counts,loaded",
    [
        ({"_dlt_pipeline_state": 1, "_read_csv": 2}, 2),
        ({"_read_jsonl": 2, "_read_jsonl__tags": 5}, 2),
        ({"_dlt_pipeline_state": 1, "_read_csv": 0}, 0),
        ({"_dlt_pipeline_state": 1}, 0),
        ({}, 0),
        (None, None),
    ],
)
def test_dlt_counts_the_rows_it_loaded(
    counts: Optional[Dict[str, int]], loaded: Optional[int]
) -> None:
    info = None if counts is None else SimpleNamespace(row_counts=counts)
    trace = SimpleNamespace(last_normalize_info=info)
    assert _rows_loaded(SimpleNamespace(last_trace=trace)) == loaded


@pytest.mark.parametrize(
    "text,pages",
    [
        (LIST, [PEOPLE]),
        (json.dumps(PEOPLE, indent=2), [PEOPLE]),
        ("\n " + LIST, [PEOPLE]),
        ("\ufeff" + LIST, [PEOPLE]),
        ("[]", []),
        (LINES, [PEOPLE]),
        (json.dumps(PEOPLE[0]), [[PEOPLE[0]]]),
        (json.dumps(PEOPLE[0], indent=2), [[PEOPLE[0]]]),
        ("[1, 2]\n[3, 4]\n", [[[1, 2], [3, 4]]]),  # JSON lines, each one a list
        (LIST + "\n\n", [PEOPLE]),
        ("", []),
    ],
)
def test_the_dlt_reader_of_a_json_file(
    monkeypatch: pytest.MonkeyPatch, text: str, pages: List[Any]
) -> None:
    common = ModuleType("dlt.common")
    vars(common)["json"] = SimpleNamespace(loadb=json.loads)
    stand_in_for_dlt_files(monkeypatch)
    monkeypatch.setitem(sys.modules, "dlt.common", common)
    file = SimpleNamespace(open=lambda: io.BytesIO(text.encode("utf-8")))
    assert list(_read_json([file])) == pages
    rows = [{"id": n} for n in range(5)]
    for long in (json.dumps(rows), "".join(json.dumps(row) + "\n" for row in rows)):
        file = SimpleNamespace(open=lambda long=long: io.BytesIO(long.encode("utf-8")))
        assert list(_read_json([file], chunksize=2)) == [rows[:2], rows[2:4], rows[4:]]


@pytest.mark.parametrize(
    "name",
    [
        "list.json",
        "list.json.gz",
        "pretty.json",
        "lines.json",
        "one.json",
        "one_pretty.json",
        "p.ndjson.gz",
        "p.parquet",
        "p.csv",
        "LIST.JSON.GZ",
        "P.NDJSON.GZ",
        "P.CSV.GZ",
    ],
)
def test_a_real_dlt_lands_the_rows(work: Path, caplog: pytest.LogCaptureFixture, name: str) -> None:
    pytest.importorskip("dlt")
    texts = {
        "list": LIST,
        "pretty": json.dumps(PEOPLE, indent=2),
        "one": json.dumps(PEOPLE[0]),
        "one_pretty": json.dumps(PEOPLE[0], indent=2),
    }
    small = name.lower()
    text = texts.get(small.split(".")[0], CSV if ".csv" in small else LINES)
    count = 1 if name.startswith("one") else 2
    if name.endswith(".parquet"):
        put_parquet(name)
    elif small.endswith(".gz"):
        Path(name).write_bytes(gzip.compress(text.encode("utf-8")))
    else:
        put(name, text)
    document = people(name)
    build = document["builds"][0]
    build["engine"] = "dlt"
    build["properties"] = {
        "source": {
            "kind": "filesystem",
            "mode": "full_refresh",
            "connection": {"uri": str(work / name)},
        },
        "sink": {"format": "parquet"},
        "dlt": {},
    }
    document["exposes"][0]["binding"]["location"] = {"path": str(work / "out" / "people.duckdb")}
    assert execute_dlt_build(build, document, work) == 0, records(work)
    con = duckdb.connect(str(work / "out" / "people.duckdb"), read_only=True)
    try:
        landed_tables = {}
        for schema, table in con.execute(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE NOT starts_with(table_name, '_dlt')"
        ).fetchall():
            found = con.execute(f'SELECT * FROM "{schema}"."{table}" ORDER BY id')
            columns = [c[0] for c in found.description if not c[0].startswith("_dlt")]
            landed_tables[table] = (columns, len(found.fetchall()))
    finally:
        con.close()
    reader = {"parquet": "_read_parquet", "csv": "_read_csv"}.get(small.split(".")[1])
    assert landed_tables == {reader or "_read_jsonl": (["id", "email"], count)}
    assert f'"records_total": {count}' in records(work)
    assert warnings_of(caplog, "no_row_landed") == []
