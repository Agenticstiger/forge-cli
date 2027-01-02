# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Sources that a look at every row can trip over. A contract before FLUID 0.8 lands them as it did,
and from 0.8 on nothing of them is lost without a word."""

from __future__ import annotations

import csv
import json
import shutil
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import PartialFailureError  # noqa: E402
from fluid_build.build_runners.duckdb import _late_csv, _late_values  # noqa: E402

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
    _told,
    work,
)

LARGE = 2**53 + 1


def _said(work: Path) -> str:
    return " ".join(records(work).split())


def _csv(path: str, header: str, first: str, *last: str, rows: int = MANY) -> None:
    """``rows`` rows ``0,first`` and so on, and the ``last`` ones as they are."""
    put(
        path,
        f"{header}\n" + "".join(f"{n},{first}\n" for n in range(rows)) + "\n".join(last) + "\n",
    )


def _parquet(**files: str) -> None:
    con = duckdb.connect()
    Path("in").mkdir(exist_ok=True)
    for name, columns in files.items():
        con.execute(f"COPY (SELECT {columns}) TO 'in/{name}.parquet' (FORMAT parquet)")


# ── Names of columns ─────────────────────────────────────────────────────

NAMES = [
    "{x}",
    "{0}",
    "a{",
    "${y}",
    "{{a}}",
    "{side:>4000000}",
    "a\tb",
    "a\nb",
    'q"x',
    "w",
    "t",
    "%s",
]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("kind", ["one csv", "two csv", "json", "parquet"])
def test_a_column_with_an_odd_name_beside_a_late_value(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, name: str, version: str
) -> None:
    """A brace was read as the field of a format, and a line end in a header of a spreadsheet was
    refused: a load that 0.59.0 landed stopped, or 3.7 was 4 from FLUID 0.8 on."""
    spelled = '"' + name.replace('"', '""') + '"'
    if kind == "one csv":
        _csv("in/a.csv", f"id,{spelled},v", "1,5", f"{MANY},1,3.7")
    elif kind == "two csv":
        put("in/a.csv", f"id,{spelled}\n1,1\n")
        put("in/b.csv", f"id,{spelled},v\n2,1,3.7\n")
    elif kind == "json":
        _files([{"id": n, name: 1, "v": 5 if n < 39 else 3.7} for n in range(40)])
    else:
        _parquet(
            a=f"1::BIGINT AS id, 1 AS {spelled}", b=f"2::BIGINT AS id, 1 AS {spelled}, 3.7 AS v"
        )
    assert _ran(_document(version, kind.split()[-1].replace("json", "ndjson")), work) == 0
    types, held = _held()
    assert list(types) == ["id", name, "v"] and float(held[-1][2]) == 3.7
    assert {row[1] for row in held} == {1} and _told(caplog) == []


# ── What cannot be read ──────────────────────────────────────────────────


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("keys", ['{"a": 1, "a": 2}', '{"a": 1, "A": 2}'], ids=["twice", "case"])
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_a_late_object_that_duckdb_cannot_read(
    work: Path, caplog: pytest.LogCaptureFixture, mode: str, keys: str, version: str
) -> None:
    _files([{"id": n, "v": 5} for n in range(39)])
    put("in/p39.ndjson", f'{{"id": 39, "v": 3.7, "o": {keys}}}\n')
    code = _ran(_document(version, "ndjson", mode=mode), work)
    if version == PREVIEW:
        assert code == 1 and not OUT.exists()
        assert "what comes late in the files could not be looked at" in _said(work)
        return
    assert code == 0 and len(_held()[1]) == 40
    assert [m for m in caplog.messages if "later_values_not_checked" in m]


class _Flaky:
    """A server of one file that answers the request ``fails`` with 404."""

    def __init__(self, folder: Path, fails: int) -> None:
        self.asked = 0
        served = self

        class Handler(SimpleHTTPRequestHandler):
            def send_head(self) -> Any:
                served.asked += 1
                if served.asked == fails:
                    self.send_error(404)
                    return None
                return super().send_head()

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(folder)))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def httpfs() -> Iterator[None]:
    probe = duckdb.connect()
    try:
        probe.execute("SET autoinstall_known_extensions=false")
        probe.execute("LOAD httpfs")
    except duckdb.Error:
        pytest.skip("DuckDB's httpfs extension is not installed here")
    yield


@pytest.mark.usefixtures("httpfs")
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize("fails", range(1, 13))
def test_an_address_that_fails_once(
    work: Path, caplog: pytest.LogCaptureFixture, fails: int, declared: bool, version: str
) -> None:
    """At whichever request: the fraction lands, or the run stops, or before 0.8 it says so."""
    _csv("served/p.csv", "id,v", "5", f"{MANY},3.7")
    flaky = _Flaky(work / "served", fails)
    try:
        document = contract(version, columns={"id": "bigint"}, streams=["p"])
        if not declared:
            del document["exposes"][0]["contract"]["schema"]
        source = document["builds"][0]["properties"]["source"]
        address = f"{flaky.address}/p.csv"
        source.update(kind="http", connection={"uri": address}, reader={"format": "csv"})
        code = _ran(document, work)
    finally:
        flaky.server.shutdown()
        flaky.server.server_close()
    if code == 0 and _held()[1][-1][1] != 3.7:
        assert version == BEFORE
        assert [m for m in caplog.messages if "later_values_not_checked" in m]


@pytest.mark.parametrize(("fails", "ends"), [(1, "drift"), (2, "drift"), (4, 1)])
def test_a_look_that_fails_at_the_schema_gate(
    work: Path, monkeypatch: pytest.MonkeyPatch, fails: int, ends: Any
) -> None:
    """The gate goes on without a source that it cannot read, and a load that read it then landed
    a column that the gate refuses. There are two ways to read the files, and each is tried twice.
    """
    put("in/a.csv", "id\n1\n")
    put("in/b.csv", "id,n\n2,x\n")
    look, asked = _late_values._look, []

    def flaky(*args: Any) -> Any:
        asked.append(1)
        if len(asked) <= fails:
            raise duckdb.IOException("HTTP 503")
        return look(*args)

    monkeypatch.setattr(_late_values, "_look", flaky)
    code = _ran(_document(PREVIEW, "csv", policy="strict"), work)
    assert code == ends and not OUT.exists()


# ── JSON ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    "first, late, value",
    [
        (7, '"5"', 5),
        (7, "5", 5),
        (7, '"0x1F"', 31),
        (7.5, '"6.5"', 6.5),
        (7.5, '"6.50"', 6.5),
        ([7], '["5"]', [5]),
        ([7.5], '["6.5", "5"]', [6.5, 5]),
    ],
)
def test_a_number_in_quotes_is_that_number(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    first: Any,
    late: str,
    value: Any,
    version: str,
) -> None:
    _files([{"id": n, "v": first} for n in range(39)])
    put("in/p39.ndjson", f'{{"id": 39, "v": {late}}}\n')
    assert _ran(_document(version, "ndjson"), work) == 0 and _told(caplog) == []
    types, held = _held()
    assert types["v"] == ("DOUBLE" if "7.5" in str(first) else "BIGINT") + "[]" * ("[" in late)
    assert held[-1] == (39, value)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("late", ['["x"]', "[true]", "[3.7]"])
def test_a_list_of_numbers_that_later_holds_something_else(
    work: Path, caplog: pytest.LogCaptureFixture, late: str, version: str
) -> None:
    _files([{"id": n, "v": [7]} for n in range(39)])
    put("in/p39.ndjson", f'{{"id": 39, "v": {late}}}\n')
    code = _ran(_document(version, "ndjson"), work)
    lands = late == "[3.7]" and _held()[1][-1][1] == [3.7]
    assert lands or code == 1 or (version == BEFORE and len(_told(caplog)) == 1)


#: What the first records hold, and a later one of another kind.
KINDS = {
    "true after numbers": ("5", "true"),
    "true after fractions": ("5.5", "true"),
    "a text after numbers": ("5", '"a b"'),
    "an object after numbers": ("5", '{"a":1}'),
    "a list after numbers": ("5", "[1]"),
    "a number after true": ("true", "5"),
    "a text after true": ("true", '"a b"'),
    "a word after dates": ('"2026-01-05"', '"n/a"'),
    "a number after objects": ('{"a":1}', "5"),
    "a fraction after numbers": ("5", "3.7"),
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", ["string", "json"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("files", [1, 40])
def test_a_column_of_text_or_json_holds_every_later_value(
    work: Path, caplog: pytest.LogCaptureFixture, files: int, kind: str, declared: str, version: str
) -> None:
    """It is the way out that the messages name, and the run still stopped: DuckDB read the column
    as numbers too, and ended at the text, or said that the file had changed."""
    first, late = KINDS[kind]
    if files == 1:
        rows = "".join(f'{{"id": {n}, "v": {first}}}\n' for n in range(MANY))
        put("in/a.ndjson", rows + f'{{"id": {MANY}, "v": {late}}}\n')
    else:
        for n in range(files):
            put(f"in/p{n:02}.ndjson", f'{{"id": {n}, "v": {late if n == files - 1 else first}}}\n')
    columns = {"id": "bigint", "v": declared}
    assert _ran(_document(version, "ndjson", columns), work) == 0 and _told(caplog) == []
    types, held = _held()
    assert types["v"] == {"string": "VARCHAR", "json": "JSON"}[declared]
    texts = [text.strip('"') if declared == "string" else text for text in (first, late)]
    assert [held[0][1], held[-1][1]] == texts


@pytest.mark.parametrize("declared", ["double", "boolean"])
def test_a_later_value_that_is_none_of_its_declared_type(work: Path, declared: str) -> None:
    """DuckDB makes 1.0 of ``true`` in a column of DOUBLE, and ``true`` of 5."""
    first, late = ("5.5", "true") if declared == "double" else ("true", "5")
    rows = "".join(f'{{"id": {n}, "v": {first}}}\n' for n in range(MANY))
    put("in/a.ndjson", rows + f'{{"id": {MANY}, "v": {late}}}\n')
    assert _ran(_document(PREVIEW, "ndjson", {"id": "bigint", "v": declared}), work) == 1
    said = _said(work)
    assert f"column 'v', declared {declared}" in said and not OUT.exists()


def test_the_way_out_under_evolve_all(work: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A contract before FLUID 0.8 lands there what it reads, also of a declared column."""
    _files([{"id": n, "v": 5 if n < 39 else True} for n in range(40)])
    columns = {"id": "bigint", "v": "string"}
    assert _ran(_document(BEFORE, "ndjson", columns, policy="evolve_all"), work) == 0
    (line,) = _told(caplog)
    assert "Set schemaPolicy to evolve_safe too" in line
    caplog.clear()
    assert _ran(_document(BEFORE, "ndjson", columns, policy="evolve_safe"), work) == 0
    assert _told(caplog) == [] and _held()[1][-1] == (39, "true")


@pytest.mark.parametrize("version", VERSIONS)
def test_fields_that_are_data(work: Path, caplog: pytest.LogCaptureFixture, version: str) -> None:
    """Each record of the last file has a key of its own: as fields they needed gigabytes."""
    _files([{"id": n, "o": {"a": 1}} for n in range(39)])
    _records("in/p39.ndjson", [{"id": 100 + n, "o": {f"k{n}": n}} for n in range(300)])
    code = _ran(_document(version, "ndjson", mode="incremental_append"), work)
    if version == PREVIEW or not DUCKDB_2:
        assert code == 1 and not OUT.exists()
        return
    assert (
        code == 0 and "column 'o' (its later records have so many other fields" in _told(caplog)[0]
    )


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", ["json", "string"])
@pytest.mark.parametrize("source", ["an append", "beside a fraction", "one file"])
def test_declared_fields_that_are_data(
    work: Path, caplog: pytest.LogCaptureFixture, source: str, declared: str, version: str
) -> None:
    """It is the way out that the message names. A column that is read as declared has every value,
    and the run stopped at it, or said that it is rounded."""
    first = [{"id": n, "v": 5, "o": {"a": 1}} for n in range(MANY if source == "one file" else 39)]
    late = [{"id": MANY + n, "v": 5, "o": {f"k{n}": n}} for n in range(300)]
    if source == "beside a fraction":
        late[-1]["v"] = 3.7
    if source == "one file":
        _records("in/a.ndjson", [*first, *late])
    else:
        _files(first)
        _records("in/p39.ndjson", late)
    mode = "incremental_append" if source == "an append" else "full_refresh"
    columns = {"id": "bigint", "o": declared}
    assert _ran(_document(version, "ndjson", columns, mode=mode), work) == 0
    types, held = _held()
    last = dict(zip(types, held[-1], strict=True))
    assert json.loads(last["o"]) == {"k299": 299} and _told(caplog) == []
    assert last["v"] == (3.7 if source == "beside a fraction" else 5)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("declared", ["json", "string"])
@pytest.mark.parametrize(
    ("folder", "mode"),
    [
        ("", "full_refresh"),
        ("day=5/", "full_refresh"),
        ("day=5/", "incremental_append"),
        ("day=5/hour=7/", "full_refresh"),
    ],
)
@pytest.mark.parametrize("what", ["maps", "an object and a number"])
def test_a_record_that_is_one_column(
    work: Path, what: str, folder: str, declared: str, mode: str, version: str
) -> None:
    """Its name is ``json``, and it lands beside the columns of the folders."""
    rows: List[Any] = [{"id": n, f"k{n}": n} for n in range(90)]
    if what != "maps":
        rows = [{"id": 0, "k0": 0}, 5]
    Path(f"in/{folder}").mkdir(parents=True, exist_ok=True)
    _records(f"in/{folder}a.ndjson", rows)
    document = _document(version, "ndjson", {"json": declared}, mode=mode, cursor="day")
    source = document["builds"][0]["properties"]["source"]
    source["streams"] = [f"./in/{'*/' * folder.count('/')}*.ndjson"]
    assert _ran(document, work) == 0
    held = duckdb.sql(f"SELECT CAST(json AS VARCHAR) FROM '{OUT}'").fetchall()
    assert len(held) == len(rows) and json.loads(held[0][0]) == {"id": 0, "k0": 0}


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_a_later_declared_object_whose_fields_are_data(work: Path, mode: str) -> None:
    _files([{"id": n, "v": 5} for n in range(39)])
    late = [{"id": 100 + n, "v": 5, "o": {f"k{n}": n}} for n in range(300)]
    late[-1]["v"] = 5 if mode == "incremental_append" else 3.7
    _records("in/p39.ndjson", late)
    columns = {"id": "bigint", "o": "json"}
    assert _ran(_document(PREVIEW, "ndjson", columns, mode=mode), work) == 0
    types, held = _held()
    last = dict(zip(types, held[-1], strict=True))
    assert json.loads(last["o"]) == {"k299": 299} and last["v"] == late[-1]["v"]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_map_that_holds_every_later_key(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """Beside another object whose keys are data, DuckDB has an object for it too."""
    first = [{"id": n, "m": {f"k{n % 300}": n}, "o": {"a": 1}} for n in range(MANY)]
    late = [{"id": MANY + n, "m": {"k1": 1}, "o": {f"k{n}": n}} for n in range(3000)]
    _records("in/a.ndjson", first)
    _records("in/b.ndjson", late)
    columns = {"id": "bigint", "o": "json"}
    assert _ran(_document(version, "ndjson", columns), work) == 0 and _told(caplog) == []
    types, held = _held()
    assert types["m"] == "MAP(VARCHAR, BIGINT)" and held[299][1] == {"k299": 299}


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
def test_one_declared_column_of_records_with_changing_keys(work: Path) -> None:
    """DuckDB took the whole record for the value of the column, which then was no number."""
    _files([{"id": n, "v": 5} for n in range(39)])
    late = [{"id": 100 + n, "v": 5, f"k{n}": n} for n in range(150)]
    late[-1]["v"] = 3.7
    _records("in/p39.ndjson", late)
    assert _ran(_document(PREVIEW, "ndjson"), work) == 0
    types, held = _held()
    assert (types["id"], types["v"], len(types)) == ("BIGINT", "DOUBLE", 152)
    last = dict(zip(types, held[-1], strict=True))
    assert (last["id"], last["v"], last["k149"], last["k1"]) == (249, 3.7, 149, None)


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("version", VERSIONS)
def test_keys_of_a_record_that_are_data(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """A thousand later columns needed 1.9 GB."""
    _files([{"id": n} for n in range(39)])
    _records("in/p39.ndjson", [{"id": 100 + n, f"k{n}": n} for n in range(300)])
    code = _ran(_document(version, "ndjson", mode="incremental_append"), work)
    if version == PREVIEW:
        assert code == 1 and "so many other keys" in _said(work) and not OUT.exists()
        return
    assert code == 0 and "so many other keys" in _told(caplog)[0]
    assert list(_held()[0]) == ["id"]


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
def test_the_way_out_for_keys_that_are_data(work: Path) -> None:
    _files([{"id": n} for n in range(39)])
    _records("in/p39.ndjson", [{"id": 100 + n, f"k{n}": n} for n in range(300)])
    columns = {"id": "bigint", **{f"k{n}": "bigint" for n in range(300)}}
    assert _ran(_document(PREVIEW, "ndjson", columns, mode="incremental_append"), work) == 0
    types, held = _held()
    assert len(types) == 301 and held[-1][list(types).index("k299")] == 299


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
def test_a_new_column_is_named(
    work: Path, caplog: pytest.LogCaptureFixture, mode: str, version: str
) -> None:
    """It has no mask, so whoever reads the log has to see it. Before FLUID 0.8 an incremental load
    takes it where the contract declares it."""
    caplog.set_level("INFO", logger="fluid_build.build_runners.duckdb._late_read")
    _files([{"id": n, **({"mail": "r@example.org"} if n == 39 else {})} for n in range(40)])
    assert _ran(_document(version, "ndjson", mode=mode), work) == 0
    if (mode, version) == ("incremental_append", BEFORE):
        assert "column 'mail' (only later records or files have it" in _told(caplog)[0]
        assert "declare it as string" in _told(caplog)[0] and list(_held()[0]) == ["id"]
        columns = {"id": "bigint", "mail": "string"}
        _files(
            [{"id": 50 + n, **({"mail": "r@example.org"} if n == 39 else {})} for n in range(40)]
        )
        assert _ran(_document(version, "ndjson", columns, mode=mode), work) == 0
        assert _held()[1][-1] == (89, "r@example.org")
    said = [m for m in caplog.messages if m.startswith("duckdb.late_values.taken")]
    assert said and all("columns 'mail':" in line for line in said)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("files", [1, 40])
@pytest.mark.parametrize("kind", ["an object", "a list of objects"])
def test_an_append_whose_object_lacks_a_field_of_the_table(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, files: int, version: str
) -> None:
    def value(**fields: Any) -> Any:
        return fields if kind == "an object" else [fields]

    document = _document(version, "ndjson", mode="incremental_append")
    _records("in/a.ndjson", [{"id": 1, "o": value(a=1, b=2)}])
    assert load(document, work) == 0
    _clear()
    count = MANY if files == 1 else files
    rows = [{"id": 10 + n, "o": value(a=n)} for n in range(count - 1)]
    rows.append({"id": 9 + count, "o": value(a=39, c=3)})
    _records("in/a.ndjson", rows) if files == 1 else _files(rows)
    assert _ran(document, work) == 0
    types, held = _held()
    # DuckDB 1.5.0 takes the types of one file from all of its records, so there none comes late.
    comes_late = files > 1 or duckdb.__version__ != "1.5.0"
    if version == BEFORE and comes_late:  # the contract does not declare the object
        assert types["o"].removesuffix("[]") == "STRUCT(a BIGINT, b BIGINT)"
        assert held[0][1] == value(a=1, b=2) and held[-1][1] == value(a=39, b=None)
        assert "column 'o' (only later records or files have a part of it" in _told(caplog)[0]
        return
    assert types["o"].removesuffix("[]") == "STRUCT(a BIGINT, b BIGINT, c BIGINT)"
    assert _told(caplog) == []
    assert held[0][1] == value(a=1, b=2, c=None) and held[1][1] == value(a=0, b=None, c=None)
    assert held[-1][1] == value(a=39, b=None, c=3)


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["an object", "a list of objects"])
def test_a_masked_object_keeps_its_hash_in_an_append(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    """A later field made another text of every object, and one value had two hashes."""

    def value(**fields: Any) -> Any:
        return fields if kind == "an object" else [fields]

    document = _document(version, "ndjson", mask=["o"], mode="incremental_append")
    _records("in/a.ndjson", [{"id": 1, "o": value(a=1)}])
    assert load(document, work) == 0
    _clear()
    _files([{"id": 10 + n, "o": value(a=1, **({"b": 2} if n == 39 else {}))} for n in range(40)])
    code = _ran(document, work)
    held = _held()[1]
    if version == PREVIEW:
        assert code == 1 and len(held) == 1
    else:
        assert code == 0 and len(held) == 41 and len({row[1] for row in held}) == 1
        assert "column 'o' (it has a cursor, a mask" in _told(caplog)[0]


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("version", VERSIONS)
def test_a_map_of_objects_of_which_some_lack_a_field(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    """It was no reason to stop: only the other column has something that comes late."""
    rows: List[Dict[str, Any]] = [
        {"id": n, "m": {f"k{n % 16}": {"a": 1, **({"b": 2} if n % 2 else {})}}, "o": {"a": 1}}
        for n in range(40)
    ]
    late = [{"id": 40 + n, "m": {"k1": {"a": 1}}, "o": {f"x{n}": n}} for n in range(40)]
    _files(rows)
    _records("in/z.ndjson", late)
    assert _ran(_document(version, "ndjson"), work) == 0 and _told(caplog) == []
    types, held = _held()
    assert types["m"] == "MAP(VARCHAR, STRUCT(a BIGINT, b BIGINT))"
    assert held[1][1] == {"k1": {"a": 1, "b": 2}} and held[-1][2]["x39"] == 39


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 ends at the field, as before")
@pytest.mark.parametrize("version", VERSIONS)
def test_a_mask_on_a_column_that_only_a_late_record_has(work: Path, version: str) -> None:
    _files([{"id": n, **({"mail": "r@example.org"} if n == 39 else {})} for n in range(40)])
    columns = {"id": "bigint", "mail": "string"}
    document = _document(version, "ndjson", columns, mask=["mail"], mode="incremental_append")
    assert _ran(document, work) == 0
    held = _held()[1]
    assert held[0][1] is None and len(held[-1][1]) == 64


# ── Outputs without types ────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
def test_an_append_to_a_csv_file_writes_each_number_as_it_is(
    work: Path, kind: str, version: str
) -> None:
    """As a DOUBLE column, 5 would be 5.0 there."""
    document = _document(version, kind, mode="incremental_append", fmt="csv")
    for start in (0, 100_000):
        if kind == "csv":
            rows = "".join(f"{start + n},5\n" for n in range(MANY))
            put("in/a.csv", f"id,v\n{rows}{start + MANY},3.7\n")
        else:
            _files([{"id": start + n, "v": 5 if n < 39 else 3.7} for n in range(40)])
        assert _ran(document, work) == 0
    with Path("out/loans.csv").open(newline="") as file:
        rows = [row["v"] for row in csv.DictReader(file)]
    assert sorted(set(rows)) == ["3.7", "5"] and rows.count("3.7") == 2


@pytest.mark.parametrize("version", VERSIONS)
def test_a_csv_file_of_one_column_is_read_back_as_one(work: Path, version: str) -> None:
    """From its rows DuckDB took the semicolon for the delimiter."""
    document = _document(version, "ndjson", {"t": "string"}, mode="incremental_append", fmt="csv")
    document["builds"][0]["properties"]["source"]["cursor_field"] = "t"
    texts = []
    for text in ("a;b", "c;d", "e;f"):
        texts.append(text)
        _records("in/a.ndjson", [{"t": one} for one in texts])
        assert load(document, work) == 0
    with Path("out/loans.csv").open(newline="") as file:
        assert list(csv.reader(file)) == [["t"], *([text] for text in texts)]


def test_an_append_to_a_json_file_leaves_every_earlier_value(work: Path) -> None:
    columns = {"id": "bigint", "s": "string", "b": "boolean", "tm": "time"}
    kwargs: Dict[str, Any] = {"mode": "incremental_append", "policy": "evolve_all", "fmt": "json"}
    document = _document(BEFORE, "ndjson", columns, **kwargs)
    first = {"id": 1, "s": 7, "b": 1, "tm": "10:00:00+02"}
    _records("in/a.ndjson", [first])
    assert load(document, work) == 0
    _records("in/a.ndjson", [{"id": 2, "s": "x", "b": True, "tm": "11:00:00"}])
    assert load(document, work) == 0
    assert json.loads(Path("out/loans.json").read_text().splitlines()[0]) == first


# ── Several CSV files ────────────────────────────────────────────────────


OTHERWISE = [
    ("01/25/2026", "05/01/2026", "2026-05-01"),
    ("cy", "'cy'", "'cy'"),
    ("a", "x;1", "x;1"),
]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("first", "second", "held"), OTHERWISE, ids=["month first", "other quotes", "a delimiter"]
)
def test_a_later_file_is_read_like_the_first_one(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    first: str,
    second: str,
    held: str,
    version: str,
) -> None:
    """By name DuckDB finds out about each file by itself, and 05/01/2026 is 5 January there."""
    put("in/a.csv", f"id,d\n1,{first}\n")
    put("in/b.csv", f"id,d,x\n2,{second},y\n")
    assert _ran(_document(version, "csv"), work) == 0 and _told(caplog) == []
    rows = duckdb.sql(f"SELECT id, d::VARCHAR, x FROM '{OUT}' ORDER BY id").fetchall()
    assert rows[-1] == (2, held, "y") and rows[0][2] is None


@pytest.mark.parametrize("version", VERSIONS)
def test_a_later_file_with_another_delimiter(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    put("in/a.csv", "id,v\n1,2\n")
    put("in/b.csv", "id;v;w\n3;4;x\n")
    assert _ran(_document(version, "csv"), work) == 0 and _told(caplog) == []
    assert _held()[1] == [(1, 2, None), (3, 4, "x")]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_later_file_that_duckdb_reads_otherwise(
    work: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """Where it cannot be told how the first file is read, no row is landed in two ways."""
    monkeypatch.setattr(_late_csv, "_of_the_first_file", lambda *_args: {})
    put("in/a.csv", "id,d\n1,01/25/2026\n")
    put("in/b.csv", "id,d,x\n2,05/01/2026,y\n")
    code = _ran(_document(version, "csv"), work)
    if version == PREVIEW:
        assert code == 1 and "DuckDB reads a later file otherwise" in _said(work)
        return
    held = duckdb.sql(f"SELECT id, d::VARCHAR FROM '{OUT}' ORDER BY id").fetchall()
    assert code == 0 and held == [(1, "2026-01-25"), (2, "2026-05-01")]
    assert "column 'x' (DuckDB reads a later file otherwise" in _told(caplog)[0]


def test_the_way_out_for_a_later_file_that_is_read_otherwise(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_late_csv, "_of_the_first_file", lambda *_args: {})
    put("in/a.csv", "id,d\n1,01/25/2026\n")
    put("in/b.csv", "id,d,x\n2,05/01/2026,y\n")
    document = _document(PREVIEW, "csv")
    reader = {"format": "csv", "options": {"dateformat": "%m/%d/%Y"}}
    document["builds"][0]["properties"]["source"]["reader"] = reader
    assert _ran(document, work) == 0
    held = duckdb.sql(f"SELECT d::VARCHAR, x FROM '{OUT}' ORDER BY id").fetchall()
    assert held == [("2026-01-25", None), ("2026-05-01", "y")]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["csv", "parquet"])
def test_a_file_name_that_is_a_pattern_for_another_one(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    """``a*`` is ``ab`` as well for DuckDB, and ``b[1]`` is ``b1``."""
    if kind == "csv":
        put("in/a*.csv", "id,day\n1,25/01/2026\n")
        put("in/ab.csv", "id,day,v\n2,05/01/2026,x\n")
    else:
        _parquet(**{"a1": "1::BIGINT AS id", "a[1]": "2::BIGINT AS id, 'x' AS v"})
        _parquet(**{"b1": "3::BIGINT AS id, DATE '2026-01-05' AS v"})
    assert _ran(_document(version, kind), work) == 0 and _told(caplog) == []
    rows = duckdb.sql(f"SELECT COLUMNS(*)::VARCHAR FROM '{OUT}' ORDER BY id").fetchall()
    if kind == "csv":
        assert rows == [("1", "2026-01-25", None), ("2", "2026-01-05", "x")]
    else:
        assert rows == [("1", None), ("2", "x"), ("3", "2026-01-05")]


@pytest.mark.parametrize("version", VERSIONS)
def test_dates_of_a_new_column_that_each_file_writes_as_it_likes(work: Path, version: str) -> None:
    """January in one file and May in the next: the text says what is meant."""
    put("in/a.csv", "id\n1\n")
    put("in/b.csv", "id,due\n2,01/25/2026\n")
    put("in/c.csv", "id,due\n3,05/01/2026\n")
    assert _ran(_document(version, "csv"), work) == 0
    assert [row[1] for row in _held()[1]] == [None, "01/25/2026", "05/01/2026"]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("declared", "text", "options", "held"),
    [
        ("date", "01/25/2026", {}, "2026-01-25"),
        ("date", "01/25/2026", {"dateformat": "%m/%d/%Y"}, "2026-01-25"),
        (
            "timestamp",
            "01/25/2026 10:30",
            {"timestampformat": "%m/%d/%Y %H:%M"},
            "2026-01-25 10:30:00",
        ),
    ],
)
def test_a_later_column_of_dates_that_the_contract_declares(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    declared: str,
    text: str,
    options: Dict[str, str],
    held: str,
    version: str,
) -> None:
    """In the first file it is the same date."""
    put("in/a.csv", "id\n1\n")
    put("in/b.csv", f"id,due\n2,{text}\n")
    document = _document(version, "csv", {"id": "bigint", "due": declared})
    reader = {"format": "csv", "options": options}
    document["builds"][0]["properties"]["source"]["reader"] = reader
    assert _ran(document, work) == 0 and _told(caplog) == []
    rows = duckdb.sql(f"SELECT due::VARCHAR FROM '{OUT}' ORDER BY id").fetchall()
    assert rows == [(None,), (held,)] and _held()[0]["due"] == declared.upper()


ALIKE: Dict[str, Sequence[Any]] = {
    "a table for rejected rows": (
        {"a": "id,v\n1,2\n", "b": "id,v\n3,4\n"},
        {"store_rejects": True},
    ),
    "an empty file": ({"a": "id,v\n1,2\n", "b": "", "c": "id,v\n3,4\n"}, {}),
    "a semicolon in a file of one column": ({"a": "note\nalpha\n", "b": "note\nx;1\ny;2\n"}, {}),
    "a bar in a file of one column": ({"a": "note\nalpha\n", "b": "note\nx|1\ny|2\n"}, {}),
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("case", ALIKE)
def test_files_in_which_nothing_comes_late(
    work: Path, caplog: pytest.LogCaptureFixture, case: str, version: str
) -> None:
    """The look failed, and from FLUID 0.8 on the run stopped."""
    files, options = ALIKE[case]
    for name, text in files.items():
        put(f"in/{name}.csv", text)
    document = _document(version, "csv")
    del document["exposes"][0]["contract"]["schema"]
    reader = {"format": "csv", "options": options}
    document["builds"][0]["properties"]["source"]["reader"] = reader
    assert _ran(document, work) == 0 and _told(caplog) == []
    assert not [m for m in caplog.messages if "later_values_not_checked" in m]
    (count,) = duckdb.sql(f"SELECT count(*) FROM '{OUT}'").fetchall()[0]
    assert count == (3 if "column" in case else 2)


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 reads such a column as text")
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("late", ["3.7", "007"])
def test_numbers_with_a_mark_for_thousands(
    work: Path, caplog: pytest.LogCaptureFixture, late: str, version: str
) -> None:
    """``1,000`` has a type of its own in DuckDB 2.0, and nobody looked at it."""
    put("in/a.csv", "id;v\n" + "".join(f"{n};1,000\n" for n in range(MANY)) + f"{MANY};{late}\n")
    document = _document(version, "csv")
    reader = {"format": "csv", "options": {"delim": ";", "thousands": ","}}
    document["builds"][0]["properties"]["source"]["reader"] = reader
    code = _ran(document, work)
    if version == PREVIEW:
        assert code == 1 and "column 'v' (its later values" in _said(work) and not OUT.exists()
    else:
        assert code == 0 and "column 'v' (its later values" in _told(caplog)[0]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["csv", "parquet"])
def test_a_later_column_that_is_named_like_those_of_duckdb(
    work: Path, kind: str, version: str
) -> None:
    if kind == "csv":
        put("in/a.csv", "id,v\n1,2\n")
        put("in/b.csv", "id,v,column1\n3,4,important\n")
    else:
        _parquet(a="1::BIGINT AS id, 2 AS v", b="3::BIGINT AS id, 4 AS v, 'important' AS column1")
    assert _ran(_document(version, kind), work) == 0
    assert _held()[0]["column1"] == "VARCHAR" and _held()[1][-1] == (3, 4, "important")


@pytest.mark.parametrize("version", VERSIONS)
def test_a_hundred_new_columns_cost_as_many_reads_as_one(
    work: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    from fluid_build.build_runners.duckdb import _late_values

    reads: List[int] = []
    counted = _late_values._with_a_value

    def count(*args: Any) -> Any:
        reads.append(1)
        return counted(*args)

    monkeypatch.setattr(_late_values, "_with_a_value", count)
    names = [f"c{n}" for n in range(100)]
    put("in/a.csv", "id\n1\n")
    put("in/b.csv", ",".join(["id", *names]) + "\n2" + ",7" * 99 + ",x\n")
    assert _ran(_document(version, "csv"), work) == 0
    assert len(reads) <= 4 and _held()[1][-1] == (2, *[7] * 99, "x")


# ── Options, and texts that a pattern missed ─────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("options", "first", "last"),
    [
        # A format for dates says nothing of the times, and the other way round.
        ({"dateformat": "%d/%m/%Y"}, "2026-01-05 10:00:00", "2026-01-05 10:00:00+05:00"),
        ({"timestampformat": "%d/%m/%Y %H:%M:%S"}, "2026-01-05", "2026-01-06 23:59:00"),
        ({}, "2026-01-05 10:00:00", "2026/01/05 10:00:00-05:00"),
        ({}, "10:00:00", "2026/01/05 11:00:00"),
    ],
)
def test_a_time_that_lost_a_part(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    options: Dict[str, Any],
    first: str,
    last: str,
    version: str,
) -> None:
    _csv("in/a.csv", "id,v", first, f"{MANY},{last}")
    document = _document(version, "csv")
    document["builds"][0]["properties"]["source"]["reader"] = {"format": "csv", "options": options}
    code = _ran(document, work)
    if version == PREVIEW:
        assert code == 1 and "column 'v' (its later values have another type" in _said(work)
    else:
        assert code == 0 and len(_told(caplog)) == 1


@pytest.mark.parametrize("version", VERSIONS)
def test_an_option_that_is_off(work: Path, caplog: pytest.LogCaptureFixture, version: str) -> None:
    put("in/a.csv", "id,v\n1,2\n")
    put("in/b.csv", "id,v,extra\n3,4,x\n")
    document = _document(version, "csv")
    options = {"union_by_name": False, "ignore_errors": False}
    document["builds"][0]["properties"]["source"]["reader"] = {"format": "csv", "options": options}
    assert _ran(document, work) == 0 and _held()[1][-1] == (3, 4, "x")


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("other", ["0x1F", "0b101"])
def test_a_fraction_beside_a_number_that_only_whole_numbers_know(
    work: Path, caplog: pytest.LogCaptureFixture, other: str, version: str
) -> None:
    _csv("in/a.csv", "id,v", "5", f"{MANY},3.7", f"{MANY + 1},{other}")
    code = _ran(_document(version, "csv"), work)
    if version == PREVIEW:
        assert code == 1 and "column 'v' (its later values have another type" in _said(work)
    else:
        assert code == 0 and [row[1] for row in _held()[1][-2:]] == [4, int(other, 0)]
        assert len(_told(caplog)) == 1


@pytest.mark.parametrize("version", VERSIONS)
def test_late_quotes_beside_an_empty_text_in_quotes(work: Path, version: str) -> None:
    _csv("in/a.csv", "id,w", "a", f'{MANY},""', f'{MANY + 1},"say ""hi"", twice"')
    assert _ran(_document(version, "csv"), work) == 0
    assert [row[1] for row in _held()[1][-2:]] == [None, 'say "hi", twice']


@pytest.mark.parametrize("last", ["3.7", "007"])
def test_a_column_that_an_earlier_contract_reads_as_declared(
    work: Path, caplog: pytest.LogCaptureFixture, last: str
) -> None:
    """Its guess is refused, so it is read as text, and nothing of it is left out."""
    _csv("in/a.csv", "id,v", "5", f"{MANY},{last}")
    assert _ran(_document(BEFORE, "csv", {"id": "bigint", "v": "string"}), work) == 0
    assert _told(caplog) == [] and _held()[1][-1][1] == last


@pytest.mark.parametrize("last", ["3.7", "007"])
def test_a_late_number_beside_a_folder_that_is_declared(work: Path, last: str) -> None:
    _csv("in/year=2026/a.csv", "id,v", "5", f"{MANY},{last}")
    columns = {"id": "bigint", "year": "string"}
    document = contract(PREVIEW, columns=columns, streams=["./in/year=*/a.csv"])
    assert load(document, work) == 0
    found = duckdb.sql(f"SELECT v::VARCHAR, year FROM '{OUT}' WHERE id = {MANY}").fetchall()
    assert found == [(last, "2026")]


# ── Parquet ──────────────────────────────────────────────────────────────


#: A new column in two files, and how the value of the second one lands, or ``None``: not at all.
TWO_TYPES = {
    "a whole number, a fraction": ("5::INTEGER", "2.5::DOUBLE", "2.5"),
    "a large type, a fraction": ("5::BIGINT", "2.5::DOUBLE", "2.5"),
    "a whole number, a decimal": ("5::INTEGER", "2.5::DECIMAL(12,2)", "2.50"),
    "a field more": ("{'a': 1}", "{'a': 2, 'b': 'u'}", "{'a': 2, 'b': u}"),
    "another order": ("{'a': 1, 'b': 2}", "{'b': 3, 'a': 4}", "{'a': 4, 'b': 3}"),
    "lists": ("[1::INTEGER]", "[2::BIGINT]", "[2]"),
    "a date, a time": (
        "DATE '2026-01-05'",
        "TIMESTAMP '2026-01-05 10:00:00'",
        "2026-01-05 10:00:00",
    ),
    "true, a whole number": ("true", "5::INTEGER", None),
    "a list of large numbers, of fractions": ("[9007199254740993]", "[1.5::DOUBLE]", None),
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("case", TWO_TYPES)
def test_a_new_column_that_two_files_have_in_two_types(
    work: Path, caplog: pytest.LogCaptureFixture, case: str, version: str
) -> None:
    first, second, lands = TWO_TYPES[case]
    _parquet(
        a="1::BIGINT AS id", b=f"2::BIGINT AS id, {first} AS n", c=f"3::BIGINT AS id, {second} AS n"
    )
    code = _ran(_document(version, "parquet"), work)
    if lands is None:
        assert code == (1 if version == PREVIEW else 0)
        assert version == PREVIEW or "write these files anew" in _told(caplog)[0]
        return
    assert code == 0 and _told(caplog) == []
    rows = duckdb.sql(f"SELECT n::VARCHAR FROM '{OUT}' ORDER BY id").fetchall()
    assert rows[0] == (None,) and rows[1][0] is not None and rows[2] == (lands,)


@pytest.mark.parametrize(
    ("files", "lands"),
    [
        (
            {
                "a": "1 AS id, {'city': 7} AS addr",
                "b": "2 AS id, {'city': 8} AS addr, 'ulm' AS city",
            },
            "ulm",
        ),
        (
            {
                "a": "1 AS id",
                "b": "2 AS id, 1.5::DECIMAL(10,2) AS city",
                "c": "3 AS id, 2.5::DECIMAL(12,2) AS city",
            },
            "2.50",
        ),
        (
            {
                "a": "1 AS id",
                "b": "2 AS id, {'a': 9007199254740993} AS city",
                "c": "3 AS id, {'a': 1.5::DOUBLE} AS city",
            },
            None,
        ),
        (
            {
                "a": "1 AS id",
                "b": "2 AS id, 9007199254740993 AS city",
                "c": "3 AS id, 1.5::DOUBLE AS City",
            },
            None,
        ),
    ],
    ids=["named like a field", "two decimals", "two numbers in an object", "another case"],
)
@pytest.mark.parametrize("version", VERSIONS)
def test_a_new_column_of_parquet_files(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    files: Dict[str, str],
    lands: Optional[str],
    version: str,
) -> None:
    _parquet(**{name: sql.replace(" AS id", "::BIGINT AS id", 1) for name, sql in files.items()})
    code = _ran(_document(version, "parquet"), work)
    if lands is None and version == PREVIEW:
        assert code == 1 and "write these files anew with one type" in _said(work)
        return
    assert code == 0 and ("city" in _held()[0]) is (lands is not None)
    if lands:
        (found,) = duckdb.sql(
            f"SELECT city::VARCHAR FROM '{OUT}' ORDER BY id DESC LIMIT 1"
        ).fetchall()
        assert found == (lands,)
    else:
        assert len(_told(caplog)) == 1


# ── Between the parts ────────────────────────────────────────────────────


@pytest.mark.parametrize("version", VERSIONS)
def test_every_stream_of_one_address_is_told(
    work: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    _csv("in/a.csv", "id,d", "2026-01-05", f"{MANY},2026-01-05 10:00:00")
    document = contract(version, columns={"id": "bigint"}, streams=["s1", "s2"])
    document["builds"][0]["properties"]["source"]["connection"] = {"uri": "./in/a.csv"}
    document["exposes"][0]["binding"]["location"]["path"] = "./out/"
    code = _ran(document, work)
    if version == PREVIEW:
        assert code not in (0, None) and not list(Path("out").glob("*.parquet"))
    else:
        assert code == 0 and len(_told(caplog)) == 2


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("streams", [["new", "old"], ["old", "new"]])
def test_each_stream_of_one_address_goes_by_its_own_table(
    work: Path, streams: List[str], version: str
) -> None:
    """The answer for the table of the first one held for all, and a table of an earlier run got
    another type."""

    def loads(names: List[str]) -> None:
        document = contract(
            version, columns={"id": "bigint"}, streams=names, mode="incremental_append"
        )
        document["builds"][0]["properties"]["source"]["connection"] = {"uri": "./in/a.csv"}
        path = "./out/" if len(names) > 1 else f"./out/{names[0]}.parquet"
        document["exposes"][0]["binding"]["location"]["path"] = path
        try:
            load(document, work)
        except PartialFailureError:
            assert version == PREVIEW

    _csv("in/a.csv", "id,v", "5", "10,5", rows=10)
    loads(["old"])
    _csv("in/a.csv", "id,v", "5", f"{MANY},3.7")
    loads(streams)
    types, held = _held(Path("out/new.parquet"))
    assert types["v"] == "DOUBLE" and held[-1] == (MANY, 3.7)
    types, held = _held(Path("out/old.parquet"))
    assert types["v"] == "BIGINT" and len(held) == (11 if version == PREVIEW else MANY + 1)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_table_outside_of_the_folder_of_the_product(work: Path, version: str) -> None:
    """The connection of the schema gate cannot read it, and its answer was kept for the load."""
    put("fluid.workspace.yaml", "name: library\n")
    product = work / "product"
    product.mkdir()
    (product / "pyproject.toml").touch()
    document = contract(
        version, columns={"id": "bigint"}, streams=["./in/a.csv"], mode="incremental_append"
    )
    document["exposes"][0]["binding"]["location"]["path"] = "../data/loans.parquet"
    (work / "data").mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(product)
        put("in/a.csv", "id,v\n1,0.5\n")
        assert load(document, product) == 0
        _csv("in/a.csv", "id,v", "5", f"{MANY},3.7")
        assert load(document, product) == 0, records(product)
    found = duckdb.sql(
        f"SELECT max(v) FILTER (id = {MANY}), typeof(any_value(v)) FROM 'data/loans.parquet'"
    )
    assert found.fetchall() == [(3.7, "DOUBLE")]


@pytest.mark.parametrize(
    ("declared", "policy"),
    [(name, "evolve_all") for name in ("numeric", "number", "decimal")] + [("numeric", None)],
)
def test_a_column_without_a_value_in_a_later_stream(
    work: Path, declared: str, policy: Optional[str]
) -> None:
    """DuckDB calls it text, and there is no value to correct."""
    put("in/a.csv", "id,v\n1,1.5\n")
    put("in/b.csv", "id,v\n2,\n")
    columns = {"id": "bigint", "v": declared}
    streams = ["./in/a.csv", "./in/b.csv"]
    document = contract(PREVIEW, columns=columns, streams=streams, policy=policy)
    document["exposes"][0]["binding"]["location"]["path"] = "./out/"
    assert load(document, work) == 0, records(work)


def test_a_gate_that_nobody_checks_keeps_no_value_back(work: Path) -> None:
    _csv("in/a.csv", "id,v", "5", f"{MANY},3.7")
    gate = {"rule": "unique", "column": "v", "severity": "error"}
    assert _ran(_document(PREVIEW, "csv", gate=gate), work) == 0
    assert _held()[1][-1][1] == 3.7


# ── The ways out that a message names ────────────────────────────────────


def _way_out(name: str) -> Sequence[Any]:
    """``(what makes it stop, what the message says, the declared type that helps)``."""
    ways: Dict[str, Sequence[Any]] = {
        "a mask": ({"mask": ["v"]}, "3.7", "under a mask as string", "string"),
        "a check": (
            {"gate": {"rule": "range", "column": "v", "min": 0, "severity": "error"}},
            "3.7",
            "with a type that holds all of them",
            "double",
        ),
        "a cursor": (
            {"cursor": "v", "mode": "incremental_append"},
            "7.5",
            "with a type that holds all of them",
            "double",
        ),
        "a large number": (
            {},
            f"3.7\n{MANY + 1},{LARGE}",
            "as decimal(38,9) or as string",
            "string",
        ),
        "a large number, decimal": (
            {},
            f"3.7\n{MANY + 1},{LARGE}",
            "as decimal(38,9) or as string",
            "decimal(38,9)",
        ),
    }
    return ways[name]


@pytest.mark.parametrize(
    "name", ["a mask", "a check", "a cursor", "a large number", "a large number, decimal"]
)
def test_the_way_out_of_a_message_works(work: Path, name: str) -> None:
    options, last, says, declared = _way_out(name)
    _csv("in/a.csv", "id,v", "5", f"{MANY},{last}")
    assert _ran(_document(PREVIEW, "csv", **options), work) == 1 and says in _said(work)
    shutil.rmtree(".fluid")
    columns = {"id": "bigint", "v": declared}
    assert _ran(_document(PREVIEW, "csv", columns, **options), work) == 0, _said(work)
    if name != "a mask":
        held = duckdb.sql(f"SELECT v::DOUBLE FROM '{OUT}' WHERE id = {MANY}").fetchall()
        assert held == [(float(last.split()[0]),)]


@pytest.mark.parametrize("declared", ["double", "string"])
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
def test_the_way_out_for_a_value_that_does_not_fit_the_table(
    work: Path, kind: str, declared: str
) -> None:
    def source(start: int, last: str) -> None:
        if kind == "csv":
            _csv("in/a.csv", "id,v", "5", f"{start + MANY},{last}")
        else:
            _files([{"id": start + n, "v": 5 if n < 39 else json.loads(last)} for n in range(40)])

    source(0, "5")
    assert load(_document(PREVIEW, kind, mode="incremental_append"), work) == 0
    source(100_000, "3.7")
    assert _ran(_document(PREVIEW, kind, mode="incremental_append"), work) == 1
    assert "declare it with the type of these values, such as double or string" in _said(work)
    shutil.rmtree(".fluid")
    OUT.unlink()
    columns = {"id": "bigint", "v": declared}
    assert _ran(_document(PREVIEW, kind, columns, mode="incremental_append"), work) == 0, _said(
        work
    )
    found = duckdb.sql(f"SELECT v::DOUBLE FROM '{OUT}' ORDER BY id DESC LIMIT 1").fetchall()
    assert found == [(3.7,)]


# ── A declared date or time, and a later text that holds more ────────────

#: A declared type, the text of the first rows, and a later one of which the type keeps a part.
LOSES_A_PART = [
    ("date", "2026-01-02", "2026-01-05 10:00:00"),
    ("date", "2026-01-02", "2026-01-05T10:00:00+02:00"),
    ("time", "10:00:00", "2026-01-05 11:00:00"),
    ("time", "10:00:00", "11:00:00+02:00"),
    ("timestamp", "2026-01-02 10:00:00", "2026-01-05 11:00:00+02:00"),
    ("timestamp", "2026-01-02", "2026-01-05 11:00:00+02:00"),
]


def _rows(kind: str, first: str, last: str) -> None:
    values = [*[first] * MANY, last, first]
    if kind == "csv":
        put("in/a.csv", "id,c\n" + "".join(f"{n},{value}\n" for n, value in enumerate(values)))
    else:
        _records("in/a.ndjson", [{"id": n, "c": value} for n, value in enumerate(values)])


@pytest.mark.parametrize("kind", ["csv", "ndjson"])
@pytest.mark.parametrize(("declared", "first", "last"), LOSES_A_PART)
def test_a_declared_date_or_time_does_not_lose_a_part(
    work: Path, declared: str, first: str, last: str, kind: str
) -> None:
    _rows(kind, first, last)
    columns = {"id": "bigint", "c": declared}
    assert _ran(_document(PREVIEW, kind, columns), work) == 1 and not OUT.exists()
    said = _said(work)  # of a JSON file DuckDB says the line alone
    assert ("column 'c'" in said or f"line {MANY + 1}" in said) and last not in said
    assert _ran(_document(PREVIEW, kind, {**columns, "c": "string"}), work) == 0
    assert _held()[1][MANY] == (MANY, last)


@pytest.mark.parametrize(
    ("declared", "first", "last", "held"),
    [
        ("date", "2026-01-02", "2026-01-05 00:00:00", "2026-01-05"),
        ("time", "10:00:00", "11:00:00.5", "11:00:00.5"),
        ("timestamp", "2026-01-02", "2026-01-05 11:00:00", "2026-01-05 11:00:00"),
        ("timestamp", "2026-01-02 10:00:00", "2026-01-05", "2026-01-05 00:00:00"),
        ("timestamptz", "2026-01-02 10:00:00", "2026-01-05 11:00:00+02:00", "2026-01-05 09:00:00"),
    ],
)
def test_a_declared_date_or_time_that_holds_the_later_text(
    work: Path, declared: str, first: str, last: str, held: str
) -> None:
    _rows("csv", first, last)
    assert _ran(_document(PREVIEW, "csv", {"id": "bigint", "c": declared}), work) == 0
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    read = f"SELECT c::{'TIMESTAMPTZ::TIMESTAMP' if declared == 'timestamptz' else 'VARCHAR'} FROM '{OUT}'"
    assert str(con.execute(f"{read} WHERE id = {MANY}").fetchall()[0][0]) == held


# ── A field that has no value yet, or two kinds of them ──────────────────

FEW = [{"id": n} for n in range(39)]
WITH_O = [{"id": n, "o": {"a": 1}} for n in range(39)]
AT = "2026-01-05 10:00:00"
#: The records of each run, and the values that the column holds in the end.
CHAINS = {
    "no value": ([[*FEW, {"id": 39, "c": None}], [{"id": 40, "c": "abc"}]], ["abc"]),
    "no value, then a time": ([[*FEW, {"id": 39, "c": None}], [{"id": 40, "c": AT}]], [AT]),
    "an empty list": ([[*FEW, {"id": 39, "c": []}], [{"id": 40, "c": ["a"]}]], [[], ["a"]]),
    "an empty list, then numbers": (
        [[*FEW, {"id": 39, "c": []}], [{"id": 40, "c": [5]}], [{"id": 41, "c": [6, 7]}]],
        [[], [5], [6, 7]],
    ),
    "none in the first records": ([[{"id": 1, "c": None}], [{"id": 2, "c": "abc"}]], ["abc"]),
    "none in the next run": (
        [[{"id": 1, "c": "x"}], [{"id": 2, "c": None}], [{"id": 3, "c": "y"}]],
        ["x", "y"],
    ),
    "two kinds": (
        [[*FEW[:38], {"id": 38, "c": 5}, {"id": 39, "c": "x"}], [{"id": 40, "c": "y"}]],
        [5, "x", "y"],
    ),
    "two kinds in a list": (
        [[{"id": 1, "c": [5, "x"]}], [{"id": 2, "c": ["y"]}]],
        [[5, "x"], ["y"]],
    ),
}


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("chain", CHAINS)
def test_the_type_of_a_field_that_has_no_value_yet(
    work: Path, caplog: pytest.LogCaptureFixture, chain: str, version: str
) -> None:
    """It is no type that a later value has to fit."""
    runs, values = CHAINS[chain]
    for records_of_a_run in runs:
        _clear() if Path("in").exists() else None
        _files(records_of_a_run)
        assert _ran(_document(version, "ndjson", mode="incremental_append"), work) == 0
    rows = duckdb.sql(f"SELECT to_json(c) FROM '{OUT}' WHERE c IS NOT NULL ORDER BY id").fetchall()
    held = [json.loads(row[0]) for row in rows]
    # Before FLUID 0.8 a new column is left out, and a warning names it.
    assert held == values or (version == BEFORE and held == values[len(values) - len(held) :])
    assert held == values or "column 'c' (only later records or files have it" in _told(caplog)[0]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("comes", ["in each record", "late"])
@pytest.mark.parametrize(("first", "later"), [(None, AT), ([], ["x"]), ("x", None)])
def test_a_field_of_an_object_that_has_no_value_yet(
    work: Path, caplog: pytest.LogCaptureFixture, first: Any, later: Any, comes: str, version: str
) -> None:
    if (comes, later) == ("late", None) and not DUCKDB_2:
        pytest.skip("DuckDB 1.5 ends at the field, as before")
    for run, value in ((1, first), (2, later)):
        _clear() if run > 1 else None
        with_it = range(39, 40) if comes == "late" else range(40)
        rows = [{"id": 100 * run + n, "o": {"a": 1}} for n in range(40)]
        for n in with_it:
            rows[n]["o"]["b"] = value
        _files(rows)
        assert _ran(_document(version, "ndjson", mode="incremental_append"), work) == 0
    if (comes, version) == ("late", BEFORE):
        assert _held()[0]["o"] == "STRUCT(a BIGINT)"
        assert "column 'o' (only later records or files have a part of it" in _told(caplog)[0]
        return
    rows = duckdb.sql(f"SELECT to_json(o.b) FROM '{OUT}' WHERE id % 100 = 39 ORDER BY id")
    assert [row[0] and json.loads(row[0]) for row in rows.fetchall()] == [first, later]


@pytest.mark.parametrize("kind", ["csv", "ndjson"])
@pytest.mark.parametrize(
    ("value", "declared"),
    [("7", "string"), ("7", "double"), ("2026-01-05", "timestamp"), ("3.7", "decimal(12,2)")],
)
def test_a_column_that_the_contract_declares_later(
    work: Path, caplog: pytest.LogCaptureFixture, value: str, declared: str, kind: str
) -> None:
    """In the second run of a contract before FLUID 0.8 only the last file has it. As another type
    than the one that the contract then declares it would stop the third run."""
    for run, columns in (
        (1, {"id": "bigint"}),
        (2, {"id": "bigint"}),
        (3, {"id": "bigint", "c": declared}),
    ):
        _clear() if run > 1 else None
        for number in range(40):
            last = {"c": value} if run == 3 or (run, number) == (2, 39) else {}
            row = {"id": 100 * run + number, **last}
            if kind == "csv":
                put(
                    f"in/{number:02}.csv",
                    ",".join(row) + "\n" + ",".join(map(str, row.values())) + "\n",
                )
            else:
                text = (
                    f', "c": {value if value[:4] != "2026" else json.dumps(value)}' if last else ""
                )
                put(f"in/{number:02}.ndjson", f'{{"id": {row["id"]}{text}}}\n')
        document = _document(BEFORE, kind, columns, mode="incremental_append")
        assert _ran(document, work) == 0, _said(work)
    assert len(_held()[1]) == 120 and _held()[1][-1][1] is not None
    (line,) = _told(caplog)
    assert "column 'c' (only later records or files have it" in line and "declare it as" in line


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("mode", ["full_refresh", "incremental_append"])
@pytest.mark.parametrize("first", [{"z": 1}, []])
def test_a_late_key_at_which_the_read_of_the_run_does_not_end(
    work: Path, caplog: pytest.LogCaptureFixture, first: Any, mode: str, version: str
) -> None:
    """DuckDB 1.5 ends at the key ``b`` where every column is read. The run does not read ``s``, as
    the declared type replaces it, so it lands without ``b`` and with 2 for 2.5."""
    rows: List[Dict[str, Any]] = [{"id": n, "s": first, "a": 1} for n in range(40)]
    rows[-1].update(a=2.5, b="new")
    _files(rows)
    columns = {"id": "bigint", "s": "string", "b": "string"}
    code = _ran(_document(version, "ndjson", columns, mode=mode), work)
    if DUCKDB_2:
        assert code == 0 and _held()[1][-1][2:] == (2.5, "new")
    elif version == PREVIEW:
        assert code == 1 and not OUT.exists()
        assert "what comes late in the files could not be looked at" in _said(work)
    else:
        assert code == 0 and len(_held()[1]) == 40
        assert "duckdb.json.later_values_not_checked" in caplog.text


@pytest.mark.parametrize("value", ["+4133", "word"])
def test_a_late_declared_column_beside_one_that_only_its_declared_type_reads(
    work: Path, caplog: pytest.LogCaptureFixture, value: str
) -> None:
    """Without its declared type DuckDB takes ``t``, which is empty in the first file, for a number
    and ends at the text in the second one. The run reads it as declared and does not end."""
    put("in/a.csv", "id,t\n1,\n2,\n3,\n4,\n")
    put("in/b.csv", f"id,c,t\n5,7.5,{value}\n")
    columns = {"id": "bigint", "c": "string", "t": "string"}
    assert _ran(_document(BEFORE, "csv", columns), work) == 0
    assert _held()[0].keys() == {"id", "t"} or _held()[1][-1][-1] is not None
    assert "c" in _held()[0] or "duckdb.csv.later_values_not_checked" in caplog.text


#: What only the last record of a run has: then the record of the next run, and its type there.
LATER = {
    "a column, null before": ({"c": None}, {"c": 5}, {"c": "x"}, "VARCHAR"),
    "a column, null before, then an object": ({"c": None}, {"c": 5}, {"c": {"a": 1}}, ""),
    "a field of an object": (
        {"o": {"a": 1}},
        {"o": {"a": 1, "b": "2026-01-05"}},
        {"o": {"a": 1, "b": 5}},
        "STRUCT(a BIGINT, b BIGINT)",
    ),
    "a field in a list of objects": (
        {"o": [{"a": 1}]},
        {"o": [{"a": 1, "b": "2026-01-05"}]},
        {"o": [{"a": 1, "b": 5}]},
        "STRUCT(a BIGINT, b BIGINT)[]",
    ),
    "a column beside one of objects that is declared as string": (
        {"s": {"z": 1}},
        {"s": {"z": 1}, "c": "2026-01-05"},
        {"s": {"z": 1}, "c": 5},
        "BIGINT",
    ),
}


@pytest.mark.parametrize("kind", LATER)
def test_before_08_a_late_value_fixes_no_type_of_the_table(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str
) -> None:
    """The contract does not declare it, so the next run can bring any other kind, and lands as if
    the value had not been there."""
    first, last, later, said = LATER[kind]
    rows = [{"id": n, **first} for n in range(40)]
    rows[-1].update(last)
    columns = {"id": "bigint", **({"s": "string"} if "s" in first else {})}
    name = list(last)[-1]
    for run, records_of_it in enumerate((rows, [{"id": 100, **later}])):
        _clear() if run else None
        _files(records_of_it)
        document = _document(BEFORE, "ndjson", columns, mode="incremental_append")
        assert _ran(document, work) == 0, _said(work)
    types, held = _held()
    assert len(held) == 41
    if name == "c" and "s" not in first and not DUCKDB_2:
        # DuckDB 1.5 has the nulls of the first records as JSON, which holds every later value.
        assert types["c"] == "JSON" and json.loads(held[-1][1]) == later["c"]
        assert json.loads(held[39][1]) == 5 and _told(caplog) == []
        return
    assert not said or types[name] == said
    got = held[-1][list(types).index(name)]
    assert got == later[name]
    (line,) = _told(caplog)
    assert f"column '{name}' (only later records or files have" in line


@pytest.mark.skipif(not DUCKDB_2, reason="DuckDB 1.5 has the column as JSON")
@pytest.mark.parametrize(("value", "declared"), [(5, "string"), ("2026-01-05", "string")])
def test_a_column_without_a_value_in_the_first_records_that_is_declared_later(
    work: Path, caplog: pytest.LogCaptureFixture, value: Any, declared: str
) -> None:
    _files([{"id": n, "c": value if n == 39 else None} for n in range(40)])
    assert _ran(_document(BEFORE, "ndjson", mode="incremental_append"), work) == 0
    _clear()
    _files([{"id": 100, "c": value}])
    columns = {"id": "bigint", "c": declared}
    assert _ran(_document(BEFORE, "ndjson", columns, mode="incremental_append"), work) == 0
    assert _held()[1][-1] == (100, str(value))
    assert "column 'c' (only later records or files have it" in _told(caplog)[0]


def test_a_full_refresh_before_08_lands_a_late_first_value(work: Path) -> None:
    """As in 0.59.0: nothing is added to its table."""
    _files([{"id": n, "c": 5 if n == 39 else None, "o": {"a": 1}} for n in range(40)])
    assert _ran(_document(BEFORE, "ndjson"), work) == 0
    assert str(_held()[1][-1][1]) == "5"
