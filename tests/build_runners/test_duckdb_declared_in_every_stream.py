# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""From FLUID 0.8 on a declared column lands as declared, or its stream stops: in every stream and
under every ``schemaPolicy``. The schema gate looks at the first stream only, and ``evolve_all``
lets a type change, so a word in a declared date landed as text there, and no run said it."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build._errors import PartialFailureError, SchemaDriftError  # noqa: E402
from fluid_build.providers._duckdb_sandbox import duckdb_version  # noqa: E402

from .test_duckdb_csv_declared_types import contract, load, put, records  # noqa: E402

BEFORE, PREVIEW = "0.7.7", "0.8.0-preview.1"
VERSIONS = [BEFORE, PREVIEW]
KINDS = ["csv", "ndjson", "sqlite"]
FITS = {
    "date": "2026-01-31",
    "timestamp": "2026-01-31 10:00:00",
    "time": "10:00:00",
    "bigint": "7",
}
#: Values that the declared type cannot hold, and no other type of theirs is the declared one.
WRONG = [
    ("date", "secret-word"),
    ("date", "2026-02-30"),
    ("date", "2026-01-31 10:00:00"),
    ("date", "537.25"),
    ("timestamp", "secret-word"),
    ("timestamp", "31.01.2026 at ten"),
    ("time", "secret-word"),
    ("bigint", "secret-word"),
]


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _file(kind: str, name: str, values: List[Tuple[int, str]]) -> None:
    """``values`` as ``{id: v}`` in a stream ``name`` of ``kind``."""
    if kind == "csv":
        put(f"in/{name}.csv", "id,v\n" + "".join(f"{n},{v}\n" for n, v in values))
    elif kind == "ndjson":
        bare = lambda v: v if v.replace(".", "", 1).isdigit() else f'"{v}"'  # noqa: E731
        put(f"in/{name}.ndjson", "".join(f'{{"id": {n}, "v": {bare(v)}}}\n' for n, v in values))
    else:
        Path("in").mkdir(exist_ok=True)
        con = sqlite3.connect("in/shop.db")
        con.execute(f"CREATE TABLE {name} (id INTEGER, v TEXT)")
        con.executemany(f"INSERT INTO {name} VALUES (?, ?)", values)
        con.commit()
        con.close()


def _document(
    kind: str, names: List[str], declared: str, version: str, policy: Optional[str]
) -> Dict[str, Any]:
    streams = names if kind == "sqlite" else [f"./in/{name}.{kind}" for name in names]
    columns = {"id": "bigint", "v": declared}
    document = contract(version, columns=columns, streams=streams, policy=policy)
    if kind == "sqlite":
        source = document["builds"][0]["properties"]["source"]
        source["kind"], source["connection"] = "sqlite", {"path": "./in/shop.db"}
    return document


def _ran(document: Dict[str, Any], work: Path) -> Any:
    try:
        return load(document, work)
    except SchemaDriftError:
        return "drift"
    except PartialFailureError:  # the other streams landed
        return "partial"


def _landed() -> Dict[str, str]:
    """``{stream: type of its v}`` of what is written. One stream alone has the output's name."""
    con = duckdb.connect()
    found = {}
    for path in Path("out").rglob("*.parquet") if Path("out").exists() else []:
        rows = con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()
        types = {str(row[0]): str(row[1]) for row in rows}
        if "v" in types:
            found[path.name.split(".")[0]] = types["v"]
    return found


@pytest.mark.parametrize("policy", [None, "evolve_safe", "evolve_all"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(("declared", "wrong"), WRONG)
def test_a_second_stream_with_a_value_that_does_not_fit_stops(
    work: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    declared: str,
    wrong: str,
    kind: str,
    policy: Optional[str],
) -> None:
    _file(kind, "first", [(1, FITS[declared])])
    _file(kind, "second", [(2, FITS[declared]), (3, wrong)])
    assert _ran(_document(kind, ["first", "second"], declared, PREVIEW, policy), work) == "partial"
    assert set(_landed()) == {"first"}
    said = " ".join((capsys.readouterr().out + records(work) + caplog.text).split())
    assert f"column 'v', declared {declared}" in said
    assert wrong not in said


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(("declared", "wrong"), WRONG)
def test_evolve_all_stops_at_it_in_the_first_stream_too(
    work: Path, declared: str, wrong: str, kind: str
) -> None:
    _file(kind, "first", [(1, FITS[declared]), (2, wrong)])
    assert _ran(_document(kind, ["first"], declared, PREVIEW, "evolve_all"), work) == 1
    assert _landed() == {}


@pytest.mark.parametrize("kind", KINDS)
def test_the_message_names_the_place_and_not_the_value(
    work: Path, capsys: pytest.CaptureFixture[str], kind: str
) -> None:
    _file(kind, "first", [(1, "2026-01-31")])
    _file(kind, "second", [(2, "2026-01-31"), (3, "2026-02-01"), (4, "secret-word")])
    assert _ran(_document(kind, ["first", "second"], "date", PREVIEW, None), work) == "partial"
    said = " ".join(records(work).split())
    place = {
        "csv": "./in/second.csv, data row 3",
        "ndjson": "./in/second.ndjson, data row 3",
        "sqlite": "table 'second' of ./in/shop.db, row 3",
    }[kind]
    assert (
        f"a value that does not fit its declared type: {place}, column 'v', declared date" in said
    )
    assert "declare a type that holds it" in said


@pytest.mark.parametrize("wrong", ["secret-word", "2026-02-30"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_schema_gate_still_has_the_first_stream(work: Path, kind: str, wrong: str) -> None:
    _file(kind, "first", [(1, "2026-01-31"), (2, wrong)])
    with pytest.raises(SchemaDriftError):
        load(_document(kind, ["first"], "date", PREVIEW, None), work)
    assert _landed() == {}


@pytest.mark.parametrize("policy", [None, "evolve_all"])
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
def test_a_contract_before_08_lands_as_it_did(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, policy: Optional[str]
) -> None:
    _file(kind, "first", [(1, "2026-01-31")])
    _file(kind, "second", [(2, "secret-word")])
    assert _ran(_document(kind, ["first", "second"], "date", BEFORE, policy), work) == 0
    assert _landed() == {"first": "DATE", "second": "VARCHAR"}
    said = [r for r in caplog.messages if "duckdb.declared_types.not_as_declared" in r]
    assert len(said) == (1 if policy else 0)


@pytest.mark.parametrize("policy", [None, "evolve_all"])
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
@pytest.mark.parametrize(
    ("declared", "value", "lands"),
    [
        ("date", "2026-02-01", "DATE"),
        ("timestamp", "2026-02-01 11:00:00", "TIMESTAMP"),
        ("timestamp", "2026-02-01", "TIMESTAMP"),
        # Documented: with an offset it lands with its time zone.
        ("timestamp", "2026-02-01T10:00:00+01:00", "TIMESTAMP WITH TIME ZONE"),
        ("string", "secret-word", "VARCHAR"),
        ("double", "7", "DOUBLE"),
    ],
)
def test_a_value_that_fits_lands(
    work: Path, declared: str, value: str, lands: str, kind: str, policy: Optional[str]
) -> None:
    _file(kind, "first", [(1, FITS.get(declared, value))])
    _file(kind, "second", [(2, value)])
    code = _ran(_document(kind, ["first", "second"], declared, PREVIEW, policy), work)
    if "+" in value and kind == "ndjson" and duckdb_version(duckdb) < (2, 0, 0):
        if duckdb_version(duckdb) < (1, 5, 1):  # a text there, in the first stream too
            assert code == "partial" and list(_landed()) == ["first"]
            return
        lands = "TIMESTAMP"  # in UTC
    assert code == 0 and _landed()["second"] == lands


@pytest.mark.parametrize("policy", [None, "evolve_all"])
def test_a_column_without_a_value_contradicts_no_type(work: Path, policy: Optional[str]) -> None:
    put("in/first.ndjson", '{"id": 1, "v": "2026-01-31"}\n')
    put("in/second.ndjson", '{"id": 2, "v": null}\n{"id": 3, "v": null}\n')
    put("in/third.ndjson", '{"id": 4}\n')
    document = _document("ndjson", ["first", "second", "third"], "date", PREVIEW, policy)
    assert _ran(document, work) == 0
    assert set(_landed()) == {"first", "second"}  # the third has no such column


def test_a_type_forge_hands_to_no_reader_still_lands(work: Path) -> None:
    """``struct<...>`` has no DuckDB type here, so the column keeps what the reader takes it for."""
    put("in/first.ndjson", '{"id": 1, "v": {"a": 1}}\n')
    document = _document("ndjson", ["first"], "struct<a:int>", PREVIEW, "evolve_all")
    assert _ran(document, work) == 0
    assert _landed()["loans"].startswith("STRUCT")


@pytest.mark.parametrize("policy", [None, "evolve_all"])
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
@pytest.mark.parametrize(
    ("declared", "values"),
    [
        ("date", [""] * 20_600 + ["2024-05-05"]),
        ("timestamp", ["2024-01-01", "2024-01-02 11:00:05"]),
        ("timestamp", [""] * 20_600 + ["2024-01-02 11:00:05"]),
        ("time", [""] * 20_600 + ["11:00:05"]),
    ],
)
def test_a_value_that_comes_late_and_fits_lands(
    work: Path, declared: str, values: List[str], kind: str, policy: Optional[str]
) -> None:
    """The reader takes the column for text, or for one without a value."""
    _file(kind, "first", [(1, FITS[declared])])
    if kind == "csv":
        _file(kind, "second", list(enumerate(values, 2)))
    else:
        rows = [
            f'{{"id": {n}, "v": {f"{chr(34)}{v}{chr(34)}" if v else "null"}}}'
            for n, v in enumerate(values, 2)
        ]
        put("in/second.ndjson", "\n".join(rows) + "\n")
    assert _ran(_document(kind, ["first", "second"], declared, PREVIEW, policy), work) == 0
    assert _landed() == {"first": declared.upper(), "second": declared.upper()}
    last = duckdb.sql(
        f"SELECT v::VARCHAR FROM 'out/in/second.{kind}.parquet' ORDER BY id DESC LIMIT 1"
    )
    assert last.fetchall() == [(values[-1],)]


@pytest.mark.parametrize("policy", [None, "evolve_all"])
def test_every_value_as_text_for_a_declared_date(work: Path, policy: Optional[str]) -> None:
    put("in/first.csv", "id,v\n1,2026-01-31\n")
    put("in/second.csv", "id,v\n2,2026-02-01\n")
    document = _document("csv", ["first", "second"], "date", PREVIEW, policy)
    source = document["builds"][0]["properties"]["source"]
    source["reader"] = {"format": "csv", "options": {"all_varchar": True}}
    assert _ran(document, work) == 0
    assert _landed() == {"first": "DATE", "second": "DATE"}


@pytest.mark.parametrize("policy", [None, "evolve_all"])
def test_a_masked_column_lands_as_what_its_strategy_makes(
    work: Path, monkeypatch: pytest.MonkeyPatch, policy: Optional[str]
) -> None:
    """A table of SQLite can have a date where the contract declares the text of the hash."""
    from fluid_build.build_runners._masking import DEFAULT_SALT_ENV

    monkeypatch.setenv(DEFAULT_SALT_ENV, "made-up-salt-for-a-test-0123456789abcdef")
    Path("in").mkdir()
    con = sqlite3.connect("in/shop.db")
    for name in ("first", "second"):
        con.execute(f"CREATE TABLE {name} (id INTEGER, v DATE)")
        con.execute(f"INSERT INTO {name} VALUES (1, '2024-01-01')")
    con.commit()
    con.close()
    document = _document("sqlite", ["first", "second"], "string", PREVIEW, policy)
    masking = [{"column": "v", "strategy": "hash"}]
    document["exposes"][0]["policy"] = {"privacy": {"masking": masking}}
    assert _ran(document, work) == 0
    assert _landed() == {"first": "VARCHAR", "second": "VARCHAR"}


def test_a_date_of_sqlite_for_a_declared_text_says_what_helps(work: Path) -> None:
    Path("in").mkdir()
    con = sqlite3.connect("in/shop.db")
    for name in ("first", "second"):
        con.execute(f"CREATE TABLE {name} (id INTEGER, v {'TEXT' if name == 'first' else 'DATE'})")
        con.execute(f"INSERT INTO {name} VALUES (1, '2024-01-01')")
    con.commit()
    con.close()
    document = _document("sqlite", ["first", "second"], "string", PREVIEW, None)
    assert _ran(document, work) == "partial"
    said = " ".join(records(work).split())
    assert "declared string" in said and "Declare the column as the source has it, as date" in said


@pytest.mark.parametrize("policy", [None, "evolve_all"])
@pytest.mark.parametrize("declared", ["numeric", "decimal", "number", "hugeint"])
@pytest.mark.parametrize("kind", ["csv", "ndjson"])
def test_a_number_without_a_size_is_a_number(
    work: Path, kind: str, declared: str, policy: Optional[str]
) -> None:
    """It is no DuckDB type of its own, so the column keeps what the reader takes it for."""
    _file(kind, "first", [(1, "1.5")])
    _file(kind, "second", [(2, "2.5"), (3, "secret-word")])
    _file(kind, "third", [(4, "7.5")])
    document = _document(kind, ["first", "second", "third"], declared, PREVIEW, policy)
    code = _ran(document, work)
    if code == "drift":  # the gate does not take a double for this name
        assert declared in ("decimal", "number") and policy is None
        return
    assert code == "partial" and _landed() == {"first": "DOUBLE", "third": "DOUBLE"}


@pytest.mark.parametrize("kind", ["csv", "ndjson"])
@pytest.mark.parametrize("policy", [None, "evolve_all"])
def test_a_word_after_many_empty_values_stops(work: Path, kind: str, policy: Optional[str]) -> None:
    """In the first stream too, where the reader has no type for the column."""
    values = [""] * 20_600 + ["secret-word"]
    if kind == "csv":
        _file(kind, "first", list(enumerate(values, 1)))
    else:
        rows = [
            f'{{"id": {n}, "v": {f"{chr(34)}{v}{chr(34)}" if v else "null"}}}'
            for n, v in enumerate(values, 1)
        ]
        put("in/first.ndjson", "\n".join(rows) + "\n")
    assert _ran(_document(kind, ["first"], "date", PREVIEW, policy), work) in (1, "drift")
    assert _landed() == {}
